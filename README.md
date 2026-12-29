# PebbleStack Labs — Automated Technical Blog Writer Agent

A strictly synthetic **Enterprise Agents** reference repository built from scratch with **Google's Agent Development Kit (ADK-Python)** (`google-adk >= 2.6`).

> **Public-repo safety:** All company names (`PebbleStack Labs`), domains (`pebblestack.example`, `example.com`), knowledge-base documents, phone numbers (`555-01xx`), and test credentials in this repository are strictly synthetic.

---

## Problem & Solution

- **Problem:** Enterprise engineering and developer-relations teams spend significant manual effort gathering internal architecture notes, checking brand style rules, drafting technical articles, reviewing them for policy/PII issues, and coordinating safe publication.
- **Solution:** A multi-agent ADK workflow that coordinates grounded research, structured drafting, iterative automated + rubric review, persistent session/memory management, PII scrubbing, distributed tracing, and an explicit **human-in-the-loop (HITL)** confirmation gate before any post can be published.
- **Runtime model:** Runs completely offline for development, demos, tests, and regression evaluations using deterministic local adapters (SQLite, regex PII scrubber, local synthetic corpus, and a scripted `BaseLlm`). Every Google Cloud integration (Vertex AI Search, Vertex AI Sessions & Memory Bank, Secret Manager, Cloud DLP, Cloud Trace, and Cloud Logging structured JSON) is wired to its real official SDK client behind environment-variable configuration, with Terraform included for provisioning.

---

## Architecture

```mermaid
flowchart TD
    U[User / CLI / ADK Web] --> GP[EditorialGuardrailPlugin<br/>input check + output self-eval]
    GP --> RP[StrategicModelRoutingPlugin<br/>Flash vs. Pro complexity routing]
    RP --> OP[ObservabilityAndAuditPlugin<br/>Intent vs. Outcome JSON logs + OTel spans]
    OP --> COORD[editorial_coordinator<br/>LlmAgent · Flash]

    COORD -->|read-only queries| RT[Research & List Tools<br/>search KB · style guide · recall memory · list drafts]
    COORD -->|AgentTool: research & draft| PIPE[blog_production_pipeline<br/>SequentialAgent]

    subgraph PIPE_BOX [Sequential Pipeline AgentTool]
        direction TB
        RES[1. topic_researcher_agent<br/>LlmAgent · Flash] --> LOOP
        subgraph LOOP [2. draft_and_review_loop · LoopAgent max 2]
            W[technical_writer_agent<br/>LlmAgent · Pro · BlogDraft schema] --> REV[editorial_reviewer_agent<br/>LlmAgent · Pro · quality checks + verdict]
            REV -->|needs revision| W
        end
    end

    COORD -->|transfer_to_agent: resumable HITL| PUB[publication_agent<br/>LlmAgent · Flash]

    PUB --> SAVE[save_blog_draft_snapshot<br/>SQLite]
    PUB --> HITL{publish_blog_post_to_cms<br/>ADK request_confirmation}
    HITL -->|approved| LIVE[Published Markdown + SQLite record]
    HITL -->|rejected| STOP[No-op / remains approved draft]

    OP -.->|after_run non-blocking| Q[AsyncMemoryConsolidator<br/>asyncio.Queue worker]
    Q -->|PII scrubbed| MEM[(ScrubbedSqliteMemoryService<br/>or Vertex AI Memory Bank)]
    COORD -.-> SESS[(SqliteSessionService +<br/>EventsCompactionConfig)]
    RT -.-> KB[(LocalSyntheticKnowledgeAdapter<br/>or Vertex AI Search)]
```

### Repository Layout (Agent Starter Pack & ADK CLI Conventions)

```text
.
├── .env.example                 # Variable names & non-secret defaults only
├── .gitignore                   # Ignores .env, SQLite DBs, traces, Terraform state
├── .github/workflows/ci.yml     # Lint, format, pytest, evals, Terraform validate, secret scan
├── Dockerfile                   # Non-root Python 3.13 container serving `adk api_server`
├── Makefile                     # Common dev, test, eval, demo, and Terraform commands
├── pyproject.toml               # Dependencies (core, [gcp], [dev]) and ruff/pytest config
├── app/                         # ADK agent package (`adk run app` / `adk web .`)
│   ├── agent.py                 # Exports ADK `app` and `root_agent`
│   ├── cli.py                   # Click CLI (`demo`, `ask`, `schemas`)
│   ├── config.py                # Pydantic-settings `AppSettings`
│   ├── prompts.py               # Constitutional system instructions
│   ├── runtime.py               # `AgentRuntime`, Runner, HITL resume helper
│   ├── schemas.py               # Strict Pydantic v2 input/output schemas
│   ├── secrets.py               # GCP Secret Manager + env fallback (fail-closed)
│   ├── sub_agents.py            # Coordinator, SequentialAgent, LoopAgent, specialists
│   ├── adapters/                # Knowledge base (Vertex AI Search/local) & PII (DLP/regex)
│   ├── data/                    # Strictly synthetic corpus & style guides
│   ├── memory/                  # SQLite store, BaseMemoryService, compaction, async worker
│   ├── observability/           # Structured JSON logging & OpenTelemetry tracing
│   ├── plugins/                 # Guardrails, model routing, audit/tracing, async memory hook
│   └── tools/                   # Action-oriented tools + schema validation helpers
├── deployment/terraform/        # GCP IaC (APIs, least-privilege IAM, Secret Manager, GCS, AR, Cloud Run)
├── evals/                       # Deterministic offline LLM, golden dataset (12 cases), eval runner
└── tests/                       # Unit and integration tests covering all 19 criteria
```

---

## Quickstart

### 1. Install Dependencies

Requires Python `3.11+` (verified on Python `3.13`).

```bash
cp .env.example .env
uv venv && source .venv/bin/activate
uv pip install -e ".[dev]"
# Optional: include live GCP SDK extras (Secret Manager, DLP, Vertex AI Search, OTLP trace exporter)
uv pip install -e ".[gcp,dev]"
```

### 2. Run Locally (Offline Demo — No API Key Required)

```bash
# Runs the real ADK multi-agent pipeline with a deterministic scripted LLM
python3 -m app.cli demo --output-dir .local_data/demo
```

To inspect the rejection path of the HITL gate:

```bash
python3 -m app.cli demo --reject --output-dir .local_data/demo-reject
```

### 3. Run Locally Against Live Gemini / Vertex AI

Choose one authentication option in `.env` (never commit `.env`):

- **Option A — Vertex AI via ADC (recommended, no static API key):**
  ```bash
  gcloud auth application-default login
  # In .env: GOOGLE_GENAI_USE_VERTEXAI=true, GOOGLE_CLOUD_PROJECT=your-project-id
  ```
- **Option B — Gemini API key via `.env` (local dev only):**
  ```bash
  # In .env: GOOGLE_GENAI_USE_VERTEXAI=false, SECRET_BACKEND=env, GOOGLE_API_KEY=<your-key>
  ```
- **Option C — Gemini API key via GCP Secret Manager:**
  ```bash
  # In .env: SECRET_BACKEND=gcp_secret_manager, GOOGLE_CLOUD_PROJECT=your-project-id
  ```

Then run via the CLI (with interactive HITL confirmation) or the official ADK CLI:

```bash
# Interactive CLI with HITL prompt
python3 -m app.cli ask "Write and publish a technical blog post about OpenTelemetry tracing."

# ADK CLI or Web UI (bound to localhost)
adk run app
adk web --host 127.0.0.1 --port 8000 .
```

### 4. Inspect Tool JSON Schemas, Run Linters, Tests, and Evals

```bash
# Export Pydantic JSON schemas for all 8 tools
python3 -m app.cli schemas

# Lint and formatting check
ruff check app evals tests
ruff format --check app evals tests

# Unit & integration tests
python3 -m pytest

# Offline golden-dataset evaluation suite (12 scenarios, exits non-zero on regression)
python3 -m evals.run_evals --output evals/latest_report.json
```

### 5. Deploy Infrastructure with Terraform

```bash
cd deployment/terraform
cp terraform.tfvars.example terraform.tfvars
# Edit terraform.tfvars with your project_id, region, and container_image

terraform fmt -check -recursive
terraform init
terraform plan
terraform apply
```

If setting `use_vertexai = false`, populate the Secret Manager secret version out-of-band before applying the Cloud Run service:

```bash
printf '%s' "$GOOGLE_API_KEY" | gcloud secrets versions add google-api-key --data-file=-
```

> **Security note:** `deployment/terraform/cloud_run.tf` intentionally omits any `allUsers` IAM binding so callers must authenticate with IAM (`roles/run.invoker`), defaults to `INGRESS_TRAFFIC_INTERNAL_LOAD_BALANCER`, uses a dedicated least-privilege service account, and stores zero secret values in Terraform state.

---

## Inspecting HITL, PII Redaction, and Traces

After running `python3 -m app.cli demo --output-dir .local_data/demo`:

1. **HITL confirmation hook:** Notice step `2) HITL gate paused` in CLI output showing the `adk_request_confirmation` payload (`slug`, `title`, `channel`, `word_count`, `review_score`, `release_note`). Nothing is written to `.local_data/demo/published/` until `submit_confirmation(..., approved=True)` runs. Re-run with `--reject` to confirm `Published posts count: 0`.
2. **PII redaction:** The demo prompt injects synthetic PII (`casey.reviewer@pebblestack.example` and `555-019-2834`). Inspect `.local_data/demo/structured_logs.jsonl`, `.local_data/demo/traces.jsonl`, and `.local_data/demo/data/blog_store.db` (`author_memories` table) — every occurrence is replaced with `[REDACTED:EMAIL]` and `[REDACTED:PHONE]`.
   ```bash
   grep -E "casey\.reviewer|555-019-2834" .local_data/demo/structured_logs.jsonl .local_data/demo/traces.jsonl || echo "No PII leaked"
   ```
3. **Distributed traces & Intent-vs-Outcome logs:**
   ```bash
   # Inspect linked OpenTelemetry spans
   jq -c '{name, trace_id, parent_span_id, duration_ms, status}' .local_data/demo/traces.jsonl

   # Inspect paired tool_intent and tool_outcome JSON log entries
   jq -c 'select(.event_type == "tool_intent" or .event_type == "tool_outcome") | {event_type, correlation_id, tool_name, status, latency_ms, trace: .["logging.googleapis.com/trace"]}' .local_data/demo/structured_logs.jsonl
   ```

---

## Rubric Traceability Table (All 19 Criteria)

| # | Criterion | Primary File(s) | Implementing Symbol(s) |
|---|-----------|-----------------|------------------------|
| 1 | Comprehensive Tool Docstrings | `app/tools/research_tools.py`, `app/tools/editorial_tools.py`, `app/tools/publishing_tools.py` | Google-style docstrings (purpose, `Args:`, `Returns:`) on all 8 tool functions; verified in `tests/test_schemas_and_tools.py::test_all_tools_have_descriptive_names_and_complete_docstrings` |
| 2 | Descriptive Naming | `app/tools/research_tools.py`, `app/tools/editorial_tools.py`, `app/tools/publishing_tools.py` | `search_editorial_knowledge_base`, `fetch_style_guide_rules`, `recall_author_memory_notes`, `run_draft_quality_and_policy_checks`, `record_editorial_review_verdict`, `save_blog_draft_snapshot`, `list_blog_drafts`, `publish_blog_post_to_cms` |
| 3 | Explicit JSON Schemas | `app/schemas.py`, `app/tools/validation.py`, `app/sub_agents.py` | `StrictSchema`, `BlogDraft` (`LlmAgent.output_schema`), `EditorialReview`, `ResearchBrief`, `*Input`/`*Output` models, `attach_tool_schemas`, `export_tool_json_schemas` |
| 4 | Guided Error Handling | `app/tools/validation.py`, `app/schemas.py`, `app/plugins/observability.py` | `ToolErrorResponse`, `validate_tool_input`, `build_tool_error`, `ObservabilityAndAuditPlugin.on_tool_error_callback` |
| 5 | Robust System Instructions | `app/prompts.py` | `EDITORIAL_CONSTITUTION`, `COORDINATOR_INSTRUCTION`, `RESEARCHER_INSTRUCTION`, `WRITER_INSTRUCTION`, `REVIEWER_INSTRUCTION`, `PUBLISHER_INSTRUCTION` |
| 6 | History Compaction | `app/memory/compaction.py`, `app/runtime.py` | `PiiSafeExtractiveSummarizer`, `PiiSafeLlmEventSummarizer`, `build_compaction_config` (`EventsCompactionConfig`), `build_context_cache_config` (`ContextCacheConfig`) |
| 7 | Persistent Session State | `app/runtime.py`, `app/memory/store.py`, `app/adapters/knowledge_base.py` | `build_session_service` (`SqliteSessionService` / `VertexAiSessionService`), `SqliteBlogStore`, `ScrubbedSqliteMemoryService`, `VertexAiSearchKnowledgeAdapter`, `LocalSyntheticKnowledgeAdapter` |
| 8 | Async Memory Operations | `app/memory/async_worker.py`, `app/plugins/memory_hook.py` | `AsyncMemoryConsolidator` (`enqueue_session`, `_worker_loop`, `_process_job`, `drain`, `stop`), `AsyncMemoryEnqueuerPlugin.after_run_callback` |
| 9 | Multi-Agent Patterns | `app/sub_agents.py` | `build_agent_hierarchy` (`editorial_coordinator` + `AgentTool` wrapping `SequentialAgent` `blog_production_pipeline` + `LoopAgent` `draft_and_review_loop` + direct `publication_agent` sub-agent + 3 specialist `LlmAgent`s) |
| 10 | Strategic Model Routing | `app/sub_agents.py`, `app/plugins/model_routing.py`, `app/config.py` | Static `fast_model` / `pro_model` role assignment + `StrategicModelRoutingPlugin` (`score_complexity`, `before_model_callback`) |
| 11 | Guardrails & Policy Plugins | `app/plugins/guardrails.py`, `app/schemas.py` | `EditorialGuardrailPlugin` (`check_user_input`, `before_agent_callback`, `before_model_callback`, `before_tool_callback`, `evaluate_model_text`, `after_model_callback`), `SelfEvalResult` |
| 12 | Human-in-the-Loop (HITL) Hooks | `app/tools/publishing_tools.py`, `app/runtime.py` | `publish_blog_post_to_cms` (`tool_context.request_confirmation`, `tool_context.tool_confirmation`), `ResumabilityConfig(is_resumable=True)`, `PendingConfirmation`, `find_pending_confirmation`, `AgentRuntime.submit_confirmation` |
| 13 | Structured JSON Logging | `app/observability/logging.py` | `configure_structured_logging` (`google.cloud.logging_v2.handlers.StructuredLogHandler`), `emit_structured_event` (zero bare `print()` calls in `app/`) |
| 14 | Intent vs. Outcome Capture | `app/plugins/observability.py` | `ObservabilityAndAuditPlugin` paired `agent_intent`/`agent_outcome`, `model_intent`/`model_outcome`, `tool_intent`/`tool_outcome` events linked by `correlation_id` |
| 15 | Distributed Tracing | `app/observability/tracing.py`, `app/plugins/observability.py`, `app/runtime.py` | `configure_tracing` (`TracerProvider`, `OTelHooks`, `maybe_set_otel_providers`, `get_gcp_exporters`, `SqliteSpanExporter`, `JsonlSpanExporter`), `set_safe_span_attributes`, `blog_writer.request` root span |
| 16 | PII Redaction | `app/adapters/pii.py`, `app/observability/logging.py`, `app/memory/store.py`, `app/memory/compaction.py` | `CloudDlpPiiScrubber`, `RegexPiiScrubber`, `PiiScrubbingLogFilter`, `ScrubbedSqliteMemoryService`, `ScrubbingMemoryServiceWrapper`, `PiiSafeExtractiveSummarizer` |
| 17 | Automated Evaluation Suites | `evals/golden_dataset.json`, `evals/offline_llm.py`, `evals/run_evals.py`, `tests/` | `ScriptedBlogLlm`, `run_evaluation_suite`, 12 golden cases, `tests/test_*.py` |
| 18 | Infrastructure as Code (IaC) | `deployment/terraform/*.tf`, `.github/workflows/ci.yml`, `Dockerfile`, `Makefile` | Terraform resources (`apis.tf`, `iam.tf`, `secrets.tf`, `storage.tf`, `cloud_run.tf`), GitHub Actions CI (`python-quality-and-evals`, `terraform-validate`, `secret-hygiene`) |
| 19 | Secure Secret Management | `app/secrets.py`, `app/config.py`, `.env.example`, `.gitignore`, `deployment/terraform/secrets.tf` | `GcpSecretManagerProvider`, `EnvSecretProvider`, `resolve_gemini_api_key`, `MissingSecretError`, `AppSettings.google_api_key` (`SecretStr`) |
