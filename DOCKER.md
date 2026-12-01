# Docker Setup — CompetitorEngine

CompetitorEngine does **not** run a browser or a scraping container. Web research is performed by the in-process research module through provider HTTP APIs (Jina, Firecrawl, Crawl4AI); LLM analysis is delegated to the sibling `llmping` service.

| Service     | Image                | Host port | Container port | Purpose                          |
|-------------|----------------------|-----------|----------------|----------------------------------|
| llmping     | (LLMPing image)      | **8000**  | 8000           | LLM analysis / extraction endpoint |
| competitorengine | `competitorengine:latest` | **8001** | 8001    | Orchestrator + research module (this repo) |

> The orchestrator resolves the LLMPing URL in this order:
>   1. Explicit `LLMPING_URL` env var
>   2. Docker DNS service name (`llmping:8000`)
>   3. `host.docker.internal` fallback
>   4. `localhost` fallback
>
> When an explicit URL is set, discovery probes are skipped entirely.
> Set `REQUIRE_SERVICE_URLS=true` to make the orchestrator fail fast
> if no URL is available.

## Prerequisites

- Docker Engine ≥ 24
- The `llmping` image already pulled / available locally
- Research provider API keys (`JINA_API_KEY`, and optionally `FIRECRAWL_API_KEY` / `CRAWL4AI_API_KEY`) — the research module makes outbound HTTPS calls from inside the container
- On Linux/macOS, `host.docker.internal` is used so the orchestrator container
  can reach a sibling service running on the host. Ensure Docker Desktop's
  "Allow host networking" is on, **or** add `--add-host=host.docker.internal:host-gateway`
  (Docker ≥ 20.10 on Linux).

## 1. Start the dependency service

```bash
# LLMPing — port 8000
docker run -d --name llmping -p 8000:8000 --restart unless-stopped \
    <your-llmping-image>
```

Verify it is reachable:

```bash
curl -sS -o /dev/null -w 'llmping  %{http_code}\n' http://localhost:8000/
```

## 2. Build the orchestrator image

```bash
docker build -t competitorengine:latest .
```

## 3. Start the orchestrator

From inside Docker, `localhost` refers to the container itself, so use
`host.docker.internal` for LLMPing.

```bash
docker run -d --name competitorengine -p 8001:8001 --restart unless-stopped \
    -e LLMPING_URL=http://host.docker.internal:8000 \
    -e JINA_API_KEY=... \
    -e FIRECRAWL_API_KEY=... \
    -e CRAWL4AI_API_KEY=... \
    competitorengine:latest
```

Linux only — if `host.docker.internal` is not resolvable in your Docker setup,
add the gateway mapping:

```bash
docker run -d --name competitorengine -p 8001:8001 --restart unless-stopped \
    --add-host=host.docker.internal:host-gateway \
    -e LLMPING_URL=http://host.docker.internal:8000 \
    --env-file .env \
    competitorengine:latest
```

## 4. Verify

```bash
# Container should report (healthy) within ~10s
docker ps --filter name=competitorengine \
    --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'

# Health endpoint
curl -sS -o /dev/null -w 'health %{http_code}\n' http://localhost:8001/health
```

## 5. Stop / reset

```bash
# Stop the orchestrator only (keep LLMPing running)
docker stop competitorengine

# Tear everything down
docker rm -f competitorengine llmping
```

## Environment variables

| Variable          | Required | Default | Notes                                    |
|-------------------|----------|---------|------------------------------------------|
| `LLMPING_URL`     | no       | —       | Full URL to LLMPing. When unset, auto-discovers via `host.docker.internal:8000` → `llmping:8000` → `localhost:8000`. Production: `https://llmping.onrender.com` |
| `LLMPING_TIMEOUT` | no       | 60      | Seconds per LLMPing request.             |
| `LLMPING_API_KEY` | no       | —       | Sent as `Authorization: Bearer ...`.      |
| `JINA_API_KEY`    | yes*     | —       | Jina Search + Reader (primary provider).  |
| `FIRECRAWL_API_KEY` | no     | —       | Firecrawl search fallback.                |
| `CRAWL4AI_API_KEY` | no      | —       | Crawl4AI scrape fallback.                 |
| `RESEARCH_MAX_QUESTIONS` | no | 3   | Clamped to 3.                             |
| `RESEARCH_RESULTS_PER_QUESTION` | no | 2 | Clamped to 2.                          |
| `RESEARCH_MAX_PAGES` | no    | 3       | Clamped to 3.                             |
| `RESEARCH_MAX_RETRIES` | no  | 1       | Clamped to 1.                             |
| `RESEARCH_SEARCH_TIMEOUT` | no | 20.0 | Seconds per search request.              |
| `RESEARCH_SCRAPE_TIMEOUT` | no | 30.0 | Seconds per page scrape.                 |
| `REQUIRE_SERVICE_URLS` | no | `false` | Set `true` to fail fast if no LLMPing URL or candidate answers. Default allows auto-discovery. |
| `DISCOVERY_CANDIDATES_LLMPING` | no | — | CSV of extra LLMPing candidates prepended before defaults |
| `SERVICE_HOST`    | no       | 0.0.0.0 | Bind address inside the container.       |
| `SERVICE_PORT`    | no       | 8001    | Must match the published port.           |
| `ALLOWED_ORIGINS` | no       | localhost + GitHub Pages | Comma-separated CORS origins. |
| `LOG_LEVEL`       | no       | INFO    | DEBUG / INFO / WARNING / ERROR.          |

\* The service boots without a key, but live research calls will fail with a
provider error until `JINA_API_KEY` is supplied. Use `FIRECRAWL_API_KEY` /
`CRAWL4AI_API_KEY` to enable the fallbacks.

## Production (Render)

The image only needs the LLMPing URL and provider keys. Research is outbound
HTTPS from the container, so no extra Render service is required:

```
LLMPING_URL=https://llmping.onrender.com
JINA_API_KEY=...
```

With an explicit URL set, the orchestrator does **not** probe any local
Docker addresses — it talks straight to the Render service. Dashboard env
vars take precedence over Dockerfile defaults.

## Troubleshooting

**Container keeps restarting with `RuntimeError: LLMPING_URL is not set`**
You set `REQUIRE_SERVICE_URLS=true` and no URL was reachable. Either set
`LLMPING_URL` explicitly, or set `REQUIRE_SERVICE_URLS=false` to allow
auto-discovery to fall back to `localhost` / Docker DNS candidates.

**Research returns `provider_failures` with 401/403**
The provider key is missing or invalid. Check `JINA_API_KEY` (and the
fallback keys) in `docker exec competitorengine env`.

**Orchestrator can't reach `host.docker.internal` (Linux)**
Use the `--add-host=host.docker.internal:host-gateway` flag shown above, or run
both containers on a shared user-defined bridge network and use the service
name instead of `host.docker.internal`.

**No page body / scraping failures**
Reader is the primary scraper. If it fails, Crawl4AI is tried once. Provider
outages are reported in `metadata.research.provider_failures`; the response is
still returned with `status: "partial"`.
