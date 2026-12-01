# ARCHITECTURE.md — CompetitorEngine

A concise walkthrough of how CompetitorEngine is put together: what each component does, how data flows through it, and the design principles that constrain it. For field-level contracts see the docs linked at the bottom.

---

## 1. System Overview

```
                    ┌─────────────────────────────────────────────┐
                    │              Frontend UI                     │
                    │  (holds context_update in sessionStorage)    │
                    └───────────────┬───────────────────────────┘
                                    │  POST /api/v1/parser/execute
                                    ▼
┌───────────────────────────────────────────────────────────────────┐
│  CompetitorEngine — FastAPI orchestrator (port 8001)              │
│                                                                   │
│  main.py ──► routers/ (overview, chat, parser)                    │
│                    │                                              │
│                    ▼                                              │
│  orchestrator.py — intent routing, entity resolution, validation  │
│                    │                    │                          │
│         ┌──────────┘                    └──────────┐              │
│         ▼                                          ▼              │
│  services/research.py                  services/llmping_client.py │
│  (bounded research pipeline,           (adapter: build query /    │
│   provider fallbacks, LLM stages)       parse fenced JSON)        │
└───────────┬───────────────────────────────────┬────────────────────┘
            │  provider HTTP APIs               │  POST /chat
            ▼                                  ▼
   ┌──────────────────────┐           ┌────────────────┐
   │ Jina Search + Reader │           │    LLMPing     │
   │ Firecrawl (fallback) │           │ LLM reasoning, │
   │ Crawl4AI  (fallback) │           │ extraction,    │
   └──────────────────────┘           │ verification   │
                                      └────────────────┘
```

**The core rule:** the orchestrator contains no browser automation and no direct scraping. Web access is isolated in `app/services/research.py`; all LLM work goes through `app/services/llmping_client.py`. Every response is validated against the Pydantic contracts before it leaves the service.

---

## 2. Component Layers

| Layer | Files | Responsibility |
|-------|-------|----------------|
| **App shell** | `app/main.py` | FastAPI instance, structlog config, CORS, lifespan (warms upstream resolution), `/health`, `/`, global exception handler |
| **Config** | `app/config.py` | `pydantic-settings` `Settings` — LLMPing URL/timeouts, provider keys, research limits/timeouts, CORS; optional fail-fast via `REQUIRE_SERVICE_URLS` |
| **Routers** | `app/routers/overview.py`, `chat.py`, `parser.py` | Three HTTP entry points; map upstream errors to 502, unexpected errors to 500 (parser returns a structured error envelope instead) |
| **Orchestrator** | `app/orchestrator.py` | Intent routing, research planning, entity resolution, retries, failure isolation, validation/normalization, chart derivation, context reuse |
| **Research module** | `app/services/research.py` | Jina/Firecrawl/Crawl4AI adapters, bounded search→scrape→verify→graph pipeline, planner/verifier/graph LLM stages, provenance metadata |
| **Schemas** | `app/schemas/{analysis,business,domain,output,research}.py` | Pydantic v2 contracts for every request/response shape |
| **Service clients** | `app/services/{research,llmping}_client.py` | Async adapters; `webhunter_client.py` remains only as a compatibility shim for the old class names |
| **Discovery** | `app/services/discovery.py` | Probes a candidate URL list for LLMPing when no explicit URL is configured |

### Six logical agents

The pipeline is staged around six logical responsibilities. They are implemented in the existing modules and reuse the LLMPing seam; they are not separate microservices or containers.

| Agent | Where | Responsibility |
|-------|-------|----------------|
| **Planner** | `research.plan_research` | Reads business + session context + prior research, emits ≤3 measurable questions and skips research when context is sufficient |
| **Collector** | `research._search_with_fallback`, `_scrape_with_fallback` | Jina first, Firecrawl/Crawl4AI fallbacks, URL/domain dedupe, page budget |
| **Verifier** | `research.verify_numerical_evidence` | Extracts claims and validates each excerpt against the scraped page and cited URL |
| **Graph generator** | `research.generate_graph_data` + `orchestrator._charts_from_research` | Builds validated chart datasets from verified claims only; never invents missing values |
| **Analysis / explanation** | LLMPing `full_analysis` / `answer_question` with a verified brief | Explains findings and separates inference, estimates and recommendations from verified fact |
| **Conversational context handler** | `orchestrator.chat` + `_research_context_from_analysis` / `_merge_research_contexts` | Decides whether to answer from context or research again, and accumulates evidence across turns |

---

## 3. Data Flows

### 3.1 Bootstrap / Overview (`intent: "bootstrap"`, `POST /api/v1/analyze`)

```
FormInput
  │
  ├─1. Plan research topics (_plan_research)
  │      default: competitor, product, pricing, customer_needs, market, source_verification
  │
  ├─2. ResearchClient.research(business, research_types)
  │      a. plan_research → ≤3 questions (planner sees prior research and
  │         session context; can return research_needed=false)
  │         - if the planner fails, deterministic topic questions are used
  │      b. Jina Search (2 results/question); Firecrawl only when Jina is short
  │      c. dedupe URLs, prefer credible sources, select ≤3 pages (one/domain)
  │      d. Jina Reader; Crawl4AI only when Reader fails
  │      e. verify_numerical_evidence → grounded claims with excerpts
  │      f. generate_graph_data → validated chart datasets (or none)
  │      → WebHunter-compatible {results, raw, batch_statuses, _research_metadata}
  │
  ├─3. LLMPing.chat({task: "full_analysis", context: {business, research},
  │                  verified_evidence: <compact brief>, ...})
  │      → the LLM sees compact sources/excerpts, never full scraped pages
  │
  ├─4. _build_analysis_result — validate every LLM claim against the research
  │      evidence: URLs must be real, quotes must appear verbatim; unsupported
  │      claims/numbers are dropped, not trusted
  │
  ├─5. _normalize_result — clamp scores 0-100, canonicalize enums, redistribute
  │      marketShare to sum 100 (only when ≥2 non-zero shares exist)
  │
  ├─6. _derive_charts + _merge_research_charts — derive LLM charts from real data
  │      and append validated research graphs; empty data produces no chart
  │
  ├─7. _comparisons_from_research — build comparison tables from verified claims
  │      when the LLM returned none
  │
  ├─8. _build_context_update — store compact research provenance in
  │      context_update.research for the next turn
  │
  └─► AnalysisResult (the `data` block) with metadata.research
```

### 3.2 Parser-driven flow (`POST /api/v1/parser/execute`)

`Orchestrator.execute(parser_input)` routes by intent (or by allowlisted `action`):

| Intent | Handler | Behavior |
|--------|---------|----------|
| `bootstrap` | `_exec_bootstrap` | Full pipeline (§3.1) + per-competitor lookups for any requested competitor the LLM didn't return + company limit (3) + entity statuses |
| `question` / `follow-up` | `_exec_question` | Resolve entities (§3.3); if none needed a lookup, answer from context via LLMPing; else build an `answer` block |
| `refine` | `_exec_refine` | Remove named competitors, or look up + merge new ones (enforcing the 3-cap with eviction) |
| `compare` | `_exec_compare` | Resolve entities, LLMPing synthesizes a comparison summary, `answer.comparedTo[]` holds the rest |
| `explain` | `_exec_explain` | LLMPing `explain` task → `{explanation, evidence[]}` |
| `regenerate` | `_exec_regenerate` | Fresh bootstrap with the same input, intent echoed back |
| `action` (allowlisted) | `_exec_structured_action` | Retrieve only the named competitor's specific data (pricing, market position, strengths/weaknesses, sources, compare); no LLM chat round-trip; missing fields reported in `missing_data` |

Every handler returns a **`ParserOutput`** envelope: `{intent, status, data, answer, missing_data, context_update, evicted_entities, result_counts, entity_statuses, derived_data, ui_state}`.

### 3.3 "Ask About Any Company" flow (§5 of ORCHESTRATOR.md)

Triggered by `question`/`compare`/`refine`/`explain` when the message names a company not in the session context:

```
message
  │
  ├─1. _extract_company_mentions — quoted names → known names → context slugs →
  │     proper-noun runs (stopwords + short all-caps acronyms like SWOT/KPI excluded)
  │
  ├─2. Classify each mention: in_context (cached profile or 24h evicted cache)
  │     vs needs_lookup
  │
  ├─3. For each needs_lookup (parallel, capped at 3 per request):
  │     a. ResearchClient.search_company(company, industry, metric)
  │        — Jina search only, metric-aware templates
  │        — 2 retries / 1s, bounded by the lookup timeout
  │        — results deduped by domain, entity-mentioning results ranked first
  │     b. LLMPing.extract_profile(company, industry, top-5 sources)
  │        — strict JSON schema with confidence (0-100) + sourceCount
  │        — 2 retries / 500ms; on failure, fall back to raw sources (partial entity)
  │     c. Low confidence (<40) or thin sourcing (<2 sources) → partial + missing_data
  │
  ├─4. Merge into answer.competitors[] (source: "web", lookupConfidence badge)
  │
  └─5. Write back into context_update.entities.competitors (max 3 active);
        a 4th addition evicts the oldest (reported in evicted_entities[],
        profile cached 24h in-memory so follow-ups stay cheap)
```

### 3.4 Chat flow (`POST /api/v1/chat`)

```
message + session_id + current_analysis
  │
  ├─1. LLMPing chat({task: "decide_research_need"})
  │      → {needs_research, research_plan, wants_visualizations}
  │
  ├─2. Reuse prior research:
  │      _research_context_from_analysis(current_analysis)
  │      → questions, verified claims, graphs, sources from earlier turns
  │
  ├─3. If needed: ResearchClient.research(..., existing_context,
  │      prior_research, allow_no_research=True)
  │      → the planner may skip the search entirely when context is sufficient
  │
  ├─4. Merge prior + fresh research context (deduped)
  │
  └─5. LLMPing chat({task: "answer_question", message, current_context,
                     fresh_research: <compact>, research_context,
                     output_instructions: distinguish inference from fact})
        → ChatResponse {session_id, answer, mini_charts, metric_cards,
                        sources, research, research_context}
```

Sessions are owned by LLMPing — the orchestrator just forwards `session_id` and never stores conversation history. The research context is returned explicitly so the UI can echo it back; no database or vector store is required.

---

## 4. Cross-Cutting Design Principles

**1. Pure orchestration / strict separation of concerns.** The orchestrator contains no browser automation, no page scraping and no prompt construction beyond the adapters. Web access lives in the research module; LLM calls go through LLMPing.

**2. Adapter pattern at every upstream boundary.** Provider adapters separate building the request from normalizing the reply. When a provider contract drifts, only the thin adapter changes.

**3. Never fabricate.** Missing or unsupported data is reported via `missing_data`. Unknown metrics stay `null`, empty charts are dropped, graph series preserve `value: null` holes, and a lone non-zero market share is never rescaled to 100%.

**4. Bounded research.** Hard caps are enforced after configuration clamping: ≤3 questions, ≤2 results per question, ≤3 pages, ≤1 retry. Queries, URLs and page bodies are deduplicated; response size and LLM source slices are bounded.

**5. Evidence-grounded output.** A claim survives only if its source URL was actually fetched and its excerpt appears verbatim in the scraped text. Verification is never traded for fewer LLM calls.

**6. Fault tolerance & failure isolation.** Per-entity status tracking (`complete`/`partial`/`failed`), provider fallbacks (Jina → Firecrawl search, Jina Reader → Crawl4AI scrape), and `status: "partial"` responses that preserve whatever succeeded. One slow or failing entity never stalls or destroys the whole response.

**7. Context reuse without persistence.** Research results are returned in `metadata.research` / `answer.research` / `context_update.research` and fed back into the planner and chat on the next turn. No database or vector store is added automatically.

**8. Defensive LLM parsing.** LLMPing returns free text (JSON wrapped in markdown fences), so `_parse_json_reply` tries a direct parse then falls back to the first balanced `{...}` block. Unexpected shapes degrade to empty rather than crashing.

**9. Statelessness.** Conversation state lives in LLMPing (`session_id`); the UI stores the compact `context_update` (business identity, active entity slugs, result meta, constraints, keywords, research summary) in `sessionStorage` and echoes it back.

---

## 5. Configuration & Topology

| Knob | Default | Notes |
|------|---------|-------|
| `LLMPING_URL` | `""` | Explicit LLMPing URL skips discovery entirely |
| `LLMPING_TIMEOUT` | 60s | httpx timeout for LLMPing |
| `JINA_API_KEY` / `FIRECRAWL_API_KEY` / `CRAWL4AI_API_KEY` | — | Research provider keys |
| `RESEARCH_MAX_QUESTIONS` / `_RESULTS_PER_QUESTION` / `_MAX_PAGES` / `_MAX_RETRIES` | 3 / 2 / 3 / 1 | Clamped to hard caps in code |
| `RESEARCH_SEARCH_TIMEOUT` / `_SCRAPE_TIMEOUT` | 20s / 30s | Per-request provider timeouts |
| `REQUIRE_SERVICE_URLS` | `false` | `true` = refuse to boot without an LLMPing URL |
| `DISCOVERY_CANDIDATES_LLMPING` | — | Extra CSV candidates prepended to the built-in probe list |
| `SERVICE_PORT` | 8001 | Orchestrator port |

Docker topology (see DOCKER.md): `competitorengine:8001` plus `llmping:8000`. The research providers are external HTTP APIs and need no local container.

---

## 6. Repository Layout

```
app/
  main.py                 # FastAPI shell, CORS, lifespan, health
  config.py               # pydantic-settings (env vars)
  orchestrator.py         # routing, research planning, entity resolution,
                          #   validation, chart/table derivation, context reuse
  routers/                # overview (/api/v1/analyze), chat (/api/v1/chat),
                          #   parser (/api/v1/parser/execute)
  schemas/                # analysis, business, domain, output, research contracts
  services/               # research, webhunter_client (shim), llmping_client, discovery
tests/                    # pytest: API, dashboard response, parser flow,
                          #   research pipeline, upstream contracts, resolution
```

---

## 7. Documentation Map

- **README.md** — quick start, API contract, configuration
- **ORCHESTRATOR.md** — full API contract, intent routing, lookup flow, fault tolerance, UI integration
- **PARSER.md** — UI data inventory: every field, validation rule, display location, chart derivation
- **SERVICES.md** — live wire contracts for LLMPing and the research providers
- **DOCKER.md** — container topology, port mappings, env vars, deployment
- **FORbacked.md** — backend → UI value contract (field → component mapping, static UI values)
