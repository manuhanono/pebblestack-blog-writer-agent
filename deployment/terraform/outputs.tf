output "service_url" {
  description = "HTTPS URL of the deployed Cloud Run service (IAM-authenticated)."
  value       = google_cloud_run_v2_service.agent.uri
}

output "service_account_email" {
  description = "Least-privilege service account email attached to Cloud Run."
  value       = google_service_account.agent_runtime.email
}

output "artifact_registry_repository" {
  description = "Artifact Registry repository URI prefix for pushing container images."
  value       = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.agent_images.repository_id}"
}

output "corpus_bucket_name" {
  description = "GCS bucket storing editorial corpus documents."
  value       = google_storage_bucket.editorial_corpus.name
}

output "api_key_secret_name" {
  description = "Secret Manager secret ID for the optional Gemini API key."
  value       = google_secret_manager_secret.google_api_key.secret_id
}

output "vertex_search_data_store_id" {
  description = "Vertex AI Search data store ID when enable_vertex_ai_search is true."
  value       = var.enable_vertex_ai_search ? google_discovery_engine_data_store.editorial_kb[0].data_store_id : null
}
