# Secret containers only. Every value is populated out of band, so none is in state (ADR-0016).
#
# Two connection strings for one database, because the migration job connects as the owner and
# every serving entrypoint as `cfokit_app`, and row-level security applies only to the second
# (infra/README.md, "Two database roles").

locals {
  secrets = {
    "database-url-owner"      = "DATABASE_URL for the migration job: the owner role."
    "database-url-app"        = "DATABASE_URL for the REST and MCP services: cfokit_app."
    "keycloak-db-password"    = "The issuer's database role's password."
    "keycloak-admin-password" = "The issuer's first administrator's password."
    "agent-client-secret"     = "CFOKit's agent's client secret at the issuer, read by both."
    "anthropic-api-key"       = "The agent's inference credential."
    "plaid-secret"            = "Plaid's secret for var.plaid_environment, read by the REST service and the worker."
  }
}

# Every secret is encrypted with a key CFOKit holds, as the database is (database.tf): its rotation
# is ours, every use of it is in the audit log, and disabling it makes every secret unreadable
# (SOC2-14, SOC2-17).
resource "google_kms_crypto_key" "secrets" {
  name            = "secrets"
  key_ring        = google_kms_key_ring.data.id
  rotation_period = "7776000s" # 90 days; older versions stay to decrypt what they encrypted

  lifecycle {
    prevent_destroy = true
  }
}

# Secret Manager's service agent encrypts and decrypts with it, and nothing else does.
resource "google_kms_crypto_key_iam_member" "secrets" {
  crypto_key_id = google_kms_crypto_key.secrets.id
  role          = "roles/cloudkms.cryptoKeyEncrypterDecrypter"
  member        = "serviceAccount:service-${data.google_project.this.number}@gcp-sa-secretmanager.iam.gserviceaccount.com"
}

resource "google_secret_manager_secret" "this" {
  for_each  = local.secrets
  secret_id = each.key
  labels    = { purpose = "cfokit" }

  annotations = { description = each.value }

  # In the deployment's region, under the key above: automatic replication is a global location,
  # which the resource locations policy refuses (orgpolicy.tf). Replication cannot change in place,
  # so changing it replaces the secret, and its values with it.
  replication {
    user_managed {
      replicas {
        location = var.region
        customer_managed_encryption {
          kms_key_name = google_kms_crypto_key.secrets.id
        }
      }
    }
  }

  depends_on = [google_project_service.this, google_kms_crypto_key_iam_member.secrets]
}

# Each bank connection's Plaid token is sealed with this key before it is stored, bound to the
# company and connection it belongs to (ADR-0062 § 6). The REST service, which faces the internet,
# may only encrypt with it; the worker, which syncs, may only decrypt. So a compromised service
# cannot read back a token it sealed, and the key never leaves KMS. Kept whether or not a feed
# runs: losing it would mean every bank linked again.
resource "google_kms_crypto_key" "feed_tokens" {
  name            = "feed-tokens"
  key_ring        = google_kms_key_ring.data.id
  rotation_period = "7776000s" # 90 days; older versions stay to decrypt what they encrypted

  lifecycle {
    prevent_destroy = true
  }
}

resource "google_kms_crypto_key_iam_member" "feed_tokens" {
  for_each = {
    seal = { role = "roles/cloudkms.cryptoKeyEncrypter", member = google_service_account.service.member }
    open = { role = "roles/cloudkms.cryptoKeyDecrypter", member = google_service_account.work.member }
  }
  crypto_key_id = google_kms_crypto_key.feed_tokens.id
  role          = each.value.role
  member        = each.value.member
}
