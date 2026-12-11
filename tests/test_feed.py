"""The bank feed's foundation (ADR-0062). Layer 1 of ADR-0036: no database, no network.

**Where the expected values come from.** The sign of every amount comes from Plaid's own
reference for `/transactions/sync` — "Positive values when money moves out of the account;
negative values when money moves in" — set against a posting's sign, positive is a debit
(`candidate.py`). The paging, restart and all-or-nothing behavior come from ADR-0062 § 4 and
Plaid's reference for the same endpoint. The refusal of `feed` from every interface is
ADR-0062 § 1, checked against the committed contracts, which are a second enforcement point
independent of the models that generate them. The replay's own figures are chosen by hand in
`replay.py`, and each expectation below restates them rather than reading them back.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import ValidationError

from cfokit.activity.errors import FeedProviderFailed, FeedSyncUnsettled, FeedTokenUnreadable
from cfokit.activity.feed import AccessToken, ChangeKind, line_reference, replay_allowed
from cfokit.activity.plaid import (
    MUTATION_DURING_PAGINATION,
    HttpsTransport,
    PlaidProvider,
    Response,
    decode,
)
from cfokit.activity.replay import (
    ACCESS_TOKEN,
    INSTITUTION,
    ITEM_ID,
    PUBLIC_TOKEN,
    STEPS,
    ReplayTransport,
    Step,
    replay_provider,
)
from cfokit.activity.seal import LocalSeal
from cfokit.assignment.api import CandidateModel
from cfokit.assignment.mcp import CandidateArgument

CONTRACTS = Path(__file__).resolve().parent.parent / "docs" / "contracts"
ENTITY = "00000000-0000-0000-0000-00000000000e"
CONNECTION = "00000000-0000-0000-0000-00000000000c"
KEY = bytes(range(32))


# --- ADR-0062 § 1: no interface accepts a feed line


def _source_kind_enums(node: Any, root: Mapping[str, Any]) -> Iterator[set[str]]:
    """Every set of values a `source_kind` property admits, following `$ref`s."""

    def resolve(schema: Any) -> Any:
        while isinstance(schema, dict) and "$ref" in schema:
            target: Any = root
            for part in schema["$ref"].lstrip("#/").split("/"):
                target = target[part]
            schema = target
        return schema

    def values(schema: Any) -> set[str]:
        schema = resolve(schema)
        found: set[str] = set()
        if isinstance(schema, dict):
            found.update(schema.get("enum", []))
            if "const" in schema:
                found.add(schema["const"])
            for key in ("anyOf", "oneOf", "allOf"):
                for option in schema.get(key, []):
                    found |= values(option)
        return found

    if isinstance(node, dict):
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict) and "source_kind" in value:
                yield values(value["source_kind"])
            yield from _source_kind_enums(value, root)
    elif isinstance(node, list):
        for item in node:
            yield from _source_kind_enums(item, root)


def test_the_published_rest_contract_admits_no_feed_line() -> None:
    contract = json.loads((CONTRACTS / "openapi.json").read_text())
    admitted = list(_source_kind_enums(contract, contract))
    assert admitted, "the candidate shape is published, so its source_kind is too"
    assert all(kinds == {"upload", "manual"} for kinds in admitted)


def test_the_published_mcp_tools_admit_no_feed_line() -> None:
    admitted: list[set[str]] = []
    for tool in json.loads((CONTRACTS / "mcp-tools.json").read_text()):
        admitted += _source_kind_enums(tool["inputSchema"], tool["inputSchema"])
    assert admitted, "run_assignment takes candidates, so a source_kind is published"
    assert all(kinds == {"upload", "manual"} for kinds in admitted)


CANDIDATE = {
    "payee": "Blue Bottle Coffee",
    "amount": "-4.50",
    "commodity": "USD",
    "source_account_id": "00000000-0000-0000-0000-000000000001",
    "transaction_date": "2026-11-02",
    "source_ref": "statement:1:1",
}


@pytest.mark.parametrize("model", [CandidateModel, CandidateArgument])
def test_a_caller_cannot_send_a_feed_line(
    model: type[CandidateModel | CandidateArgument],
) -> None:
    with pytest.raises(ValidationError):
        model.model_validate({**CANDIDATE, "source_kind": "feed"})


@pytest.mark.parametrize("model", [CandidateModel, CandidateArgument])
@pytest.mark.parametrize("kind", ["upload", "manual"])
def test_a_caller_still_sends_uploads_and_manual_lines(
    model: type[CandidateModel | CandidateArgument], kind: str
) -> None:
    assert model.model_validate({**CANDIDATE, "source_kind": kind}).source_kind == kind


# --- ADR-0062 § 2: the replay is Plaid's API, and says where it got each answer


def test_every_replay_step_cites_the_plaid_page_it_follows() -> None:
    assert set(STEPS) == {
        "/link/token/create",
        "/item/public_token/exchange",
        "/accounts/get",
        "/transactions/sync",
        "/item/get",
        "/item/remove",
    }
    assert all(step.cites.startswith("https://plaid.com/docs/api/") for step in STEPS.values())


def test_a_replay_step_without_a_citation_cannot_be_built() -> None:
    with pytest.raises(ValueError, match="cites no Plaid reference"):
        Step("/transactions/sync", "", ReplayTransport._sync)


@pytest.mark.parametrize(
    ("address", "allowed"),
    [
        ("http://localhost:8000", True),
        ("http://cfokit.localhost", True),
        ("http://127.0.0.1:8000", True),
        ("http://127.8.9.10", True),
        ("http://[::1]:8000", True),
        ("https://cfokit.example.com", False),
        ("https://localhost.example.com", False),
        ("http://10.0.0.5", False),
        ("http://192.168.1.2:8000", False),
        ("not a url", False),
        ("", False),
    ],
)
def test_the_replay_runs_only_on_loopback(address: str, allowed: bool) -> None:
    assert replay_allowed(address) is allowed


# --- Linking


def test_linking_starts_with_a_short_lived_token_and_ends_with_a_connection() -> None:
    provider = replay_provider()
    started = provider.begin_link(user_reference="person-1", webhook=None)
    assert started.link_token == "link-replay-0001"  # noqa: S105
    assert started.expires_at.tzinfo is not None

    completed = provider.complete_link(PUBLIC_TOKEN)
    assert completed.item_id == ITEM_ID
    assert completed.institution_name == INSTITUTION
    assert completed.access_token == AccessToken(ACCESS_TOKEN)
    assert [(a.name, a.type, a.currency) for a in completed.accounts] == [
        ("Replay Checking", "depository", "USD"),
        ("Replay Card", "credit", "USD"),
    ]


def test_a_link_with_an_unknown_public_token_is_refused_with_plaids_code() -> None:
    with pytest.raises(FeedProviderFailed) as refused:
        replay_provider().complete_link("public-someone-else")
    assert refused.value.provider_code == "INVALID_PUBLIC_TOKEN"


# --- ADR-0062 § 4 and § 5: synchronizing


def test_the_first_sync_reads_every_page_of_history_and_translates_the_sign() -> None:
    synced = replay_provider().synchronize(AccessToken(ACCESS_TOKEN), None)

    assert synced.cursor_before is None
    assert synced.cursor_after == "cursor-replay-2"
    assert synced.pages == 2
    assert synced.restarts == 0
    amounts = {
        change.transaction_id: change.transaction.amount
        for change in synced.changes
        if change.transaction
    }
    # Plaid: coffee 4.50 out, payroll 2500.00 in, design tool 15.00 out, utility 182.37 out,
    # flight 412.20 out and still pending. Out is a credit to the account; in is a debit.
    assert amounts == {
        "txn-replay-0001": Decimal("-4.50"),
        "txn-replay-0002": Decimal("2500.00"),
        "txn-replay-0003": Decimal("-15.00"),
        "txn-replay-0004": Decimal("-182.37"),
        "txn-replay-0005p": Decimal("-412.20"),
    }
    assert all(isinstance(amount, Decimal) for amount in amounts.values())
    assert {c.transaction_id for c in synced.changes if c.bookable()} == {
        "txn-replay-0001",
        "txn-replay-0002",
        "txn-replay-0003",
        "txn-replay-0004",
    }


def test_a_pending_transaction_is_received_and_never_bookable() -> None:
    synced = replay_provider().synchronize(AccessToken(ACCESS_TOKEN), None)
    (pending,) = [c for c in synced.changes if c.transaction and c.transaction.pending]
    assert pending.transaction_id == "txn-replay-0005p"
    assert not pending.bookable()


def test_the_next_sync_carries_the_banks_corrections_and_only_the_new_one_is_bookable() -> None:
    synced = replay_provider().synchronize(AccessToken(ACCESS_TOKEN), "cursor-replay-2")

    assert synced.cursor_after == "cursor-replay-3"
    by_kind = {
        kind: sorted(c.transaction_id for c in synced.changes if c.kind is kind)
        for kind in ChangeKind
    }
    assert by_kind == {
        ChangeKind.ADDED: ["txn-replay-0005"],
        ChangeKind.MODIFIED: ["txn-replay-0001"],
        ChangeKind.REMOVED: ["txn-replay-0003", "txn-replay-0005p"],
    }
    (posted,) = [c for c in synced.changes if c.bookable()]
    assert posted.transaction is not None
    assert posted.transaction.pending_transaction_id == "txn-replay-0005p"
    (tipped,) = [c for c in synced.changes if c.kind is ChangeKind.MODIFIED]
    assert tipped.transaction is not None and tipped.transaction.amount == Decimal("-4.75")


def test_a_sync_with_nothing_new_stays_at_its_cursor() -> None:
    synced = replay_provider().synchronize(AccessToken(ACCESS_TOKEN), "cursor-replay-3")
    assert synced.changes == ()
    assert synced.cursor_after == "cursor-replay-3"


def test_each_change_keeps_what_the_bank_said_with_its_amount_exact() -> None:
    synced = replay_provider().synchronize(AccessToken(ACCESS_TOKEN), None)
    (coffee,) = [c for c in synced.changes if c.transaction_id == "txn-replay-0001"]
    received = json.loads(coffee.received)
    assert received["amount"] == "4.50"
    assert received["original_description"] == "BLUE BOTTLE #12"


class Interrupting:
    """A transport that refuses the `nth` sync call it sees, once, with a Plaid error code."""

    def __init__(self, inner: ReplayTransport, *, nth: int, code: str, times: int = 1) -> None:
        self.inner = inner
        self.nth = nth
        self.code = code
        self.times = times
        self.syncs = 0

    def post(self, path: str, body: Mapping[str, Any]) -> Response:
        if path == "/transactions/sync":
            self.syncs += 1
            if self.times and self.syncs % self.nth == 0:
                self.times -= 1
                return Response(
                    400,
                    {"error_type": "TRANSACTIONS_ERROR", "error_code": self.code},
                )
        return self.inner.post(path, body)


def test_a_refusal_part_way_through_returns_nothing_to_store() -> None:
    provider = PlaidProvider(Interrupting(ReplayTransport(), nth=2, code="INSTITUTION_DOWN"))
    with pytest.raises(FeedProviderFailed) as refused:
        provider.synchronize(AccessToken(ACCESS_TOKEN), None)
    assert refused.value.provider_code == "INSTITUTION_DOWN"


def test_data_moving_during_paging_restarts_from_the_first_cursor() -> None:
    transport = Interrupting(ReplayTransport(), nth=2, code=MUTATION_DURING_PAGINATION)
    synced = PlaidProvider(transport).synchronize(AccessToken(ACCESS_TOKEN), None)
    assert synced.restarts == 1
    assert synced.cursor_before is None
    assert synced.cursor_after == "cursor-replay-2"
    # The first attempt's first page is not kept beside the second's: five changes, once each.
    assert len(synced.changes) == 5
    assert len({c.transaction_id for c in synced.changes}) == 5


def test_data_that_never_settles_fails_the_sync() -> None:
    transport = Interrupting(
        ReplayTransport(), nth=1, code=MUTATION_DURING_PAGINATION, times=99
    )
    with pytest.raises(FeedSyncUnsettled):
        PlaidProvider(transport, max_restarts=2).synchronize(AccessToken(ACCESS_TOKEN), None)
    assert transport.syncs == 3


@given(st.decimals(min_value=-(10**9), max_value=10**9, places=2, allow_nan=False))
def test_every_plaid_amount_becomes_its_negation(plaid_amount: Decimal) -> None:
    entry = {
        "transaction_id": "t",
        "account_id": "a",
        "date": "2026-11-02",
        "amount": "AMOUNT",
        "iso_currency_code": "USD",
        "merchant_name": "Someone",
        "pending": False,
    }
    page = {
        "added": [entry],
        "modified": [],
        "removed": [],
        "accounts": [],
        "next_cursor": "c",
        "has_more": False,
    }
    text = json.dumps(page).replace('"AMOUNT"', str(plaid_amount))

    class Once:
        def post(self, path: str, body: Mapping[str, Any]) -> Response:
            return Response(200, decode(text))

    (change,) = PlaidProvider(Once()).synchronize(AccessToken("x"), None).changes
    assert change.transaction is not None
    assert change.transaction.amount == -plaid_amount


# --- ADR-0062 § 7: a broken connection, and removal


def test_a_connection_needing_its_owner_reports_plaids_code() -> None:
    transport = ReplayTransport()
    transport.login_required = True
    provider = replay_provider(transport)
    token = AccessToken(ACCESS_TOKEN)

    with pytest.raises(FeedProviderFailed) as refused:
        provider.synchronize(token, None)
    assert refused.value.provider_code == "ITEM_LOGIN_REQUIRED"
    assert provider.health(token).error_code == "ITEM_LOGIN_REQUIRED"
    # Repair is Link's update mode, which works on exactly such a connection.
    repaired = provider.begin_link(user_reference="person-1", webhook=None, repairing=token)
    assert repaired.link_token


def test_a_healthy_connection_reports_when_it_last_updated() -> None:
    health = replay_provider().health(AccessToken(ACCESS_TOKEN))
    assert health.error_code is None
    assert health.item_id == ITEM_ID
    assert health.last_successful_update is not None


def test_a_removed_connection_no_longer_reads() -> None:
    provider = replay_provider()
    token = AccessToken(ACCESS_TOKEN)
    provider.remove(token)
    with pytest.raises(FeedProviderFailed) as refused:
        provider.synchronize(token, None)
    assert refused.value.provider_code == "INVALID_ACCESS_TOKEN"


# --- ADR-0062 § 6: the credential never shows, and is sealed to where it belongs


def test_a_token_never_prints() -> None:
    token = AccessToken(ACCESS_TOKEN)
    completed = replay_provider().complete_link(PUBLIC_TOKEN)
    for shown in (repr(token), str(token), f"{token}", repr(completed), str(completed)):
        assert ACCESS_TOKEN not in shown


def test_a_refusal_never_carries_the_token() -> None:
    transport = ReplayTransport()
    transport.login_required = True
    with pytest.raises(FeedProviderFailed) as refused:
        replay_provider(transport).synchronize(AccessToken(ACCESS_TOKEN), None)
    assert ACCESS_TOKEN not in str(refused.value)
    assert ACCESS_TOKEN not in refused.value.message


def test_the_https_transport_never_prints_its_secret() -> None:
    transport = HttpsTransport(environment="sandbox", client_id="client-1", secret="shh-secret")  # noqa: S106
    assert "shh-secret" not in repr(transport)
    with pytest.raises(ValueError):
        HttpsTransport(environment="development", client_id="c", secret="s")  # noqa: S106


def test_a_sealed_token_opens_for_its_own_connection() -> None:
    seal = LocalSeal(KEY)
    token = AccessToken(ACCESS_TOKEN)
    sealed = seal.seal(token, entity_id=ENTITY, connection_id=CONNECTION)
    assert ACCESS_TOKEN.encode() not in sealed
    assert seal.open(sealed, entity_id=ENTITY, connection_id=CONNECTION) == token


def test_sealing_twice_gives_two_different_results() -> None:
    seal = LocalSeal(KEY)
    token = AccessToken(ACCESS_TOKEN)
    first = seal.seal(token, entity_id=ENTITY, connection_id=CONNECTION)
    second = seal.seal(token, entity_id=ENTITY, connection_id=CONNECTION)
    assert first != second


@pytest.mark.parametrize(
    ("entity", "connection"),
    [
        (ENTITY, "00000000-0000-0000-0000-0000000000cc"),
        ("00000000-0000-0000-0000-0000000000ee", CONNECTION),
    ],
)
def test_a_sealed_token_moved_elsewhere_does_not_open(entity: str, connection: str) -> None:
    seal = LocalSeal(KEY)
    sealed = seal.seal(AccessToken(ACCESS_TOKEN), entity_id=ENTITY, connection_id=CONNECTION)
    with pytest.raises(FeedTokenUnreadable):
        seal.open(sealed, entity_id=entity, connection_id=connection)


def test_a_sealed_token_does_not_open_under_another_key() -> None:
    sealed = LocalSeal(KEY).seal(
        AccessToken(ACCESS_TOKEN), entity_id=ENTITY, connection_id=CONNECTION
    )
    with pytest.raises(FeedTokenUnreadable):
        LocalSeal(bytes(32)).open(sealed, entity_id=ENTITY, connection_id=CONNECTION)


def test_the_local_seal_takes_a_32_byte_key_in_base64() -> None:
    import base64

    seal = LocalSeal.from_base64(base64.b64encode(KEY).decode())
    token = AccessToken(ACCESS_TOKEN)
    sealed = LocalSeal(KEY).seal(token, entity_id=ENTITY, connection_id=CONNECTION)
    assert seal.open(sealed, entity_id=ENTITY, connection_id=CONNECTION) == token
    with pytest.raises(ValueError):
        LocalSeal.from_base64(base64.b64encode(bytes(16)).decode())
    with pytest.raises(ValueError):
        LocalSeal.from_base64("not base64!")


def test_a_feed_line_is_named_for_its_connection_and_the_banks_id() -> None:
    assert line_reference(CONNECTION, "txn-1") == f"feed:{CONNECTION}:txn-1"
    with pytest.raises(ValueError):
        line_reference(CONNECTION, "")


def test_the_provider_never_learns_who_is_linking() -> None:
    """Plaid asks that `client_user_id` carry no personal information
    (https://plaid.com/docs/api/link/#linktokencreate), and an issuer's subject can be an email
    address. The reference is stable for one person and differs between two."""
    from cfokit.activity.feed_service import feed_user_reference

    reference = feed_user_reference("geoff@example.com")

    assert "geoff" not in reference and "example" not in reference
    assert reference == feed_user_reference("geoff@example.com")
    assert reference != feed_user_reference("tijana@example.com")
