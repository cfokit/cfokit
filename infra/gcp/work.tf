# The tick that starts a pass of unattended work (ADR-0061 § 3).
#
# Cloud Scheduler calls Cloud Run's Admin API to run the cfokit-work job (run.tf) every fifteen
# minutes, as cfokit-tick, which may run that job and do nothing else. What a pass does is decided
# by the queue in the database, so the tick knows only that a pass should start: a bank feed's
# daily sync is a schedule stored there, not here.
#
# Not built: the API's wake after a person connects a bank (ADR-0061 § 3, WORK_JOB). Until it is,
# a new connection's first sync waits for the next tick, fifteen minutes at most.

resource "google_cloud_run_v2_job_iam_member" "tick" {
  name     = google_cloud_run_v2_job.work.name
  location = var.region
  role     = "roles/run.jobsExecutor"
  member   = google_service_account.tick.member
}

resource "google_cloud_scheduler_job" "work" {
  name      = "cfokit-work-tick"
  region    = var.region
  schedule  = "*/15 * * * *"
  time_zone = "Etc/UTC"

  # A missed tick is not retried: the next one comes in fifteen minutes and finds the same runs due.
  retry_config {
    retry_count = 0
  }

  http_target {
    http_method = "POST"
    uri         = "https://run.googleapis.com/v2/projects/${var.project_id}/locations/${var.region}/jobs/${google_cloud_run_v2_job.work.name}:run"

    oauth_token {
      service_account_email = google_service_account.tick.email
      scope                 = "https://www.googleapis.com/auth/cloud-platform"
    }
  }

  depends_on = [google_project_service.this, google_cloud_run_v2_job_iam_member.tick]
}
