# CompetitorEngine Architecture

CompetitorEngine is a FastAPI service that collects web evidence directly and uses a custom LangChain/LangGraph workflow for model tasks.

## System overview

```mermaid
flowchart LR
  UI[Frontend] --> API[FastAPI routes]
  API --> ORCH[Orchestrator]
  ORCH --> RESEARCH[Research pipeline]
  RESEARCH --> JINA[Jina Search / Reader]
  RESEARCH -. fallback .-> FIRECRAWL[Firecrawl Search]
  RESEARCH -. fallback .-> CRAWL[Crawl4AI]
  ORCH --> GRAPH[LangGraph task router]
  GRAPH --> PLAN[Plan / decide]
  GRAPH --> VERIFY[Verify evidence]
  GRAPH --> CHARTS[Generate charts]
  GRAPH --> ANSWER[Synthesize / answer]
  PLAN --> MODELS[Configured model APIs]
  VERIFY --> MODELS
  CHARTS --> MODELS
  ANSWER --> MODELS
```

## Components

| Component | Path | Responsibility |
|---|---|---|
| FastAPI app | `app/main.py`, `app/routers/` | HTTP endpoints, health, CORS, lifecycle |
| Orchestrator | `app/orchestrator.py` | Intent routing, research timing, context merging, response validation |
| Research pipeline | `app/services/research.py` | Direct Jina, Firecrawl, and Crawl4AI API adapters; bounded collection; evidence checks |
| LangGraph workflow | `app/services/langgraph_client.py` | LangChain model clients, task-specific graph nodes, provider failover, response parsing |
| Configuration | `app/config.py` | Model credentials/order, research keys/limits, and service settings |
| Schemas | `app/schemas/` | Pydantic request and response contracts |

## Model graph

Each model request enters a task-specific node: full analysis, research decision, research plan, evidence verification, chart generation, profile extraction, explanation, comparison, or question answering. The selected prompt then passes through providers in `LLM_PROVIDER_ORDER`. A failed call advances to the next configured provider. The model clients use OpenAI-compatible chat APIs through LangChain's `ChatOpenAI` integration.

The graph is stateless across HTTP requests. The frontend returns prior analysis and `context_update`; the orchestrator merges compact verified research into `research_context` for later turns.

## Research flow

1. The planner proposes at most two dashboard-focused questions or skips a search when existing evidence is sufficient.
2. Jina Search is tried first; Firecrawl Search runs only when results are insufficient.
3. Up to two unique pages are selected, with coverage spread across planned questions. Jina Reader extracts page text; Crawl4AI is the fallback.
4. The verifier accepts numerical claims only when their page was fetched and their excerpt appears verbatim.
5. The graph generator builds chart datasets only from verified claims. Missing values remain missing.
6. The dashboard synthesis node gets a compact evidence brief and produces source-linked competitor profiles, SWOT, market gaps, recommendations and action plans. The orchestrator derives the comparison table and charts from validated values and returns provenance with the analysis.

Hard limits are enforced in the research module after reading configuration: 2 questions, 2 results per question, 2 pages, and 1 retry. Provider response size, stored page text, and text sent to models are separately bounded.

## Configuration

`LLM_PROVIDER_ORDER` chooses the model fallback order. Credentials are supplied with `GROQ_API_KEY`, `MISTRAL_API_KEY`, `GEMINI_API_KEY`, `CEREBRAS_API_KEY`, `NVIDIA_API_KEY`, `OPENROUTER_API_KEY`, `VERCEL_API_KEY`, and `REQUESTY_API_KEY`; only configured providers are used. Optional `LLM_MODEL_*` variables override model IDs. Direct research APIs use `JINA_API_KEY`, `FIRECRAWL_API_KEY`, and `CRAWL4AI_API_KEY`.

See [DOCKER.md](DOCKER.md) for runtime setup and [SERVICES.md](SERVICES.md) for provider configuration.
