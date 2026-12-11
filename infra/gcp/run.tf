# The services and the migration job (ADR-0023: one image, two shapes; ADR-0060).
#
# Every service's ingress is internal and Cloud Load Balancing only, so the load balancer's
# hostnames are the only public addresses (ADR-0060 § 2). Each is created from the `latest` image
# setup/images.sh pushes; the deploy owns the image from then on, which is why OpenTofu ignores it.

locals {
  images    = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.images.repository_id}"
  app_image = "${local.images}/app:latest"

  vpc_egress = {
    network    = google_compute_network.this.id
    subnetwork = google_compute_subnetwork.run.id
  }

  # What the REST and MCP services both read. PUBLIC_BASE_URL differs per service, so it is
  # set beside each (infra/README.md).
  service_env = {
    AUTH_ISSUER_URL = local.issuer_url
    AUTH_AUDIENCE   = local.audience
    LOG_LEVEL       = "info"
  }

  # The bank feed, where var.plaid_environment names one (ADR-0062): read by the REST service,
  # which connects a bank, and the worker, which syncs it. Empty everywhere otherwise, so no
  # service runs a feed. The token is sealed with Cloud KMS (secrets.tf), never a local key.
  # Filtered rather than chosen with `? :`, whose two sides must be the same type.
  feed_on = var.plaid_environment != ""
  feed_env = { for name, value in {
    FEED_PROVIDER      = "plaid"
    PLAID_ENV          = var.plaid_environment
    PLAID_CLIENT_ID    = var.plaid_client_id
    FEED_TOKEN_KMS_KEY = google_kms_crypto_key.feed_tokens.id
  } : name => value if local.feed_on }
  feed_secrets = { for name, secret in { PLAID_SECRET = "plaid-secret" } : name => secret if local.feed_on }
}

resource "google_cloud_run_v2_service" "api" {
  for_each = {
    rest = { host = local.app_host, secrets = local.feed_secrets, extra = merge(local.feed_env, {
      MCP_PUBLIC_BASE_URL   = "https://${local.mcp_host}"
      AGENT_PUBLIC_BASE_URL = "https://${local.agent_host}"
    }) }
    mcp = { host = local.mcp_host, secrets = {}, extra = { WEB_PUBLIC_BASE_URL = "https://${local.app_host}" } }
  }

  name                = "cfokit-${each.key}"
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"
  deletion_protection = true

  template {
    service_account = google_service_account.service.email

    scaling {
      min_instance_count = 0
      max_instance_count = 4
    }

    vpc_access {
      network_interfaces {
        network    = local.vpc_egress.network
        subnetwork = local.vpc_egress.subnetwork
      }
      egress = "PRIVATE_RANGES_ONLY"
    }

    containers {
      image   = local.app_image
      command = ["python", "-m", "cfokit.server", each.key]

      ports {
        container_port = 8080
      }

      dynamic "env" {
        for_each = merge(local.service_env, each.value.extra, {
          PUBLIC_BASE_URL = "https://${each.value.host}"
        })
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = merge({ DATABASE_URL = "database-url-app" }, each.value.secrets)
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.this[env.value].secret_id
              version = "latest"
            }
          }
        }
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
        startup_cpu_boost = true
      }

      # Liveness only: /healthz does not touch the database, so a migration never restarts a
      # healthy container (infra/README.md, "Health endpoints").
      #
      # Nearly every visit starts cold, because people look at their books rarely. A cold start
      # takes two or three of Cloud Run's default checks — three, ten seconds apart, a second to
      # answer each — so the slowest were killed and their request answered 503. Checked every
      # five seconds, three seconds to answer, for up to two minutes: a slow start is waited for,
      # and a ready one is noticed sooner.
      startup_probe {
        http_get {
          path = "/healthz"
        }
        period_seconds    = 5
        timeout_seconds   = 3
        failure_threshold = 24
      }
      # A busy instance that answers in two seconds is not dead.
      liveness_probe {
        http_get {
          path = "/healthz"
        }
        period_seconds    = 10
        timeout_seconds   = 3
        failure_threshold = 3
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].containers[0].image,
      client,
      client_version,
    ]

    precondition {
      condition     = !local.feed_on || var.plaid_client_id != ""
      error_message = "plaid_client_id is needed when plaid_environment is set."
    }
  }

  depends_on = [google_secret_manager_secret_iam_member.reader]
}

# ---------------------------------------------------------------------------------------------
# CFOKit's agent, behind the web app's chat (ADR-0075): a separate component, reaching the books
# only through MCP and the issuer only to exchange a person's token, both at their public
# addresses, as any client does. It holds no database credential. Its egress is private ranges
# only, as the organization policy requires of every service, so public calls go out directly.
# ---------------------------------------------------------------------------------------------
resource "google_cloud_run_v2_service" "agent" {
  name                = "cfokit-agent"
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"
  deletion_protection = true

  template {
    service_account = google_service_account.agent.email

    scaling {
      min_instance_count = 0
      max_instance_count = 4
    }

    vpc_access {
      network_interfaces {
        network    = local.vpc_egress.network
        subnetwork = local.vpc_egress.subnetwork
      }
      egress = "PRIVATE_RANGES_ONLY"
    }

    containers {
      image   = local.app_image
      command = ["python", "-m", "cfokit.agent"]

      ports {
        container_port = 8080
      }

      dynamic "env" {
        for_each = {
          CFOKIT_API_URL      = "https://${local.app_host}"
          CFOKIT_MCP_URL      = "https://${local.mcp_host}/mcp"
          AUTH_ISSUER_URL     = local.issuer_url
          AUTH_CLIENT_ID      = "cfokit-agent"
          WEB_PUBLIC_BASE_URL = "https://${local.app_host}"
          LOG_LEVEL           = "info"
        }
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = {
          AUTH_CLIENT_SECRET = "agent-client-secret"
          ANTHROPIC_API_KEY  = "anthropic-api-key"
        }
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.this[env.value].secret_id
              version = "latest"
            }
          }
        }
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "512Mi"
        }
        startup_cpu_boost = true
      }

      # As the API's: it scales to zero, so most turns start cold.
      startup_probe {
        http_get {
          path = "/healthz"
        }
        period_seconds    = 5
        timeout_seconds   = 3
        failure_threshold = 24
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].containers[0].image,
      client,
      client_version,
    ]
  }

  depends_on = [google_secret_manager_secret_iam_member.reader]
}

# ---------------------------------------------------------------------------------------------
# The issuer: Keycloak, one instance, never scaled to zero (ADR-0060 § 3).
# ---------------------------------------------------------------------------------------------
locals {
  # One definition, read by the service and by the realm import job below, so the two can never
  # disagree about which database or which settings the realm is built from.
  identity_env = {
    KC_DB             = "postgres"
    KC_DB_URL         = "jdbc:postgresql://${google_sql_database_instance.this.private_ip_address}:5432/keycloak?sslmode=require"
    KC_DB_USERNAME    = "keycloak"
    KC_HOSTNAME       = local.issuer_origin
    KC_HOSTNAME_ADMIN = "https://${local.admin_host}"
    KC_HTTP_ENABLED   = "true"
    KC_HTTP_PORT      = "8080"
    KC_PROXY_HEADERS  = "xforwarded"
    KC_HEALTH_ENABLED = "true"
    KC_CACHE          = "local"
    # The realm's web client redirects to the web client and nowhere else.
    PUBLIC_BASE_URL             = "https://${local.app_host}"
    KC_BOOTSTRAP_ADMIN_USERNAME = "admin"
    # The hosted service is a service organization: every person signs in with a second
    # factor (SOC2-19). Read when the realm is first imported; a self-hosted install
    # leaves it unset and the factor optional (IAM-23).
    CFOKIT_REQUIRE_SECOND_FACTOR = "true"
    # A revoked session stops working within fifteen minutes, wherever its token went
    # (SOC2-20). Read when the realm is first imported, like the line above; a self-hosted
    # install keeps eight hours (infra/keycloak/README.md says why).
    CFOKIT_ACCESS_TOKEN_LIFESPAN = "900"
    # The issuer is reachable from anywhere, so a client that registers itself may send a
    # person's sign-in only to Claude or back to their own machine (ADR-0064).
    CFOKIT_RESTRICT_REGISTERED_REDIRECTS = "true"
    # CFOKit's agent's client, which exchanges a person's web-client token for one of its own
    # (ADR-0077). Read at import, and by the settings job for a realm that predates it.
    CFOKIT_AGENT_ENABLED = "true"
    # Every sign-in, success or failure, and every administrator's change, in the issuer's log
    # at a level Cloud Logging keeps and monitoring.tf alerts on (PLT-17, SOC2-24). Keycloak logs
    # successes at debug otherwise. Identifiers and the sign-in name; never a credential.
    KC_SPI_EVENTS_LISTENER__JBOSS_LOGGING__SUCCESS_LEVEL = "info"
  }

  identity_secrets = {
    KC_DB_PASSWORD              = "keycloak-db-password"
    KC_BOOTSTRAP_ADMIN_PASSWORD = "keycloak-admin-password"
    CFOKIT_AGENT_CLIENT_SECRET  = "agent-client-secret"
  }
}
resource "google_cloud_run_v2_service" "identity" {
  name                = "cfokit-identity"
  location            = var.region
  ingress             = "INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER"
  deletion_protection = true

  template {
    service_account = google_service_account.identity.email

    # Exactly one: clustering needs instances to discover each other, which Cloud Run does not
    # provide, and a sign-in must not wait for a JVM to start.
    scaling {
      min_instance_count = 1
      max_instance_count = 1
    }

    vpc_access {
      network_interfaces {
        network    = local.vpc_egress.network
        subnetwork = local.vpc_egress.subnetwork
      }
      egress = "PRIVATE_RANGES_ONLY"
    }

    containers {
      image = "${local.images}/identity:latest"
      args  = ["start", "--import-realm"]

      ports {
        container_port = 8080
      }

      dynamic "env" {
        for_each = local.identity_env
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = local.identity_secrets
        content {
          name = env.key
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.this[env.value].secret_id
              version = "latest"
            }
          }
        }
      }

      resources {
        limits = {
          cpu    = "1"
          memory = "2Gi"
        }
        # Billed per request, with the one instance kept warm: about $20 a month against $58 with
        # CPU always allocated (Cloud Billing catalog, us-central1). Between requests the CPU is
        # throttled, so Keycloak's background work — expiring sessions, cleaning caches — runs
        # slowly; sessions persist in the database, so nobody is signed out, and a sign-in runs
        # at full speed. Set false if sign-ins ever stall after an idle spell.
        cpu_idle          = true
        startup_cpu_boost = true
      }

      # Ready when a realm answers, not when the port opens: Keycloak listens before it has
      # bootstrapped and answers 503 until it has. Until this passes the instance is starting and
      # has its full CPU, so the bootstrap finishes before traffic arrives rather than crawling
      # between throttled requests. Health is on the management port, which Cloud Run cannot probe.
      startup_probe {
        http_get {
          path = "/realms/master"
          port = 8080
        }
        initial_delay_seconds = 10
        period_seconds        = 10
        timeout_seconds       = 5
        failure_threshold     = 30
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].containers[0].image,
      client,
      client_version,
    ]
  }

  depends_on = [google_secret_manager_secret_iam_member.reader]
}

# Replaces the realm with the one in the issuer image (setup/realm.sh --replace). Keycloak imports
# a realm only when it does not exist, so this is how the whole of cfokit-realm.json reaches a
# running deployment, and it removes the realm's accounts. The settings job below changes a
# realm in place instead.
resource "google_cloud_run_v2_job" "identity_import" {
  name                = "cfokit-identity-import"
  location            = var.region
  deletion_protection = false

  template {
    task_count = 1
    template {
      service_account = google_service_account.identity.email
      max_retries     = 0
      timeout         = "900s"

      vpc_access {
        network_interfaces {
          network    = local.vpc_egress.network
          subnetwork = local.vpc_egress.subnetwork
        }
        egress = "PRIVATE_RANGES_ONLY"
      }

      containers {
        image = "${local.images}/identity:latest"
        args  = ["import", "--dir", "/opt/keycloak/data/import", "--override", "true"]

        dynamic "env" {
          for_each = local.identity_env
          content {
            name  = env.key
            value = env.value
          }
        }

        dynamic "env" {
          for_each = local.identity_secrets
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = google_secret_manager_secret.this[env.value].secret_id
                version = "latest"
              }
            }
          }
        }

        resources {
          limits = {
            cpu    = "1"
            memory = "2Gi"
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].template[0].containers[0].image,
      client,
      client_version,
    ]
  }

  depends_on = [google_secret_manager_secret_iam_member.reader]
}

# Applies the realms' settings in place, keeping every account (setup/realm.sh --settings,
# infra/keycloak/realm-settings.sh). It needs the issuer's database and nothing else: none of the
# issuer's hostnames, and not the first administrator's password, because it signs in as a
# temporary administrator it creates and then deletes.
resource "google_cloud_run_v2_job" "identity_settings" {
  name                = "cfokit-identity-settings"
  location            = var.region
  deletion_protection = false

  template {
    task_count = 1
    template {
      service_account = google_service_account.identity.email
      max_retries     = 0
      timeout         = "900s"

      vpc_access {
        network_interfaces {
          network    = local.vpc_egress.network
          subnetwork = local.vpc_egress.subnetwork
        }
        egress = "PRIVATE_RANGES_ONLY"
      }

      containers {
        image   = "${local.images}/identity:latest"
        command = ["/bin/bash", "/opt/cfokit/realm-settings.sh"]

        dynamic "env" {
          for_each = {
            KC_DB                                = local.identity_env.KC_DB
            KC_DB_URL                            = local.identity_env.KC_DB_URL
            KC_DB_USERNAME                       = local.identity_env.KC_DB_USERNAME
            CFOKIT_ACCESS_TOKEN_LIFESPAN         = local.identity_env.CFOKIT_ACCESS_TOKEN_LIFESPAN
            CFOKIT_RESTRICT_REGISTERED_REDIRECTS = local.identity_env.CFOKIT_RESTRICT_REGISTERED_REDIRECTS
            CFOKIT_MASTER_FRONTEND_URL           = "https://${local.admin_host}"
            CFOKIT_AGENT_ENABLED                 = local.identity_env.CFOKIT_AGENT_ENABLED
          }
          content {
            name  = env.key
            value = env.value
          }
        }

        dynamic "env" {
          for_each = {
            KC_DB_PASSWORD             = "keycloak-db-password"
            CFOKIT_AGENT_CLIENT_SECRET = "agent-client-secret"
          }
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = google_secret_manager_secret.this[env.value].secret_id
                version = "latest"
              }
            }
          }
        }

        resources {
          limits = {
            cpu    = "1"
            memory = "2Gi"
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].template[0].containers[0].image,
      client,
      client_version,
    ]
  }

  depends_on = [google_secret_manager_secret_iam_member.reader]
}

# The load balancer reaches every service without IAM, so each admits unauthenticated
# invocation; ingress keeps it to the load balancer. The application authenticates every
# request itself (ADR-0019).
resource "google_cloud_run_v2_service_iam_member" "public" {
  for_each = {
    rest     = google_cloud_run_v2_service.api["rest"].name
    mcp      = google_cloud_run_v2_service.api["mcp"].name
    identity = google_cloud_run_v2_service.identity.name
    agent    = google_cloud_run_v2_service.agent.name
  }
  name     = each.value
  location = var.region
  role     = "roles/run.invoker"
  member   = "allUsers"
}

# ---------------------------------------------------------------------------------------------
# Migrations: a job, run explicitly by the deploy before any revision rolls out, never at
# startup (ADR-0004). No request timeout.
# ---------------------------------------------------------------------------------------------
resource "google_cloud_run_v2_job" "migrate" {
  name                = "cfokit-migrate"
  location            = var.region
  deletion_protection = true

  template {
    task_count = 1
    template {
      service_account = google_service_account.migrate.email
      max_retries     = 0
      timeout         = "1800s"

      vpc_access {
        network_interfaces {
          network    = local.vpc_egress.network
          subnetwork = local.vpc_egress.subnetwork
        }
        egress = "PRIVATE_RANGES_ONLY"
      }

      containers {
        image   = local.app_image
        command = ["python", "-m", "cfokit.ledger.migrations"]

        env {
          name  = "LOG_LEVEL"
          value = "info"
        }
        env {
          name = "DATABASE_URL"
          value_source {
            secret_key_ref {
              secret  = google_secret_manager_secret.this["database-url-owner"].secret_id
              version = "latest"
            }
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].template[0].containers[0].image,
      client,
      client_version,
    ]
  }

  depends_on = [google_secret_manager_secret_iam_member.reader]
}

# ---------------------------------------------------------------------------------------------
# Unattended work (ADR-0061 § 3): one pass of the queue, started every fifteen minutes by the
# tick in work.tf. A pass runs what is due and exits, within its ten-minute budget; a run cut off
# is due again and runs from the start. It reads the database as cfokit_app, as the services do,
# and the bank feed's settings where one runs. The deploy updates its image with the services'.
# ---------------------------------------------------------------------------------------------
resource "google_cloud_run_v2_job" "work" {
  name                = "cfokit-work"
  location            = var.region
  deletion_protection = true

  template {
    task_count = 1
    template {
      service_account = google_service_account.work.email
      # The queue retries a failed run itself (ADR-0061 § 4); a retried task would run the pass
      # again, not the run.
      max_retries = 0
      timeout     = "900s"

      vpc_access {
        network_interfaces {
          network    = local.vpc_egress.network
          subnetwork = local.vpc_egress.subnetwork
        }
        egress = "PRIVATE_RANGES_ONLY"
      }

      containers {
        image   = local.app_image
        command = ["python", "-m", "cfokit.server", "work", "--once"]

        dynamic "env" {
          for_each = merge(local.service_env, local.feed_env, {
            PUBLIC_BASE_URL = "https://${local.app_host}"
          })
          content {
            name  = env.key
            value = env.value
          }
        }

        dynamic "env" {
          for_each = merge({ DATABASE_URL = "database-url-app" }, local.feed_secrets)
          content {
            name = env.key
            value_source {
              secret_key_ref {
                secret  = google_secret_manager_secret.this[env.value].secret_id
                version = "latest"
              }
            }
          }
        }

        resources {
          limits = {
            cpu    = "1"
            memory = "512Mi"
          }
        }
      }
    }
  }

  lifecycle {
    ignore_changes = [
      template[0].template[0].containers[0].image,
      client,
      client_version,
    ]
  }

  depends_on = [google_secret_manager_secret_iam_member.reader, google_kms_crypto_key_iam_member.feed_tokens]
}
