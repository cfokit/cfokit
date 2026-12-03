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
}

resource "google_cloud_run_v2_service" "api" {
  for_each = {
    rest = { host = local.app_host, extra = {
      MCP_PUBLIC_BASE_URL   = "https://${local.mcp_host}"
      AGENT_PUBLIC_BASE_URL = "https://${local.agent_host}"
    } }
    mcp = { host = local.mcp_host, extra = { WEB_PUBLIC_BASE_URL = "https://${local.app_host}" } }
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

      env {
        name = "DATABASE_URL"
        value_source {
          secret_key_ref {
            secret  = google_secret_manager_secret.this["database-url-app"].secret_id
            version = "latest"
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
  }

  depends_on = [google_secret_manager_secret_iam_member.reader]
}

# ---------------------------------------------------------------------------------------------
# CFOKit's agent, behind the web app's chat (ADR-0075): a separate component, reaching the books
# only through MCP and the issuer only to exchange a person's token, both at their public
# addresses, as any client does. It holds no database credential. Its egress is private ranges
# only, as the organization policy requires of every service, so public calls go out directly.
#
# Its inference credential is the API key in the anthropic-api-key secret until a federation rule
# is configured (var.anthropic_federation). Then a sidecar keeps a Google identity token for its
# service account in an in-memory file, and the Anthropic SDK exchanges that for short-lived access
# tokens, so no key exists to expire or leak (ADR-0085). The sidecar, not the agent, reads the
# metadata server, so the agent's configuration stays environment variables only (ADR-0004).
# ---------------------------------------------------------------------------------------------
locals {
  agent_federated  = var.anthropic_federation != null
  agent_token_dir  = "/run/anthropic"
  agent_token_file = "/run/anthropic/token"

  # Only the variables that have a value, so a key-only deployment sets none of them.
  agent_federation_env = {
    for name, value in {
      ANTHROPIC_FEDERATION_RULE_ID  = try(var.anthropic_federation.rule_id, null)
      ANTHROPIC_ORGANIZATION_ID     = try(var.anthropic_federation.organization_id, null)
      ANTHROPIC_WORKSPACE_ID        = try(var.anthropic_federation.workspace_id, null)
      ANTHROPIC_IDENTITY_TOKEN_FILE = local.agent_federated ? local.agent_token_file : null
    } : name => value if value != null
  }

  agent_secret_env = {
    for name, secret in {
      AUTH_CLIENT_SECRET = "agent-client-secret"
      ANTHROPIC_API_KEY  = local.agent_federated ? null : "anthropic-api-key"
    } : name => secret if secret != null
  }
}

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

    # First, so it stays the container the deploy rolls a new image into (setup/deploy.sh).
    containers {
      name    = "agent"
      image   = local.app_image
      command = ["python", "-m", "cfokit.agent"]

      # With federation, it starts only once the sidecar has written the first token.
      depends_on = local.agent_federated ? ["identity-token"] : []

      ports {
        container_port = 8080
      }

      dynamic "env" {
        for_each = merge({
          CFOKIT_API_URL      = "https://${local.app_host}"
          CFOKIT_MCP_URL      = "https://${local.mcp_host}/mcp"
          AUTH_ISSUER_URL     = local.issuer_url
          AUTH_CLIENT_ID      = "cfokit-agent"
          WEB_PUBLIC_BASE_URL = "https://${local.app_host}"
          LOG_LEVEL           = "info"
        }, local.agent_federation_env)
        content {
          name  = env.key
          value = env.value
        }
      }

      dynamic "env" {
        for_each = local.agent_secret_env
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

      dynamic "volume_mounts" {
        for_each = local.agent_federated ? ["identity-token"] : []
        content {
          name       = volume_mounts.value
          mount_path = local.agent_token_dir
        }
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

    # The sidecar, from the same image: fetches the service account's identity token for the
    # Claude API from the metadata server and replaces the file every ten minutes
    # (identity_token.py). Its port is opened only once the first token is written, which is what
    # the startup probe waits for. It serves nothing.
    dynamic "containers" {
      for_each = local.agent_federated ? ["identity-token"] : []
      content {
        name    = containers.value
        image   = local.app_image
        command = ["python", "-I", "-c", file("${path.module}/identity_token.py")]

        env {
          name  = "ANTHROPIC_IDENTITY_TOKEN_FILE"
          value = local.agent_token_file
        }

        volume_mounts {
          name       = "identity-token"
          mount_path = local.agent_token_dir
        }

        resources {
          limits = {
            cpu    = "0.5"
            memory = "256Mi"
          }
        }

        startup_probe {
          tcp_socket {
            port = 8090
          }
          period_seconds    = 2
          timeout_seconds   = 1
          failure_threshold = 30
        }
      }
    }

    dynamic "volumes" {
      for_each = local.agent_federated ? ["identity-token"] : []
      content {
        name = volumes.value
        empty_dir {
          medium     = "MEMORY"
          size_limit = "1Mi"
        }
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
