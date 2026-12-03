# CFOKit's own production values are the defaults; a self-hosted deployment sets its own through
# TF_VAR_* (setup/env.sh does). Every value is a name, not a secret. Secrets are containers in
# secrets.tf, populated out of band (ADR-0016).

variable "project_id" {
  description = "The GCP project production runs in."
  type        = string
  default     = "cfokit-prod"
}

variable "region" {
  description = "Where the services, the job and the database run."
  type        = string
  default     = "us-central1"
}

variable "zone" {
  description = "The database's zone. The instance is zonal (ADR-0060 § 4)."
  type        = string
  default     = "us-central1-a"
}

variable "domain" {
  description = <<-EOT
    The deployment's domain. The API and web client are app.<domain>, MCP is mcp.<domain>, and
    the issuer is auth.<domain> (ADR-0060 § 2).
  EOT
  type        = string
  default     = "cfokit.ai"
}

variable "github_repository" {
  description = "owner/name of the repository whose main branch may deploy: yours, if a fork (ADR-0060 § 5)."
  type        = string
  default     = "cfokit/cfokit"
}

variable "admin_members" {
  description = <<-EOF2
    Who may reach the issuer's admin console through Identity-Aware Proxy, as IAM members
    ("user:someone@example.com"). setup/env.sh sets it to whoever runs the setup; no address is
    kept in the repository.
  EOF2
  type        = list(string)
}


variable "alert_emails" {
  description = <<-EOT
    Where monitoring.tf sends alerts, as email addresses. setup/env.sh sets it to whoever runs
    the setup; no address is kept in the repository.
  EOT
  type        = list(string)
}

variable "org_policies" {
  description = <<-EOT
    Whether orgpolicy.tf sets organization policy on the project. Needs roles/orgpolicy.policyAdmin
    at the organization; false for a project that has no organization.
  EOT
  type        = bool
  default     = true
}

variable "retained_backups" {
  description = "Daily Cloud SQL backups kept, and so the most days a deletion takes to leave every backup (ADR-0071)."
  type        = number
  default     = 30
}

variable "recovery_log_days" {
  description = "Days of point-in-time recovery logs; at most 7 on Enterprise edition (ADR-0071)."
  type        = number
  default     = 7
}

variable "backup_location" {
  description = "Where Cloud SQL keeps backups: a multi-region such as \"us\", or a region (ADR-0071)."
  type        = string
  default     = "us"
}

variable "anthropic_federation" {
  description = <<-EOT
    The Claude API federation rule the agent signs in with instead of an API key (ADR-0085): the
    rule's id, the organization's id and, if the rule targets one, the workspace's id, all from
    the Claude Console. Names, not secrets. Null keeps the agent on the anthropic-api-key secret.
  EOT
  type = object({
    rule_id         = string
    organization_id = string
    workspace_id    = optional(string)
  })
  default = null
}
