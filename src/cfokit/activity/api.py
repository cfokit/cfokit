"""The activity module's REST surface: a router the module owns, included by `cfokit.server`.

The ledger's adapter cannot mount it — "the ledger depends on no module" is an `import-linter`
contract (ADR-0022). Amounts are strings, as on every other surface, because a JSON number
cannot carry the scale it was written at.
"""

from __future__ import annotations

import uuid
from datetime import date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, Path, Request, status
from pydantic import BaseModel
from pydantic import Field as Body

from cfokit.activity import Statement, StatementLine, source_ref
from cfokit.activity.config import FeedWiring
from cfokit.activity.errors import FeedUnavailable
from cfokit.activity.feed_service import LinkedAccount, begin_link, finish_link
from cfokit.activity.replay import stand_in_link
from cfokit.activity.service import Recorded, record_statement, statement_agreement
from cfokit.ledger.api import ERRORS, get_database, get_principal
from cfokit.ledger.api.models import Money
from cfokit.ledger.repository.unit_of_work import Database
from cfokit.ledger.service.principal import Principal

router = APIRouter(tags=["activity"])


class StatementLineModel(BaseModel):
    """One line, as printed."""

    transaction_date: date
    payee: str
    amount: Money = Body(description="Signed as a posting is signed: positive is a debit.")
    description: str | None = None


class StatementModel(BaseModel):
    """An account statement. Every figure signed as a posting is signed: positive is a debit,
    so a card's balance owed is negative."""

    account_id: str = Body(description="The entity's own account the statement is for.")
    period_start: date
    period_end: date = Body(description="Inclusive, as the statement prints it.")
    opening_balance: Money
    closing_balance: Money
    commodity: str
    lines: list[StatementLineModel] = Body(description="In the order they were printed.")


def _rendered(recorded: Recorded) -> dict[str, Any]:
    """The statement, and each line as the candidate assignment takes."""
    stored = recorded.stored
    statement = stored.statement
    follows = recorded.continuity
    return {
        "statement_id": stored.id,
        "replayed": recorded.replayed,
        "lines": len(statement.lines),
        "continuity": (
            None
            if follows is None
            else {
                "previous_statement_id": follows.previous_statement_id,
                "contiguous": follows.contiguous,
                "balance_continues": follows.balance_continues,
            }
        ),
        "candidates": [
            {
                "payee": line.payee,
                "amount": str(line.amount),
                "commodity": statement.commodity,
                "source_account_id": statement.account_id,
                "transaction_date": line.transaction_date.isoformat(),
                "source_kind": "upload",
                "source_ref": source_ref(stored.id, position),
                "description": line.description,
            }
            for position, line in enumerate(statement.lines, start=1)
        ],
    }


@router.post(
    "/entities/{entity_id}/account-statements",
    status_code=status.HTTP_201_CREATED,
    summary="Record an account statement, refused unless its lines account for its balances",
    responses=ERRORS,
)
def record_account_statement(
    body: StatementModel,
    entity_id: Annotated[str, Path()],
    principal: Annotated[Principal, Depends(get_principal)],
    database: Annotated[Database, Depends(get_database)],
    request_id: Annotated[str | None, Header(alias="X-Request-Id")] = None,
) -> dict[str, Any]:
    """`BKP-03`. Posts nothing and codes nothing: `candidates` is what to send to assignment,
    each carrying the reference its transaction will record (`BKP-19`). The same statement
    sent again replays; a different one overlapping it is refused."""
    recorded = record_statement(
        database,
        entity_id=entity_id,
        principal=principal,
        request_id=request_id or f"req-{uuid.uuid4().hex}",
        statement=Statement(
            account_id=body.account_id,
            period_start=body.period_start,
            period_end=body.period_end,
            opening_balance=body.opening_balance,
            closing_balance=body.closing_balance,
            commodity=body.commodity,
            lines=tuple(
                StatementLine(
                    transaction_date=line.transaction_date,
                    payee=line.payee,
                    amount=line.amount,
                    description=line.description,
                )
                for line in body.lines
            ),
        ),
    )
    return _rendered(recorded)


@router.get(
    "/entities/{entity_id}/account-statements/{statement_id}/agreement",
    summary="Whether the books' posted balances match the statement's",
    responses=ERRORS,
)
def account_statement_agreement(
    entity_id: Annotated[str, Path()],
    statement_id: Annotated[str, Path()],
    principal: Annotated[Principal, Depends(get_principal)],
    database: Annotated[Database, Depends(get_database)],
) -> dict[str, Any]:
    """Two figures and whether they agree, for the opening and the closing balance. Drafts are
    not in the books, so a statement whose lines await posting disagrees by what is waiting."""
    found = statement_agreement(
        database, entity_id=entity_id, principal=principal, statement_id=statement_id
    )
    return {
        "statement_id": found.statement_id,
        "agrees": found.agrees,
        "opening": {"stated": str(found.stated_opening), "books": str(found.books_opening)},
        "closing": {"stated": str(found.stated_closing), "books": str(found.books_closing)},
    }


# --- bank feeds (ADR-0062 § 3) ----------------------------------------------------------------


def get_feed(request: Request) -> FeedWiring:
    """The deployment's provider and seal, set by whatever composed the app.

    Absent where the deployment names no provider, which these routes answer with a refusal
    rather than by not existing, so the published contract is the same everywhere.
    """
    wiring = getattr(request.app.state, "feed", None)
    if not isinstance(wiring, FeedWiring):
        raise FeedUnavailable("this deployment connects no bank; upload statements instead")
    return wiring


class LinkedAccountModel(BaseModel):
    """One account the linking screen reported, and where its activity should land."""

    provider_account_id: str = Body(description="The provider's id for the account.")
    mask: str | None = Body(
        default=None, description="The last digits the provider shows, as the screen gave them."
    )
    account_id: str = Body(description="The company's own account its lines land on.")


class FinishLinkModel(BaseModel):
    """What the linking screen returned when the person finished, and the accounts chosen."""

    public_token: str = Body(description="Single use; exchanged at once, never stored.")
    institution_name: str | None = None
    accounts: list[LinkedAccountModel] = Body(
        description="Only these accounts are booked. Any other the link reaches is stored "
        "when it reports activity, and never booked."
    )


@router.post(
    "/entities/{entity_id}/feed-connections/link-token",
    summary="Start linking a bank: a short-lived token for the provider's own linking screen",
    responses=ERRORS,
)
def create_feed_link_token(
    entity_id: Annotated[str, Path()],
    principal: Annotated[Principal, Depends(get_principal)],
    database: Annotated[Database, Depends(get_database)],
    feed: Annotated[FeedWiring, Depends(get_feed)],
) -> dict[str, Any]:
    """`BKP-01`. Only for a person who may connect this company's bank, acting for themselves:
    a bank goes where its owner says, so an agent is refused. The token opens the provider's
    screen and nothing else; the bank's credentials go to the provider and never here.

    `provider` says which linking screen to open. With the replay, which reaches no bank and
    runs only on a loopback address, `stand_in` is what that screen reports when finished."""
    started = begin_link(
        database, entity_id=entity_id, principal=principal, provider=feed.provider
    )
    answer: dict[str, Any] = {
        "link_token": started.link_token,
        "expires_at": started.expires_at.isoformat(),
        "provider": feed.provider_name,
    }
    if feed.provider_name == "replay":
        answer["stand_in"] = stand_in_link()
    return answer


@router.post(
    "/entities/{entity_id}/feed-connections",
    status_code=status.HTTP_201_CREATED,
    summary="Connect a bank the person just linked, and start syncing it daily",
    responses=ERRORS,
)
def create_feed_connection(
    body: FinishLinkModel,
    entity_id: Annotated[str, Path()],
    principal: Annotated[Principal, Depends(get_principal)],
    database: Annotated[Database, Depends(get_database)],
    feed: Annotated[FeedWiring, Depends(get_feed)],
    request_id: Annotated[str | None, Header(alias="X-Request-Id")] = None,
) -> dict[str, Any]:
    """A link this company already reaches is refused before the exchange, as
    `feed_already_connected`, so it is never billed twice. The first sync is queued at once;
    its lines are coded by the company's rules, and what no rule codes waits for a person."""
    connection_id = finish_link(
        database,
        entity_id=entity_id,
        principal=principal,
        request_id=request_id or f"req-{uuid.uuid4().hex}",
        provider_name=feed.provider_name,
        provider=feed.provider,
        seal=feed.seal,
        public_token=body.public_token,
        institution_name=body.institution_name,
        accounts=[
            LinkedAccount(
                provider_account_id=account.provider_account_id,
                mask=account.mask,
                account_id=account.account_id,
            )
            for account in body.accounts
        ],
    )
    return {"connection_id": connection_id}
