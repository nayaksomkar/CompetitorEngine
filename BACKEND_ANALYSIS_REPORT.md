# Backend Architecture Summary

CompetitorEngine is a single FastAPI application. It retrieves web evidence through direct provider APIs and runs language-model tasks in a custom LangChain/LangGraph workflow. It does not require a separate search or model gateway service.

## Model workflow

`app/services/langgraph_client.py` creates LangChain chat clients for configured OpenAI-compatible providers and compiles a LangGraph workflow. Task nodes cover research planning, evidence verification, chart generation, analysis synthesis, follow-up decisions, profile extraction, explanations, comparisons, and answers. The graph tries providers in `LLM_PROVIDER_ORDER` and falls back when a provider call fails.

Supported credentials: `GROQ_API_KEY`, `GEMINI_API_KEY`, `NVIDIA_API_KEY`, `OPENROUTER_API_KEY`, `MISTRAL_API_KEY`, `CEREBRAS_API_KEY`, `VERCEL_API_KEY`, and `REQUESTY_API_KEY`. Provider model IDs can be overridden with `LLM_MODEL_*` variables. The default fallback order starts with providers verified to return responses, then keeps the remaining providers available as later fallbacks.

## Web research

`app/services/research.py` calls Jina Search and Reader directly, falls back to Firecrawl Search when Jina search results are insufficient, and uses Crawl4AI when Reader cannot extract a selected page. Dashboard research is bounded to 2 questions, 2 results per question, 2 unique fetched pages, and 1 focused numeric-query retry.

The verifier requires the cited URL to have been fetched and the quoted excerpt to appear verbatim in the page text. Graph data is built only from verified claims, and missing values are preserved.

## Dashboard response

The planner targets the sections shown in the dashboard: competitor profiles and SWOT, market metrics, products and pricing tiers, comparisons, market gaps, insights, recommendations, action plans, and sources. It can plan up to 2 questions and fetch up to 2 unique pages. Search results need a relevant numerical signal to be selected, and a fetched page is kept only when it contains relevant numerical evidence. Numerical charts and factual fields use validated source values; analysis scores and recommendations remain labeled as analysis and cite the evidence behind them. With this small evidence budget, some dashboard sections may be empty or partial. Comparison tables and charts are assembled from validated response records when the model does not return them.

## Context and API

`app/orchestrator.py` decides when to collect new evidence, passes compact evidence briefs to the graph, validates model output, and merges verified research into response context. Conversation context is sent back by the frontend; the application does not need a hosted provider session.

See [ARCHITECTURE.md](ARCHITECTURE.md), [ORCHESTRATOR.md](ORCHESTRATOR.md), [SERVICES.md](SERVICES.md), and [DOCKER.md](DOCKER.md).
