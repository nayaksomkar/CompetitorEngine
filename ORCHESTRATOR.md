# Orchestrator and LangGraph Flow

CompetitorEngine exposes analysis, chat, and parser endpoints. It collects evidence directly through web provider APIs and routes model work through a custom LangChain/LangGraph workflow.

## Request flow

1. The orchestrator checks the business profile, current analysis, and carried research context.
2. A LangGraph task router sends the request to a task node: research planning, evidence verification, chart generation, analysis, follow-up decision, profile extraction, explanation, or comparison.
3. The selected task is sent through configured model providers in `LLM_PROVIDER_ORDER`. If a call fails or returns malformed JSON for a structured task, LangGraph advances to the next configured provider; a final type-checked JSON repair is attempted if needed.
4. When more evidence is needed, the research collector searches with Jina, falls back to Firecrawl when search results are insufficient, retries once with a numerical-focused query when snippets contain no numeric evidence, and reads only eligible pages with Jina Reader or Crawl4AI fallback.
5. The verifier accepts numerical claims only when the source page was fetched and the excerpt occurs verbatim. Graph output is limited to verified values.
6. The synthesis task receives a compact evidence brief, and the response returns sources and reusable research context.

## Model providers

The current configuration supports Groq, Gemini, NVIDIA, OpenRouter, Mistral, Cerebras, Vercel AI Gateway, and Requesty through OpenAI-compatible chat APIs. Credentials are read from the matching `*_API_KEY` settings. The default order prioritizes providers that have returned successful responses; `LLM_PROVIDER_ORDER` and `LLM_MODEL_*` can be overridden. Any provider failure advances to the next configured provider.

Provider calls are stateless. The UI returns `current_analysis` and `context_update` on follow-up requests; the orchestrator also merges verified research into `research_context` so the graph can reuse prior evidence.

## Evidence limits

- The dashboard planner covers up to 2 questions, 2 results per question, 2 unique pages, and 1 retry. It prioritizes market metrics, competitor positioning, official product/pricing pages, customer needs, and SWOT evidence.
- The verifier requires a fetched URL and a verbatim excerpt before accepting a numerical claim.
- Unsupported reported facts and prices are dropped. Missing chart points remain missing. Market-gap scores, insights, and action plans are analysis based on cited evidence and are not represented as source-reported facts.
- The response includes competitor SWOT, product/pricing records, market gaps, insights, recommendations, action plans, sources, and derived comparison/chart data when evidence supports them.
- Provider errors produce partial or insufficient-evidence responses instead of fabricated claims.

## Endpoints

- `POST /api/v1/analyze` — full competitive analysis
- `POST /api/v1/chat` — conversational follow-up
- `POST /api/v1/parser/execute` — parser-driven intent execution
- `GET /health` — health check

See [PARSER.md](PARSER.md), [SERVICES.md](SERVICES.md), and [ARCHITECTURE.md](ARCHITECTURE.md) for the request shapes and system details.
