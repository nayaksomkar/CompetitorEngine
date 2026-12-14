# Docker Setup — CompetitorEngine

CompetitorEngine runs as one container. It calls model providers and web research providers directly over HTTPS; no separate model gateway or web-search container is required.

## Run

```bash
docker build -t competitorengine:latest .
docker run -d --name competitorengine -p 8001:8001 \
  --env-file .env competitorengine:latest
```

Create `.env` from `.env.example` and add the provider API keys you want to use. `LLM_PROVIDER_ORDER` controls the provider fallback order. At least one model key is required for analysis; research provider keys enable Jina, Firecrawl, and Crawl4AI fallbacks.

Check the service:

```bash
curl -fsS http://localhost:8001/health
```

## Configuration

| Variable | Purpose |
|---|---|
| `LLM_PROVIDER_ORDER` | Ordered list of model providers to try |
| `LLM_TIMEOUT` | Per-provider request timeout in seconds |
| `GROQ_API_KEY`, `MISTRAL_API_KEY`, `GEMINI_API_KEY`, `CEREBRAS_API_KEY`, `NVIDIA_API_KEY`, `OPENROUTER_API_KEY`, `VERCEL_API_KEY`, `REQUESTY_API_KEY` | Model provider credentials; configure one or more |
| `LLM_MODEL_*` per-provider model ID overrides | Optional model ID overrides |
| `JINA_API_KEY` | Jina Search and Reader credential |
| `FIRECRAWL_API_KEY` | Firecrawl Search fallback credential |
| `CRAWL4AI_API_KEY` | Crawl4AI page extraction fallback credential |
| `RESEARCH_MAX_QUESTIONS` | Planner question cap (hard maximum 2) |
| `RESEARCH_RESULTS_PER_QUESTION` | Search result cap per question (hard maximum 2) |
| `RESEARCH_MAX_PAGES` | Page scrape cap (hard maximum 2) |
| `RESEARCH_MAX_RETRIES` | Retry cap (hard maximum 1) |
| `SERVICE_HOST` / `SERVICE_PORT` | Bind address and port (defaults `0.0.0.0` / `8001`) |

Keep API keys in the private `.env` file. The checked-in `.env.example` contains blank values only.
