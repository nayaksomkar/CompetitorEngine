# CompetitorEngine — Complete Backend Analysis Report

**Generated:** 2026-12-01  
**Status:** Production-ready pure orchestrator microservice (v2.1.0)

---

## 1. Executive Summary

CompetitorEngine is a **stateless, pure orchestrator microservice** (FastAPI, Python 3.11+) that sits between a frontend UI and two independent upstream services:
- **WebHunter** — Web search + page harvesting (`POST /research/sync`)
- **LLMPing** — LLM reasoning over gathered context (`POST /chat`)

The orchestrator performs **no reasoning, no prompting, no scraping itself**. It only:
1. Decides what information a request needs
2. Delegates research to WebHunter via HTTP
3. Delegates reasoning to LLMPing via HTTP
4. Validates, normalizes, and derives frontend-ready JSON

**Key characteristics:**
- Stateless (no DB, no session store)
- Conversation state lives in LLMPing (`session_id`)
- UI stores compact `context_update` in `sessionStorage`
- Auto-discovers sibling containers when URLs unset
- Fault-tolerant: per-entity retries, partial results, no fabricated data
- Evidence-grounded: LLM claims must cite WebHunter URLs with verbatim quotes

---

## 2. Backend Purpose & Responsibilities

| Responsibility | Implementation |
|----------------|----------------|
| Intent routing & planning | `app/orchestrator.py:Orchestrator.execute()` routes 7 intents + structured actions |
| Research planning | `_plan_research()` maps `research_goals` → 9 WebHunter topics |
| Entity resolution ("Ask About Any Company") | `_resolve_entities()` extracts names → WebHunter search → LLMPing extraction |
| Validation & normalization | `_normalize_result()` clamps scores, canonicalizes enums, redistributes marketShare |
| Chart derivation | `_derive_charts()` builds bar+pie from real marketShare/growthRate/pricing/adoption |
| Evidence verification | `_build_analysis_result()` validates every LLM claim against WebHunter sources |
| Context management | `_update_active_entities()` caps at 3 competitors, 24h evicted cache |
| Service discovery | `app/services/discovery.py` probes candidates, caches first healthy |
| API exposure | 3 routers: `/api/v1/analyze` (legacy), `/api/v1/chat` (legacy), `/api/v1/parser/execute` (primary) |

---

## 3. Complete Technology Stack

### Core Framework
| Package | Version | Purpose |
|---------|---------|---------|
| fastapi | 0.115.0 | Async web framework |
| uvicorn[standard] | 0.30.6 | ASGI server |
| pydantic | 2.9.2 | Data validation & serialization |
| pydantic-settings | 2.5.2 | Configuration from env vars |

### HTTP & Resilience
| Package | Version | Purpose |
|---------|---------|---------|
| httpx | 0.27.2 | Async HTTP client for upstream calls |
| tenacity | 9.0.0 | Retry policies (configured inline, not via decorator) |

### Observability
| Package | Version | Purpose |
|---------|---------|---------|
| structlog | 24.4.0 | Structured JSON logging |

### Utilities
| Package | Version | Purpose |
|---------|---------|---------|
| python-dotenv | 1.0.1 | `.env` file loading |

### Dev Dependencies
| Package | Version | Purpose |
|---------|---------|---------|
| pytest | 8.3.3 | Testing |
| pytest-asyncio | 0.24.0 | Async test support |

---

## 4. Backend Architecture

### 4.1 Application Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                      CompetitorEngine (8001)                    │
│                                                                 │
│  FastAPI app (main.py)                                          │
│    ├── lifespan: warm upstream resolution                       │
│    ├── CORS: hardcoded origins (3)                              │
│    ├── /health, / (root with resolved upstream URLs)            │
│    ├── global exception handler → 500                           │
│    └── 3 Routers:                                               │
│         ├── /api/v1/analyze  (overview)  → Orchestrator.run_overview()  │
│         ├── /api/v1/chat     (chat)      → Orchestrator.chat()          │
│         └── /api/v1/parser/execute       → Orchestrator.execute()       │
│                                                                 │
│  Orchestrator (orchestrator.py) — THE BRAIN                     │
│    ├── Intent routing (7 intents + structured actions)          │
│    ├── Research planning (_plan_research)                       │
│    ├── Entity resolution (§5 "Ask About Any Company")           │
│    ├── Retry & fault tolerance (per-entity, budgeted)           │
│    ├── Validation & normalization (_normalize_result)           │
│    ├── Chart derivation (_derive_charts)                        │
│    └── Evidence verification (_build_analysis_result)           │
│                                                                 │
│  Service Clients (adapters only — no logic elsewhere)           │
│    ├── app/services/llmping_client.py   → POST /chat            │
│    ├── app/services/webhunter_client.py → POST /research/sync   │
│    └── app/services/discovery.py        → health probes         │
└─────────────────────────────────────────────────────────────────┘
```

### 4.2 Design Principles (Enforced in Code)

1. **Pure orchestration** — No reasoning, prompting, or scraping in orchestrator
2. **Adapter pattern at boundaries** — `_build_query` (internal→wire) + `_adapt_response` (wire→internal)
3. **Never fabricate** — Missing data → `missing_data` with severity; unknown metrics stay `null`
4. **Fault tolerance & failure isolation** — Retries, per-entity status, `status: "partial"`
5. **Evidence-grounded output** — `evidence_urls` must match WebHunter URLs; `evidence_quotes` must appear verbatim
6. **Statelessness** — No DB, no session store; context in `sessionStorage`
7. **Fail-fast config (opt-in)** — `REQUIRE_SERVICE_URLS=true` refuses boot without URLs
8. **Defensive LLM parsing** — `_parse_json_reply` tries direct parse, then first balanced `{...}`

---

## 5. Directory & File Structure

```
CompetitorEngine/
├── app/
│   ├── __init__.py
│   ├── main.py                 # FastAPI shell, CORS, lifespan, health, routers
│   ├── config.py               # pydantic-settings Settings (all env vars)
│   ├── orchestrator.py         # Core logic (2,900+ lines)
│   ├── routers/
│   │   ├── __init__.py
│   │   ├── overview.py         # POST /api/v1/analyze (legacy)
│   │   ├── chat.py             # POST /api/v1/chat (legacy)
│   │   └── parser.py           # POST /api/v1/parser/execute (primary)
│   ├── schemas/
│   │   ├── __init__.py
│   │   ├── business.py         # FormInput, BusinessProfile
│   │   ├── analysis.py         # ParserInput, EntityStatus, MissingData, ContextUpdate, ResultCounts
│   │   ├── domain.py           # Competitor, Product, PricingTier, MarketGap, InsightItem, etc.
│   │   ├── output.py           # AnalysisResult, AnswerBlock, ParserOutput, ChatResponse
│   │   └── research.py         # ResearchRequest, ResearchResponse
│   └── services/
│       ├── __init__.py
│       ├── discovery.py        # Service URL discovery (probes candidates)
│       ├── llmping_client.py   # LLMPing adapter (_build_query, _adapt_response, extract_profile)
│       └── webhunter_client.py # WebHunter adapter (research, search_company, _adapt_response)
├── tests/                      # 7 test files, 3,000+ lines
├── .env.example                # Template env vars
├── .env                        # Local overrides (gitignored)
├── config.json                 # Service/CORS config (host, port, log_level, origins)
├── pyproject.toml              # Project metadata, dependencies
├── requirements.txt            # Pinned dependencies
├── Dockerfile                  # Production image (bakes Render URLs)
├── README.md                   # Quick start, API contract
├── ARCHITECTURE.md             # System overview, components, data flows
├── ORCHESTRATOR.md             # API contract, intent routing, lookup flow
├── PARSER.md                   # UI data inventory, validation, chart derivation
├── SERVICES.md                 # Live LLMPing/WebHunter wire contracts
├── FORbacked.md                # Backend→UI value contract (field→component)
└── DOCKER.md                   # Container topology, deployment
```

---

## 6. Module-by-Module Explanation

### 6.1 `app/main.py` — FastAPI Shell
- **Lifespan**: Warms upstream resolution on startup (non-blocking)
- **CORS**: Hardcoded 3 origins (Render, localhost:5173, localhost:3000)
- **Routers**: Includes overview, chat, parser
- **Endpoints**: `/health`, `/` (root with resolved upstream URLs), global 500 handler
- **Uvicorn entrypoint**: Reads `service` config from `config.json`

### 6.2 `app/config.py` — Configuration
- `Settings` class with `pydantic-settings`, reads `.env`
- **All env vars**: `LLMPING_URL`, `WEBHUNTER_URL`, timeouts, `LLMPING_API_KEY`, `REQUIRE_SERVICE_URLS`, discovery candidates, `SERVICE_HOST/PORT`, `LOG_LEVEL`, `ALLOWED_ORIGINS`
- **Fail-fast**: `REQUIRE_SERVICE_URLS=true` raises at init if URLs missing
- **Config file**: Loads `config.json` for `service{}` and `cors{}`

### 6.3 `app/orchestrator.py` — Core Logic (2,900+ lines)

#### Primary Entry Points:
| Method | Trigger | Purpose |
|--------|---------|---------|
| `run_overview()` | `/api/v1/analyze` | Full bootstrap pipeline |
| `chat()` | `/api/v1/chat` | Conversational follow-up |
| `execute()` | `/api/v1/parser/execute` | Parser-driven (7 intents + actions) |

#### Intent Handlers (`execute()` routes to):
| Intent | Handler | Behavior |
|--------|---------|----------|
| `bootstrap` | `_exec_bootstrap` | Full analysis + per-competitor lookups + company limit (3) |
| `question` / `follow-up` | `_exec_question` | Resolve entities; if lookup needed → answer block; else context chat |
| `refine` | `_exec_refine` | Add/remove competitors; lookup new; enforce 3-cap with eviction |
| `compare` | `_exec_compare` | Resolve entities, LLMPing comparison summary |
| `explain` | `_exec_explain` | LLMPing explain task → `{explanation, evidence[]}` |
| `regenerate` | `_exec_regenerate` | Fresh bootstrap with same input |
| `action` (structured) | `_exec_structured_action` | Retrieve specific competitor data (pricing, position, strengths, etc.) |

#### Key Internal Flows:

**Entity Resolution (§5 "Ask About Any Company"):**
1. `_extract_company_mentions()` — quoted → known names → context slugs → proper-noun runs (stopwords + acronym filter)
2. Classify: `in_context` (cached or 24h evicted cache) vs `needs_lookup`
3. For each `needs_lookup` (parallel, capped at 3/request):
   - `WebHunter.search_company(company, industry, metric)` — metric-aware templates
   - `LLMPing.extract_profile(company, industry, top-5 sources)` — strict JSON schema
   - Confidence < 40 or sourceCount < 2 → `partial` + `missing_data`
4. Merge into `answer.competitors[]` with `source: "web"`, `lookupConfidence`
5. Write back to `context_update.entities.competitors` (max 3, evict oldest)

**Bootstrap Pipeline (`run_overview`):**
1. `_plan_research()` → research_types (default 6 topics)
2. `WebHunter.research()` — parallel per-topic, bounded concurrency (4), 90s batch budget
3. `LLMPing.chat({task: "full_analysis", ...})` — builds massive NL prompt demanding JSON + evidence
4. `_build_analysis_result()` — validates every claim against WebHunter evidence
5. `_normalize_result()` — clamps scores, canonicalizes enums, redistributes marketShare
6. `_derive_charts()` — bar+pie from real data (never fabricates)

**Evidence Verification (Critical):**
- `evidence_urls` must be subset of WebHunter-returned URLs
- `evidence_quotes` must appear verbatim (≥20 chars) in cited source text
- Unsupported claims/numbers/quotes are **dropped**, not trusted
- Scalar where list expected → degrades to empty, never crashes

**Chart Derivation (PARSER.md §10):**
| Source Data | Charts Generated |
|-------------|------------------|
| `competitors[].marketShare` > 0 | Market Share bar + pie |
| `competitors[].growthRate` != 0 | Growth Rate bar + pie |
| `pricing_tiers[].priceMonthly` numeric | Pricing bar + pie |
| `products[].features[].adoption` > 0 | Feature Adoption bar + pie |
- Entity colors consistent across charts (deterministic MD5 hash of name)
- Empty data → no chart (values never fabricated)

### 6.4 `app/services/llmping_client.py` — LLMPing Adapter
- **Wire contract**: `POST /chat` `{query, session_id}` → `{answer, provider, model}`
- **`_build_query()`** collapses internal payloads into NL prompts per task:
  - `full_analysis` → massive prompt demanding structured JSON with evidence_urls/quotes
  - `decide_research_need` → asks for JSON `{needs_research, research_plan[], wants_visualizations}`
  - `extract_profile` → strict schema with `confidence` (0-100), `sourceCount`
  - `explain` / `compare` / `answer_question` → NL prompts
- **`_adapt_response()`** parses JSON from `answer` (handles markdown fences via regex)
- **`extract_profile()`** — §5.1 helper, validates extraction schema
- **Lazy resolution**: probes candidates on first call, caches URL, clears on connection error

### 6.5 `app/services/webhunter_client.py` — WebHunter Adapter
- **Wire contract**: `POST /research/sync` `{query, max_results, max_pages, timeout_ms}`
- **`research()`** — runs independent per-topic batches:
  - Bounded concurrency (4), 90s batch timeout, 45s per-request
  - Retries once with changed query on failure
  - `_adapt_response()` dedupes by URL, rejects irrelevant/adult/no-context pages
  - Returns `{results: {topic: {sources[], crawled[]}}, batch_statuses, raw}`
- **`search_company()`** — §5.1 per-company lookup:
  - Metric-aware query templates (profile/market_share/pricing/funding)
  - 2 retries / 1s, 60s HTTP timeout, 130s wall-time budget
  - `_dedupe_sources()` — top 5 by relevance, domain-deduped, entity-mentioning first
- **`_reject_reason()`** filters: invalid_url, adult_content, no_business_context, no_task_match
- **Lazy resolution**: same pattern as LLMPing client

### 6.6 `app/services/discovery.py` — Service Discovery
- **Candidate order** (first healthy wins):
  - LLMPing: `host.docker.internal:8000` → `llmping:8000` → `localhost:8000`
  - WebHunter: `host.docker.internal:8765` → `webhunter:8000` → `localhost:8765`
- **Probe**: HTTP GET, any response = healthy (even 404)
- **User candidates**: `DISCOVERY_CANDIDATES_*` CSV prepended to built-ins
- **`discover_all()`** resolves both in parallel

### 6.7 Schemas (Pydantic v2)

| File | Key Models |
|------|------------|
| `business.py` | `FormInput` (raw form), `BusinessProfile` (validated) |
| `analysis.py` | `ParserInput`, `EntityStatus`, `MissingData`, `ContextUpdate`, `ResultCounts`, `StructuredAction` |
| `domain.py` | `Competitor`, `Product`, `PricingTier`, `MarketGap`, `InsightItem`, `ActionPlanItem`, `Report`, `ChartData`, `Source`, `SWOT`, `EvidenceItem`, `Explanation`, `MetricCard` + enums |
| `output.py` | `AnalysisResult` (data block), `AnswerBlock` (lookup result), `LookupCompetitor`, `LookupProfile`, `ParserOutput` (envelope), `ChatRequest/Response`, `DerivedData`, `UIState`, `EvictedEntity` |
| `research.py` | `ResearchRequest`, `ResearchResponse` |

---

## 7. Complete API Inventory

### 7.1 Primary Endpoint: `POST /api/v1/parser/execute`

**Request:**
```json
{
  "parser_input": {
    "intent": "bootstrap|question|refine|compare|explain|regenerate|follow-up",
    "message": "string (for question/compare/explain/refine)",
    "session_id": "uuid|null",
    "context_update": "object|null (from sessionStorage)",
    "current_analysis": "object|null (last full data payload)",
    "action": "StructuredAction|null {action, entity, section, target?}",
    "form_input": "FormInput|null (for bootstrap/refine/regenerate)",
    "requested_count": "int (1-3, default 3)",
    "entities": "object (parser-extracted)",
    "facts": "object",
    "constraints": "string[]",
    "requested_operations": "string[]",
    "missing_information": "string[]",
    "confidence": "object"
  }
}
```

**Response (`ParserOutput` envelope):**
```json
{
  "intent": "string",
  "status": "success|partial|error",
  "data": "AnalysisResult (full analysis payload)",
  "answer": "AnswerBlock|null (populated for question/compare/explain)",
  "missing_data": "[{field, reason, severity: critical|warning|info}]",
  "context_update": "ContextUpdate|null (compact, for sessionStorage)",
  "evicted_entities": "[{id, name}]",
  "error": "string|null",
  "result_counts": "{requested, retrieved, valid, displayed}",
  "operations_performed": "string[]",
  "entity_statuses": "{competitors: [{id, name, status, missing_fields, source, lookupConfidence}]}",
  "derived_data": "{charts_generated[], calculations_performed[]}",
  "ui_state": "{active_tab, highlighted_entities[], result_counts}"
}
```

### 7.2 Legacy Endpoints

| Endpoint | Method | Request | Response | Status |
|----------|--------|---------|----------|--------|
| `/api/v1/analyze` | POST | `FormInput` | `AnalysisResult` (direct, no envelope) | Legacy, kept for compat |
| `/api/v1/chat` | POST | `ChatRequest {session_id, message, current_analysis, fresh_research}` | `ChatResponse {session_id, answer, mini_charts, metric_cards, sources}` | Legacy |
| `/health` | GET | — | `{status: "ok", service: "orchestrator", version: "2.1.0"}` | Active |
| `/` | GET | — | Root info + resolved upstream URLs | Active |

### 7.3 Intent-Specific Behavior

| Intent | `data` | `answer` | Upstream Calls |
|--------|--------|----------|----------------|
| `bootstrap` | Full `AnalysisResult` | `null` | WebHunter.research + LLMPing.full_analysis + per-competitor lookups |
| `question` | Previous analysis (unchanged) | `AnswerBlock` with competitors/sources | Lookups if unknown companies; else LLMPing.chat only |
| `refine` | Modified analysis | `AnswerBlock` if lookups ran | Lookups for new companies; merge + evict |
| `compare` | Previous analysis | `AnswerBlock` with `competitors[]` + `comparedTo[]` | Lookups for unknown; LLMPing.compare |
| `explain` | Previous analysis | `AnswerBlock` with `question, explanation, evidence[], sources[]` | LLMPing.explain only |
| `regenerate` | Fresh full analysis | `null` | Same as bootstrap |
| `action` | Previous analysis | `AnswerBlock` with specific evidence | WebHunter.search_company only (no LLMPing chat) |

### 7.4 Allowlisted Structured Actions
```python
ActionId = Literal[
    "explain_context", "show_pricing", "show_market_position",
    "show_weaknesses", "show_strengths", "show_sources",
    "compare_competitors", "show_market_share", "show_growth",
    "show_market_gap", "show_supporting_data", "explain_trend",
    "show_price_gaps", "explain_premium_positioning",
    "show_affected_competitors", "explain_opportunity",
    "show_supporting_evidence", "explore_related_products",
    "explore_implications", "show_underlying_data"
]
```

### 7.5 Error Responses

| HTTP | Condition | Body |
|------|-----------|------|
| 200 | Success or partial | `ParserOutput` with `status: "success|partial"` |
| 422 | Validation error | FastAPI default |
| 500 | Unhandled exception | `{"detail": "Internal server error"}` |
| 502 | Upstream error (LLMPing/WebHunter) | `{"detail": "Upstream service error: ..."}` |

---

## 8. Business Logic & Processing Pipelines

### 8.1 Bootstrap Pipeline (Full Analysis)
```
FormInput
  │
  ├─1. _plan_research() → research_types[]
  │
  ├─2. WebHunter.research(business, research_types)
  │      → parallel POST /research/sync per topic
  │      → _adapt_response: dedupe, filter, merge search+crawled
  │      → partial success preserved per topic
  │
  ├─3. LLMPing.chat({task: "full_analysis", context: {business, research}, ...})
  │      → _build_query: massive NL prompt demanding JSON + evidence_urls/quotes
  │      → _adapt_response: parse JSON from answer (fences handled)
  │
  ├─4. _build_analysis_result()
  │      → _has_valid_evidence_urls() — URLs must match WebHunter
  │      → _has_valid_evidence_quotes() — quotes must appear verbatim
  │      → _evidence_supports_text/number() — claim-level validation
  │      → Drops unsupported claims/numbers/quotes
  │
  ├─5. _normalize_result()
  │      → clamp scores 0-100
  │      → canonicalize enums (marketPosition, maturity, etc.)
  │      → redistribute marketShare to 100 (only when ≥2 non-zero)
  │
  ├─6. _derive_charts() — bar+pie from real data
  │
  └─► AnalysisResult (data block)
```

### 8.2 Parser-Driven Execution (`execute()`)
```
ParserInput
  │
  ├─ Route by intent (or structured action)
  │
  ├─ bootstrap → _exec_bootstrap
  │      → run_overview() + per-competitor lookups for missing requested
  │      → enforce 3-company cap
  │      → derive charts, track entity statuses, build context_update
  │
  ├─ question/follow-up → _exec_question
  │      → _resolve_entities() (§5 flow)
  │      → if no lookups: chat() from context
  │      → else: build answer block with looked-up entities
  │
  ├─ refine → _exec_refine
  │      → removal: drop from data + context
  │      → addition: _resolve_entities() + merge + evict
  │
  ├─ compare → _exec_compare
  │      → _resolve_entities() + LLMPing.compare() summary
  │
  ├─ explain → _exec_explain
  │      → LLMPing.explain() → AnswerBlock with explanation/evidence
  │
  ├─ regenerate → _exec_regenerate (fresh bootstrap)
  │
  └─ action → _exec_structured_action
         → Direct WebHunter lookup for specific data (pricing, position, etc.)
         → No LLMPing chat round-trip
```

### 8.3 Entity Resolution (§5 "Ask About Any Company")
```
User message
  │
  ├─1. _extract_company_mentions()
  │      1. Quoted names ("Fragante")
  │      2. Known competitor names from current_analysis
  │      3. Context slugs matched in slugified message
  │      4. Proper-noun runs (capitalized, not stopwords, not short all-caps)
  │
  ├─2. _resolve_reference() — pronouns ("it", "cheaper", "leader")
  │
  ├─3. Classify each: in_context (current_analysis or 24h evicted cache) vs needs_lookup
  │
  ├─4. For needs_lookup (parallel, max 3):
  │      a. WebHunter.search_company(company, industry, metric)
  │         — metric-aware template, 2 retries/1s, 130s budget
  │         — _dedupe_sources: top 5, domain-deduped, entity-first
  │      b. LLMPing.extract_profile(company, industry, top-5 sources)
  │         — strict JSON schema, 2 retries/500ms
  │         — fallback: raw sources only (partial entity)
  │      c. Confidence < 40 or sourceCount < 2 → partial + missing_data
  │
  ├─5. Merge → answer.competitors[] (source: "web", lookupConfidence)
  │
  └─6. _update_active_entities() → context_update (cap 3, evict oldest, 24h cache)
```

### 8.4 Chat Flow (Legacy `/api/v1/chat`)
```
message + session_id
  │
  ├─1. LLMPing.chat({task: "decide_research_need"}) → {needs_research, research_plan[], wants_visualizations}
  ├─2. If needs_research: WebHunter.research(business, research_plan)
  └─3. LLMPing.chat({task: "answer_question", message, current_context, fresh_research, include_visualizations})
        → ChatResponse {session_id, answer, mini_charts, metric_cards, sources}
```

---

## 9. Database & Storage Architecture

**No database.** The orchestrator is completely stateless.

### Storage Mechanisms:
| Mechanism | Purpose | TTL |
|-----------|---------|-----|
| `sessionStorage` (UI) | `context_update` — compact session context | Tab close |
| LLMPing (upstream) | Conversation state keyed by `session_id` | Upstream config |
| In-memory `_evicted_profile_cache` | Evicted competitor profiles for cheap follow-ups | 24 hours |
| In-memory `_resolved_upstreams` | Last resolved upstream URLs (visibility) | Process lifetime |

### Context Update Structure (stored by UI):
```json
{
  "version": 1,
  "business": {"name": "...", "industry": "...", "pricing": "...", "model": "..."},
  "entities": {"competitors": ["slug1", "slug2", "slug3"], "focus": null},
  "result_meta": {"requested_count": 3, "retrieved_count": 2, "filters": []},
  "constraints": {"included": [], "excluded": []},
  "keywords": ["compact", "keyword", "tags"]
}
```

---

## 10. AI/ML & LLM Architecture

### 10.1 Provider Integration
- **LLMPing** — Multi-provider LLM gateway (observed: Google GenAI `gemini-2.5-flash`, Groq `openai/gpt-oss-20b`)
- **Failover**: Automatic at LLMPing level (mistral 429, cerebras 402 observed)
- **Session continuity**: Real server-side — same `session_id` recalls context

### 10.2 Prompt Templates (Internal → Wire)

| Task | Purpose | Key Requirements in Prompt |
|------|---------|---------------------------|
| `full_analysis` | Bootstrap synthesis | JSON only, evidence_urls from provided sources, evidence_quotes verbatim, no invented facts |
| `decide_research_need` | Chat planning | JSON `{needs_research, research_plan[], wants_visualizations}` |
| `extract_profile` | §5.1 company lookup | Strict schema: name, description, pricingTier, marketPosition, marketShare, growthRate, funding, founded, hq, strengths[3], weaknesses[3], confidence(0-100), sourceCount |
| `explain` | Explain intent | JSON `{explanation, evidence[{label,detail}]}` |
| `compare` | Comparison summary | Plain text 2-4 sentences, grounded |
| `answer_question` | Chat follow-up | NL answer with context inline |

### 10.3 Response Handling
- **Always free text** — LLMPing never returns structured JSON directly
- **JSON in markdown fences** — `_parse_json_reply` handles: direct parse → regex `\{.*\}` fallback
- **Evidence verification** — Orchestrator validates every claim against WebHunter sources
- **Structured output error** — If LLMPing returns prose instead of JSON, `_adapt_response` sets `_structured_output_error: true`

### 10.4 Token/Cost Management
- Top 5 sources per entity to LLMPing (token budget)
- Lookup budget: max 3 WebHunter searches per request
- Parallel lookups for multiple entities
- 24h evicted cache avoids re-fetching

---

## 11. External Integrations

### 11.1 WebHunter (Research Service)
| Aspect | Detail |
|--------|--------|
| **Endpoint** | `POST /research/sync` |
| **Request** | `{query, max_results: 8, max_pages: 2, timeout_ms: 45000}` |
| **Response** | `{status, search_results[], crawled_contents[], stats, errors, error}` |
| **Auth** | None required |
| **Failure modes** | Flaky (~17-40% "no search results"), 30-56s latency, poor relevance |
| **Orchestrator handling** | 2 retries, batch status tracking, partial success, never kills analysis |

### 11.2 LLMPing (Reasoning Service)
| Aspect | Detail |
|--------|--------|
| **Endpoint** | `POST /chat` |
| **Request** | `{query, session_id}` |
| **Response** | `{answer, provider, model}` |
| **Auth** | Optional `Authorization: Bearer` via `LLMPING_API_KEY` |
| **Providers** | Google GenAI, Groq, Mistral, Cerebras, NVIDIA (auto-failover) |
| **Latency** | Simple <5s; full_analysis ~10-30s |
| **Orchestrator handling** | Retries on bootstrap (2×/1s), connection error clears cached URL |

### 11.3 Service Discovery
| Service | Candidates (order) |
|---------|-------------------|
| LLMPing | `host.docker.internal:8000` → `llmping:8000` → `localhost:8000` |
| WebHunter | `host.docker.internal:8765` → `webhunter:8000` → `localhost:8765` |
- Explicit env vars (`LLMPING_URL`, `WEBHUNTER_URL`) skip discovery entirely
- `REQUIRE_SERVICE_URLS=true` fails fast if no URL and no candidate answers

---

## 12. Background Processing & Task Management

**No background job system.** All processing is request-synchronous.

### Concurrency Control:
| Operation | Mechanism | Limits |
|-----------|-----------|--------|
| WebHunter research batches | `asyncio.Semaphore` | 4 concurrent |
| Per-company lookups | `asyncio.gather` | 3 per request (budget) |
| LLMPing calls | Sequential per request | 1-2 per intent |
| Batch timeout | `asyncio.wait(timeout=90s)` | Cancels pending |

### Retry Policies:
| Operation | Max Retries | Delay | Fallback |
|-----------|-------------|-------|----------|
| Bootstrap (full analysis) | 2 | 1s | Return partial/error |
| WebHunter research (per topic) | 1 | 0.25s | Empty results + failed status |
| WebHunter search_company | 2 | 1s | Raise `WebHunterError` (orchestrator retries) |
| LLMPing extract_profile | 2 | 500ms | Raw sources only (partial entity) |
| Chat/Explain/Compare | 0 | — | Single attempt |

### Time Budgets:
- **WebHunter research batch**: 90s wall time
- **WebHunter per-request**: 45s (research), 60s (lookup)
- **Lookup operation**: 80s per entity (enforced by `asyncio.timeout`)
- **Lookup wall-time budget**: 130s total for all retries

---

## 13. Security & Reliability

### 13.1 Authentication & Authorization
- **No authentication** on orchestrator endpoints (assumes trusted network/UI)
- **LLMPing API Key**: Optional `LLMPING_API_KEY` sent as `Authorization: Bearer`
- **WebHunter**: No auth

### 13.2 Input Validation
- **Pydantic v2** on all request models (`ParserExecuteRequest`, `FormInput`, `ChatRequest`)
- **Enum canonicalization** with defaults (unknown → default, not reject)
- **Clamping** numeric fields to valid ranges (0-100 for scores)

### 13.3 API Security
- **CORS**: Hardcoded 3 origins (no dynamic configuration)
- **No rate limiting** implemented
- **No request size limits** beyond httpx defaults

### 13.4 Secret Management
- **Environment variables only** (`.env` for local, Render dashboard for prod)
- **No secrets in code** — Dockerfile bakes public URLs only
- **`LLMPING_API_KEY`** optional, not logged

### 13.5 Exception Handling
- **Global handler** → 500 with generic message (logs full error via structlog)
- **Upstream errors** → 502 with service name
- **Parser endpoint** → Returns structured `ParserOutput` with `status: "error"` instead of raising
- **Validation errors** → 422 (FastAPI default)

### 13.6 Logging & Tracing
- **structlog** with JSON output, ISO timestamps
- **Request-scoped binding**: `logger.bind(business=..., session_id=..., intent=...)`
- **Key events logged**: upstream resolution, research batches, LLM calls, retries, validation
- **No distributed tracing** (no trace IDs propagated)

### 13.7 Known Security Issues
| Issue | Severity | Status |
|-------|----------|--------|
| No authentication on endpoints | Medium | By design (internal mesh) |
| No rate limiting | Medium | Not implemented |
| CORS hardcoded (no env override at runtime) | Low | Configurable via `ALLOWED_ORIGINS` env but not used in main.py |
| No input sanitization beyond Pydantic | Low | Pydantic handles type safety |

### 13.8 Reliability Features
- **Failure isolation**: One entity failure never breaks whole response
- **Partial results**: `status: "partial"` preserves successful data
- **No hallucinated filler**: Missing data → `missing_data` with honest reason
- **Evidence grounding**: Claims without WebHunter-backed evidence dropped
- **Connection error recovery**: Cached URL cleared, next call re-discovers

---

## 14. Configuration & Infrastructure

### 14.1 Environment Variables
| Variable | Default | Purpose |
|----------|---------|---------|
| `LLMPING_URL` | `""` | Explicit LLMPing base URL |
| `WEBHUNTER_URL` | `""` | Explicit WebHunter base URL |
| `LLMPING_TIMEOUT` | `60` | httpx timeout for LLMPing |
| `WEBHUNTER_TIMEOUT` | `75` | httpx client default for WebHunter |
| `LLMPING_API_KEY` | `None` | Bearer token for LLMPing |
| `REQUIRE_SERVICE_URLS` | `false` | Fail fast if URLs missing |
| `DISCOVERY_CANDIDATES_LLMPING` | `""` | Extra CSV candidates |
| `DISCOVERY_CANDIDATES_WEBHUNTER` | `""` | Extra CSV candidates |
| `SERVICE_HOST` | `0.0.0.0` | Bind address |
| `SERVICE_PORT` | `8001` | Port |
| `LOG_LEVEL` | `INFO` | Log level |
| `ALLOWED_ORIGINS` | `3 origins` | CORS override (not used in main.py) |

### 14.2 Docker Configuration
**Dockerfile:**
- Base: `python:3.11-slim`
- **Bakes production URLs**: `LLMPING_URL=https://llmping.onrender.com`, `WEBHUNTER_URL=https://webhunter-1v83.onrender.com`
- Installs from `requirements.txt`
- Exposes 8001
- Healthcheck: `curl /health`
- CMD: `uvicorn app.main:app --host 0.0.0.0 --port 8001`

**Docker Compose Topology (DOCKER.md):**
| Container | Host Port | Container Port | Purpose |
|-----------|-----------|----------------|---------|
| `llmping` | 8000 | 8000 | LLM analysis |
| `webhunter` | 8765 | 8000 | Web search |
| `competitorengine` | 8001 | 8001 | Orchestrator |

### 14.3 Production (Render)
- Docker image built with baked upstream URLs
- Render service env vars override Dockerfile `ENV` if needed
- No separate config needed — explicit URLs skip discovery

### 14.4 Config File (`config.json`)
```json
{
  "service": {"host": "0.0.0.0", "port": 8001, "log_level": "INFO"},
  "cors": {"allowed_origins": ["https://nayaksomkar.github.io", "http://localhost:5173", "http://localhost:3000"]}
}
```
- Used by `Settings.get_service_config()` for uvicorn host/port/log_level
- CORS origins in `config.json` are **not used** — main.py has hardcoded list

---

## 15. Implementation Status

| Component | Status | Evidence |
|-----------|--------|----------|
| **FastAPI app shell** | ✅ Fully implemented | `main.py` complete with lifespan, CORS, health, routers |
| **Configuration** | ✅ Fully implemented | `config.py` with all env vars, fail-fast opt-in |
| **Service discovery** | ✅ Fully implemented | `discovery.py` probes candidates, caches, clears on error |
| **LLMPing client** | ✅ Fully implemented | All tasks (full_analysis, decide, extract, explain, compare, answer) |
| **WebHunter client** | ✅ Fully implemented | Research batches + per-company lookup, filtering, retries |
| **Orchestrator core** | ✅ Fully implemented | 7 intents + structured actions, entity resolution, validation |
| **Bootstrap pipeline** | ✅ Fully implemented | Research → LLM → validate → normalize → charts |
| **Parser-driven flow** | ✅ Fully implemented | All intent handlers, structured actions, context management |
| **Entity resolution (§5)** | ✅ Fully implemented | Extraction, classification, lookup, merge, eviction, 24h cache |
| **Evidence verification** | ✅ Fully implemented | URL matching, verbatim quote checking, claim-level validation |
| **Chart derivation** | ✅ Fully implemented | 4 chart types × bar+pie from real data |
| **Context management** | ✅ Fully implemented | 3-cap, eviction, focus, keywords, 24h cache |
| **Legacy endpoints** | ✅ Implemented (compat) | `/api/v1/analyze`, `/api/v1/chat` |
| **Schemas (Pydantic v2)** | ✅ Fully implemented | All request/response contracts |
| **Testing** | ✅ Comprehensive | 7 test files, 3000+ lines, contract + integration + unit |
| **Docker** | ✅ Production-ready | Multi-stage not used but functional, healthcheck |
| **Documentation** | ⚠️ Partially aligned | 6 markdown files; some conflicts with code (see §17) |

---

## 16. Performance & Scalability

### 16.1 Synchronous vs Asynchronous
- **Fully async** — `async def` throughout, `httpx.AsyncClient`, `asyncio.gather` for parallelism
- **No blocking calls** in request path

### 16.2 Database Query Efficiency
- **N/A** — No database

### 16.3 Memory Usage Risks
- **Low** — Stateless, only in-memory caches:
  - `_evicted_profile_cache`: max ~3 entries × 24h TTL
  - `_resolved_upstreams`: 2 entries
  - httpx connection pools (2 clients)

### 16.4 CPU/GPU-Intensive Operations
- **None** in orchestrator — all heavy work delegated to upstreams

### 16.5 API Response Bottlenecks
| Bottleneck | Typical Latency | Mitigation |
|------------|-----------------|------------|
| WebHunter research | 30-56s (success) | 45s timeout, 90s batch budget, parallel topics |
| WebHunter lookup | 27-50s | 60s timeout, 130s wall budget, 2 retries |
| LLMPing full_analysis | 10-30s | 60s timeout, 2 retries on bootstrap |
| LLMPing extract_profile | <5s | 2 retries/500ms |

### 16.6 Concurrent Request Handling
- **Uvicorn workers** handle concurrency (configured externally)
- **Per-request**: New `Orchestrator()` instance (stateless), new client connections or pooled
- **httpx connection pooling** per client instance

### 16.7 Caching Opportunities
- **Implemented**: 24h evicted profile cache, resolved upstream URL cache
- **LLMPing session_id** provides conversation caching upstream
- **WebHunter**: No client-side caching (upstream may cache)

### 16.8 Horizontal Scalability
- **Stateless** — can run multiple replicas behind load balancer
- **No shared state** — all context in `sessionStorage` (UI) or LLMPing
- **Discovery** works per-replica (probes local candidates)

### 16.9 Resource Management
- **httpx clients** created lazily, closed in lifespan
- **Connection pools** default limits (configurable via httpx)
- **No resource leaks** observed in tests

---

## 17. Known Issues & Technical Debt

### 17.1 Documentation vs Code Conflicts (from FORbacked.md analysis)

| Conflict | Code Reality | Docs State |
|----------|--------------|------------|
| **C1: API endpoint** | `/api/v1/parser/execute` primary | README documents legacy `/api/v1/analyze` |
| **C2: Chart schema** | `ChartData` with `kind` + `series[].points` | README shows legacy `chart_type` + `labels` + `datasets` |
| **C3: Report shape** | `AnalysisResult.report` (string) + `reports[]` (array) | Three conflicting shapes across docs |
| **C4: pricingTier enum** | Code accepts both "Mid-range" and "Mid" | PARSER.md says "Mid", ORCHESTRATOR.md says "Mid-range" |
| **C5: Required fields** | Only `business_name`, `idea`, `industry` required | PARSER.md marks `targetCustomers` as required |
| **C7: charts container** | `AnalysisResult.charts` is `list[ChartData]` | PARSER.md shows named object with 8 slots |

### 17.2 Code-Level Technical Debt
| Issue | Location | Impact |
|-------|----------|--------|
| CORS hardcoded in `main.py` | `main.py:80-84` | `ALLOWED_ORIGINS` env var read but not used |
| `config.json` CORS unused | `main.py` vs `config.json` | Duplicate config source |
| Massive `_build_analysis_result` | `orchestrator.py:2976-3454` | 478 lines, hard to maintain |
| Duplicate enum sets | `domain.py` + `orchestrator.py` | `MARKET_POSITIONS` defined twice |
| No rate limiting | — | DoS risk if exposed publicly |
| No request timeout at FastAPI level | — | Relies on httpx timeouts only |
| `_evicted_profile_cache` global | `orchestrator.py:119-124` | Not process-safe for multi-worker (but stateless per worker) |

### 17.3 Upstream Dependency Risks
| Risk | Service | Evidence |
|------|---------|----------|
| Flaky search (17-40% failure) | WebHunter | SERVICES.md §2.4.1 |
| Poor relevance (dictionary pages for brands) | WebHunter | SERVICES.md §2.4.2 |
| Variable latency (8s-56s) | WebHunter | SERVICES.md §2.4.4 |
| Provider availability varies | LLMPing | SERVICES.md §2.4.4, 2.4.7 |
| No structured output mode | LLMPing | SERVICES.md §1.4.2 |

### 17.4 Test Coverage Gaps
- No integration tests against live upstreams (only mocked)
- No load/performance tests
- No chaos engineering (network partitions, upstream crashes)

---

## 18. Missing or Incomplete Components

| Component | Status | Notes |
|-----------|--------|-------|
| **Authentication/Authorization** | Not implemented | Assumes trusted internal network |
| **Rate limiting** | Not implemented | No middleware |
| **Request/Response compression** | Not implemented | No gzip/brotli middleware |
| **Metrics/Monitoring endpoints** | `/health` only | No Prometheus `/metrics`, no `/ready` |
| **Distributed tracing** | Not implemented | No trace IDs, no OpenTelemetry |
| **API versioning strategy** | Implicit v1 in path | No deprecation policy documented |
| **Webhook/callback support** | Not implemented | Pure request-response |
| **Batch/async API** | Not implemented | All endpoints synchronous |
| **Multi-tenancy** | Not implemented | Single-tenant design |

---

## 19. Overall Technical Assessment

### Strengths
1. **Clean architecture** — Pure orchestration, strict separation of concerns, adapter pattern at boundaries
2. **Fault tolerance** — Per-entity retries, partial results, failure isolation, no fabricated data
3. **Evidence grounding** — Every LLM claim validated against WebHunter sources with verbatim quotes
4. **Stateless design** — Horizontal scalability, no database, context in UI sessionStorage
5. **Comprehensive testing** — 3000+ lines of tests covering contracts, edge cases, failure modes
6. **Production-ready Docker** — Baked URLs, healthcheck, proper env var handling
7. **Lazy service discovery** — Boots without URLs, resolves on demand, caches results
8. **Rich observability** — Structured JSON logging with request-scoped context

### Weaknesses
1. **Documentation drift** — 6 markdown files with conflicts (C1-C7) vs actual implementation
2. **No authentication/rate limiting** — Not suitable for public exposure without gateway
3. **Upstream fragility** — WebHunter flakiness and poor relevance are load-bearing risks
4. **Monolithic orchestrator** — 2,900+ lines in single file; `_build_analysis_result` is 478 lines
5. **No monitoring** — Only `/health`, no metrics, no distributed tracing
6. **CORS config duplication** — Hardcoded in main.py, also in config.json and env var (unused)
7. **Global in-memory cache** — `_evicted_profile_cache` not shared across workers (acceptable for stateless)

### Risk Assessment
| Risk | Likelihood | Impact | Mitigation |
|------|------------|--------|------------|
| WebHunter relevance degrades further | High | High | Confidence gating (confidence<40 → partial) already mitigates |
| LLMPing provider outage | Medium | High | Multi-provider failover at LLMPing level |
| Documentation causes integration bugs | High | Medium | This report + aligned docs |
| Orchestrator becomes unmaintainable | Medium | Medium | Could split into sub-modules |
| No rate limiting → DoS | Low (internal) | High | Deploy behind API gateway |

### Recommendation Priority
1. **Align all markdown docs with code** (this report provides the truth)
2. **Add rate limiting + auth** if ever exposed beyond internal mesh
3. **Split `orchestrator.py`** into `bootstrap.py`, `lookup.py`, `validation.py`, `charts.py`
4. **Add `/metrics` endpoint** (Prometheus) and structured trace IDs
5. **Consolidate CORS config** to single source (config.json → Settings → main.py)
6. **Consider async WebHunter polling** for >90s research tasks

---

## 20. End-to-End Execution Workflows

### 20.1 Bootstrap (First Analysis)
```
UI → POST /api/v1/parser/execute {intent: "bootstrap", form_input: {...}, requested_count: 3}
  → Orchestrator._exec_bootstrap()
    → run_overview()
      → _plan_research() → 6 topics
      → WebHunter.research() [parallel 4, 90s budget]
      → LLMPing.chat(task=full_analysis) [60s timeout]
      → _build_analysis_result() [evidence validation]
      → _normalize_result() [clamps, enums, marketShare redistribution]
      → _derive_charts() [bar+pie from real data]
      → _enforce_company_limit(3)
      → _track_entity_statuses()
      → _build_context_update() [cap 3, keywords]
    → + per-competitor lookups for any requested not returned by LLM
    → ParserOutput envelope with data, context_update, result_counts, entity_statuses
  → UI renders data.* tabs, stores context_update in sessionStorage
```

### 20.2 Question ("Tell me about Fragante")
```
UI → POST /api/v1/parser/execute {intent: "question", message: "tell me about Fragante", context_update: {...}}
  → Orchestrator._exec_question()
    → _resolve_entities()
      → _extract_company_mentions() → ["Fragante"]
      → Classify: not in context → needs_lookup
      → WebHunter.search_company("Fragante", "Fragrance", "profile") [2 retries, 130s budget]
      → LLMPing.extract_profile("Fragante", "Fragrance", top-5 sources) [2 retries/500ms]
      → Confidence 78, sourceCount 5 → complete
      → _update_active_entities() → context_update with "fragante" added (evicts oldest if 4th)
    → Build AnswerBlock with Fragante profile + sources
    → ParserOutput with answer populated, data=previous analysis
  → UI renders answer.competitors[] as lookup cards, updates sessionStorage
```

### 20.3 Compare ("Compare A and B")
```
UI → POST /api/v1/parser/execute {intent: "compare", message: "compare A and B", context_update: {...}}
  → Orchestrator._exec_compare()
    → _resolve_entities() → resolves both (lookups if needed)
    → LLMPing.compare(entities) → summary text
    → AnswerBlock with competitors[0]=A, comparedTo[0]=B
    → ParserOutput with answer populated
  → UI renders comparison table from answer.competitors + answer.comparedTo
```

### 20.4 Structured Action ("Show pricing for X")
```
UI → POST /api/v1/parser/execute {intent: "question", action: {action: "show_pricing", entity: "X", section: "competitor"}, current_analysis: {...}}
  → Orchestrator._exec_structured_action()
    → Verify X in current_analysis (no fresh search)
    → WebHunter.search_company("X", industry, "pricing") [if not in context]
    → Build evidence from returned profile (pricingTier, priceMonthly)
    → AnswerBlock with evidence[] + sources[]
    → NO LLMPing chat call
  → UI renders pricing evidence card
```

---

*End of Report*