"""The replay provider: Plaid's API answered from responses CFOKit wrote (ADR-0062 § 2).

**Not a fake provider. A fake bank behind the real one.** `PlaidProvider` runs unchanged over
this transport, so local development, the demo and the suite drive the same parsing, paging,
restart and sign translation production does. What is invented is only what Plaid would have
said, and each answer is written in the shape Plaid's reference publishes — every step cites
the page it follows, and a step with no citation cannot be built.

**Only on a loopback address** (`feed.replay_allowed`). The bank here does not exist; its lines
in books anyone else can reach would read as a real bank's. Its institution says so in its name,
and every id it issues carries `replay`.

**The script.** One checking account and one card. The first synchronization reads two pages of
history, the second of them holding a pending card charge. The next one is a day at a bank:
the pending charge posts under a new id that names the pending one, a coffee gains a tip, and
a card charge is withdrawn. After that, nothing new.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from cfokit.activity.plaid import PlaidProvider, Response, decode

__all__ = [
    "ACCESS_TOKEN",
    "INSTITUTION",
    "ITEM_ID",
    "PUBLIC_TOKEN",
    "ReplayTransport",
    "Step",
    "replay_provider",
    "stand_in_link",
]

REFERENCE = "https://plaid.com/docs/api/"

INSTITUTION = "Replay Bank (not a real bank)"
ITEM_ID = "item-replay-0001"
ACCESS_TOKEN = "access-replay-0001"  # noqa: S105 — a replay's, reaching no bank.
PUBLIC_TOKEN = "public-replay-0001"  # noqa: S105

_CHECKING = "acct-replay-checking"
_CARD = "acct-replay-card"


@dataclass(frozen=True)
class Step:
    """One endpoint the replay answers, and the Plaid reference page its answer follows."""

    path: str
    cites: str
    answer: Callable[[ReplayTransport, Mapping[str, Any]], Response]

    def __post_init__(self) -> None:
        if not self.cites.startswith(REFERENCE):
            raise ValueError(f"replay step {self.path} cites no Plaid reference page")


def _ok(text: str) -> Response:
    return Response(200, decode(text))


def _error(status: int, error_type: str, error_code: str, request_id: str) -> Response:
    # https://plaid.com/docs/errors/: the shape every Plaid error shares.
    return Response(
        status,
        {
            "error_type": error_type,
            "error_code": error_code,
            "error_message": "replay",
            "display_message": None,
            "request_id": request_id,
        },
    )


_ACCOUNTS = f"""[
  {{"account_id": "{_CHECKING}", "name": "Replay Checking", "official_name": null,
    "mask": "0000", "type": "depository", "subtype": "checking",
    "balances": {{"available": 7420.13, "current": 7420.13, "limit": null,
                  "iso_currency_code": "USD", "unofficial_currency_code": null}}}},
  {{"account_id": "{_CARD}", "name": "Replay Card", "official_name": null,
    "mask": "0001", "type": "credit", "subtype": "credit card",
    "balances": {{"available": null, "current": 427.20, "limit": 5000,
                  "iso_currency_code": "USD", "unofficial_currency_code": null}}}}
]"""


def _transaction(
    transaction_id: str,
    account_id: str,
    on: str,
    amount: str,
    merchant: str,
    description: str,
    *,
    pending: bool = False,
    pending_transaction_id: str | None = None,
) -> str:
    # https://plaid.com/docs/api/products/transactions/#transactionssync, the transaction
    # object. `amount` is Plaid's sign: positive when money moves out.
    return json.dumps(
        {
            "transaction_id": transaction_id,
            "account_id": account_id,
            "date": on,
            "authorized_date": on,
            "amount": "AMOUNT",
            "iso_currency_code": "USD",
            "unofficial_currency_code": None,
            "merchant_name": merchant,
            "name": description,
            "original_description": description,
            "pending": pending,
            "pending_transaction_id": pending_transaction_id,
            "payment_channel": "in store",
        }
    ).replace('"AMOUNT"', amount)


_COFFEE = _transaction(
    "txn-replay-0001", _CHECKING, "2026-11-02", "4.50", "Blue Bottle Coffee", "BLUE BOTTLE #12"
)
_COFFEE_WITH_TIP = _transaction(
    "txn-replay-0001", _CHECKING, "2026-11-02", "4.75", "Blue Bottle Coffee", "BLUE BOTTLE #12"
)
_PAYROLL = _transaction(
    "txn-replay-0002", _CHECKING, "2026-11-03", "-2500.00", "Acme Payroll", "ACME PAYROLL DEP"
)
_DESIGN_TOOL = _transaction(
    "txn-replay-0003", _CARD, "2026-11-04", "15.00", "Figma", "FIGMA MONTHLY"
)
_UTILITY = _transaction(
    "txn-replay-0004", _CHECKING, "2026-11-05", "182.37", "Pacific Gas & Electric", "PGANDE WEB"
)
_FLIGHT_PENDING = _transaction(
    "txn-replay-0005p",
    _CARD,
    "2026-11-06",
    "412.20",
    "Delta Air Lines",
    "DELTA AIR",
    pending=True,
)
_FLIGHT_POSTED = _transaction(
    "txn-replay-0005",
    _CARD,
    "2026-11-07",
    "412.20",
    "Delta Air Lines",
    "DELTA AIR",
    pending_transaction_id="txn-replay-0005p",
)


def _page(
    added: list[str],
    modified: list[str],
    removed: list[tuple[str, str]],
    next_cursor: str,
    has_more: bool,
    status: str,
    request_id: str,
) -> str:
    removals = ", ".join(
        f'{{"transaction_id": "{transaction}", "account_id": "{account}"}}'
        for transaction, account in removed
    )
    return f"""{{
  "added": [{", ".join(added)}],
  "modified": [{", ".join(modified)}],
  "removed": [{removals}],
  "accounts": {_ACCOUNTS},
  "next_cursor": "{next_cursor}",
  "has_more": {"true" if has_more else "false"},
  "transactions_update_status": "{status}",
  "request_id": "{request_id}"
}}"""


_SYNC = {
    None: _page(
        [_COFFEE, _PAYROLL, _DESIGN_TOOL],
        [],
        [],
        "cursor-replay-1",
        True,
        "HISTORICAL_UPDATE_COMPLETE",
        "req-replay-sync-1",
    ),
    "cursor-replay-1": _page(
        [_UTILITY, _FLIGHT_PENDING],
        [],
        [],
        "cursor-replay-2",
        False,
        "HISTORICAL_UPDATE_COMPLETE",
        "req-replay-sync-2",
    ),
    "cursor-replay-2": _page(
        [_FLIGHT_POSTED],
        [_COFFEE_WITH_TIP],
        [("txn-replay-0005p", _CARD), ("txn-replay-0003", _CARD)],
        "cursor-replay-3",
        False,
        "HISTORICAL_UPDATE_COMPLETE",
        "req-replay-sync-3",
    ),
    "cursor-replay-3": _page(
        [], [], [], "cursor-replay-3", False, "HISTORICAL_UPDATE_COMPLETE", "req-replay-sync-4"
    ),
}


class ReplayTransport:
    """A `Transport` that answers Plaid's paths from the script above.

    It checks a request the way Plaid would where a mistake here would hide one in
    `PlaidProvider`: a missing required field, an unknown credential, a removed item.
    """

    def __init__(self) -> None:
        self.removed = False
        self.login_required = False
        self.calls: list[str] = []

    def post(self, path: str, body: Mapping[str, Any]) -> Response:
        self.calls.append(path)
        step = STEPS.get(path)
        if step is None:
            return _error(404, "INVALID_REQUEST", "UNKNOWN_FIELDS", "req-replay-unknown")
        return step.answer(self, body)

    def _token(self, body: Mapping[str, Any]) -> Response | None:
        if body.get("access_token") != ACCESS_TOKEN or self.removed:
            return _error(400, "INVALID_INPUT", "INVALID_ACCESS_TOKEN", "req-replay-token")
        if self.login_required:
            return _error(400, "ITEM_ERROR", "ITEM_LOGIN_REQUIRED", "req-replay-login")
        return None

    def _link_token(self, body: Mapping[str, Any]) -> Response:
        required = ("client_name", "language", "country_codes", "user")
        if any(not body.get(field) for field in required) or not body["user"].get(
            "client_user_id"
        ):
            return _error(400, "INVALID_REQUEST", "MISSING_FIELDS", "req-replay-link")
        if "access_token" in body:
            if (refused := self._token(body)) and refused.body["error_code"] != (
                "ITEM_LOGIN_REQUIRED"
            ):
                return refused
        elif body.get("products") != ["transactions"]:
            return _error(400, "INVALID_REQUEST", "MISSING_FIELDS", "req-replay-link")
        return _ok(
            '{"link_token": "link-replay-0001", "expiration": "2026-12-08T20:00:00Z",'
            ' "request_id": "req-replay-link"}'
        )

    def _exchange(self, body: Mapping[str, Any]) -> Response:
        if body.get("public_token") != PUBLIC_TOKEN:
            return _error(400, "INVALID_INPUT", "INVALID_PUBLIC_TOKEN", "req-replay-exchange")
        self.removed = False
        return _ok(
            f'{{"access_token": "{ACCESS_TOKEN}", "item_id": "{ITEM_ID}",'
            ' "request_id": "req-replay-exchange"}'
        )

    def _accounts(self, body: Mapping[str, Any]) -> Response:
        if refused := self._token(body):
            return refused
        return _ok(
            f'{{"accounts": {_ACCOUNTS}, "item": {{"item_id": "{ITEM_ID}",'
            f' "institution_id": "ins_replay", "institution_name": "{INSTITUTION}"}},'
            ' "request_id": "req-replay-accounts"}'
        )

    def _sync(self, body: Mapping[str, Any]) -> Response:
        if refused := self._token(body):
            return refused
        page = _SYNC.get(body.get("cursor"))
        if page is None:
            return _error(400, "INVALID_INPUT", "INVALID_FIELD", "req-replay-cursor")
        return _ok(page)

    def _item(self, body: Mapping[str, Any]) -> Response:
        if body.get("access_token") != ACCESS_TOKEN or self.removed:
            return _error(400, "INVALID_INPUT", "INVALID_ACCESS_TOKEN", "req-replay-token")
        error = (
            '{"error_type": "ITEM_ERROR", "error_code": "ITEM_LOGIN_REQUIRED"}'
            if self.login_required
            else "null"
        )
        return _ok(
            f'{{"item": {{"item_id": "{ITEM_ID}", "institution_id": "ins_replay",'
            f' "institution_name": "{INSTITUTION}", "error": {error},'
            ' "consent_expiration_time": null, "update_type": "background"},'
            ' "status": {"transactions": {"last_successful_update": "2026-12-08T12:00:00Z",'
            ' "last_failed_update": null}}, "request_id": "req-replay-item"}'
        )

    def _remove(self, body: Mapping[str, Any]) -> Response:
        if body.get("access_token") != ACCESS_TOKEN or self.removed:
            return _error(400, "INVALID_INPUT", "INVALID_ACCESS_TOKEN", "req-replay-token")
        self.removed = True
        return _ok('{"request_id": "req-replay-remove"}')


STEPS: dict[str, Step] = {
    step.path: step
    for step in (
        Step(
            "/link/token/create",
            "https://plaid.com/docs/api/link/#linktokencreate",
            ReplayTransport._link_token,
        ),
        Step(
            "/item/public_token/exchange",
            "https://plaid.com/docs/api/items/#itempublic_tokenexchange",
            ReplayTransport._exchange,
        ),
        Step(
            "/accounts/get",
            "https://plaid.com/docs/api/accounts/#accountsget",
            ReplayTransport._accounts,
        ),
        Step(
            "/transactions/sync",
            "https://plaid.com/docs/api/products/transactions/#transactionssync",
            ReplayTransport._sync,
        ),
        Step("/item/get", "https://plaid.com/docs/api/items/#itemget", ReplayTransport._item),
        Step(
            "/item/remove",
            "https://plaid.com/docs/api/items/#itemremove",
            ReplayTransport._remove,
        ),
    )
}


def stand_in_link() -> dict[str, Any]:
    """What the web client's stand-in for Plaid Link reports when the person finishes it.

    Plaid Link's `onSuccess` gives the public token and, in its metadata, the institution and
    each account's id, name, mask and subtype
    (https://plaid.com/docs/link/web/#onsuccess). The stand-in completes without a bank
    (ADR-0062 § 2), so the server hands it this replay's own answer to report back.
    """
    return {
        "public_token": PUBLIC_TOKEN,
        "institution_name": INSTITUTION,
        "accounts": [
            {
                "id": account["account_id"],
                "name": account["name"],
                "mask": account["mask"],
                "subtype": account["subtype"],
            }
            for account in json.loads(_ACCOUNTS)
        ],
    }


def replay_provider(transport: ReplayTransport | None = None) -> PlaidProvider:
    """The Plaid provider over the replay. The caller checks `replay_allowed` first."""
    return PlaidProvider(transport or ReplayTransport())
