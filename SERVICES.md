# Backend Services — Wire Contracts

This document records how the orchestrator talks to its upstreams and what
those upstreams return. It covers:

- **LLMPing** — the LLM reasoning/extraction service (captured from live requests).
- **Internal research module** — Jina, Firecrawl and Crawl4AI provider contracts,
  plus the local planner/verifier/graph stages. These are in-process adapters,
  not a separate deployed service.

All LLMPing examples below are actual responses captured on 2026-10-08.
Provider response shapes are normalized defensively because free-tier APIs
change frequently.

---

## 1. LLMPing

### 1.1 Endpoints (from live `openapi.json`)

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/chat` | Primary endpoint. Send a query, get an answer. |
| `GET` | `/health` | Health + configured providers |
| `GET` | `/` | Root info |
| `GET` | `/ping` | Multi-provider probe (query params) |
| `POST` | `/ping` | Multi-provider probe (JSON body) |

### 1.2 What we send

**`POST /chat`** — the only endpoint the orchestrator uses.

```text
POST https://llmping.onrender.com/chat
Content-Type: application/json

{
    "query": "<string, required — the full natural-language prompt>",
    "session_id": "<string | null, optional — server-side conversation key>"
}
```

- Required: `query` (string)
- Optional: `session_id` (string | null)
- No auth header required (the client can send `Authorization: Bearer` if `LLMPING_API_KEY` is set, but the live service accepts requests without it)
- No `provider`/`model` field exists on the request — provider selection is internal failover

**Real request the orchestrator sends** (collapsed from its internal task
payload by `llmping_client._build_query`):

```json
{
  "query": "Perform a full competitive analysis of TestCo (SaaS). Cover executive summary, market size and growth, positioning, a SWOT, key competitors with pricing and market position, market gaps, opportunities, risks, recommendations and an action plan. Include competitor profiling for: CompA, CompB.",
  "session_id": "doc-test-full"
}
```

### 1.3 What we get back

**Success** (`200`):

```json
{
  "answer": "The capital of France is Paris.",
  "provider": "google_genai",
  "model": "gemini-2.5-flash"
}
```

- `answer` (string, required) — the model's reply. **Free text.** For
  prose prompts it is a markdown report; for JSON-requesting prompts it is
  JSON wrapped in markdown fences (see 1.4).
- `provider` (string, required) — which provider actually served the request.
  Observed values: `google_genai` (`gemini-2.5-flash`), `groq`
  (`openai/gpt-oss-20b`). The service failovers automatically.
- `model` (string, required)

**Validation error** (`422`, missing `query`):

```json
{"detail": [{"type": "missing", "loc": ["body", "query"], "msg": "Field required", "input": {}}]}
```

**`GET /health`**:

```json
{"status": "healthy", "configured_providers": ["google_genai", "mistral", "groq", "cerebras", "nvidia"]}
```

**`GET /`**: `{"service": "LLMPing", "status": "running"}`

### 1.4 Observed behaviors (live-verified)

1. **`answer` is always free text.** There is no structured-output mode.
2. **JSON requests come back markdown-fenced.** When the prompt says
   "Reply with JSON only", the answer is:
   `` ```json\n{...}\n``` `` — a bare `json.loads()` on the answer **fails**.
   `_parse_json_reply` handles this: direct parse first, then a balanced
   `{...}` fallback.
3. **`session_id` gives real server-side conversation continuity.** Verified:
   turn 1 "My company is called TestCo..." → turn 2 (same `session_id`)
   "What is my company called?" correctly recalled **TestCo**. The UI must
   persist and send `session_id` for follow-up flows to benefit.
4. **Provider failover is automatic** — `/chat` returned `google_genai` and
   `groq` on different calls. `/ping` showed `mistral` rate-limited (429)
   and `cerebras` billing-blocked (402) at test time.
5. Latency: simple replies < 5s; a full-analysis prompt ~10-30s.

### 1.5 LLMPing tasks used by the research pipeline

| Task | Stage | Output |
|---|---|---|
| `research_plan` | Planner | `{research_needed, reason, questions[]}` (≤3 questions) |
| `verify_numerical_evidence` | Verifier | `{claims[]}` — each claim locally checked against the page and URL |
| `generate_graph_data` | Graph generator | `{graphs[]}` — strict schema, verified claims only |
| `full_analysis` | Synthesis | Structured analysis + prose report |
| `answer_question` | Chat | Answer, optional charts/metric cards |
| `decide_research_need` | Chat | `{needs_research, research_plan, wants_visualizations}` |
| `extract_profile` | Entity lookup | Strict competitor profile with `confidence` + `sourceCount` |

The synthesis and chat tasks receive a **compact verified brief** (`verified_evidence` /
`research_context`) containing claims, graph summaries and short excerpts — never
full scraped pages.

---

## 2. Internal research providers

The research module lives in `app/services/research.py`. It makes outbound
HTTPS requests with `httpx` and enforces the following hard caps **after**
clamping configuration:

| Cap | Value |
|---|---|
| Questions per request | 3 |
| Results per question | 2 |
| Pages scraped | 3 |
| Retries | 1 |
| Response size | 4 MB |
| Stored Markdown per page | 60k chars |
| Markdown sent to an LLM per source | 8k chars |

### 2.1 Jina Search (primary search)

```text
GET https://s.jina.ai/?q=<query>&num=<1-2>
Authorization: Bearer $JINA_API_KEY
X-Respond-With: no-content
```

- A `POST` is attempted only after a transient `5xx`/transport failure; auth and
  rate-limit failures are not retried.
- Results are read from `data[]` / `results[]` / `items[]` envelopes.
- Each result becomes `{url, title, snippet, published_time, provider}`.

**Jina Reader (primary scrape)**

```text
GET https://r.jina.ai/<url>
Authorization: Bearer $JINA_API_KEY
X-Respond-With: markdown
X-Max-Tokens: 8000
X-Timeout: <research_scrape_timeout>
X-Retain-Images: none
X-Retain-Links: text
```

Reader returns Markdown plus title/date metadata. A target `HTTP >= 400`, empty
content, or non-Markdown body is a failure and triggers the Crawl4AI fallback.

### 2.2 Firecrawl Search (fallback search)

Used **only** when Jina returns fewer usable results than the per-question
limit.

```text
POST https://api.firecrawl.dev/v2/search
Authorization: Bearer $FIRECRAWL_API_KEY

{
  "query": "<query>",
  "limit": 2,
  "sources": ["web"],
  "safe": true,
  "ignoreInvalidURLs": true,
  "timeout": 20000
}
```

Search never requests scraping (`scrapeOptions`) by default, so it cannot
bypass the three-page scrape budget. Results are read from `data.web[]` or
`data[]`.

### 2.3 Crawl4AI scrape (fallback extraction)

Used **only** when Jina Reader fails for a selected page.

```text
POST https://api.crawl4ai.com/tools/scrape
Authorization: Bearer $CRAWL4AI_API_KEY

{
  "url": "<url>",
  "format": "md",
  "timeout": <5-120 seconds>
}
```

Markdown is read from `data.markdown` / `data.content` / `data.text`. If
`data.ok` is false, the page is marked failed and reported in
`metadata.research.provider_failures`.

### 2.4 Search and scrape rules

- Queries are capped at 500 chars and deduplicated (case-insensitive).
- Result URLs are normalized, junk domains are rejected, and duplicates are
  removed before selection.
- Page selection prefers credible sources (filings/government/research/news)
  and one page per domain.
- Bodies are deduplicated by content hash; a duplicate is marked
  `duplicate`, never counted twice.
- Boilerplate (cookie banners, newsletter prompts, nav text, image-only
  lines) is stripped before usefulness checks.
- A page with no meaningful content is treated as failed, not as evidence.

### 2.5 Verifier and graph stages

**Verifier** (`verify_numerical_evidence`): extracts claims with `metric_name`,
`value`, `unit`, `currency`, `entity`, `reporting_period`, `geography`,
`source_url`, `source_title`, `source_excerpt`, `publication_date`,
`claim_type` and `confidence`. Local validation then requires:

1. The source URL was actually scraped.
2. The excerpt appears verbatim (normalized whitespace) in that page.
3. The numeric value is supported by the cited text.

Claims failing any check are dropped. `verification_status` is set to
`verified` only after all checks pass; `claim_type` distinguishes `reported`,
`estimate`, `forecast`, `calculated` and `qualitative` values.

**Graph generator** (`generate_graph_data`): receives only verified claims and
must return `{title, graph_type, x_label, y_label, units, series[], source_refs,
interpretation, completeness}`. Validation rejects:

- unknown entities or reporting periods not present in the claims,
- incompatible units on one axis,
- pie slices that are negative or do not sum to ~100,
- series with fewer than two usable points.

Missing values are preserved as `value: null`; they are never zero-filled.
`completeness` is downgraded to `partial` when points are dropped. If no graph
can be validated, `graphs` is empty and `graph_generation_status` becomes
`insufficient_evidence` (claims exist) or `no_numerical_evidence` (no claims).

---

## 3. How the orchestrator consumes the research module

### 3.1 Research seam (`app/services/research.py`)

| Orchestrator need | Method | Behavior |
|---|---|---|
| Bootstrap research | `research(business, research_types, existing_context=..., prior_research=..., allow_no_research=...)` | Runs plan → search → scrape → verify → graph. Returns the WebHunter-compatible `{results, raw, batch_statuses, _research_metadata}` shape. A failed topic/provider is recorded, not raised. |
| Chat research | same, with `allow_no_research=True` | The planner may return `research_needed=false`, producing `status: "skipped"` instead of repeating prior work. |
| Per-company lookup (§5.1) | `search_company(company, industry, metric)` | **Search only** (no scraping), Jina-first. Returns up to 5 `{url, title, snippet}` records. Raises `ResearchError` when search fails so the orchestrator's per-entity retry applies. |

`_research_metadata` is stripped before the payload reaches LLMPing and is
exposed to clients through `Metadata.research`, `AnswerBlock.research`,
`context_update.research` and `ChatResponse.research`.

### 3.2 LLMPing seam (`app/services/llmping_client.py`)

| Orchestrator need | Client method | Wire request | Response transformation |
|---|---|---|---|
| Full analysis | `chat({task: "full_analysis", ...})` | `POST /chat` `{query: <NL analysis prompt>, session_id}` | `_adapt_response` copies `answer` → `business_summary`, `executive_summary`, `report` |
| Research-need decision | `chat({task: "decide_research_need", ...})` | `POST /chat` `{query: <NL prompt requesting JSON>, session_id}` | caller parses JSON from `answer` |
| Answer a question | `chat({task: "answer_question", ...})` | `POST /chat` `{query: <message + context>, session_id}` | `answer` string |
| Research plan | `chat({task: "research_plan", ...})` | `POST /chat` | `_parse_json_reply` |
| Numerical verification | `chat({task: "verify_numerical_evidence", ...})` | `POST /chat` | `_parse_json_reply` + local validation |
| Graph generation | `chat({task: "generate_graph_data", ...})` | `POST /chat` | `_parse_json_reply` + strict graph validation |
| Extract company profile (§5.1) | `extract_profile(company, industry, sources)` | `POST /chat` `{query: <strict-schema JSON prompt + top-5 sources>, session_id}` | `_parse_json_reply` — direct `json.loads`, fallback to first balanced `{...}` |
| Explain / compare | `explain(...)` / `compare(...)` | `POST /chat` | `_parse_json_reply` / raw `answer` |

### 3.3 Configuration (`app/config.py`)

| Setting | Default | Meaning |
|---|---|---|
| `LLMPING_URL` | `""` | Explicit LLMPing base URL; when unset, lazy discovery probes the candidate list |
| `llmping_timeout` | `60` | httpx timeout for LLMPing |
| `jina_api_key` / `firecrawl_api_key` / `crawl4ai_api_key` | `None` | Provider credentials |
| `research_max_questions` | `3` | Clamped to 3 |
| `research_results_per_question` | `2` | Clamped to 2 |
| `research_max_pages` | `3` | Clamped to 3 |
| `research_max_retries` | `1` | Clamped to 1 |
| `research_search_timeout` | `20.0` | Seconds per search request |
| `research_scrape_timeout` | `30.0` | Seconds per page scrape |
| `discovery_timeout_seconds` | `2.0` | Per-candidate probe timeout |
| `discovery_candidates_llmping` | `""` | Extra CSV candidates probed before the built-ins |

Built-in discovery candidates (`app/services/discovery.py`):
`host.docker.internal:8000` → `llmping:8000` → `localhost:8000`.

`WEBHUNTER_URL` / `webhunter_timeout` are retained only for backward
compatibility; the research module is in-process and does not use them.

---

## 4. Key findings for consuming these services

1. **Verification is load-bearing.** Web search relevance is noisy. A claim is
   trusted only after its excerpt is found verbatim in the fetched page and its
   URL was actually scraped. Do not relax this gate for latency.
2. **Provider budgets must stay bounded.** Free tiers punish retries and
   concurrency. Caps are enforced in code; fallbacks trigger only on shortage or
   failure.
3. **LLMPing always answers in free text.** JSON-typed tasks must parse the
   `answer` string (fences included) — `_parse_json_reply` does this and
   must stay in the seam.
4. **LLMPing `session_id` is real conversation state.** Follow-up flows
   (`/api/v1/chat`, `question` intent) only benefit if the UI persists and
   returns the `session_id` the orchestrator generated.
5. **Bootstrap structured fields are LLMPing-dependent.** The real LLMPing
   returns a prose markdown report for `full_analysis` — it does **not**
   return the structured `competitors` / `swot` / `charts` / `metric_cards`
   keys the orchestrator's `_build_analysis_result` reads. Against the live
   service, bootstrap therefore populates `business_summary`,
   `executive_summary`, and `report` (via `_adapt_response`) but leaves
   competitor cards, SWOT, charts, and metric cards empty. Research graphs and
   verified comparison tables are merged independently, so numerical output is
   still produced when evidence supports it.
6. **Provider health varies.** At test time `google_genai` and `groq` served
   traffic; `mistral` was rate-limited (429) and `cerebras` billing-blocked
   (402). `/chat` failovers automatically, so no orchestrator change is
   needed — but latency and quality will vary by provider.

---

## 5. Reproducing these probes

```bash
# LLMPing
curl -s https://llmping.onrender.com/health
curl -s -X POST https://llmping.onrender.com/chat -H 'Content-Type: application/json' \
  -d '{"query": "What is the capital of France?", "session_id": "probe-1"}'
curl -s "https://llmping.onrender.com/ping?prompt=Say%20hi"

# Jina search + reader
curl -s 'https://s.jina.ai/?q=SaaS+analytics+competitors&num=2' \
  -H "Authorization: Bearer $JINA_API_KEY" -H 'X-Respond-With: no-content'
curl -s 'https://r.jina.ai/https://example.com' \
  -H "Authorization: Bearer $JINA_API_KEY" -H 'X-Respond-With: markdown'

# Firecrawl search
curl -s -X POST https://api.firecrawl.dev/v2/search \
  -H "Authorization: Bearer $FIRECRAWL_API_KEY" -H 'Content-Type: application/json' \
  -d '{"query": "SaaS analytics competitors", "limit": 2}'

# Crawl4AI scrape
curl -s -X POST https://api.crawl4ai.com/tools/scrape \
  -H "Authorization: Bearer $CRAWL4AI_API_KEY" -H 'Content-Type: application/json' \
  -d '{"url": "https://example.com", "format": "md"}'
```

Expect variability: free-tier search relevance is unstable and provider
response envelopes change without notice. The adapters normalize common
shapes and record `provider_failures` instead of crashing.
