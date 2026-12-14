from fastapi import APIRouter, HTTPException, status
import structlog

from app.orchestrator import Orchestrator
from app.schemas.business import FormInput
from app.schemas.output import AnalysisResult
from app.services.langgraph_client import LLMError
from app.services.research import ResearchError

logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/api/v1", tags=["overview"])


@router.post(
    "/analyze",
    response_model=AnalysisResult,
    status_code=status.HTTP_200_OK,
    summary="Run competitive analysis (Overview)",
    description=(
        "Submit business form data. CompetitorEngine runs bounded "
        "external research APIs (Jina AI, Firecrawl, Crawl4AI) and uses "
        "LangGraph for reasoning, then returns a complete structured "
        "analysis."
    ),
)
async def analyze_business(form_input: FormInput) -> AnalysisResult:
    log = logger.bind(business=form_input.business_name)
    log.info("overview_request_received")
    try:
        orchestrator = Orchestrator()
        return await orchestrator.run_overview(form_input)
    except (LLMError, ResearchError) as e:
        log.error("overview_upstream_error", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Upstream service error: {str(e)}",
        )
    except Exception as e:
        log.error("overview_unhandled_error", error=str(e))
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Analysis failed: {str(e)}",
        )
