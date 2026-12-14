# Model and Research Provider Interfaces

CompetitorEngine uses LangChain model adapters inside a custom LangGraph workflow. It calls configured model endpoints through the provider adapters; some configured providers are hosted gateways. Web research uses direct external provider APIs.

## LangGraph model workflow

`app/services/langgraph_client.py` builds LangChain `ChatOpenAI` clients for OpenAI-compatible endpoints and compiles a LangGraph. The graph routes each prompt to a task node, then tries configured providers in `LLM_PROVIDER_ORDER`. If a provider request fails, the graph continues to the next configured provider.

Supported provider keys and default model IDs:

| Provider | Key | Default model |
|---|---|---|
| Groq | `GROQ_API_KEY` | `openai/gpt-oss-120b` |
| Mistral | `MISTRAL_API_KEY` | `mistral-small-latest` |
| Gemini | `GEMINI_API_KEY` | `gemini-2.5-flash` |
| Cerebras | `CEREBRAS_API_KEY` | `zai-glm-4.7` |
| NVIDIA | `NVIDIA_API_KEY` | `nvidia/nemotron-3.5-lightning-30b-a3b` |
| OpenRouter | `OPENROUTER_API_KEY` | `openai/gpt-oss-120b` |
| Vercel AI Gateway | `VERCEL_API_KEY` | `openai/gpt-oss-120b` |
| Requesty | `REQUESTY_API_KEY` | `google/gemini-2.5-flash` |

Override IDs with the corresponding `LLM_MODEL_*` variables for any provider. OpenRouter, Vercel AI Gateway, and Requesty use OpenAI-compatible endpoints. The Requesty provider is named Requesty because the supplied `rqsty-` credential format matches its API keys. Change ordering with `LLM_PROVIDER_ORDER`. Provider/model values are returned by `GET /` without credentials.

The graph has task-specific nodes for overview synthesis, follow-up research decisions, research planning, numerical verification, chart generation, profile extraction, explanations, comparisons, and normal answers. JSON tasks are parsed and type-checked; malformed output advances through configured providers, then receives one bounded JSON repair pass before it is rejected.

## Dashboard data pipeline

The full-analysis workflow plans up to 2 questions around reported numerical metrics such as market size and growth, competitor share, official product prices, ratings and review counts. If search snippets contain no numeric metric, it makes one focused numerical-query retry. Only results with a numeric value and metric or unit context can be selected for page reads; scraped pages without numerical evidence are rejected and excluded from synthesis. The collector fetches up to 2 eligible pages.

The response can include competitor profiles and SWOT, sourced comparisons, market metrics, product and pricing tiers, evidence-backed market gaps, insights and risks, a prioritized action plan, charts, and source records. A chart builder derives chart data from the validated response data: market-share pies appear only when category totals support a complete distribution; growth and pricing pies show relative contributions; comparable 50ml EDP prices and feature-adoption data can be shown as bar and line charts. The API omits chart data when verified claims do not support usable labels and values.

Fetched-page quotes and URLs are required to validate factual claims such as reported prices, shares, growth rates, and product attributes. Opportunity and difficulty scores, recommendations, and action plans are analytical outputs grounded in cited evidence; scenario revenue must be labeled as an estimate and include its assumptions. Market-share values are preserved from sources and are not rescaled to make incomplete competitor sets total 100%.

## Direct web research providers

| Stage | Primary | Fallback |
|---|---|---|
| Search | Jina Search | Firecrawl Search when Jina results are insufficient |
| Page extraction | Jina Reader | Crawl4AI when Reader cannot extract the page |

Provider credentials are `JINA_API_KEY`, `FIRECRAWL_API_KEY`, and `CRAWL4AI_API_KEY`. The research pipeline is bounded to 2 questions, 2 results per question, 2 pages, and 1 retry. Provider responses are size-limited, and numerical claims require verbatim evidence from fetched pages.

## Operational settings

`LLM_TIMEOUT` controls the timeout for one model provider call. `RESEARCH_SEARCH_TIMEOUT` and `RESEARCH_SCRAPE_TIMEOUT` control research provider requests. Research limits can be reduced through environment configuration but cannot exceed their hard-coded caps.
