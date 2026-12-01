# CompetitorEngine

CompetitorEngine is a **context-driven competitive-analysis orchestrator**. It understands a business request, plans bounded research, fetches web pages through provider APIs, extracts and verifies structured evidence, produces tables/graphs plus explanations, and reuses the collected context across follow-up questions.

The orchestrator itself does not run a browser and does not scrape pages directly. It talks to two upstreams over HTTP:

| Service | Role | Endpoint used |
|---------|------|---------------|
| **CompetitorEngine** (this repo) | Planning, orchestration, validation, extraction, context reuse | — |
| **Internal research module** (`app/services/research.py`) | Jina Search + Reader, Firecrawl search fallback, Crawl4AI scrape fallback | Provider HTTP APIs |
| **LLMPing** | LLM reasoning, extraction, verification, graph planning, explanations | `POST /chat` |

```
UI ──► Orchestrator (port 8001) ──► Internal research module ──► Jina / Firecrawl / Crawl4AI
                    │
                    └──► LLMPing (reasoning + extraction)
```

The orchestrator is **stateless**: conversation state lives in LLMPing (`session_id`) and the UI stores a compact `context_update` in `sessionStorage` and echoes it back on follow-ups. Verified research is additionally carried in `metadata.research`, so follow-ups can explain or chart existing evidence without repeating the whole search.

---

## Preview

![Competitor Overview](https://raw.githubusercontent.com/NayakSomkar/CompetitorEngine/master/Competitor_01.png)
![Competitor Analysis](https://raw.githubusercontent.com/NayakSomkar/CompetitorEngine/master/Competitor_02.png)
![Competitor Details](https://raw.githubusercontent.com/NayakSomkar/CompetitorEngine/master/Competitor_03.png)
![Competitor Comparison](https://raw.githubusercontent.com/NayakSomkar/CompetitorEngine/master/Competitor_04.png)
![Competitor Insights](https://raw.githubusercontent.com/NayakSomkar/CompetitorEngine/master/Competitor_05.png)

---

## How It Works

1. The UI sends a request (form data or a natural-language intent).
2. The **planner** reads the business context, the session context and any research already collected, then produces at most **3 measurable research questions**. It returns `research_needed: false` when existing evidence already answers the request.
3. The **collector** runs at most **2 search results per question**, deduplicates URLs, and selects at most **3 unique pages** (one per domain where possible).
4. **Jina Search** is the primary search provider; **Firecrawl** is used only when Jina returns too few usable results. **Jina Reader** is the primary scraper; **Crawl4AI** is used only when Reader fails. There is no Playwright/Selenium/Chromium dependency.
5. The **verifier** extracts numerical claims and checks each quoted excerpt against the scraped page text and its cited URL. Claims that cannot be grounded are dropped.
6. The **graph generator** turns verified claims into validated chart datasets. Missing values stay missing; incompatible units are never combined; a chart is not produced when evidence is insufficient.
7. The synthesis/explanation stage uses a compact verified brief — not full page bodies — and is instructed to label inference, estimates and recommendations separately from verified facts.
8. The orchestrator merges verified graph output into `data.charts`, derives comparison tables from verified claims when none were returned, and returns research provenance in `metadata.research`.

If a named company is not already in the session context, the orchestrator searches the internal research module for it, asks LLMPing to extract a strict profile, and returns it in an `answer` block — all without the UI needing to know where the data came from.

**The orchestrator never fabricates data.** Missing fields are reported in `missing_data`; failed entities are isolated so one failure never breaks the whole response (`status: "partial"`).

### Research status fields

Every research response exposes `metadata.research` with:

- `status` — `completed`, `partial`, `failed` or `skipped`
- `stages` — `planning`, `search`, `scraping`, `verification`, `graph_generation`
- `questions` / `search_queries` — the bounded plan that was executed
- `numerical_claims` — verified claims with entity, metric, value, unit, currency, period, geography, source, excerpt, publication date, claim type (`reported` / `estimate` / `forecast` / `calculated` / `qualitative`), confidence and verification status
- `graphs` — validated datasets (no chart data when evidence is insufficient)
- `evidence` — compact source excerpts and metric names (never full pages)
- `provider_failures`, `limits`, `partial`, `elapsed_ms`

---

## Architecture

| Layer | Path | Responsibility |
|-------|------|----------------|
| API | `app/main.py`, `app/routers/` | FastAPI app, CORS, health, three routers |
| Orchestrator | `app/orchestrator.py` | Intent routing, research planning, entity resolution, validation, normalization, chart derivation, context reuse |
| Research | `app/services/research.py` | Providers, bounded pipeline, planner/verifier/graph LLM stages |
| Schemas | `app/schemas/` | Pydantic v2 request/response contracts |
| Service clients | `app/services/` | LLMPing adapter + research module/compatibility shim (the only seams to upstreams) |
| Discovery | `app/services/discovery.py` | Auto-discovers the LLMPing container when its URL is unset |

See **[ARCHITECTURE.md](ARCHITECTURE.md)** for the full component/data-flow walkthrough.

---

## API Contract

### `GET /health`
```json
{ "status": "ok", "service": "orchestrator", "version": "2.1.0" }
```

### `POST /api/v1/parser/execute` (primary endpoint)
Request:
```json
{
  "parser_input": {
    "intent": "bootstrap",
    "message": "tell me about Fragante",
    "session_id": "uuid",
    "context_update": { "/* last response's context_update */": null },
    "current_analysis": { "/* last full data payload */": null },
    "form_input": { "business_name": "MyCo", "idea": "AI analytics", "industry": "SaaS" },
    "requested_count": 3
  }
}
```
`intent` is one of `bootstrap`, `question`, `follow-up`, `refine`, `compare`, `explain`, `regenerate`; or send an allowlisted `action` object (`{action, entity, section, target?}`) for structured dashboard actions.

Response:
```json
{
  "intent": "bootstrap",
  "status": "success | partial | error",
  "data": {
    "competitors": [ /* ... */ ],
    "swot": {},
    "charts": [],
    "comparisons": [],
    "sources": [],
    "metadata": { "research": { "questions": [], "numerical_claims": [], "graphs": [] } }
  },
  "answer": null,
  "missing_data": [{ "field": "competitors[X]", "reason": "...", "severity": "warning" }],
  "context_update": { "/* compact, store in sessionStorage */": null },
  "evicted_entities": [],
  "result_counts": { "requested": 3, "retrieved": 3, "valid": 3, "displayed": 3 },
  "entity_statuses": { "competitors": [{ "id": "x", "name": "X", "status": "complete", "missing_fields": [], "source": "web", "lookupConfidence": 78 }] }
}
```

- `bootstrap`/`refine`/`regenerate` render from `data.*`; `question`/`compare`/`explain` render from `answer.*`.
- `lookupConfidence < 60` → render a subtle confidence badge for web-sourced entities.
- `missing_data` with `severity: "warning"` → show warning notifications.
- Research provenance is additive: read `data.metadata.research` (bootstrap) or `answer.research` (question/compare/explain). The `context_update.research` field carries the same compact summary back to the orchestrator for follow-ups.

### `POST /api/v1/analyze` (legacy overview)
Submit a `FormInput` (`business_name`, `idea`, `industry` required) and get back the full `data` payload directly (no envelope).

### `POST /api/v1/chat` (legacy chat)
`{session_id, message, current_analysis, fresh_research}` → `{session_id, answer, mini_charts, metric_cards, sources, research, research_context}`. The orchestrator asks LLMPing whether fresh research is needed and calls the internal research module only if so. `research_context` accumulates prior + fresh evidence for the next turn.

Full field-by-field contracts: **[ORCHESTRATOR.md](ORCHESTRATOR.md)** (API), **[PARSER.md](PARSER.md)** (UI data inventory), **[FORbacked.md](FORbacked.md)** (backend→UI mapping).

---

## Configuration

All configuration comes from environment variables (`.env` / `.env.example`). LLMPing's URL is optional: when unset, the orchestrator auto-discovers the sibling container at runtime. Research providers are called directly through `httpx`.

| Variable | Default | Purpose |
|----------|---------|---------|
| `LLMPING_URL` | `""` | Explicit LLMPing base URL; when set, discovery is skipped entirely |
| `LLMPING_TIMEOUT` | `60` | httpx timeout for LLMPing |
| `LLMPING_API_KEY` | — | Sent as `Authorization: Bearer ...` |
| `JINA_API_KEY` | — | Jina Search + Reader (primary research provider) |
| `FIRECRAWL_API_KEY` | — | Firecrawl search (used only when Jina is insufficient) |
| `CRAWL4AI_API_KEY` | — | Crawl4AI scrape fallback (used only when Reader fails) |
| `RESEARCH_MAX_QUESTIONS` | `3` | Hard-capped at 3 |
| `RESEARCH_RESULTS_PER_QUESTION` | `2` | Hard-capped at 2 |
| `RESEARCH_MAX_PAGES` | `3` | Hard-capped at 3 |
| `RESEARCH_MAX_RETRIES` | `1` | Hard-capped at 1 |
| `RESEARCH_SEARCH_TIMEOUT` | `20.0` | Seconds per search request |
| `RESEARCH_SCRAPE_TIMEOUT` | `30.0` | Seconds per page scrape |
| `REQUIRE_SERVICE_URLS` | `false` | `true` = refuse to start without an LLMPing URL (fail fast) |
| `DISCOVERY_CANDIDATES_LLMPING` | — | Extra CSV candidates probed before the built-ins |
| `SERVICE_HOST` / `SERVICE_PORT` | `0.0.0.0` / `8001` | Bind address / port |
| `ALLOWED_ORIGINS` | localhost + GitHub Pages | CORS origins, comma-separated |

Research budgets are enforced in code after clamping the configured values, so a misconfigured environment cannot exceed the hard caps.

Discovery order (when `LLMPING_URL` is unset): explicit URL → `host.docker.internal` → Docker DNS service name → `localhost`.

---

## Run Locally

```bash
uv venv && source .venv/bin/activate
uv pip install -r requirements.txt
uvicorn app.main:app --reload --port 8001
```

## Run with Docker

```bash
docker build -t competitorengine:latest .
docker run -d -p 8001:8001 --env-file .env competitorengine:latest
```

See **[DOCKER.md](DOCKER.md)** for the two-container topology (llmping:8000, competitorengine:8001) and production (Render) wiring.

## Testing

```bash
pytest tests/ -v
```

---

## Documentation Map

| Doc | Covers |
|-----|--------|
| **[ARCHITECTURE.md](ARCHITECTURE.md)** | System overview, components, data flows, design principles |
| **[ORCHESTRATOR.md](ORCHESTRATOR.md)** | API contract, intent routing, "Ask About Any Company" flow, fault tolerance |
| **[PARSER.md](PARSER.md)** | UI data inventory — every field, validation rule, display location |
| **[SERVICES.md](SERVICES.md)** | Live wire contracts for LLMPing and the research providers |
| **[DOCKER.md](DOCKER.md)** | Container topology, port mappings, env vars, deployment |
| **[FORbacked.md](FORbacked.md)** | Backend → UI value contract (field → component mapping) |
