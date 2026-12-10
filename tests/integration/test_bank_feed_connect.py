"""Connecting a bank over REST, as the connect page will (ADR-0062 § 3).

Against the replay bank, so every expected value comes from the ADR or from the replay's script
of Plaid's documented answers (`cfokit.activity.replay`), never from a first run (ADR-0036).
"""

from __future__ import annotations

import uuid
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient

from cfokit.activity.config import FeedWiring
from cfokit.activity.replay import INSTITUTION, PUBLIC_TOKEN, ReplayTransport, replay_provider
from cfokit.activity.seal import LocalSeal
from cfokit.ledger.config import Settings
from cfokit.ledger.repository.unit_of_work import Database
from cfokit.ledger.service.administration import create_account
from cfokit.ledger.service.principal import ActorClass, Principal
from cfokit.server import rest_app

pytestmark = pytest.mark.integration

OWNER = Principal(id="user:geoff", actor_class=ActorClass.PERSON)
AGENT = Principal(id="client:skill", actor_class=ActorClass.AGENT, acting_for=OWNER.id)
SEAL = LocalSeal(b"\x07" * 32)
CHECKING = "acct-replay-checking"
CARD = "acct-replay-card"
EXCHANGE = "/item/public_token/exchange"


class StubAuthenticator:
    """Stands in for the issuer; a token's shape still decides who is acting (ADR-0033)."""

    def __init__(self, principal: Principal = OWNER) -> None:
        self._principal = principal

    def claims_for(self, credential: str | None) -> dict[str, Any]:
        claims: dict[str, Any] = {
            "sub": self._principal.id,
            "azp": "cfokit-web",
            "iss": "http://localhost:8180/realms/cfokit",
            "aud": "cfokit-ledger",
        }
        if self._principal.acting_for is not None:
            claims["act"] = {"sub": self._principal.acting_for}
        return claims


@pytest.fixture
def settings(app_dsn: str) -> Settings:
    return Settings(
        database_url=app_dsn,
        public_base_url="http://localhost:8080",
        auth_issuer_url="http://localhost:8180/realms/cfokit",
        auth_audience="cfokit-ledger",
    )


@pytest.fixture
def transport() -> ReplayTransport:
    return ReplayTransport()


def client_for(
    settings: Settings, transport: ReplayTransport | None, principal: Principal = OWNER
) -> TestClient:
    app = rest_app(settings, authenticator=StubAuthenticator(principal))
    if transport is not None:
        app.state.feed = FeedWiring(
            provider_name="replay", provider=replay_provider(transport), seal=SEAL
        )
    return TestClient(app)


@pytest.fixture
def client(settings: Settings, transport: ReplayTransport) -> TestClient:
    return client_for(settings, transport)


@pytest.fixture
def entity(owned_books: tuple[str, str, str]) -> str:
    return owned_books[0]


@pytest.fixture
def chart(database: Database, owned_books: tuple[str, str, str]) -> dict[str, str]:
    entity_id, cash, _ = owned_books
    card = create_account(
        database,
        entity_id=entity_id,
        principal=OWNER,
        request_id="connect-test",
        code="2100",
        name="Card",
        account_type="liability",
    )
    return {"Bank": cash, "Card": card}


def finish(client: TestClient, entity: str, accounts: list[dict[str, Any]]) -> Any:
    return client.post(
        f"/entities/{entity}/feed-connections",
        json={
            "public_token": PUBLIC_TOKEN,
            "institution_name": INSTITUTION,
            "accounts": accounts,
        },
    )


def checking(chart: dict[str, str]) -> dict[str, Any]:
    """The replay's checking account as the linking screen reports it: mask 0000."""
    return {"provider_account_id": CHECKING, "mask": "0000", "account_id": chart["Bank"]}


def rows(owner_conn: psycopg.Connection[Any], sql: str, **params: Any) -> list[tuple[Any, ...]]:
    with owner_conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


# --- the link token -----------------------------------------------------------------------


def test_a_person_who_may_connect_gets_a_link_token(
    client: TestClient, entity: str, transport: ReplayTransport
) -> None:
    answered = client.post(f"/entities/{entity}/feed-connections/link-token")

    assert answered.status_code == 200, answered.text
    assert answered.json()["link_token"] == "link-replay-0001"  # noqa: S105 - the replay's own
    assert transport.calls == ["/link/token/create"]


def test_the_replay_says_so_and_hands_the_stand_in_its_own_answer(
    client: TestClient, entity: str
) -> None:
    """ADR-0062 § 2: with the replay, a stand-in replaces Plaid Link and completes without a
    bank. What it reports is the replay's script of Plaid's documented accounts: checking ending
    0000 and a card ending 0001, behind the replay's own public token."""
    answered = client.post(f"/entities/{entity}/feed-connections/link-token").json()

    assert answered["provider"] == "replay"
    stand_in = answered["stand_in"]
    assert stand_in["public_token"] == PUBLIC_TOKEN
    assert stand_in["institution_name"] == INSTITUTION
    assert [(a["id"], a["mask"]) for a in stand_in["accounts"]] == [
        (CHECKING, "0000"),
        (CARD, "0001"),
    ]


def test_what_the_stand_in_reports_finishes_a_link(
    client: TestClient, entity: str, chart: dict[str, str]
) -> None:
    """The web client sends back what the stand-in reported, as it would Plaid Link's."""
    stand_in = client.post(f"/entities/{entity}/feed-connections/link-token").json()["stand_in"]
    card = next(a for a in stand_in["accounts"] if a["id"] == CARD)

    answered = client.post(
        f"/entities/{entity}/feed-connections",
        json={
            "public_token": stand_in["public_token"],
            "institution_name": stand_in["institution_name"],
            "accounts": [
                {
                    "provider_account_id": card["id"],
                    "mask": card["mask"],
                    "account_id": chart["Card"],
                }
            ],
        },
    )

    assert answered.status_code == 201, answered.text


def test_an_agent_gets_no_link_token_and_the_provider_is_never_asked(
    settings: Settings, entity: str, transport: ReplayTransport
) -> None:
    """§ 3: connecting is a person's own act, so the token is refused before it exists."""
    agent = client_for(settings, transport, AGENT)

    answered = agent.post(f"/entities/{entity}/feed-connections/link-token")

    assert answered.status_code == 403
    assert answered.json()["code"] == "not_a_person"
    assert transport.calls == []


def test_a_deployment_with_no_provider_refuses_and_still_serves_the_routes(
    settings: Settings, entity: str
) -> None:
    """The routes exist everywhere, so the contract is the same; without a provider they say
    so, and uploads remain the way in (`BKP-03`)."""
    unwired = client_for(settings, None)

    token = unwired.post(f"/entities/{entity}/feed-connections/link-token")
    connected = unwired.post(
        f"/entities/{entity}/feed-connections",
        json={"public_token": PUBLIC_TOKEN, "accounts": []},
    )

    assert (token.status_code, token.json()["code"]) == (501, "feed_unavailable")
    assert (connected.status_code, connected.json()["code"]) == (501, "feed_unavailable")


# --- finishing the link -------------------------------------------------------------------


def test_finishing_a_link_connects_only_the_accounts_chosen_and_queues_the_first_sync(
    client: TestClient,
    entity: str,
    chart: dict[str, str],
    owner_conn: psycopg.Connection[Any],
) -> None:
    """The replay link reaches a checking account and a card; the person chose checking."""
    answered = finish(client, entity, [checking(chart)])

    assert answered.status_code == 201, answered.text
    connection_id = answered.json()["connection_id"]
    assert rows(
        owner_conn,
        "SELECT provider_account_id, account_id::text FROM feed_account"
        " WHERE connection_id = %(c)s",
        c=connection_id,
    ) == [(CHECKING, chart["Bank"])]
    assert rows(
        owner_conn,
        "SELECT kind FROM work_run WHERE entity_id = %(e)s AND reference = %(c)s",
        e=entity,
        c=connection_id,
    ) == [("feed_sync",)]


def test_the_same_account_again_is_refused_before_the_exchange(
    client: TestClient, entity: str, chart: dict[str, str], transport: ReplayTransport
) -> None:
    """§ 3: a duplicate is refused before the exchange, because an exchanged link is billed."""
    assert finish(client, entity, [checking(chart)]).status_code == 201

    again = finish(client, entity, [checking(chart)])

    assert (again.status_code, again.json()["code"]) == (409, "feed_already_connected")
    assert transport.calls.count(EXCHANGE) == 1


def test_a_ledger_account_from_elsewhere_is_refused_before_the_exchange(
    client: TestClient, entity: str, transport: ReplayTransport
) -> None:
    answered = finish(
        client,
        entity,
        [{"provider_account_id": CHECKING, "mask": "0000", "account_id": str(uuid.uuid4())}],
    )

    assert (answered.status_code, answered.json()["code"]) == (404, "account_not_found")
    assert EXCHANGE not in transport.calls


def test_a_refusal_after_the_exchange_removes_the_new_link(
    client: TestClient, entity: str, chart: dict[str, str], transport: ReplayTransport
) -> None:
    """An account the link turns out not to reach is known only after the exchange. The link
    is then removed at the provider, so a refused connection leaves nothing billing."""
    answered = finish(
        client,
        entity,
        [
            {
                "provider_account_id": "acct-not-reached",
                "mask": "9999",
                "account_id": chart["Bank"],
            }
        ],
    )

    assert (answered.status_code, answered.json()["code"]) == (422, "feed_account_unknown")
    assert transport.calls[-1] == "/item/remove"
    assert transport.removed


def test_an_agent_cannot_finish_a_link(
    settings: Settings, entity: str, chart: dict[str, str], transport: ReplayTransport
) -> None:
    agent = client_for(settings, transport, AGENT)

    answered = finish(agent, entity, [checking(chart)])

    assert (answered.status_code, answered.json()["code"]) == (403, "not_a_person")
    assert EXCHANGE not in transport.calls
