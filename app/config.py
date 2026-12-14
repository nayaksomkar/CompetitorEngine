import json
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """CompetitorEngine runtime settings.

    LangGraph runs model tasks directly through configured LangChain
    providers. Research provider APIs are configured separately.
    """

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Config file path (only used for service{} and cors{} blocks)
    config_path: str = str(Path(__file__).parent.parent / "config.json")

    # LangChain model providers (OpenAI-compatible chat endpoints).
    llm_timeout: float = 60.0
    llm_provider_order: str = "groq,gemini,nvidia,openrouter,mistral,cerebras,vercel,requesty"
    llm_model_groq: str = "openai/gpt-oss-120b"
    llm_model_mistral: str = "mistral-small-latest"
    llm_model_gemini: str = "gemini-2.5-flash"
    llm_model_cerebras: str = "zai-glm-4.7"
    llm_model_nvidia: str = "nvidia/nemotron-3.5-lightning-30b-a3b"
    llm_model_openrouter: str = "openai/gpt-oss-120b"
    llm_model_vercel: str = "openai/gpt-oss-120b"
    llm_model_requesty: str = "google/gemini-2.5-flash"
    groq_api_key: str | None = None
    mistral_api_key: str | None = None
    gemini_api_key: str | None = None
    cerebras_api_key: str | None = None
    nvidia_api_key: str | None = None
    openrouter_api_key: str | None = None
    vercel_api_key: str | None = None
    requesty_api_key: str | None = None

    # Service (host/port/log_level)
    service_host: str = "0.0.0.0"
    service_port: int = 8001
    log_level: str = "INFO"

    # CORS env override
    allowed_origins: str = (
        "https://nayaksomkar.github.io,http://localhost:3000,http://localhost:5173"
    )

    # Research provider API keys
    jina_api_key: str | None = None
    firecrawl_api_key: str | None = None
    crawl4ai_api_key: str | None = None

    # Research limits
    research_max_questions: int = 2
    research_results_per_question: int = 2
    research_max_pages: int = 2
    research_max_retries: int = 1

    # Research timeouts (seconds)
    research_search_timeout: float = 20.0
    research_scrape_timeout: float = 30.0

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
    def _load_config(self) -> dict:
        try:
            with open(self.config_path, "r") as f:
                return json.load(f)
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    @property
    def app_config(self) -> dict:
        return self._load_config()

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.allowed_origins.split(",") if o.strip()]

    def get_service_config(self) -> dict:
        return self.app_config.get("service", {})


settings = Settings()
