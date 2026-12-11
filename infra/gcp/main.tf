locals {
  app_host  = "app.${var.domain}"
  mcp_host  = "mcp.${var.domain}"
  auth_host = "auth.${var.domain}"
  # CFOKit's agent, behind the web app's chat (ADR-0075): its own host, as MCP has, because its
  # routes would collide with the API's under the app's.
  agent_host = "agent.${var.domain}"
  # The issuer's admin console, reachable only through Identity-Aware Proxy (ADR-0060).
  admin_host = "admin.${var.domain}"

  # What the issuer calls itself, and so what every token's `iss` is (ADR-0019).
  issuer_url    = "https://${local.auth_host}/realms/cfokit"
  issuer_origin = "https://${local.auth_host}"
  audience      = "cfokit-ledger"

  services = toset([
    "artifactregistry.googleapis.com",
    "cloudkms.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    # The tick that starts a pass of unattended work (work.tf, ADR-0061).
    "cloudscheduler.googleapis.com",
    "compute.googleapis.com",
    "iam.googleapis.com",
    "iamcredentials.googleapis.com",
    "iap.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
    "orgpolicy.googleapis.com",
    # Every image pushed is scanned for known vulnerabilities, once, at $0.26 an image (ADR-0060).
    "containerscanning.googleapis.com",
    "essentialcontacts.googleapis.com",
    "run.googleapis.com",
    "secretmanager.googleapis.com",
    "servicenetworking.googleapis.com",
    "sqladmin.googleapis.com",
    "sts.googleapis.com",
  ])
}

resource "google_project_service" "this" {
  for_each           = local.services
  service            = each.value
  disable_on_destroy = false
}

# ---------------------------------------------------------------------------------------------
# Images. One repository: the application image and the identity image, tagged by commit.
# ---------------------------------------------------------------------------------------------
resource "google_artifact_registry_repository" "images" {
  repository_id = "cfokit"
  location      = var.region
  format        = "DOCKER"
  description   = "The application and identity images, tagged by commit (ADR-0023, ADR-0060)."

  # Tags are left mutable. Immutable tags would stop the cleanup below deleting any tagged image,
  # so the repository would only grow; and a moved tag cannot change what runs, because Cloud Run
  # records the digest it pulled on each revision and runs that.
  #
  # Keep the most recent images, so a rollback has somewhere to go, and nothing older.
  cleanup_policies {
    id     = "keep-recent"
    action = "KEEP"
    most_recent_versions {
      keep_count = 20
    }
  }
  cleanup_policies {
    id     = "delete-older"
    action = "DELETE"
    condition {
      tag_state = "ANY"
    }
  }

  depends_on = [google_project_service.this]
}
