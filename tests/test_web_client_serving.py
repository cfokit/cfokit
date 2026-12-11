"""The REST service serves the web client's build at /app/, and nothing else (ADR-0049 § 5).

No database and no real build: a directory shaped like Vite's output stands in for it, because
what is under test is how the files are handed out, not how they were made.
"""

from __future__ import annotations

import base64
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cfokit.activity.config import FeedSettings
from cfokit.ledger.config import Settings
from cfokit.server import rest_app
from cfokit.server.web import PLAID_LINK_SCRIPT, security_headers

INDEX = "<!doctype html><title>CFOKit</title>"
KEY = base64.b64encode(bytes(32)).decode()
SCRIPT = "console.log('client')"


def settings() -> Settings:
    return Settings(
        database_url="postgresql://web.invalid/none",
        public_base_url="http://localhost:8080",
        auth_issuer_url="http://localhost:8180/realms/cfokit",
        auth_audience="cfokit-ledger",
    )


@pytest.fixture
def build(tmp_path: Path) -> Path:
    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text(INDEX)
    (tmp_path / "assets" / "index-abc123.js").write_text(SCRIPT)
    (tmp_path.parent / "secret.txt").write_text("outside the build")
    return tmp_path


@pytest.fixture
def client(build: Path) -> TestClient:
    return TestClient(rest_app(settings(), web_root=build), follow_redirects=False)


def test_the_root_sends_a_browser_to_the_client(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 308
    assert response.headers["location"] == "/app/"


def test_the_client_path_without_a_slash_is_redirected(client: TestClient) -> None:
    response = client.get("/app")
    assert response.status_code == 308
    assert response.headers["location"] == "/app/"


def test_the_client_index_is_served(client: TestClient) -> None:
    response = client.get("/app/")
    assert response.status_code == 200
    assert response.text == INDEX


def test_a_deep_link_is_answered_with_the_index_for_the_router(client: TestClient) -> None:
    response = client.get("/app/entities/42/import")
    assert response.status_code == 200
    assert response.text == INDEX


def test_a_missing_file_is_404_not_the_index(client: TestClient) -> None:
    """HTML handed to a script tag fails confusingly; a missing chunk must fail as missing."""
    assert client.get("/app/assets/index-gone.js").status_code == 404


def test_nothing_outside_the_build_is_reachable(client: TestClient) -> None:
    assert client.get("/app/../secret.txt").status_code == 404
    assert client.get("/app/%2e%2e/secret.txt").status_code == 404


def test_every_client_response_carries_the_csp(client: TestClient) -> None:
    """ADR-0049 § 6: default-src 'self', on every page and file the client is served from."""
    for path in ("/app/", "/app/entities/42", "/app/assets/index-abc123.js"):
        csp = client.get(path).headers["content-security-policy"]
        assert "default-src 'self'" in csp
        assert client.get(path).headers["x-content-type-options"] == "nosniff"


def test_the_page_may_connect_to_the_issuer_and_nowhere_else(client: TestClient) -> None:
    """ADR-0049 § 6: signing in fetches the issuer's metadata and token endpoint, so connect-src
    names the issuer's origin, scheme and port included, and no other."""
    csp = client.get("/app/").headers["content-security-policy"]
    directives = dict(d.strip().split(" ", 1) for d in csp.split(";"))
    assert directives["connect-src"] == "'self' http://localhost:8180"


def test_the_page_may_also_connect_to_cfokit_s_agent_where_one_runs() -> None:
    """ADR-0075 § 1: the chat window streams a turn from the agent's own address, so connect-src
    names that origin too, and still no other."""
    headers = security_headers("http://localhost:8180/realms/cfokit", "https://localhost:8082/")
    directives = dict(
        d.strip().split(" ", 1) for d in headers["Content-Security-Policy"].split(";")
    )
    assert directives["connect-src"] == "'self' http://localhost:8180 https://localhost:8082"


def directives_of(csp: str) -> dict[str, str]:
    return dict(d.strip().split(" ", 1) for d in csp.split(";"))


def test_without_plaid_the_page_names_no_other_source_of_script_or_frame(
    client: TestClient,
) -> None:
    """ADR-0086: Plaid's address appears only where the deployment connects banks through
    Plaid. Everywhere else, script and frame fall back to default-src 'self'."""
    csp = client.get("/app/").headers["content-security-policy"]
    assert "plaid" not in csp
    assert "script-src" not in directives_of(csp)
    assert "frame-src" not in directives_of(csp)


def test_with_plaid_the_page_may_load_link_and_call_plaid_s_api_and_nothing_more() -> None:
    """ADR-0086: Plaid Link loads its one script from Plaid's address, opens its own frame, and
    calls the API of the deployment's Plaid environment. Nothing is inline, nothing else is
    allowed, and every other directive is as ADR-0049 § 6 has it."""
    headers = security_headers(
        "http://localhost:8180/realms/cfokit", None, "https://sandbox.plaid.com"
    )
    directives = directives_of(headers["Content-Security-Policy"])
    assert directives["script-src"] == f"'self' {PLAID_LINK_SCRIPT}"
    assert PLAID_LINK_SCRIPT == "https://cdn.plaid.com/link/v2/stable/link-initialize.js"
    assert directives["frame-src"] == "https://cdn.plaid.com"
    assert directives["connect-src"] == "'self' http://localhost:8180 https://sandbox.plaid.com"
    assert directives["default-src"] == "'self'"
    assert directives["frame-ancestors"] == "'none'"
    assert "unsafe" not in headers["Content-Security-Policy"]


def test_a_deployment_on_plaid_serves_the_client_with_plaid_allowed(build: Path) -> None:
    """ADR-0086: the composition passes the configured Plaid environment's API, and only it."""
    feed = FeedSettings(
        provider="plaid",
        token_key=KEY,
        plaid_environment="production",
        plaid_client_id="client",
        plaid_secret="secret",  # noqa: S106 - a placeholder; the test calls no API
    )
    client = TestClient(rest_app(settings(), web_root=build, feed=feed), follow_redirects=False)
    directives = directives_of(client.get("/app/").headers["content-security-policy"])
    assert directives["connect-src"] == (
        "'self' http://localhost:8180 https://production.plaid.com"
    )
    assert directives["frame-src"] == "https://cdn.plaid.com"


def test_a_replayed_feed_allows_no_bank_s_screen(build: Path) -> None:
    """ADR-0086: the replay has no screen to load, so it changes nothing about the page."""
    feed = FeedSettings(provider="replay", token_key=KEY)
    client = TestClient(rest_app(settings(), web_root=build, feed=feed), follow_redirects=False)
    assert "plaid" not in client.get("/app/").headers["content-security-policy"]


def test_hashed_assets_are_immutable_and_the_index_revalidates(client: TestClient) -> None:
    """ADR-0055 § 2: a content-hashed file never changes meaning; the index must, per deploy."""
    asset = client.get("/app/assets/index-abc123.js").headers["cache-control"]
    assert "immutable" in asset
    assert client.get("/app/").headers["cache-control"] == "no-cache"


def test_the_client_adds_nothing_to_the_published_interface(build: Path) -> None:
    """ADR-0049 § 4: no endpoints of its own. Serving files is not API; gate 5 sees nothing."""
    with_client = set(rest_app(settings(), web_root=build).openapi()["paths"])
    without = set(rest_app(settings()).openapi()["paths"])
    assert with_client == without


def test_without_a_build_the_api_is_served_alone() -> None:
    client = TestClient(rest_app(settings()), follow_redirects=False)
    assert client.get("/app/").status_code == 404
    assert client.get("/healthz").status_code == 200
