"""What the GCP configuration must agree with in the application (ADR-0055, ADR-0060).

CI runs no cloud deployment (ADR-0004), so these read `infra/gcp/` as text. Whether the load
balancer then routes as declared is the deployment check's to verify, after each deploy.
"""

from __future__ import annotations

import re
from pathlib import Path

from cfokit.server.web import security_headers

GCP = Path(__file__).resolve().parent.parent / "infra" / "gcp"


def _terraform() -> str:
    return "\n".join(path.read_text(encoding="utf-8") for path in sorted(GCP.glob("*.tf")))


def _default(name: str) -> str:
    match = re.search(
        rf'variable "{name}" \{{.*?default\s*=\s*"([^"]+)"', _terraform(), flags=re.DOTALL
    )
    assert match, f"variable {name} has no default"
    return match.group(1)


def test_the_bucket_sends_the_headers_the_rest_service_sends() -> None:
    """ADR-0055 § 2: one set of security headers, from `security_headers()`, in two serving
    paths. The OpenTofu writes the issuer's and the agent's origins as references; resolved,
    every header the REST service sends for /app/, told where the agent is, must be configured
    on the backend bucket verbatim."""
    domain = _default("domain")
    issuer_origin, agent_origin = f"https://auth.{domain}", f"https://agent.{domain}"
    configured = (
        _terraform()
        .replace("${local.issuer_origin}", issuer_origin)
        .replace("https://${local.agent_host}", agent_origin)
    )

    headers = security_headers(f"{issuer_origin}/realms/cfokit", agent_origin)
    for name, value in headers.items():
        assert f'"{name}: {value}"' in configured, name


def test_the_bucket_names_plaid_exactly_when_the_services_run_plaid() -> None:
    """ADR-0086: Plaid's address is allowed only where the deployment connects banks through
    Plaid. The CDN and the REST service must agree on that as on everything else, so the bucket
    names Plaid if and only if the services are configured with FEED_PROVIDER=plaid."""
    configured = _terraform()
    runs_plaid = re.search(r'FEED_PROVIDER\s*=\s*"plaid"', configured) is not None
    bucket = re.search(
        r'resource "google_compute_backend_bucket" "web".*?\n\}', configured, re.DOTALL
    )
    assert bucket
    assert ("plaid" in bucket.group(0).split("custom_response_headers", 1)[1]) == runs_plaid


def test_no_database_role_is_declared() -> None:
    """ADR-0060 § 4: a role's password would be in state. Roles are created out of band."""
    assert "google_sql_user" not in _terraform()


def test_no_secret_value_is_declared() -> None:
    """ADR-0016: IaC creates secret containers, never values."""
    assert "google_secret_manager_secret_version" not in _terraform()


def test_the_master_realm_answers_only_behind_identity_aware_proxy() -> None:
    """SOC2-23: the realm holding the administrators is privileged access. On the public sign-in
    host its paths are served by the backend Identity-Aware Proxy guards, as the console is."""
    auth = re.search(r'path_matcher \{\s*name\s*=\s*"auth".*?\n  \}\n', _terraform(), re.DOTALL)
    assert auth, "no auth path matcher"
    rule = re.search(
        r'paths\s*=\s*\["/realms/master", "/realms/master/\*"\]\s*service\s*=\s*([\w.]+)',
        auth.group(0),
    )
    assert rule and rule.group(1) == "google_compute_backend_service.identity_admin.id"
    assert re.search(
        r'resource "google_compute_backend_service" "identity_admin" \{'
        r".*?iap \{\s*enabled\s*=\s*true",
        _terraform(),
        re.DOTALL,
    )


def test_production_sets_the_access_token_lifetime() -> None:
    """SOC2-20: the hosted service does not inherit the eight hours a laptop uses."""
    match = re.search(r'CFOKIT_ACCESS_TOKEN_LIFESPAN\s*=\s*"(\d+)"', _terraform())
    assert match and int(match.group(1)) <= 900


def test_every_backend_that_runs_code_has_a_security_policy() -> None:
    """Every backend service carries Cloud Armor; the bucket serves only static files."""
    terraform = _terraform()
    backends = re.findall(
        r'resource "google_compute_backend_service" "(\w+)" \{(.*?)\n\}', terraform, re.DOTALL
    )
    assert backends
    for name, body in backends:
        assert "security_policy" in body, name


def test_no_cloud_armor_expression_has_a_capture_group() -> None:
    """Cloud Armor refuses a regular expression containing a capture group ("Capture Groups
    are not allowed"), and only when the policy is created: OpenTofu sees only a string."""
    armor = (GCP / "armor.tf").read_text(encoding="utf-8")
    for pattern in re.findall(r"matches\('([^']*)'\)", armor):
        assert "(" not in pattern.replace("(?:", ""), pattern


def test_the_master_realm_is_pointed_at_the_admin_console_host() -> None:
    """The console signs in to the master realm at its frontend URL, from a hidden frame. On the
    public host, Identity-Aware Proxy guards the master realm and cannot answer in a frame, so
    the settings job points it at the console's own host."""
    job = re.search(
        r'resource "google_cloud_run_v2_job" "identity_settings" \{.*?\n\}',
        _terraform(),
        re.DOTALL,
    )
    assert job, "no settings job"
    assert re.search(
        r'CFOKIT_MASTER_FRONTEND_URL\s*=\s*"https://\$\{local\.admin_host\}"', job.group(0)
    )
    assert 'command = ["/bin/bash", "/opt/cfokit/realm-settings.sh"]' in job.group(0)


def test_production_restricts_where_a_registered_client_may_redirect() -> None:
    """ADR-0064: the hosted issuer is reachable from anywhere, so the switch is on, and the
    settings job applies the same value to the running realm."""
    terraform = _terraform()
    assert re.search(r'CFOKIT_RESTRICT_REGISTERED_REDIRECTS\s*=\s*"true"', terraform)
    assert re.search(
        r"CFOKIT_RESTRICT_REGISTERED_REDIRECTS\s*=\s*local\.identity_env\.CFOKIT_RESTRICT_REGISTERED_REDIRECTS",
        terraform,
    )


def test_every_cloud_run_ingress_and_egress_is_one_the_org_policy_allows() -> None:
    """A service or job declared with a setting the project's policy refuses fails only when
    OpenTofu applies it. Each ingress and egress in run.tf must be among the policy's values."""
    terraform = _terraform()
    named = {
        "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER": "internal-and-cloud-load-balancing",
        "PRIVATE_RANGES_ONLY": "private-ranges-only",
    }
    for setting, constraint in (
        ("ingress", "run.allowedIngress"),
        ("egress", "run.allowedVPCEgress"),
    ):
        allowed = re.search(rf'"{re.escape(constraint)}"\s*=\s*\[([^\]]*)\]', terraform)
        assert allowed, constraint
        for used in set(re.findall(rf'\b{setting}\s*=\s*"([A-Z_]+)"', terraform)):
            assert f'"{named[used]}"' in allowed.group(1), (setting, used)


def test_a_change_to_organization_policy_is_alerted() -> None:
    """orgpolicy.tf rests on a policy change being audited and alerted (SOC2-24): an alert's log
    filter names the Org Policy service, and the legacy methods that set the same policies."""
    monitoring = (GCP / "monitoring.tf").read_text(encoding="utf-8")
    filters = re.findall(r"filter\s*=\s*\"(.*)\"\n", monitoring)
    assert any(
        'serviceName=\\"orgpolicy.googleapis.com\\"' in f and "SetOrgPolicy" in f
        for f in filters
    )


def test_the_database_refuses_deletion_and_its_backups_outlive_it() -> None:
    """SOC2-14: deletion is refused by Cloud SQL itself, not only by OpenTofu, and a deleted
    instance's backups are kept."""
    database = (GCP / "database.tf").read_text(encoding="utf-8")
    assert re.search(r"deletion_protection_enabled\s*=\s*true", database)
    assert re.search(r"retain_backups_on_delete\s*=\s*true", database)


def test_audit_evidence_is_kept_where_nobody_can_delete_it() -> None:
    """SOC2-24: Data Access audit logs, and the issuer's sign-in events, are routed to a bucket
    that is locked for 400 days, the review period and its lookback."""
    audit = (GCP / "audit.tf").read_text(encoding="utf-8")
    bucket = re.search(
        r'resource "google_logging_project_bucket_config" "audit" \{(.*?)\n\}', audit, re.DOTALL
    )
    assert bucket
    assert re.search(r"locked\s*=\s*true", bucket.group(1))
    assert re.search(r"retention_days\s*=\s*400", bucket.group(1))
    sink = re.search(
        r'resource "google_logging_project_sink" "audit" \{(.*?)\n\}', audit, re.DOTALL
    )
    assert sink
    assert "cloudaudit.googleapis.com%2Fdata_access" in sink.group(1)
    assert "org.keycloak.events" in sink.group(1)


def test_a_slow_cold_start_is_waited_for() -> None:
    """A REST or MCP instance's startup probe allows at least a minute. Production's cold
    starts took two or three of Cloud Run's three default checks; the slowest were killed."""
    run = (GCP / "run.tf").read_text(encoding="utf-8")
    api = re.search(r'resource "google_cloud_run_v2_service" "api" \{(.*?)\n\}', run, re.DOTALL)
    assert api
    probe = re.search(r"startup_probe \{(.*?)\n      \}", api.group(1), re.DOTALL)
    assert probe
    period = re.search(r"period_seconds\s*=\s*(\d+)", probe.group(1))
    tries = re.search(r"failure_threshold\s*=\s*(\d+)", probe.group(1))
    assert period and tries
    assert int(period.group(1)) * int(tries.group(1)) >= 60


def test_the_web_client_and_the_api_are_https_only_in_the_browser() -> None:
    """A browser told Strict-Transport-Security never tries the host over HTTP again, so nothing
    on the path can strip TLS. The web client's bucket and the REST and MCP backends send it."""
    lb = (GCP / "loadbalancer.tf").read_text(encoding="utf-8")
    assert re.search(r'hsts\s*=\s*"Strict-Transport-Security: max-age=31536000', lb)
    bucket = re.search(
        r'resource "google_compute_backend_bucket" "web" \{(.*?)\n\}', lb, re.DOTALL
    )
    assert bucket and "local.hsts" in bucket.group(1)
    run = re.search(
        r'resource "google_compute_backend_service" "run" \{(.*?)\n\}', lb, re.DOTALL
    )
    assert run and "local.hsts" in run.group(1)


def test_what_browsers_were_served_is_recoverable() -> None:
    """The web client's bucket keeps a replaced or deleted file's previous version."""
    lb = (GCP / "loadbalancer.tf").read_text(encoding="utf-8")
    bucket = re.search(r'resource "google_storage_bucket" "web" \{(.*?)\n\}', lb, re.DOTALL)
    assert bucket
    assert re.search(r"versioning \{\s*enabled\s*=\s*true", bucket.group(1))


def test_a_fixable_critical_vulnerability_stops_the_deploy_before_anything_runs() -> None:
    """Scanning records findings nobody reads; the deploy acts on them. It checks both images
    after pushing them and before the migration job or any service runs them, and the deploy
    identity can read the findings, and nothing more for them."""
    deploy = (GCP / "setup" / "deploy.sh").read_text(encoding="utf-8")
    gate = deploy.index('vulnerabilities.sh" "$app" "$identity"')
    assert deploy.index('images.sh" "$sha"') < gate < deploy.index("cfokit-migrate")
    iam = (GCP / "iam.tf").read_text(encoding="utf-8")
    assert re.search(
        r'"deploy_scan_results" \{[^}]*roles/containeranalysis\.occurrences\.viewer', iam
    )


def test_the_database_accepts_only_encrypted_connections() -> None:
    """ADR-0065: every connection is encrypted, and the instance refuses one that is not; no
    virtual machine may sit on the network with a public address."""
    assert re.search(r'ssl_mode\s*=\s*"ENCRYPTED_ONLY"', (GCP / "database.tf").read_text())
    orgpolicy = (GCP / "orgpolicy.tf").read_text(encoding="utf-8")
    assert "compute.vmExternalIpAccess" in orgpolicy


def test_schema_and_role_changes_are_audited() -> None:
    """pgaudit records every change to the schema or a role (SOC2-24); reads and writes of data,
    whose statements carry customer data, are not audited by it."""
    database = (GCP / "database.tf").read_text(encoding="utf-8")
    assert re.search(r'"cloudsql\.enable_pgaudit"\s*value\s*=\s*"on"', database)
    assert re.search(r'"pgaudit\.log"\s*value\s*=\s*"ddl,role"', database)
    setup = (GCP / "setup" / "database.sh").read_text(encoding="utf-8")
    assert "CREATE EXTENSION IF NOT EXISTS pgaudit" in setup


def test_the_rest_service_tells_the_web_client_where_the_agent_is() -> None:
    """The client shows the chat only when the REST service names the agent (ADR-0075 § 1), and
    the bucket's CSP lets the page reach the same origin."""
    terraform = _terraform()
    assert 'AGENT_PUBLIC_BASE_URL = "https://${local.agent_host}"' in terraform
    assert 'agent_host = "agent.${var.domain}"' in terraform


def test_the_agent_holds_no_database_credential() -> None:
    """ADR-0075: the agent reaches the books only through MCP, so it holds no DATABASE_URL."""
    agent = re.search(
        r'resource "google_cloud_run_v2_service" "agent" \{(.*?)\n\}\n', _terraform(), re.DOTALL
    )
    assert agent
    assert "DATABASE_URL" not in agent.group(1)


def test_every_secret_is_encrypted_with_the_deployment_s_own_key() -> None:
    """SOC2-14: the secrets, like the database, are under a key CFOKit holds, in the region the
    location policy allows, never Google's default key or automatic (global) replication."""
    secret = re.search(
        r'resource "google_secret_manager_secret" "this" \{(.*?)\n\}\n', _terraform(), re.DOTALL
    )
    assert secret
    assert "kms_key_name = google_kms_crypto_key.secrets.id" in secret.group(1)
    assert "location = var.region" in secret.group(1)
    assert "auto {}" not in secret.group(1)
