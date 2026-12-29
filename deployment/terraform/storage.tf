resource "google_artifact_registry_repository" "agent_images" {
  location      = var.region
  repository_id = "${var.service_name}-repo"
  description   = "Container images for the PebbleStack blog writer ADK agent."
  format        = "DOCKER"
  labels        = local.common_labels

  depends_on = [google_project_service.enabled]
}

resource "google_storage_bucket" "editorial_corpus" {
  name                        = "${var.project_id}-${var.service_name}-corpus"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false
  labels                      = local.common_labels

  versioning {
    enabled = true
  }

  lifecycle_rule {
    condition {
      num_newer_versions = 5
      with_state         = "ARCHIVED"
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.enabled]
}

resource "google_storage_bucket_iam_member" "corpus_viewer" {
  bucket = google_storage_bucket.editorial_corpus.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.agent_runtime.email}"
}

resource "google_discovery_engine_data_store" "editorial_kb" {
  count = var.enable_vertex_ai_search ? 1 : 0

  location                    = "global"
  data_store_id               = "${var.service_name}-kb"
  display_name                = "PebbleStack Editorial Knowledge Base"
  industry_vertical           = "GENERIC"
  content_config              = "CONTENT_REQUIRED"
  solution_types              = ["SOLUTION_TYPE_SEARCH"]
  create_advanced_site_search = false

  depends_on = [google_project_service.enabled]
}
