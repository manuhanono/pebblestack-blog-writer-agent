resource "google_service_account" "agent_runtime" {
  account_id   = "${var.service_name}-sa"
  display_name = "Blog Writer Agent Runtime (${var.environment})"
  description  = "Least-privilege service account used by the Cloud Run ADK agent service."
  project      = var.project_id

  depends_on = [google_project_service.enabled]
}

resource "google_project_iam_member" "agent_runtime_roles" {
  for_each = toset(local.runtime_roles)

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.agent_runtime.email}"

  depends_on = [google_project_service.enabled]
}
