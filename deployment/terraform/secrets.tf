# Secret container only: never store secret values in Terraform files or state.
# Populate out-of-band if use_vertexai = false:
#   printf '%s' "$GOOGLE_API_KEY" | gcloud secrets versions add google-api-key --data-file=-
resource "google_secret_manager_secret" "google_api_key" {
  secret_id = var.api_key_secret_name
  project   = var.project_id
  labels    = local.common_labels

  replication {
    auto {}
  }

  depends_on = [google_project_service.enabled]
}

# Scoped exclusively to this single secret (least privilege).
resource "google_secret_manager_secret_iam_member" "agent_api_key_accessor" {
  project   = var.project_id
  secret_id = google_secret_manager_secret.google_api_key.secret_id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.agent_runtime.email}"
}
