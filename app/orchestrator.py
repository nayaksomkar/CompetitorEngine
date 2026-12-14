"""
CompetitorEngine — pure orchestrator.

This module does no reasoning, no prompting, no scraping. Its only
job is to:
  1. Decide what information the user's request needs.
  2. Call external research provider APIs for fresh evidence when needed.
  3. Call LangGraph to reason over that context.
  4. Validate and normalize the response into a clean
      frontend-ready shape.

Parser-driven flow (PARSER.md):
  The orchestrator accepts structured parser output (intent,
  entities, constraints) and executes the required operations
  with fault-tolerance: validation, retries, partial results,
  and per-entity status tracking. Dynamic company data is
  capped at 3.

The "Ask About Any Company" flow (ORCHESTRATOR.md §5):
  For question/compare/explain intents that name a company not
  in the session context, the orchestrator searches via the
  research module (Jina AI, Firecrawl, Crawl4AI), asks LangGraph
  to extract a strict profile, and returns the merged result in
  an `answer` block — writing the new entity into the compact
  context (evicting the oldest active entity when the 3-company
  cap is hit).
"""
from __future__ import annotations

import asyncio
import hashlib
import math
import re
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import structlog

from app.schemas.analysis import (
    ComparisonRow,
    ContextUpdate,
    EntityStatus,
    MissingData,
    ParserInput,
    ResultCounts,
)
from app.schemas.business import BusinessProfile, FormInput
from app.schemas.domain import (
    CHART_KINDS,
    EFFORT_LEVELS,
    ENTITY_STATUSES,
    HORIZONS,
    IMPACT_LEVELS,
    INSIGHT_CATEGORIES,
    MARKET_POSITIONS,
    MATURITY_LEVELS,
    PRIORITIES,
    REPORT_TYPES,
    ActionPlanItem,
    ChartData,
    ChartPoint,
    ChartSeries,
    Competitor,
    EvidenceItem,
    Explanation,
    InsightItem,
    MarketGap,
    MetricCard,
    PricingTier,
    Product,
    ProductFeature,
    Report,
    ReportSection,
    SWOT,
    clamp_score,
)
from app.schemas.output import (
    AnalysisResult,
    AnswerBlock,
    ChatResponse,
    ComparisonTable,
    DerivedData,
    EvictedEntity,
    LookupCompetitor,
    LookupProfile,
    Metadata,
    ParserOutput,
    Source,
    UIState,
)
from app.services.langgraph_client import (
    LLMError,
    LangGraphClient,
    get_default_model_client,
)
from app.services.research import (
    LOOKUP_HTTP_TIMEOUT_S,
    ResearchClient,
    ResearchError,
    build_analysis_brief,
)

logger = structlog.get_logger(__name__)


# 24h TTL cache for evicted entity profiles (ORCHESTRATOR.md §8.4).
# Bounded, in-memory, and keyed by slug — the orchestrator stays
# stateless with respect to sessions; this only avoids re-fetching
# a profile the user evicted minutes ago.
_evicted_profile_cache: dict[str, dict[str, Any]] = {}
_EVICTED_TTL_S = 24 * 3600


# What the Overview analysis is required to return from LangGraph.
OVERVIEW_REQUIRED_OUTPUTS = [
    "executive_summary",
    "market_info",
    "competitors",
    "products",
    "pricing_tiers",
    "positioning",
    "swot",
    "gaps",
    "opportunities",
    "risks",
    "market_gaps",
    "insights",
    "recommendations",
    "action_plan",
    "reports",
    "metric_cards",
]

# Retry policy (PARSER.md §4.2, ORCHESTRATOR.md §7.1).
_BOOTSTRAP_MAX_RETRIES = 2
_BOOTSTRAP_RETRY_DELAY_S = 1.0
_SINGLE_OP_MAX_RETRIES = 1
_SINGLE_OP_RETRY_DELAY_S = 0.5

# Per-entity lookup retry policy (ORCHESTRATOR.md §7.1):
# Research module search 2 retries / 1s; LangGraph extraction 2 retries / 500ms.
_LOOKUP_RESEARCH_RETRIES = 2
_LOOKUP_RESEARCH_DELAY_S = 1.0
_LOOKUP_LLM_RETRIES = 2
_LOOKUP_LLM_DELAY_S = 0.5

# Total wall-time budget for the research retry loop. Measured
# legacy provider latency: ~7s on fast transient failures,
# ~27-50s on successful crawls. Retrying fast failures is cheap
# and genuinely helps (upstream search flakiness is transient);
# retrying slow timeouts burns the request budget, so once the
# budget cannot fit another full attempt the remaining retries
# are skipped and the entity is reported partial instead of
# timing out the whole request. With LOOKUP_HTTP_TIMEOUT_S=60
# this admits at most 2 real attempts (~121s worst case).
_LOOKUP_RESEARCH_BUDGET_S = 130.0
_LOOKUP_OPERATION_TIMEOUT_S = 80.0

# Lookup budget: cap each request at 3 research searches so one
# user message naming 3 new companies stays under the cap (§12).
_MAX_LOOKUP_BUDGET = 3

# Validation sets (PARSER.md §4.1).
_VALID_MARKET_POSITIONS = {"Leader", "Challenger", "Niche", "Emerging"}

# Hard cap on dynamically generated competitors (PARSER.md §3.1).
_MAX_DYNAMIC_COMPANIES = 3

# Stopwords for proper-noun extraction from free-text messages.
_MESSAGE_STOPWORDS = {
    "about", "tell", "me", "compare", "comparing", "versus", "vs",
    "the", "and", "of", "is", "are", "was", "were", "do", "does",
    "did", "can", "could", "should", "would", "will", "what", "who",
    "how", "why", "explain", "as", "to", "other", "relevant",
    "companies", "company", "in", "this", "that", "these", "those",
    "it", "its", "list", "a", "an", "please", "show", "for", "with",
    "between", "my", "our", "your", "their", "i", "we", "you", "they",
    # Analysis-vocabulary words: request shape, not entity names
    # ("give me a SWOT analysis of X" must not look up "SWOT"
    # or "Analysis" as companies).
    "swot", "analysis", "overview", "profile", "comparison",
    "insights", "insight", "report", "reports", "summary",
    "breakdown", "benchmark", "benchmarks", "review", "data",
}

# Pure all-caps tokens at or below this length are treated as
# acronyms (SWOT, KPI, ROI), not company names, unless they are
# already known entities in the session context. Known all-caps
# companies (IBM, SAP) still resolve via the context/known-name
# extraction paths above.
_ACRONYM_MAX_LEN = 5

# Metric hints: "what is the market share of X" must research
# market share, not a generic profile (§7 question alignment).
_METRIC_PATTERNS: tuple[tuple[str, str], ...] = (
    ("market share", "market_share"),
    ("marketshare", "market_share"),
    ("pricing", "pricing"),
    ("price", "pricing"),
    ("cost", "pricing"),
    ("funding", "funding"),
    ("valuation", "funding"),
    ("headquarters", "funding"),
)


def _detect_metric(message: str) -> str:
    """Return the metric the user asked about, if any.

    Maps a free-text question onto one of the research §5.1
    query templates so the upstream research targets the
    requested data point. Defaults to a generic profile.
    """
    text = (message or "").lower()
    for needle, metric in _METRIC_PATTERNS:
        if needle in text:
            return metric
    return "profile"


@dataclass
class _ResolvedEntities:
    """Outcome of ORCHESTRATOR.md §5 entity resolution."""

    in_context: list[LookupCompetitor] = field(default_factory=list)
    looked_up: list[LookupCompetitor] = field(default_factory=list)
    missing_data: list[MissingData] = field(default_factory=list)
    evicted: list[EvictedEntity] = field(default_factory=list)
    context_update: dict[str, Any] | None = None
    mentions: list[str] = field(default_factory=list)
    # True when at least one named entity needed a fresh
    # research/LangGraph lookup (vs. pure context question).
    attempted: bool = False

    @property
    def entities(self) -> list[LookupCompetitor]:
        return self.in_context + self.looked_up


@dataclass
class _LookupOutcome:
    """One requested competitor lookup, including a classified failure."""

    status: str
    competitor: LookupCompetitor | None = None
    reason: str = ""


class Orchestrator:
    """Stateless orchestration layer. Safe to construct per request."""

    def __init__(
        self,
        model_client: LangGraphClient | None = None,
        research_client: ResearchClient | None = None,
    ):
        self.model_client = model_client or get_default_model_client()
        self.research_client = research_client or ResearchClient(
            model_client=self.model_client
        )

    # ── Overview ───────────────────────────────────────────────
    async def run_overview(
        self,
        form_input: FormInput,
        requested_count: int = _MAX_DYNAMIC_COMPANIES,
        provider_failures: list[str] | None = None,
        existing_context: dict[str, Any] | None = None,
    ) -> AnalysisResult:
        """
        Full competitive analysis pipeline:
          Research module (fresh research) → LangGraph (synthesis) →
          validate → AnalysisResult.
        """
        start = time.time()
        log = logger.bind(business=form_input.business_name)
        log.info("overview_started")
        if provider_failures is None:
            provider_failures = []

        business = form_input.model_dump()

        # Decide what research areas to request from the research module.
        research_types = self._plan_research(form_input)
        log.info("research_planned", types=research_types)

        # 1. External research. When a prior analysis exists (regenerate /
        #    refine re-runs), the planner sees it so it can avoid repeating
        #    questions and queries that were already answered.
        prior_research = self._research_context_from_analysis(existing_context)
        research: dict[str, Any] = {}
        research_metadata: dict[str, Any] = {}
        if research_types:
            try:
                research = await self.research_client.research(
                    business=business,
                    research_types=research_types,
                    existing_context=existing_context,
                    prior_research=prior_research,
                )
                # Keep provenance out of the LangGraph synthesis payload;
                # it is returned to the client as response metadata.
                if isinstance(research, dict):
                    raw_metadata = research.pop("_research_metadata", {})
                    if isinstance(raw_metadata, dict):
                        research_metadata = raw_metadata
                batch_statuses = research.get("batch_statuses")
                if isinstance(batch_statuses, dict):
                    for topic, status in batch_statuses.items():
                        if not isinstance(status, dict):
                            continue
                        log.info(
                            "research_batch_result",
                            topic=topic,
                            status=status.get("status"),
                            duration_ms=status.get("duration_ms"),
                            accepted=status.get("accepted"),
                            rejected=status.get("rejected"),
                            rejected_reasons=status.get("rejected_reasons") or {},
                            attempts=[
                                {
                                    key: attempt.get(key)
                                    for key in (
                                        "attempt", "provider_status",
                                        "http_status", "duration_ms",
                                        "accepted", "rejected",
                                        "rejected_reasons", "error",
                                    )
                                }
                                for attempt in status.get("attempts") or []
                                if isinstance(attempt, dict)
                            ],
                        )
                        if status.get("status") != "completed":
                            attempt_details = ", ".join(
                                (
                                    f"try {attempt.get('attempt')}: "
                                    f"{attempt.get('provider_status')}"
                                    + (
                                        f"/HTTP {attempt['http_status']}"
                                        if attempt.get("http_status") is not None
                                        else ""
                                    )
                                    + f"/{attempt.get('duration_ms', 0)}ms"
                                )
                                for attempt in status.get("attempts") or []
                                if isinstance(attempt, dict)
                            )
                            provider_failures.append(
                                f"{topic}: {status.get('error') or 'no relevant results'} "
                                f"(accepted={status.get('accepted', 0)}, "
                                f"rejected={status.get('rejected', 0)}"
                                + (
                                    f"; rejected_by={status['rejected_reasons']}"
                                    if status.get("rejected_reasons") else ""
                                )
                                + (f"; {attempt_details}" if attempt_details else "")
                                + ")"
                            )
            except ResearchError as e:
                # Never let a research failure kill the analysis —
                # LangGraph can still synthesize from context alone.
                reason = str(e)[:240]
                log.warning("research_failed_continuing", error=reason)
                provider_failures.append(reason)
                research = {}

        # 2. Reasoning over the gathered context.
        #
        # The synthesis LLM never receives full scraped pages. It gets
        # provider sources plus a verified brief (claims, graph data and
        # short excerpts) built from the research metadata.
        research_for_llm = self._compact_research_for_llm(
            research, research_metadata
        )
        analysis_brief = build_analysis_brief(research_metadata)
        payload = {
            "task": "full_analysis",
            "session_id": str(uuid.uuid4()),
            "context": {
                "business": business,
                "research": research_for_llm,
            },
            "verified_evidence": analysis_brief,
            "output_instructions": {
                "use_verified_claims_as_facts": True,
                "distinguish_inference_from_fact": True,
                "do_not_invent_missing_metrics": True,
            },
            "requested_count": requested_count,
            "required_outputs": OVERVIEW_REQUIRED_OUTPUTS,
        }

        try:
            llm_response = await self.model_client.chat(payload)
        except LLMError:
            log.error("model_client_failed")
            raise

        if llm_response.get("_structured_fallback"):
            research_metadata["analysis_fallback"] = llm_response.get(
                "_fallback_reason", "AI analysis was unavailable"
            )

        # 3. Validate + normalize → AnalysisResult.
        result = self._build_analysis_result(
            form_input=form_input,
            llm_response=llm_response,
            research=research,
            processing_time_ms=int((time.time() - start) * 1000),
            research_metadata=research_metadata,
        )
        # Surface the dedicated graph-generator output as renderable
        # charts, and derive tables from verified claims when the LLM
        # did not provide comparisons.
        result.charts = self._merge_research_charts(
            result.charts,
            self._charts_from_research(research_metadata),
        )
        if not result.comparisons:
            result.comparisons = self._comparisons_from_competitors(
                result.competitors
            ) or self._comparisons_from_research(research_metadata)
        result = self._normalize_result(result)

        log.info(
            "overview_complete",
            processing_time_ms=result.metadata.processing_time_ms,
            competitors=len(result.competitors),
            recommendations=len(result.recommendations),
        )
        return result

    # ── Chat follow-ups ────────────────────────────────────────
    async def chat(
        self,
        session_id: str | None,
        message: str,
        current_analysis: dict[str, Any] | None = None,
        fresh_research: dict[str, Any] | None = None,
    ) -> ChatResponse:
        """
        Conversational follow-up. Decides whether to call the research module
        for fresh research or just hand the existing context to
        LangGraph. Sessions are owned by LangGraph — we just forward
        the session_id.
        """
        sid = session_id or str(uuid.uuid4())
        log = logger.bind(session_id=sid)
        log.info("chat_started")

        # 1. Ask LangGraph whether new research is required.
        decision_payload = {
            "task": "decide_research_need",
            "session_id": sid,
            "message": message,
            "current_context": current_analysis,
        }
        decision: dict[str, Any] = {}
        try:
            decision = await self.model_client.chat(decision_payload)
        except LLMError as e:
            log.warning("model_client_decide_failed", error=str(e))
        if not isinstance(decision, dict):
            # Malformed upstream response — treat as "no
            # research needed" and answer from context alone.
            decision = {}

        needs_research = bool(decision.get("needs_research"))
        research_types = decision.get("research_plan") or []
        include_viz = bool(decision.get("wants_visualizations"))

        # Reuse verified research already present in the analysis context.
        prior_research = self._research_context_from_analysis(current_analysis)
        prior_sources = self._sources_from_research_context(prior_research)

        # 2. Optionally call research module.
        research_data = fresh_research or {}
        research_metadata: dict[str, Any] = {}
        if needs_research and research_types and not fresh_research:
            business = dict(
                (current_analysis or {}).get("profile") or {}
            )
            business.setdefault("user_query", message)
            try:
                research_data = await self.research_client.research(
                    business=business,
                    research_types=research_types,
                    existing_context=current_analysis,
                    prior_research=prior_research,
                    allow_no_research=True,
                )
            except ResearchError as e:
                log.warning("research_chat_failed", error=str(e))
                research_data = {}

        # Keep internal provenance out of the LangGraph payload; surface it
        # on the response instead.
        if isinstance(research_data, dict):
            raw_metadata = research_data.get("_research_metadata")
            if isinstance(raw_metadata, dict):
                research_metadata = raw_metadata
            research_data = {
                key: value
                for key, value in research_data.items()
                if key != "_research_metadata"
            }

        research_context = self._merge_research_contexts(
            prior_research,
            (
                self._research_context_from_analysis(
                    {"metadata": research_metadata}
                )
                if research_metadata
                else {}
            ),
        )
        prior_sources = self._sources_from_research_context(research_context)

        # Never send full scraped bodies to the chat LLM.
        compact_research = self._compact_research_for_llm(
            research_data, research_metadata
        )

        # 3. Get the answer from LangGraph. The verified brief lets the
        #    model explain existing numbers without re-researching.
        answer_payload = {
            "task": "answer_question",
            "session_id": sid,
            "message": message,
            "current_context": current_analysis,
            "fresh_research": compact_research,
            "research_context": research_context,
            "output_instructions": {
                "use_verified_claims_as_facts": True,
                "distinguish_inference_from_fact": True,
                "do_not_invent_missing_metrics": True,
            },
            "include_visualizations": include_viz,
        }
        llm_response = await self.model_client.chat(answer_payload)
        if not isinstance(llm_response, dict):
            llm_response = {}

        # 4. Normalize to ChatResponse.
        return ChatResponse(
            session_id=sid,
            answer=str(llm_response.get("answer", "")),
            mini_charts=self._sanitize_charts(
                llm_response.get("charts") or llm_response.get("visualizations")
            ),
            metric_cards=self._sanitize_metric_cards(
                llm_response.get("metric_cards")
            ),
            sources=self._merge_sources(
                self._sanitize_sources(None, research_data),
                prior_sources,
            ),
            research=research_metadata,
            research_context=research_context,
        )

    # ── Parser-driven execution (PARSER.md) ────────────────────
    async def execute(self, parser_input: ParserInput) -> ParserOutput:
        """Parser-driven entry point.

        Accepts structured parser output and executes the operations
        required by the intent. Adds fault-tolerance: validation,
        retries, partial results, and per-entity status tracking.
        """
        intent = parser_input.intent
        log = logger.bind(intent=intent)
        log.info("parser_execute_started")

        # Structured dashboard actions bypass free-form chat planning.
        handlers = {
            "bootstrap": self._exec_bootstrap,
            "question": self._exec_question,
            "follow-up": self._exec_question,
            "refine": self._exec_refine,
            "compare": self._exec_compare,
            "explain": self._exec_explain,
            "regenerate": self._exec_regenerate,
        }
        handler = (
            self._exec_structured_action
            if parser_input.action is not None
            else handlers.get(intent, self._exec_bootstrap)
        )

        try:
            return await handler(parser_input)
        except Exception as e:
            log.error("parser_execute_failed", error=str(e))
            return ParserOutput(
                intent=intent,
                status="error",
                data=self._empty_result(),
                error=f"Execution failed: {e}",
                missing_data=[
                    MissingData(
                        field="execution",
                        reason=str(e),
                        severity="critical",
                    )
                ],
            )

    async def _exec_bootstrap(self, parser_input: ParserInput) -> ParserOutput:
        """Full competitive analysis with retry and fault-tolerance."""
        # Resolve form input — either provided directly or built
        # from the parser's extracted entities.
        form_input = parser_input.form_input
        if form_input is None:
            form_input = self._build_form_from_parser(parser_input)

        if not form_input or not form_input.business_name:
            return ParserOutput(
                intent="bootstrap",
                status="error",
                data=self._empty_result(),
                error="Business name required",
                missing_data=[
                    MissingData(
                        field="businessName",
                        reason="Business name is required to start analysis",
                        severity="critical",
                    )
                ],
            )

        # Enforce max 3 companies for dynamic data.
        requested_count = min(
            max(parser_input.requested_count, 1), _MAX_DYNAMIC_COMPANIES
        )
        # Pass the limit through to LangGraph so it can scope work.
        form_input.competitors = (form_input.competitors or [])[:requested_count]

        # Retry loop for the full bootstrap (PARSER.md §4.2).
        last_error: Exception | None = None
        for attempt in range(_BOOTSTRAP_MAX_RETRIES + 1):
            try:
                provider_failures: list[str] = []
                result = await self.run_overview(
                    form_input,
                    requested_count=requested_count,
                    provider_failures=provider_failures,
                    existing_context=(
                        parser_input.current_analysis
                        if isinstance(parser_input.current_analysis, dict)
                        else None
                    ),
                )
                break
            except LLMError as e:
                last_error = e
                logger.warning(
                    "bootstrap_retry",
                    attempt=attempt,
                    error=str(e),
                )
                if attempt < _BOOTSTRAP_MAX_RETRIES:
                    await asyncio.sleep(_BOOTSTRAP_RETRY_DELAY_S)
        else:
            # All retries exhausted — return structured error.
            return ParserOutput(
                intent="bootstrap",
                status="error",
                data=self._empty_result(),
                error=(
                    f"Analysis failed after {_BOOTSTRAP_MAX_RETRIES + 1} "
                    f"attempts: {last_error}"
                ),
                missing_data=[
                    MissingData(
                        field="analysis",
                        reason=str(last_error),
                        severity="critical",
                    )
                ],
            )

        missing_data = self._build_missing_data(parser_input, result)
        missing_data.extend(
            MissingData(
                field="research",
                reason=f"Research failed: {failure}",
                severity="warning",
            )
            for failure in provider_failures
        )
        lookup_statuses: list[EntityStatus] = []
        if form_input.competitors:
            requested_names = list(dict.fromkeys(
                name.strip()
                for name in form_input.competitors[:requested_count]
                if name.strip()
            ))
            existing_slugs = {
                self._slugify(competitor.name)
                for competitor in result.competitors
            }
            missing_names = [
                name for name in requested_names
                if self._slugify(name) not in existing_slugs
            ]
            outcomes = await asyncio.gather(
                *[
                    self._lookup_entity_outcome(
                        name, form_input.industry, "profile"
                    )
                    for name in missing_names
                ],
                return_exceptions=True,
            )
            for name, outcome in zip(missing_names, outcomes):
                if isinstance(outcome, asyncio.CancelledError):
                    raise outcome
                slug = self._slugify(name)
                if isinstance(outcome, BaseException):
                    reason = f"Competitor lookup failed for {name}: {outcome}"
                    lookup_statuses.append(
                        EntityStatus(
                            id=slug,
                            name=name,
                            status="failed",
                            missing_fields=["provider lookup failed"],
                            source="web",
                        )
                    )
                elif outcome.competitor is None:
                    reason = outcome.reason
                    lookup_statuses.append(
                        EntityStatus(
                            id=slug,
                            name=name,
                            status="failed",
                            missing_fields=[outcome.status],
                            source="web",
                        )
                    )
                else:
                    retrieved = self._lookup_to_competitor(outcome.competitor)
                    retrieved.status = (
                        "partial" if outcome.status != "complete" else "complete"
                    )
                    result.competitors.append(retrieved)
                    if outcome.reason:
                        reason = outcome.reason
                        lookup_statuses.append(
                            EntityStatus(
                                id=retrieved.id,
                                name=retrieved.name,
                                status="partial",
                                missing_fields=[outcome.status, outcome.reason],
                                source="web",
                                lookupConfidence=outcome.competitor.lookupConfidence,
                            )
                        )
                    else:
                        reason = ""
                result.sources = self._merge_sources(
                    result.sources,
                    outcome.competitor.sources
                    if not isinstance(outcome, BaseException)
                    and outcome.competitor is not None
                    else [],
                )
                if reason:
                    missing_data.append(
                        MissingData(
                            field=f"competitors[{name}]",
                            reason=reason,
                            severity="warning",
                        )
                    )

        # Enforce company limit on results and track per-entity status.
        result = self._enforce_company_limit(result, requested_count)

        # Derive charts from the real data (PARSER.md §10).
        derived_charts, derived_names = self._derive_charts(result)
        if derived_charts:
            result.charts = result.charts + derived_charts
        research_meta = result.metadata.research or {}
        for graph in research_meta.get("graphs") or []:
            if not isinstance(graph, dict):
                continue
            title = str(graph.get("title") or "").strip()
            if title and title not in derived_names:
                derived_names.append(title)

        entity_statuses = self._track_entity_statuses(result, form_input)
        for lookup_status in lookup_statuses:
            existing_status = next(
                (
                    item
                    for item in entity_statuses["competitors"]
                    if item.id == lookup_status.id
                ),
                None,
            )
            if existing_status is None:
                entity_statuses["competitors"].append(lookup_status)
                continue
            existing_status.status = lookup_status.status
            existing_status.missing_fields = list(dict.fromkeys(
                existing_status.missing_fields + lookup_status.missing_fields
            ))
            existing_status.source = lookup_status.source
            existing_status.lookupConfidence = lookup_status.lookupConfidence

        # Build missing-data report from parser gaps + validation.
        missing_data.extend(
            self._validate_result_fields(result, requested_count)
        )

        # Determine overall status.
        status = self._determine_status(result, missing_data)

        # Build compact context update for the parser.
        context_update = self._build_context_update(
            form_input,
            result,
            requested_count,
            research_metadata=result.metadata.research,
        )

        # Result counts for UI.
        retrieved = len(result.competitors)
        valid = sum(
            1
            for c in entity_statuses.get("competitors", [])
            if c.status in ("complete", "partial")
        )
        counts = ResultCounts(
            requested=requested_count,
            retrieved=retrieved,
            valid=valid,
            displayed=valid,
        )

        return ParserOutput(
            intent="bootstrap",
            status=status,
            data=result,
            missing_data=missing_data,
            context_update=context_update,
            result_counts=counts,
            operations_performed=(
                parser_input.requested_operations
                or ["extract", "infer", "calculate", "normalize"]
            ),
            entity_statuses=entity_statuses,
            derived_data=DerivedData(
                charts_generated=derived_names,
                calculations_performed=["marketShare_normalization"],
            ),
            ui_state=UIState(
                active_tab="overview",
                highlighted_entities=[],
                result_counts=counts,
            ),
        )

    async def _exec_question(self, parser_input: ParserInput) -> ParserOutput:
        """Answer a question — from context, or via §5 lookups.

        `follow-up` is an alias for this intent (§4.3).
        """
        resolved = await self._resolve_entities(parser_input)
        entities = resolved.entities
        current = parser_input.current_analysis
        message = parser_input.message or ""

        if not resolved.attempted:
            # Pure context question (§4.3: "If it references existing
            # context → answer from context"). No research calls.
            chat_result = await self.chat(
                session_id=parser_input.session_id,
                message=message,
                current_analysis=current,
            )
            answer = AnswerBlock(
                summary=chat_result.answer,
                competitors=entities,
                comparedTo=[],
                question=message or None,
                sources=chat_result.sources,
                research=chat_result.research_context,
            )
            counts = ResultCounts(
                requested=len(resolved.mentions),
                retrieved=len(entities),
                valid=len(entities),
                displayed=len(entities),
            )
            return ParserOutput(
                intent=parser_input.intent,
                status="success" if chat_result.answer else "partial",
                data=self._analysis_from_dict(current),
                answer=answer,
                missing_data=resolved.missing_data,
                context_update=self._context_from_dict(resolved.context_update),
                result_counts=counts,
                operations_performed=["extract", "infer"],
                entity_statuses={
                    "competitors": self._lookup_entity_statuses(entities)
                },
                ui_state=UIState(result_counts=counts),
            )

        # Lookup question — build the §5.2 answer block.
        if parser_input.intent == "compare":
            primary, compared = entities[:1], entities[1:]
        else:
            primary, compared = entities, []

        summary = ""
        if len(entities) == 1:
            summary = entities[0].profile.description
        elif entities:
            summary = await self._compare_summary(
                entities, current, parser_input.session_id
            )

        all_sources: list[Source] = []
        for e in entities:
            all_sources.extend(e.sources)

        # If the user asked for a specific metric and the evidence
        # did not yield it, report the field as unavailable in the
        # existing missing_data contract — never invent a value
        # to make the response look complete (§11).
        metric_gap = self._requested_metric_gap(
            _detect_metric(message), entities
        )
        missing = list(resolved.missing_data)
        if metric_gap is not None:
            missing.append(metric_gap)

        counts = ResultCounts(
            requested=len(resolved.mentions),
            retrieved=len(entities),
            valid=sum(
                1
                for s in self._lookup_entity_statuses(entities)
                if s.status in ("complete", "partial")
            ),
            displayed=len(entities),
        )
        answer_research = self._research_context_from_analysis(current)
        if not answer_research and isinstance(resolved.context_update, dict):
            answer_research = self._research_context_from_analysis(
                {"metadata": resolved.context_update}
            )
        return ParserOutput(
            intent=parser_input.intent,
            status="partial" if missing else "success",
            data=self._analysis_from_dict(current),
            answer=AnswerBlock(
                summary=summary,
                competitors=primary,
                comparedTo=compared,
                question=message or None,
                sources=all_sources,
                research=answer_research,
            ),
            missing_data=missing,
            context_update=self._context_from_dict(resolved.context_update),
            evicted_entities=resolved.evicted,
            result_counts=counts,
            operations_performed=["extract", "infer", "normalize"],
            entity_statuses={
                "competitors": self._lookup_entity_statuses(entities)
            },
            ui_state=UIState(
                active_tab="competitors", result_counts=counts
            ),
        )

    async def _exec_structured_action(
        self,
        parser_input: ParserInput,
    ) -> ParserOutput:
        """Retrieve only missing, competitor-specific action information."""
        action = parser_input.action
        current = parser_input.current_analysis or {}
        if action is None:
            raise ValueError("A structured action is required.")

        entity = action.entity.strip()
        target = (action.target or "").strip()
        requested_names = [entity]
        if action.action == "compare_competitors":
            if target:
                requested_names.append(target)
            else:
                return self._action_missing_result(
                    parser_input,
                    "comparison",
                    "Choose another competitor to compare.",
                )

        profile = current.get("profile")
        profile = profile if isinstance(profile, dict) else {}
        business = (
            profile.get("business_name")
            or profile.get("businessName")
            or current.get("businessName")
            or ""
        )
        known_names = {
            self._slugify(str(name))
            for name in profile.get("competitors", []) or []
            if isinstance(name, str) and name.strip()
        }
        known_names.update(
            self._slugify(str(competitor.get("name")))
            for competitor in current.get("competitors", []) or []
            if isinstance(competitor, dict) and competitor.get("name")
        )
        if any(self._slugify(name) not in known_names for name in requested_names):
            unsupported = next(
                name
                for name in requested_names
                if self._slugify(name) not in known_names
            )
            return self._action_missing_result(
                parser_input,
                f"competitors[{unsupported}]",
                (
                    f"No saved competitor profile or source evidence exists for "
                    f"{unsupported}; this action did not search for the business "
                    f"itself ({business or 'unnamed business'})."
                ),
            )

        metric_by_action = {
            "show_pricing": "pricing",
            "show_market_share": "market_share",
            "show_growth": "profile",
        }
        metric = metric_by_action.get(action.action, "profile")
        outcomes = await asyncio.gather(
            *[
                self._lookup_entity_outcome(name, self._industry_from(
                    parser_input.context_update, current
                ), metric, parser_input.session_id)
                for name in requested_names
            ],
            return_exceptions=True,
        )

        retrieved: list[LookupCompetitor] = []
        missing: list[MissingData] = []
        statuses: list[EntityStatus] = []
        for name, outcome in zip(requested_names, outcomes):
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
            if isinstance(outcome, BaseException):
                missing.append(
                    MissingData(
                        field=f"competitors[{name}]",
                        reason=f"Lookup failed for {name}: {outcome}",
                        severity="warning",
                    )
                )
                statuses.append(EntityStatus(
                    id=self._slugify(name),
                    name=name,
                    status="failed",
                    missing_fields=["provider_failed"],
                    source="web",
                ))
                continue
            if outcome.competitor is None:
                missing.append(
                    MissingData(
                        field=f"competitors[{name}]",
                        reason=outcome.reason,
                        severity="warning",
                    )
                )
                statuses.append(EntityStatus(
                    id=self._slugify(name),
                    name=name,
                    status="failed",
                    missing_fields=[outcome.status],
                    source="web",
                ))
                continue
            retrieved.append(outcome.competitor)
            if outcome.reason:
                missing.append(
                    MissingData(
                        field=f"competitors[{name}]",
                        reason=outcome.reason,
                        severity="warning",
                    )
                )
            statuses.append(EntityStatus(
                id=outcome.competitor.id,
                name=outcome.competitor.name,
                status="partial" if outcome.status != "complete" else "complete",
                missing_fields=[outcome.status] if outcome.reason else [],
                source="web",
                lookupConfidence=outcome.competitor.lookupConfidence,
            ))

        evidence: list[EvidenceItem] = []
        for competitor in retrieved:
            p = competitor.profile
            evidence_before = len(evidence)
            if action.action == "show_pricing":
                if p.pricingTier and p.pricingTier.lower() != "unknown":
                    evidence.append(EvidenceItem(
                        label=f"{competitor.name} pricing",
                        detail=p.pricingTier,
                    ))
                else:
                    missing.append(MissingData(
                        field=f"competitors[{competitor.name}].pricing",
                        reason="No verified pricing details were found in the retrieved sources.",
                        severity="info",
                    ))
            elif action.action == "show_market_position":
                if p.marketPosition:
                    evidence.append(EvidenceItem(
                        label=f"{competitor.name} position",
                        detail=p.marketPosition,
                    ))
                if p.marketShare is not None:
                    evidence.append(EvidenceItem(
                        label=f"{competitor.name} market share",
                        detail=f"{p.marketShare}%",
                    ))
                if p.growthRate is not None:
                    evidence.append(EvidenceItem(
                        label=f"{competitor.name} growth",
                        detail=f"{p.growthRate}%",
                    ))
            elif action.action == "show_weaknesses":
                evidence.extend(EvidenceItem(
                    label=f"{competitor.name} weakness",
                    detail=detail,
                ) for detail in p.weaknesses)
            elif action.action == "show_strengths":
                evidence.extend(EvidenceItem(
                    label=f"{competitor.name} strength",
                    detail=detail,
                ) for detail in p.strengths)
            elif p.description:
                evidence.append(EvidenceItem(
                    label=competitor.name,
                    detail=p.description,
                ))
            if len(evidence) == evidence_before and action.action in {
                "show_market_position",
                "show_market_share",
                "show_growth",
                "show_weaknesses",
                "show_strengths",
            }:
                missing.append(MissingData(
                    field=f"competitors[{competitor.name}].{action.action}",
                    reason=(
                        f"No verified {action.action.replace('_', ' ')} information "
                        "was found in the retrieved sources."
                    ),
                    severity="info",
                ))

        sources = self._merge_sources(
            [],
            [source for competitor in retrieved for source in competitor.sources],
        )
        if action.action == "show_sources" and not sources:
            missing.append(MissingData(
                field="sources",
                reason="No supporting sources were returned for this action.",
                severity="warning",
            ))
        if not retrieved and not missing:
            missing.append(MissingData(
                field=action.action,
                reason="No usable information was returned for this action.",
                severity="warning",
            ))

        answer_competitors = retrieved[:1] if action.action == "compare_competitors" else retrieved
        compared = retrieved[1:] if action.action == "compare_competitors" else []
        summary = (
            f"Retrieved {len(retrieved)} of {len(requested_names)} requested competitor profiles."
            if retrieved
            else f"No additional sourced information is available for {entity}."
        )
        counts = ResultCounts(
            requested=len(requested_names),
            retrieved=len(retrieved),
            valid=sum(
                1 for item in statuses if item.status in ("complete", "partial")
            ),
            displayed=len(retrieved),
        )
        return ParserOutput(
            intent=parser_input.intent,
            status="partial" if missing else "success",
            data=self._analysis_from_dict(current),
            answer=AnswerBlock(
                summary=summary,
                competitors=answer_competitors,
                comparedTo=compared,
                question=action.action,
                evidence=evidence,
                sources=sources,
            ),
            missing_data=missing,
            context_update=self._context_from_dict(parser_input.context_update),
            result_counts=counts,
            operations_performed=["retrieve", "normalize"],
            entity_statuses={"competitors": statuses},
            ui_state=UIState(result_counts=counts),
        )

    def _action_missing_result(
        self,
        parser_input: ParserInput,
        field: str,
        reason: str,
    ) -> ParserOutput:
        """Return a quick, explicit missing-data result without an LLM call."""
        counts = ResultCounts(requested=1)
        return ParserOutput(
            intent=parser_input.intent,
            status="partial",
            data=self._analysis_from_dict(parser_input.current_analysis),
            answer=AnswerBlock(
                summary="The requested action has no supporting data in the current analysis."
            ),
            missing_data=[MissingData(field=field, reason=reason, severity="warning")],
            context_update=self._context_from_dict(parser_input.context_update),
            result_counts=counts,
            operations_performed=["inspect_context"],
            ui_state=UIState(result_counts=counts),
        )

    async def _exec_refine(self, parser_input: ParserInput) -> ParserOutput:
        """Modify existing data (add/remove competitor)."""
        message = (parser_input.message or "").lower()
        current = parser_input.current_analysis
        context = parser_input.context_update

        mentions = self._extract_company_mentions(
            parser_input.message or "", context, current
        )
        is_removal = any(
            w in message
            for w in ("remove", "delete", "drop", "exclude", "without")
        )

        if is_removal:
            # Remove named entities from the active set and the data.
            removed: list[str] = []
            data = self._analysis_from_dict(current)
            for company in mentions:
                slug = self._slugify(company)
                data.competitors = [
                    c
                    for c in data.competitors
                    if (c.id or self._slugify(c.name)) != slug
                ]
                removed.append(slug)
            ctx = self._mutable_context(context)
            entities = dict(ctx.get("entities") or {})
            active = [
                str(s)
                for s in entities.get("competitors") or []
                if s not in removed
            ]
            entities["competitors"] = active
            ctx["entities"] = entities
            counts = ResultCounts(
                requested=len(mentions),
                retrieved=len(active),
                valid=len(data.competitors),
                displayed=len(data.competitors),
            )
            return ParserOutput(
                intent="refine",
                status="success" if removed else "partial",
                data=data,
                missing_data=(
                    []
                    if removed
                    else [
                        MissingData(
                            field="refine",
                            reason="No named competitors found to remove",
                            severity="warning",
                        )
                    ]
                ),
                context_update=self._context_from_dict(ctx),
                result_counts=counts,
                operations_performed=["extract", "normalize"],
                entity_statuses=self._track_entity_statuses(data),
            )

        # Addition (or update): look up new companies (§5 flow),
        # merge into the current data, enforce the 3-company cap.
        resolved = await self._resolve_entities(parser_input)
        data = self._analysis_from_dict(current)
        for lc in resolved.looked_up:
            comp = self._lookup_to_competitor(lc)
            if all(
                (c.id or self._slugify(c.name)) != (comp.id or self._slugify(comp.name))
                for c in data.competitors
            ):
                data.competitors.append(comp)

        # _resolve_entities already capped the active set (and
        # recorded evictions) in its context write-back. Mirror
        # that same set onto the merged data instead of evicting
        # a second time.
        active_slugs = {
            str(s)
            for s in (
                (resolved.context_update or {}).get("entities")
                or {}
            ).get("competitors")
            or []
        }
        if active_slugs:
            data.competitors = [
                c
                for c in data.competitors
                if (c.id or self._slugify(c.name)) in active_slugs
            ]
        evicted = resolved.evicted

        counts = ResultCounts(
            requested=len(resolved.mentions),
            retrieved=len(data.competitors),
            valid=sum(
                1
                for s in self._track_entity_statuses(data)["competitors"]
                if s.status in ("complete", "partial")
            ),
            displayed=len(data.competitors),
        )
        return ParserOutput(
            intent="refine",
            status="partial" if resolved.missing_data else "success",
            data=data,
            answer=AnswerBlock(
                summary=(
                    "Added "
                    + ", ".join(e.name for e in resolved.looked_up)
                    if resolved.looked_up
                    else ""
                ),
                competitors=resolved.looked_up,
                sources=[
                    s for e in resolved.looked_up for s in e.sources
                ],
            )
            if resolved.looked_up
            else None,
            missing_data=resolved.missing_data,
            context_update=self._context_from_dict(resolved.context_update),
            evicted_entities=evicted,
            result_counts=counts,
            operations_performed=["extract", "infer", "normalize"],
            entity_statuses=self._track_entity_statuses(data),
        )

    async def _exec_compare(self, parser_input: ParserInput) -> ParserOutput:
        """Generate a side-by-side comparison (§4.3, §5.2)."""
        resolved = await self._resolve_entities(parser_input)
        entities = resolved.entities
        current = parser_input.current_analysis

        summary = ""
        if entities:
            summary = await self._compare_summary(
                entities, current, parser_input.session_id
            )

        all_sources: list[Source] = []
        for e in entities:
            all_sources.extend(e.sources)

        counts = ResultCounts(
            requested=len(resolved.mentions),
            retrieved=len(entities),
            valid=len(entities),
            displayed=len(entities),
        )
        return ParserOutput(
            intent="compare",
            status="partial" if resolved.missing_data else "success",
            data=self._analysis_from_dict(current),
            answer=AnswerBlock(
                summary=summary,
                competitors=entities[:1],
                comparedTo=entities[1:],
                sources=all_sources,
            ),
            missing_data=resolved.missing_data,
            context_update=self._context_from_dict(resolved.context_update),
            evicted_entities=resolved.evicted,
            result_counts=counts,
            operations_performed=["extract", "calculate", "normalize"],
            entity_statuses={
                "competitors": self._lookup_entity_statuses(entities)
            },
        )

    async def _exec_explain(self, parser_input: ParserInput) -> ParserOutput:
        """Drill into a single data point (§4.3, §5.2)."""
        message = parser_input.message or ""
        current = parser_input.current_analysis
        try:
            expl = await self.model_client.explain(
                message, current, session_id=parser_input.session_id
            )
        except LLMError as e:
            logger.warning("explain_failed", error=str(e))
            expl = {}

        evidence = [
            EvidenceItem(
                label=str(e.get("label") or ""),
                detail=str(e.get("detail") or ""),
            )
            for e in expl.get("evidence") or []
            if isinstance(e, dict)
        ]
        explanation = str(expl.get("explanation") or "")
        counts = ResultCounts(requested=1, retrieved=1 if explanation else 0,
                              valid=1 if explanation else 0,
                              displayed=1 if explanation else 0)
        return ParserOutput(
            intent="explain",
            status="success" if explanation else "partial",
            data=self._analysis_from_dict(current),
            answer=AnswerBlock(
                question=message or None,
                explanation=explanation or None,
                evidence=evidence,
            ),
            missing_data=(
                []
                if explanation
                else [
                    MissingData(
                        field="explanation",
                        reason="No explanation generated",
                        severity="warning",
                    )
                ]
            ),
            context_update=self._context_from_dict(parser_input.context_update),
            result_counts=counts,
            operations_performed=["infer"],
        )

    async def _exec_regenerate(self, parser_input: ParserInput) -> ParserOutput:
        """Regenerate a specific section (re-run bootstrap)."""
        # Regeneration is a fresh bootstrap with the same input.
        output = await self._exec_bootstrap(parser_input)
        # Preserve the original intent in the output.
        output.intent = "regenerate"
        return output

    # ── §5 "Ask About Any Company" flow ────────────────────────
    async def _resolve_entities(
        self, parser_input: ParserInput
    ) -> _ResolvedEntities:
        """Resolve every company named in the message.

        Each named entity is either `in_context` (cached profile
        from the current analysis or the 24h evicted-profile cache)
        or `needs_lookup` (fresh research search → LangGraph
        extraction). Lookups run in parallel, capped at
        `_MAX_LOOKUP_BUDGET` research searches per request (§12).
        """
        message = parser_input.message or ""
        context = parser_input.context_update
        current = parser_input.current_analysis
        industry = self._industry_from(context, current)

        resolved = _ResolvedEntities(context_update=context)

        # 1. Resolve entities from the message (§5.1 step 1).
        mentions = self._extract_company_mentions(message, context, current)
        reference = self._resolve_reference(message, context, current)
        if reference and reference not in mentions:
            mentions.append(reference)
        resolved.mentions = mentions

        # 2. Classify each entity as in-context or needs-lookup.
        to_lookup: list[str] = []
        seen_slugs: set[str] = set()
        for company in mentions:
            slug = self._slugify(company)
            # The same company can surface as a raw name, a
            # quoted name and a slug-reconstructed name —
            # classify each slug once.
            if not slug or slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            profile = self._profile_from_current(current, slug)
            if profile is None:
                cached = self._evicted_cache_get(slug)
                if cached is not None:
                    profile = cached
            if profile is not None:
                resolved.in_context.append(
                    self._to_lookup_competitor(slug, company, profile, "context")
                )
            else:
                to_lookup.append(company)

        if not to_lookup:
            return resolved
        resolved.attempted = True

        # Preserve what the user actually asked for: a market-share
        # question must drive a market-share research query, not a
        # generic profile search (§7 entity/question alignment).
        metric = _detect_metric(message)
        if metric != "profile":
            log = logger.bind(metric=metric)
            log.info("lookup_metric_detected")

        # 3. Look up each needs-lookup entity (§5.1 steps 2-3),
        #    in parallel, under the lookup budget.
        budget = to_lookup[:_MAX_LOOKUP_BUDGET]
        results = await asyncio.gather(
            *[
                self._lookup_entity(
                    c, industry, metric, parser_input.session_id
                )
                for c in budget
            ],
            return_exceptions=True,
        )
        for company, res in zip(budget, results):
            if isinstance(res, BaseException):
                logger.warning(
                    "lookup_failed", company=company, error=str(res)
                )
                resolved.missing_data.append(
                    MissingData(
                        field=f"competitors[{company}]",
                        reason=f"Lookup failed for {company}: {res}",
                        severity="warning",
                    )
                )
                continue
            if res is None:
                # Research module never returned usable sources — the
                # entity failed. Skip it and report (§7.2 failure
                # isolation). Cause is genuinely ambiguous
                # (transport timeout, upstream-reported failure,
                # or zero results — search flakiness was
                # observed to be transient), so the report names
                # all three instead of guessing "timeout".
                resolved.missing_data.append(
                    MissingData(
                        field=f"competitors[{company}]",
                        reason=(
                            f"No sources found for {company} after "
                            f"{_LOOKUP_RESEARCH_RETRIES + 1} research "
                            f"attempts (timeout, upstream error, or "
                            f"no results)"
                        ),
                        severity="warning",
                    )
                )
                continue
            if (res.lookupConfidence is not None and res.lookupConfidence < 40) or len(
                res.sources
            ) < 2:
                # §5.1 step 3: low confidence or thin sourcing →
                # partial entity, reported in missing_data.
                resolved.missing_data.append(
                    MissingData(
                        field=f"competitors[{company}]",
                        reason=(
                            f"Partial data for {company} "
                            f"(confidence={res.lookupConfidence}, "
                            f"sources={len(res.sources)})"
                        ),
                        severity="warning",
                    )
                )
            resolved.looked_up.append(res)

        # 4. Write new entities back into the context, evicting
        #    the oldest active entity when the cap is hit (§5.1
        #    step 5, §8.4).
        if resolved.looked_up:
            resolved.context_update, resolved.evicted = (
                self._update_active_entities(
                    context, current, resolved.looked_up, parser_input
                )
            )
        return resolved

    async def _lookup_entity(
        self,
        company: str,
        industry: str,
        metric: str = "profile",
        session_id: str | None = None,
    ) -> LookupCompetitor | None:
        """Compatibility wrapper for normal question lookups."""
        outcome = await self._lookup_entity_outcome(
            company, industry, metric, session_id
        )
        return outcome.competitor

    async def _lookup_entity_outcome(
        self,
        company: str,
        industry: str,
        metric: str = "profile",
        session_id: str | None = None,
    ) -> _LookupOutcome:
        try:
            async with asyncio.timeout(_LOOKUP_OPERATION_TIMEOUT_S):
                return await self._run_lookup_entity(
                    company, industry, metric, session_id
                )
        except TimeoutError:
            return _LookupOutcome(
                status="timed_out",
                reason=f"Competitor lookup timed out for {company}.",
            )

    async def _run_lookup_entity(
        self,
        company: str,
        industry: str,
        metric: str = "profile",
        session_id: str | None = None,
    ) -> _LookupOutcome:
        """Look up a single company (§5.1 steps 2-3).

        Research search (2 retries / 1s) → LangGraph extraction
        (2 retries / 500ms, fallback: raw sources only). The outcome
        distinguishes an empty search from provider, timeout, and
        malformed-response failures while retaining usable evidence.
        """
        log = logger.bind(company=company, metric=metric)

        sources: list[dict[str, Any]] = []
        search_succeeded = False
        search_errors: list[str] = []
        loop_start = time.monotonic()
        for attempt in range(_LOOKUP_RESEARCH_RETRIES + 1):
            if attempt > 0 and (
                time.monotonic() - loop_start + LOOKUP_HTTP_TIMEOUT_S
                > _LOOKUP_RESEARCH_BUDGET_S
            ):
                # Budget cannot fit another full attempt — remaining
                # retries would push the request past platform
                # limits. Report what failed instead.
                log.warning(
                    "lookup_research_budget_exhausted",
                    attempts_left=_LOOKUP_RESEARCH_RETRIES - attempt + 1,
                )
                break
            try:
                sources = await self.research_client.search_company(
                    company, industry, metric
                )
                search_succeeded = True
                break
            except ResearchError as e:
                search_errors.append(str(e))
                log.warning(
                    "lookup_research_failed",
                    attempt=attempt,
                    error=str(e),
                )
                if attempt < _LOOKUP_RESEARCH_RETRIES:
                    await asyncio.sleep(_LOOKUP_RESEARCH_DELAY_S)
        if not sources:
            if search_succeeded:
                return _LookupOutcome(
                    status="not_found",
                    reason=f"No usable sources found for {company}.",
                )
            timed_out = bool(search_errors) and all(
                "timeout" in error.lower() or "timed out" in error.lower()
                for error in search_errors
            )
            status = "timed_out" if timed_out else "provider_failed"
            reason = (
                f"Research timed out while researching {company}."
                if timed_out
                else f"Research failed while researching {company}: "
                f"{search_errors[-1] if search_errors else 'no usable response'}"
            )
            return _LookupOutcome(status=status, reason=reason)
        if not isinstance(sources, list):
            return _LookupOutcome(
                status="malformed",
                reason=f"Research returned malformed sources for {company}.",
            )
        valid_sources = [
            source for source in sources
            if isinstance(source, dict) and isinstance(source.get("url"), str) and source["url"]
        ]
        if not valid_sources:
            return _LookupOutcome(
                status="malformed",
                reason=f"Research returned unusable sources for {company}.",
            )
        sources = valid_sources

        profile: dict[str, Any] | None = None
        extraction_errors: list[str] = []
        malformed_profile = False
        for attempt in range(_LOOKUP_LLM_RETRIES + 1):
            try:
                extracted = await self.model_client.extract_profile(
                    company, industry, sources, session_id=session_id
                )
                if not isinstance(extracted, dict):
                    malformed_profile = True
                    break
                profile = extracted
                break
            except LLMError as e:
                extraction_errors.append(str(e))
                log.warning(
                    "lookup_extract_failed",
                    attempt=attempt,
                    error=str(e),
                )
                if attempt < _LOOKUP_LLM_RETRIES:
                    await asyncio.sleep(_LOOKUP_LLM_DELAY_S)
        extraction_failed = profile is None and bool(extraction_errors)
        if profile is None:
            # §7.1 fallback: raw sources only — partial entity.
            profile = {
                "name": company,
                "description": (
                    sources[0].get("snippet", "") if sources else ""
                ),
                "confidence": 0,
                "sourceCount": len(sources),
            }

        if malformed_profile or extraction_failed:
            profile = {
                "name": company,
                "description": sources[0].get("snippet", ""),
                "confidence": 0,
                "sourceCount": len(sources),
            }
        malformed_fields: list[str] = []
        for key in (
            "name", "description", "pricingTier", "pricing_tier",
            "marketPosition", "market_position", "funding", "founded", "hq",
        ):
            value = profile.get(key)
            if value is not None and not isinstance(value, str):
                malformed_fields.append(key)
                if key == "description":
                    profile[key] = sources[0].get("snippet", "")
                elif key != "name":
                    profile[key] = ""
                else:
                    profile[key] = company
        for key in ("strengths", "weaknesses"):
            values = profile.get(key)
            if values is None:
                profile[key] = []
            elif not isinstance(values, list):
                malformed_fields.append(key)
                profile[key] = []
            else:
                valid_values = [value for value in values if isinstance(value, str)]
                if len(valid_values) != len(values):
                    malformed_fields.append(key)
                profile[key] = valid_values
        for key in ("marketShare", "market_share", "growthRate", "growth_rate"):
            value = profile.get(key)
            if value is not None and (
                isinstance(value, bool)
                or not isinstance(value, (int, float, str))
                or isinstance(value, str) and not value.strip()
            ):
                malformed_fields.append(key)
                profile[key] = None
        profile["sources"] = sources
        profile["confidence"] = clamp_score(profile.get("confidence"))
        profile["sourceCount"] = int(
            self._to_float(profile.get("sourceCount"), len(sources))
        )
        name = str(profile.get("name") or company)
        slug = self._slugify(name) or self._slugify(company)
        competitor = self._to_lookup_competitor(slug, name, profile, "web")
        if malformed_profile:
            return _LookupOutcome(
                status="malformed",
                competitor=competitor,
                reason=(
                    f"LangGraph returned malformed profile data for {company}; "
                    "source evidence was retained."
                ),
            )
        if malformed_fields:
            return _LookupOutcome(
                status="malformed",
                competitor=competitor,
                reason=(
                    f"LangGraph returned malformed fields for {company}: "
                    f"{', '.join(sorted(set(malformed_fields)))}; "
                    "valid profile fields and sources were retained."
                ),
            )
        if extraction_failed:
            return _LookupOutcome(
                status="provider_failed",
                competitor=competitor,
                reason=(
                    f"LangGraph profile extraction failed for {company}; "
                    f"retained available source evidence. {extraction_errors[-1]}"
                ),
            )
        if not competitor.profile.description:
            return _LookupOutcome(
                status="partial",
                competitor=competitor,
                reason=f"Profile details for {company} were incomplete.",
            )
        if (
            competitor.lookupConfidence is not None
            and competitor.lookupConfidence < 40
        ) or len(sources) < 2 or not competitor.profile.marketPosition:
            return _LookupOutcome(
                status="partial",
                competitor=competitor,
                reason=(
                    f"Partial data for {company} "
                    f"(confidence={competitor.lookupConfidence}, "
                    f"sources={len(sources)}, "
                    f"marketPosition={bool(competitor.profile.marketPosition)})."
                ),
            )
        return _LookupOutcome(status="complete", competitor=competitor)

    # ── Entity extraction & reference resolution ───────────────
    @staticmethod
    def _requested_metric_gap(
        metric: str, entities: list[LookupCompetitor]
    ) -> MissingData | None:
        """Report a user-requested metric as unavailable when the
        resolved entities carry no evidence-backed value for it.

        Mechanical check on the resolved profiles — the orchestrator
        neither guesses a value nor silently drops the question's
        data point (PARSER.md §11, ORCHESTRATOR.md §7).
        """
        if metric == "profile" or not entities:
            return None
        names = ", ".join(e.name for e in entities)
        if metric == "market_share":
            found = any(
                e.profile.marketShare is not None for e in entities
            )
            field, label = "marketShare", "market-share"
        elif metric == "pricing":
            # "unknown" is the extraction schema's explicit
            # no-data value (§5.1) — not real pricing evidence.
            found = any(
                e.profile.pricingTier
                and e.profile.pricingTier.lower() != "unknown"
                for e in entities
            )
            field, label = "pricingTier", "pricing"
        elif metric == "funding":
            found = any(e.profile.funding for e in entities)
            field, label = "funding", "funding"
        else:
            return None
        if found:
            return None
        return MissingData(
            field=field,
            reason=(
                f"No reliable {label} data found in sources "
                f"for {names}"
            ),
            severity="info",
        )

    def _extract_company_mentions(
        self,
        message: str,
        context_update: dict[str, Any] | None,
        current_analysis: dict[str, Any] | None,
    ) -> list[str]:
        """Extract company/brand mentions from a free-text message.

        Heuristic, in priority order:
          1. Quoted phrases ("tell me about \\"Fragante\\"")
          2. Names already known from the current analysis
          3. Context slugs matched against the slugified message
          4. Proper-noun sequences (capitalized word runs)
        """
        text = (message or "").strip()
        if not text:
            return []
        mentions: list[str] = []

        # 1. Quoted names.
        for quoted in re.findall(r'["\']([^"\']+)["\']', text):
            quoted = quoted.strip()
            if quoted and quoted not in mentions:
                mentions.append(quoted)

        # 2. Known competitor names from the current analysis.
        for name in self._known_competitor_names(current_analysis):
            if (
                len(name) > 1
                and name.lower() in text.lower()
                and name not in mentions
            ):
                mentions.append(name)

        # 3. Context slugs matched against the slugified message.
        slug_text = self._slugify(text)
        for slug in self._context_slugs(context_update):
            if slug and slug in slug_text:
                name = slug.replace("-", " ").title()
                if name not in mentions:
                    mentions.append(name)

        # 4. Proper-noun sequences: runs of capitalized words that
        #    are not sentence-initial (avoids "Tell"/"What" false
        #    positives) and not stopwords.
        known = {
            n.lower()
            for n in self._known_competitor_names(current_analysis)
        } | {
            s.lower()
            for s in self._context_slugs(context_update)
        }

        def _is_company_token(token: str) -> bool:
            """A capitalized token names an entity unless it is a
            stopword or a short all-caps acronym (SWOT, KPI) that
            is not a known entity."""
            lowered = token.lower().rstrip(".,;:!?")
            if lowered in _MESSAGE_STOPWORDS:
                return False
            if (
                token.isupper()
                and len(token.rstrip(".,;:!?")) <= _ACRONYM_MAX_LEN
                and lowered not in known
            ):
                return False
            return True

        tokens = re.findall(r"[A-Za-z][A-Za-z0-9&.'-]*", text)
        i = 0
        while i < len(tokens):
            if tokens[i][0].isupper() and _is_company_token(tokens[i]):
                j = i
                while (
                    j + 1 < len(tokens)
                    and tokens[j + 1][0].isupper()
                    and _is_company_token(tokens[j + 1])
                ):
                    j += 1
                if i > 0:  # skip sentence-initial words
                    # Strip sentence punctuation riding on the
                    # last token ("Spotify." → "Spotify") so the
                    # research query and relevance needle stay
                    # clean.
                    candidate = " ".join(tokens[i : j + 1]).rstrip(
                        ".,;:!?"
                    )
                    if 2 <= len(candidate) <= 60 and candidate not in mentions:
                        mentions.append(candidate)
                i = j + 1
            else:
                i += 1

        return mentions

    def _resolve_reference(
        self,
        message: str,
        context_update: dict[str, Any] | None,
        current_analysis: dict[str, Any] | None,
    ) -> str | None:
        """Resolve pronouns and relative references (§8.3).

        Returns the referenced company name, or None.
        """
        text = (message or "").lower()

        # "it" / "that one" → context.entities.focus
        if re.search(r"\b(it|that one|this one)\b", text):
            if isinstance(context_update, dict):
                focus = (context_update.get("entities") or {}).get(
                    "focus"
                )
                if focus:
                    return self._display_name(
                        str(focus), current_analysis
                    )

        # "the cheaper one" → lowest priceMonthly in the entity set
        if "cheaper" in text or "cheapest" in text:
            cheapest = self._cheapest_competitor(current_analysis)
            if cheapest:
                return cheapest

        # "the leader" → competitor with marketPosition == Leader
        if "leader" in text:
            leader = self._leader_competitor(current_analysis)
            if leader:
                return leader

        return None

    def _known_competitor_names(
        self, current_analysis: dict[str, Any] | None
    ) -> list[str]:
        if not isinstance(current_analysis, dict):
            return []
        names: list[str] = []
        for c in current_analysis.get("competitors") or []:
            if isinstance(c, dict):
                name = str(c.get("name") or "")
                if name and name not in names:
                    names.append(name)
        return names

    def _context_slugs(
        self, context_update: dict[str, Any] | None
    ) -> list[str]:
        if not isinstance(context_update, dict):
            return []
        entities = context_update.get("entities") or {}
        if not isinstance(entities, dict):
            return []
        return [str(s) for s in entities.get("competitors") or []]

    def _profile_from_current(
        self, current_analysis: dict[str, Any] | None, slug: str
    ) -> dict[str, Any] | None:
        """Find a competitor profile in the current analysis by slug."""
        if not isinstance(current_analysis, dict) or not slug:
            return None
        for c in current_analysis.get("competitors") or []:
            if not isinstance(c, dict):
                continue
            cid = str(c.get("id") or "")
            cname = str(c.get("name") or "")
            if cid == slug or self._slugify(cname) == slug:
                return c
        return None

    def _cheapest_competitor(
        self, current_analysis: dict[str, Any] | None
    ) -> str | None:
        """Company with the lowest numeric priceMonthly (§8.3)."""
        if not isinstance(current_analysis, dict):
            return None
        best_name: str | None = None
        best_price: float | None = None
        for pt in current_analysis.get("pricingTiers") or []:
            if not isinstance(pt, dict):
                continue
            price = pt.get("priceMonthly")
            if not isinstance(price, (int, float)):
                continue
            if best_price is None or float(price) < best_price:
                best_price = float(price)
                cid = str(pt.get("competitorId") or "")
                best_name = self._name_for_slug(cid, current_analysis)
        return best_name

    def _leader_competitor(
        self, current_analysis: dict[str, Any] | None
    ) -> str | None:
        """Company with marketPosition == Leader (§8.3)."""
        if not isinstance(current_analysis, dict):
            return None
        for c in current_analysis.get("competitors") or []:
            if isinstance(c, dict) and c.get("marketPosition") == "Leader":
                return str(c.get("name") or None)
        return None

    def _name_for_slug(
        self, slug: str, current_analysis: dict[str, Any]
    ) -> str | None:
        for c in current_analysis.get("competitors") or []:
            if isinstance(c, dict):
                if str(c.get("id") or "") == slug or self._slugify(
                    str(c.get("name") or "")
                ) == slug:
                    return str(c.get("name") or "")
        return slug.replace("-", " ").title() if slug else None

    def _display_name(
        self, slug: str, current_analysis: dict[str, Any] | None
    ) -> str:
        if isinstance(current_analysis, dict):
            for c in current_analysis.get("competitors") or []:
                if isinstance(c, dict):
                    if str(c.get("id") or "") == slug or self._slugify(
                        str(c.get("name") or "")
                    ) == slug:
                        return str(c.get("name") or slug)
        return slug.replace("-", " ").title()

    def _industry_from(
        self,
        context_update: dict[str, Any] | None,
        current_analysis: dict[str, Any] | None,
    ) -> str:
        if isinstance(context_update, dict):
            industry = (context_update.get("business") or {}).get("industry")
            if industry:
                return str(industry)
        if isinstance(current_analysis, dict):
            profile = current_analysis.get("profile")
            if isinstance(profile, dict) and profile.get("industry"):
                return str(profile["industry"])
            if current_analysis.get("industry"):
                return str(current_analysis["industry"])
        return ""

    # ── Context management (§8) ────────────────────────────────
    def _update_active_entities(
        self,
        context: dict[str, Any] | None,
        current_analysis: dict[str, Any] | None,
        looked_up: list[LookupCompetitor],
        parser_input: ParserInput,
    ) -> tuple[dict[str, Any], list[EvictedEntity]]:
        """Write looked-up entities into the compact context.

        The active set is capped at 3 competitors; when a 4th is
        added the oldest active entity is evicted, reported back,
        and its profile cached for 24h (§8.4).
        """
        ctx = self._mutable_context(context)
        entities = dict(ctx.get("entities") or {})
        active = [str(s) for s in entities.get("competitors") or []]
        evicted: list[EvictedEntity] = []

        profiles_by_slug: dict[str, dict[str, Any]] = {}
        for lc in looked_up:
            profiles_by_slug[lc.id] = self._profile_dict_from_lookup(lc)

        for lc in looked_up:
            if lc.id in active:
                continue
            active.append(lc.id)
            while len(active) > _MAX_DYNAMIC_COMPANIES:
                oldest = active.pop(0)
                evicted.append(
                    EvictedEntity(
                        id=oldest,
                        name=self._display_name(oldest, current_analysis),
                    )
                )
                # §8.4: evicted profiles stay cached for 24h.
                cached = self._profile_from_current(
                    current_analysis, oldest
                ) or profiles_by_slug.get(oldest)
                if cached is not None:
                    self._evicted_cache_set(oldest, cached)

        entities["competitors"] = active
        ctx["entities"] = entities

        business = dict(ctx.get("business") or {})
        if parser_input.form_input is not None:
            business["name"] = parser_input.form_input.business_name
            business["industry"] = parser_input.form_input.industry
            if parser_input.form_input.pricing:
                business["pricing"] = parser_input.form_input.pricing
            if parser_input.form_input.business_model:
                business["model"] = parser_input.form_input.business_model
        ctx["business"] = business

        result_meta = dict(ctx.get("result_meta") or {})
        result_meta["requested_count"] = parser_input.requested_count
        result_meta["retrieved_count"] = len(active)
        ctx["result_meta"] = result_meta

        return ctx, evicted

    @staticmethod
    def _mutable_context(
        context: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if not isinstance(context, dict):
            return {
                "version": 1,
                "business": {},
                "entities": {"competitors": [], "focus": None},
                "result_meta": {"requested_count": 3, "retrieved_count": 0, "filters": []},
                "constraints": {"included": [], "excluded": []},
                "keywords": [],
            }
        return dict(context)

    def _profile_dict_from_lookup(
        self, lc: LookupCompetitor
    ) -> dict[str, Any]:
        """Flatten a LookupCompetitor back into a competitor-shaped
        dict so it can be cached / merged like an in-context profile."""
        p = lc.profile
        return {
            "id": lc.id,
            "name": lc.name,
            "description": p.description,
            "pricingTier": p.pricingTier,
            "marketPosition": p.marketPosition,
            "marketShare": p.marketShare,
            "growthRate": p.growthRate,
            "strengths": p.strengths,
            "weaknesses": p.weaknesses,
            "funding": p.funding,
            "founded": p.founded,
            "hq": p.hq,
            "sources": [s.model_dump() for s in lc.sources],
        }

    def _evicted_cache_get(self, slug: str) -> dict[str, Any] | None:
        entry = _evicted_profile_cache.get(slug)
        if not entry:
            return None
        if time.time() - entry["cached_at"] > _EVICTED_TTL_S:
            _evicted_profile_cache.pop(slug, None)
            return None
        return entry["profile"]

    @staticmethod
    def _evicted_cache_set(slug: str, profile: dict[str, Any]) -> None:
        _evicted_profile_cache[slug] = {
            "profile": profile,
            "cached_at": time.time(),
        }

    # ── Validation & normalization (PARSER.md §4.1) ────────────
    def _normalize_result(self, result: AnalysisResult) -> AnalysisResult:
        """Apply §4.1 validation defaults and clamps in place."""
        self._normalize_market_share(result.competitors)
        for c in result.competitors:
            c.marketPosition = self._canon(
                c.marketPosition, MARKET_POSITIONS, "unknown"
            )
            if c.marketShare is not None:
                c.marketShare = max(0.0, min(100.0, c.marketShare))
            if c.growthRate is not None:
                c.growthRate = self._to_float(c.growthRate)
            if c.status not in ENTITY_STATUSES:
                c.status = "complete"
        for p in result.products:
            for f in p.features:
                if f.maturity:
                    f.maturity = self._canon(
                        f.maturity, MATURITY_LEVELS, "GA"
                    )
                if f.adoption is not None:
                    f.adoption = max(0.0, min(100.0, f.adoption))
        for mg in result.market_gaps:
            if mg.opportunityScore is not None:
                mg.opportunityScore = max(0.0, min(100.0, mg.opportunityScore))
            if mg.difficultyScore is not None:
                mg.difficultyScore = max(0.0, min(100.0, mg.difficultyScore))
        for ins in result.insights + result.recommendations:
            ins.category = self._canon(
                ins.category, INSIGHT_CATEGORIES, "Insight"
            )
            ins.impact = self._canon(ins.impact, IMPACT_LEVELS, "Medium")
            if ins.confidence is not None:
                ins.confidence = max(0.0, min(100.0, ins.confidence))
        for ap in result.action_plan:
            ap.priority = self._canon(ap.priority, PRIORITIES, "P1")
            ap.horizon = self._canon(ap.horizon, HORIZONS, "Next")
            ap.effort = self._canon(ap.effort, EFFORT_LEVELS, "Medium")
            ap.impact = self._canon(ap.impact, IMPACT_LEVELS, "Medium")
        for rep in result.reports:
            rep.type = self._canon(rep.type, REPORT_TYPES, "Executive Summary")
        for ch in result.charts:
            ch.kind = self._canon(ch.kind, CHART_KINDS, "bar")
        return result

    def _normalize_market_share(
        self, competitors: list[Competitor]
    ) -> None:
        """Clamp source-reported shares without rescaling them."""
        for competitor in competitors:
            if competitor.marketShare is not None:
                competitor.marketShare = max(
                    0.0, min(100.0, competitor.marketShare)
                )

    def _derive_charts(
        self, result: AnalysisResult
    ) -> tuple[list[ChartData], list[str]]:
        """Derive charts from real data (PARSER.md §10).

        Reported values produce bars. Relative pie charts are emitted
        only when their denominator is explicit or the categories sum
        to a complete distribution. Feature adoption is also grouped
        into competitor series when published values allow it.
        """
        charts: list[ChartData] = []
        names: list[str] = []
        colors = {c.id: c.logoColor for c in result.competitors}

        def entity_color(cid: str, fallback: str) -> str:
            return colors.get(cid) or self._color_for(fallback or cid)

        # Reported market shares are never rescaled. A pie is only
        # meaningful when the cited categories account for the whole market.
        if result.competitors and any(
            c.marketShare is not None and c.marketShare > 0
            for c in result.competitors
        ):
            points = [
                ChartPoint(
                    label=c.name,
                    value=c.marketShare,
                    color=entity_color(c.id, c.name),
                )
                for c in result.competitors
                if c.marketShare is not None
            ]
            charts.append(
                ChartData(
                    title="Market Share",
                    kind="bar",
                    xLabel="Competitor",
                    yLabel="Share (%)",
                    series=[
                        ChartSeries(
                            id="market-share",
                            name="Market Share",
                            color="#10a37f",
                            points=points,
                        )
                    ],
                )
            )
            names.append("marketShare")
            share_total = sum(point.value for point in points)
            if points and abs(share_total - 100.0) <= 1.0:
                charts.append(
                    ChartData(
                        title="Market Share Distribution",
                        kind="pie",
                        xLabel="Competitor",
                        yLabel="Share (%)",
                        series=[
                            ChartSeries(
                                id="market-share-pie",
                                name="Market Share",
                                color="#10a37f",
                                points=points,
                            )
                        ],
                    )
                )
                names.append("marketSharePie")

        # growthRate → bar + pie
        if result.competitors and any(
            c.growthRate is not None and c.growthRate != 0
            for c in result.competitors
        ):
            points = [
                ChartPoint(
                    label=c.name,
                    value=c.growthRate,
                    color=entity_color(c.id, c.name),
                )
                for c in result.competitors
                if c.growthRate is not None
            ]
            charts.append(
                ChartData(
                    title="Growth Rate",
                    kind="bar",
                    xLabel="Competitor",
                    yLabel="Growth (%)",
                    series=[
                        ChartSeries(
                            id="growth",
                            name="Growth Rate",
                            color="#3b82f6",
                            points=points,
                        )
                    ],
                )
            )
            names.append("growth")
            total_positive_growth = sum(
                point.value for point in points if point.value > 0
            )
            if len(points) > 1 and total_positive_growth > 0 and all(
                point.value >= 0 for point in points
            ):
                relative_points = [
                    ChartPoint(
                        label=point.label,
                        value=round(point.value / total_positive_growth * 100, 1),
                        color=point.color,
                    )
                    for point in points
                ]
                charts.append(
                    ChartData(
                        title="YoY Growth Share (Relative)",
                        kind="pie",
                        xLabel="Competitor",
                        yLabel="Relative growth contribution (%)",
                        series=[
                            ChartSeries(
                                id="growth-share-relative",
                                name="Relative Growth Share",
                                color="#3b82f6",
                                points=relative_points,
                            )
                        ],
                    )
                )
                names.append("growthShareRelative")

        # pricingTiers[].priceMonthly → bar + pie
        priced = [
            pt
            for pt in result.pricing_tiers
            if isinstance(pt.priceMonthly, (int, float))
        ]
        if priced:
            points = [
                ChartPoint(
                    label=pt.name,
                    value=float(pt.priceMonthly),
                    color=entity_color(pt.competitorId, pt.name),
                )
                for pt in priced
            ]
            charts.append(
                ChartData(
                    title="Pricing",
                    kind="bar",
                    xLabel="Tier",
                    yLabel="Monthly (₹)",
                    series=[
                        ChartSeries(
                            id="pricing",
                            name="Monthly Price",
                            color="#8b5cf6",
                            points=points,
                        )
                    ],
                )
            )
            names.append("pricing")
            total_price = sum(point.value for point in points if point.value > 0)
            if len(points) > 1 and total_price > 0 and all(
                point.value >= 0 for point in points
            ):
                relative_prices = [
                    ChartPoint(
                        label=point.label,
                        value=round(point.value / total_price * 100, 1),
                        color=point.color,
                    )
                    for point in points
                ]
                charts.append(
                    ChartData(
                        title="Relative Pricing Share",
                        kind="pie",
                        xLabel="Tier",
                        yLabel="Share of listed price values (%)",
                        series=[ChartSeries(
                            id="pricing-share-relative",
                            name="Relative Price Share",
                            color="#8b5cf6",
                            points=relative_prices,
                        )],
                    )
                )
                names.append("pricingShareRelative")

        # Comparable 50 ml EDP product prices can power a like-for-like
        # market overview chart without mixing package sizes or categories.
        comparable_prices: dict[str, list[float]] = {}
        for product in result.products:
            label = f"{product.name} {product.category}".casefold()
            if (
                product.startingPrice is not None
                and re.search(r"\b50\s*ml\b", label)
                and re.search(r"\bedp\b", label)
            ):
                comparable_prices.setdefault(
                    product.competitorId or product.name, []
                ).append(product.startingPrice)
        if comparable_prices:
            competitor_names = {
                competitor.id: competitor.name for competitor in result.competitors
            }
            average_points = [
                ChartPoint(
                    label=competitor_names.get(cid, cid),
                    value=round(sum(values) / len(values), 2),
                    color=entity_color(cid, cid),
                )
                for cid, values in comparable_prices.items()
            ]
            if average_points:
                charts.append(ChartData(
                    title="Average 50ml EDP Price",
                    kind="bar",
                    xLabel="Competitor",
                    yLabel="Price (₹)",
                    series=[ChartSeries(
                        id="average-50ml-edp-price",
                        name="Average 50ml EDP price",
                        color="#64748b",
                        points=average_points,
                    )],
                ))
                names.append("average50mlEdpPrice")

        # products[].features[].adoption → bar + pie
        feature_points: list[ChartPoint] = []
        for p in result.products:
            for f in p.features:
                if f.adoption is not None and f.adoption > 0:
                    feature_points.append(
                        ChartPoint(
                            label=f.name,
                            value=f.adoption,
                            color=entity_color(p.competitorId, f.name),
                        )
                    )
        if feature_points:
            charts.append(
                ChartData(
                    title="Feature Adoption",
                    kind="bar",
                    xLabel="Feature",
                    yLabel="Adoption (%)",
                    series=[
                        ChartSeries(
                            id="feature-adoption",
                            name="Adoption",
                            color="#f59e0b",
                            points=feature_points,
                        )
                    ],
                )
            )
            charts.append(
                ChartData(
                    title="Feature Adoption",
                    kind="pie",
                    xLabel="Feature",
                    yLabel="Adoption (%)",
                    series=[
                        ChartSeries(
                            id="feature-adoption-pie",
                            name="Adoption",
                            color="#f59e0b",
                            points=feature_points,
                        )
                    ],
                )
            )
            names.extend(["featureAdoption", "featureAdoptionPie"])

        # Multi-series line chart: competitor series share feature labels
        # where adoption was explicitly published; absent points stay absent.
        feature_points_by_competitor: dict[str, list[ChartPoint]] = {}
        product_names_by_competitor: dict[str, str] = {}
        for product in result.products:
            competitor_id = product.competitorId or product.name
            product_names_by_competitor.setdefault(competitor_id, product.name)
            feature_points_by_competitor.setdefault(competitor_id, []).extend(
                ChartPoint(
                    label=feature.name,
                    value=feature.adoption,
                    color=entity_color(product.competitorId, product.name),
                )
                for feature in product.features
                if feature.name and feature.adoption is not None
            )
        competitor_names = {
            competitor.id: competitor.name for competitor in result.competitors
        }
        feature_series = [
            ChartSeries(
                id=self._slugify(competitor_id),
                name=competitor_names.get(
                    competitor_id, product_names_by_competitor[competitor_id]
                ),
                color=entity_color(
                    competitor_id, product_names_by_competitor[competitor_id]
                ),
                points=points,
            )
            for competitor_id, points in feature_points_by_competitor.items()
            if points
        ]
        if len(feature_series) >= 2 and len({
            point.label for series in feature_series for point in series.points
        }) >= 2:
            charts.append(ChartData(
                title="Feature Adoption by Competitor",
                kind="line",
                xLabel="Feature",
                yLabel="Adoption (%)",
                series=feature_series,
            ))
            names.append("featureAdoptionByCompetitor")

        return charts, names

    # ── Status tracking ────────────────────────────────────────
    def _enforce_company_limit(
        self,
        result: AnalysisResult,
        limit: int,
    ) -> AnalysisResult:
        """Cap dynamically generated competitors at the limit.

        Never fabricates missing results to satisfy the limit.
        Preserves whatever was successfully retrieved.
        """
        effective_limit = min(max(limit, 1), _MAX_DYNAMIC_COMPANIES)
        if len(result.competitors) > effective_limit:
            result.competitors = result.competitors[:effective_limit]
        return result

    def _track_entity_statuses(
        self,
        result: AnalysisResult,
        form_input: FormInput | None = None,
    ) -> dict[str, list[EntityStatus]]:
        """Assign per-entity status based on field completeness."""
        form_competitors = [
            self._slugify(n) for n in (form_input.competitors if form_input else []) or []
        ]
        comp_statuses: list[EntityStatus] = []
        for comp in result.competitors:
            missing = self._missing_competitor_fields(comp)
            status = (
                "failed" if "name" in missing
                else "partial" if missing
                else "complete"
            )
            slug = comp.id or self._slugify(comp.name)
            comp_statuses.append(
                EntityStatus(
                    id=slug,
                    name=comp.name,
                    status=status,
                    missing_fields=missing,
                    source=(
                        "web"
                        if comp.explanation and comp.explanation.sources
                        else "context" if slug in form_competitors else "web"
                    ),
                    lookupConfidence=None,
                )
            )
        return {"competitors": comp_statuses}

    def _lookup_entity_statuses(
        self, entities: list[LookupCompetitor]
    ) -> list[EntityStatus]:
        """Per-entity statuses for looked-up / in-context entities."""
        statuses: list[EntityStatus] = []
        for e in entities:
            missing: list[str] = []
            p = e.profile
            if not p.description:
                missing.append("description")
            if not p.pricingTier:
                missing.append("pricingTier")
            if not p.marketPosition:
                missing.append("marketPosition")
            statuses.append(
                EntityStatus(
                    id=e.id,
                    name=e.name,
                    status="partial" if missing else "complete",
                    missing_fields=missing,
                    source=e.source,
                    lookupConfidence=e.lookupConfidence,
                )
            )
        return statuses

    def _missing_competitor_fields(self, comp: Competitor) -> list[str]:
        """List required fields that are missing or invalid."""
        missing: list[str] = []
        if not comp.name:
            missing.append("name")
        if not comp.description:
            missing.append("description")
        if comp.marketPosition not in _VALID_MARKET_POSITIONS:
            missing.append("marketPosition")
        return missing

    def _validate_result_fields(
        self,
        result: AnalysisResult,
        requested_count: int,
    ) -> list[MissingData]:
        """Validate result and build missing-data report."""
        missing: list[MissingData] = []

        # Check if we got fewer competitors than requested.
        if len(result.competitors) < requested_count:
            missing.append(
                MissingData(
                    field="competitors",
                    reason=(
                        f"Only {len(result.competitors)} of "
                        f"{requested_count} requested competitors "
                        f"could be retrieved"
                    ),
                    severity="warning",
                )
            )

        # Check for empty critical sections.
        if not result.swot.strengths and not result.swot.opportunities:
            missing.append(
                MissingData(
                    field="swot",
                    reason="SWOT analysis incomplete",
                    severity="info",
                )
            )

        if not result.competitors:
            missing.append(
                MissingData(
                    field="competitors",
                    reason="No competitor data available",
                    severity="warning",
                )
            )

        if not result.sources:
            missing.append(
                MissingData(
                    field="sources",
                    reason="No supporting sources were returned for this analysis.",
                    severity="warning",
                )
            )

        for field_name, has_results in (
            ("products", bool(result.products)),
            ("pricing_tiers", bool(result.pricing_tiers)),
            ("market_gaps", bool(result.market_gaps)),
            ("insights", bool(result.insights or result.recommendations)),
            ("reports", bool(result.reports)),
        ):
            if not has_results:
                missing.append(
                    MissingData(
                        field=field_name,
                        reason=f"No structured {field_name.replace('_', ' ')} were returned.",
                        severity="info",
                    )
                )

        has_analysis = any((
            result.business_summary,
            result.executive_summary,
            result.positioning,
            result.competitors,
            result.products,
            result.pricing_tiers,
            result.market_gaps,
            result.insights,
            result.recommendations,
        ))
        if not has_analysis:
            missing.append(
                MissingData(
                    field="analysis",
                    reason="LangGraph returned no usable structured analysis.",
                    severity="warning",
                )
            )

        return missing

    def _determine_status(
        self,
        result: AnalysisResult,
        missing_data: list[MissingData],
    ) -> str:
        """Determine overall status from result and missing data."""
        has_critical = any(m.severity == "critical" for m in missing_data)
        has_warnings = any(
            m.severity in ("warning", "info") for m in missing_data
        )

        if has_critical or not result.competitors:
            return "error" if has_critical else "partial"
        if has_warnings:
            return "partial"
        return "success"

    def _build_missing_data(
        self,
        parser_input: ParserInput,
        result: AnalysisResult,
    ) -> list[MissingData]:
        """Report parser-identified missing information."""
        missing: list[MissingData] = []
        for field in parser_input.missing_information:
            # Only report if we also couldn't fill it.
            if not self._field_is_filled(field, result):
                missing.append(
                    MissingData(
                        field=field,
                        reason=f"Could not determine {field} from input or research",
                        severity="info",
                    )
                )
        return missing

    def _field_is_filled(self, field: str, result: AnalysisResult) -> bool:
        """Check if a parser-missing field was filled by the analysis."""
        field_lower = field.lower()
        if "competitor" in field_lower:
            return len(result.competitors) > 0
        if "pricing" in field_lower:
            return any(c.pricingTier for c in result.competitors)
        if "swot" in field_lower:
            return bool(result.swot.strengths or result.swot.opportunities)
        if "market" in field_lower:
            return bool(result.market_info)
        return False

    def _build_context_update(
        self,
        form_input: FormInput,
        result: AnalysisResult,
        requested_count: int,
        research_metadata: dict[str, Any] | None = None,
    ) -> ContextUpdate:
        """Build compact context update for the parser to store."""
        competitor_ids = [
            self._slugify(c.name) for c in result.competitors if c.name
        ]
        keywords = list(
            set(
                [
                    form_input.industry,
                    form_input.business_model,
                    form_input.geography,
                ]
                + (form_input.competitors or [])
            )
        )
        keywords = [k for k in keywords if k][:10]  # Cap at 10

        research_context = (
            self._research_context_from_analysis(
                {"metadata": {"research": research_metadata}}
            )
            if research_metadata
            else {}
        )

        return ContextUpdate(
            business={
                "name": form_input.business_name,
                "industry": form_input.industry,
                "pricing": form_input.pricing,
                "model": form_input.business_model,
            },
            entities={
                "competitors": competitor_ids[:_MAX_DYNAMIC_COMPANIES],
                "products": [p.id for p in result.products][:5],
                "focus": None,
            },
            result_meta={
                "requested_count": requested_count,
                "retrieved_count": len(result.competitors),
                "filters": [],
            },
            constraints={
                "included": (
                    [form_input.differentiators]
                    if form_input.differentiators
                    else []
                ),
                "excluded": [],
            },
            keywords=keywords,
            research=research_context,
        )

    def _build_form_from_parser(
        self, parser_input: ParserInput
    ) -> FormInput | None:
        """Build FormInput from parser-extracted entities + facts."""
        entities = parser_input.entities
        facts = parser_input.facts

        name = (
            facts.get("business_name")
            or entities.get("business_names", [None])[0]
            or facts.get("product_type", "")
        )
        if not name:
            return None

        industry = (
            facts.get("industry")
            or entities.get("industries", [None])[0]
            or "Unknown"
        )
        idea = (
            facts.get("product_type")
            or entities.get("product_names", [None])[0]
            or name
        )

        return FormInput(
            business_name=str(name),
            idea=str(idea),
            industry=str(industry),
            products_services=entities.get("product_names", []),
            target_customers=facts.get("target_market", ""),
            geography=entities.get("geographic_mentions", [None])[0] or "",
            pricing=facts.get("pricing_tier", ""),
            business_model=facts.get("business_model", ""),
            competitors=entities.get("competitor_names", [])[
                :_MAX_DYNAMIC_COMPANIES
            ],
            differentiators="",
            research_goals=[],
            user_query=parser_input.message,
        )

    def _analysis_from_dict(
        self, data: dict[str, Any] | None
    ) -> AnalysisResult:
        """Safely reconstruct AnalysisResult from a dict."""
        if not isinstance(data, dict) or not data:
            return self._empty_result()
        try:
            return AnalysisResult(
                **{
                    k: v
                    for k, v in data.items()
                    if k in AnalysisResult.model_fields
                }
            )
        except Exception:
            logger.warning("analysis_rebuild_failed")
            return self._empty_result()

    def _context_from_dict(
        self, context: dict[str, Any] | None
    ) -> ContextUpdate | None:
        """Safely reconstruct ContextUpdate from a dict."""
        if not isinstance(context, dict):
            return None
        try:
            return ContextUpdate(
                **{
                    k: v
                    for k, v in context.items()
                    if k in ContextUpdate.model_fields
                }
            )
        except Exception:
            return None

    def _empty_result(self) -> AnalysisResult:
        """Return an empty AnalysisResult placeholder."""
        return AnalysisResult()

    @staticmethod
    def _slugify(name: str) -> str:
        """Generate a URL-safe slug from a name (PARSER.md §4.1:
        `name.toLowerCase().replace(/\\s+/g, '-')`), with accents
        stripped (Café → cafe) so slugs stay ASCII."""
        if not name:
            return ""
        ascii_name = (
            unicodedata.normalize("NFKD", name.lower().strip())
            .encode("ascii", "ignore")
            .decode("ascii")
        )
        return re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-")

    @staticmethod
    def _color_for(name: str) -> str:
        """Deterministic logo color for an entity name — stable
        across charts for the same entity (PARSER.md §11.4)."""
        if not name:
            return "#10a37f"
        digest = hashlib.md5(name.lower().encode()).hexdigest()
        return f"#{digest[:6]}"

    @staticmethod
    def _to_float(value: Any, default: float = 0.0) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _optional_float(value: Any) -> float | None:
        """Float or None — unlike _to_float, missing/invalid stays
        None so an absent metric is reported as unavailable rather
        than fabricated as 0 (PARSER.md §11: no hallucinated filler)."""
        if value is None or isinstance(value, bool):
            return None
        try:
            converted = float(value)
        except (TypeError, ValueError):
            return None
        return converted if math.isfinite(converted) else None

    @staticmethod
    def _canon(value: Any, valid: set[str], default: str) -> str:
        """Canonicalize an enum-ish string; unknown → default."""
        if not value:
            return default
        s = str(value).strip()
        if s in valid:
            return s
        for v in valid:  # case-insensitive match
            if v.lower() == s.lower():
                return v
        return default

    # ── Internals ──────────────────────────────────────────────
    def _plan_research(self, form_input: FormInput) -> list[str]:
        """Decide which research areas to request from the research module."""
        explicit = [
            g.strip().casefold()
            for g in (form_input.research_goals or [])
            if isinstance(g, str) and g.strip()
        ]

        default = [
            "competitor_research",
            "product_research",
            "pricing_research",
            "customer_needs",
            "market_research",
            "source_verification",
        ]
        if not explicit:
            return default

        topic_keywords = {
            "competitor_research": (
                "competitor", "competitive landscape", "positioning",
            ),
            "product_research": ("product", "feature", "capability"),
            "pricing_research": ("pricing", "price", "cost", "subscription"),
            "customer_needs": (
                "customer", "need", "workflow", "market gap", "opportunit",
                "unmet",
            ),
            "market_research": (
                "market size", "market growth", "market trend", "landscape",
            ),
            "customer_reviews": ("review", "sentiment", "complaint"),
            "source_verification": ("source", "verify", "evidence"),
            "swot_research": ("swot", "strengths", "weaknesses"),
        }
        selected = {
            topic
            for topic, keywords in topic_keywords.items()
            if any(
                goal == topic or any(keyword in goal for keyword in keywords)
                for goal in explicit
            )
        }
        if not selected:
            return default
        if len(selected) > 1:
            selected.add("source_verification")
        elif "competitor_research" in selected:
            selected.add("source_verification")
        return [
            topic
            for topic in (
                "competitor_research",
                "product_research",
                "pricing_research",
                "customer_needs",
                "market_research",
                "source_verification",
                "customer_reviews",
                "swot_research",
            )
            if topic in selected
        ]

    def _build_analysis_result(
        self,
        form_input: FormInput,
        llm_response: dict[str, Any],
        research: dict[str, Any],
        processing_time_ms: int,
        research_metadata: dict[str, Any] | None = None,
    ) -> AnalysisResult:
        """Validate LangGraph's response and assemble AnalysisResult.

        Tolerates partial structured responses and only preserves
        narrative summaries when returned in their dedicated fields.
        Transport-level failures (timeouts, connection errors) still
        raise `LLMError` upstream.

        Accepts both the legacy LangGraph key style (`market_position`,
        `pricing`, `visualizations`) and the current domain style
        (`marketPosition`, `pricingTier`, `series`) — the mappers
        below normalize both into the PARSER.md §2 shapes.
        """
        missing = [k for k in OVERVIEW_REQUIRED_OUTPUTS if k not in llm_response]
        if missing:
            # Don't fail the whole call — surface as a warning. The
            # downstream ResultCounts / status logic will mark this as
            # `partial` when key sections are empty.
            log = logger.bind(missing=missing)
            log.warning("model_client_response_partial")

        evidence_required = bool(llm_response.get("_evidence_required"))
        source_context = self._provider_source_data(research)
        source_urls = set(source_context)

        def records(
            key: str,
            *,
            require_name_evidence: bool = False,
        ) -> list[dict[str, Any]]:
            raw = llm_response.get(key)
            if not isinstance(raw, list):
                return []
            accepted: list[dict[str, Any]] = []
            analysis_derived = key in {
                "marketGaps", "market_gaps", "insights",
                "recommendations", "action_plan",
            }
            for item in raw:
                if not isinstance(item, dict):
                    continue
                if evidence_required and not self._has_valid_evidence_urls(
                    item.get("evidence_urls"), source_urls
                ):
                    continue
                if evidence_required and not self._has_valid_evidence_quotes(
                    item.get("evidence_quotes"),
                    item.get("evidence_urls"),
                    source_context,
                ):
                    continue
                if evidence_required and analysis_derived:
                    narrative = " ".join(
                        str(item.get(field) or "")
                        for field in (
                            "title", "summary", "description", "detail",
                            "rationale",
                        )
                    )
                    # These sections are analytical and may express a
                    # conclusion in the model's own words. Keep the citation
                    # requirement above, while still rejecting numerical
                    # claims in the narrative unless the cited quote supports
                    # each number.
                    if not self._evidence_supports_numeric_mentions(
                        narrative, item.get("evidence_quotes")
                    ):
                        continue
                if evidence_required and key == "reports":
                    title = item.get("title") or item.get("name")
                    if not self._evidence_supports_text(
                        title, item.get("evidence_quotes")
                    ):
                        continue
                if evidence_required and (
                    require_name_evidence
                    or key in {
                        "products",
                        "pricingTiers",
                        "pricing_tiers",
                    }
                ):
                    name = item.get("name")
                    if not isinstance(name, str) or not self._evidence_mentions(
                        name, item.get("evidence_urls"), source_context
                    ):
                        continue
                accepted_item = dict(item)
                if evidence_required:
                    claim_fields = {} if analysis_derived else {
                        "competitors": (
                            "description", "funding", "founded", "hq",
                            "pricingTier", "pricing_tier", "marketPosition",
                            "market_position",
                        ),
                        "products": (
                            "tagline", "category", "pricingModel", "pricing_model",
                        ),
                        "pricingTiers": (
                            "billing", "pricingModel", "pricing_model", "bestFor",
                        ),
                        "pricing_tiers": (
                            "billing", "pricingModel", "pricing_model", "bestFor",
                        ),
                        "marketGaps": (
                            "description", "estimatedRevenue",
                            "estimated_revenue",
                        ),
                        "market_gaps": (
                            "description", "estimatedRevenue",
                            "estimated_revenue",
                        ),
                        "insights": (
                            "summary", "detail", "explanation", "category", "impact",
                        ),
                        "recommendations": (
                            "summary", "detail", "explanation", "category", "impact",
                        ),
                        "action_plan": (
                            "description", "rationale", "owner", "priority",
                            "horizon", "effort", "impact",
                        ),
                        "reports": ("summary", "date"),
                        "metric_cards": ("label",),
                    }.get(key, ())
                    for field_name in claim_fields:
                        value = accepted_item.get(field_name)
                        if (
                            isinstance(value, str)
                            and value.strip()
                            and not self._evidence_supports_text(
                                value, item.get("evidence_quotes")
                            )
                        ):
                            accepted_item.pop(field_name, None)
                    if key in {"marketGaps", "market_gaps"}:
                        estimate = accepted_item.get(
                            "estimatedRevenue", accepted_item.get("estimated_revenue")
                        )
                        if (
                            isinstance(estimate, str)
                            and estimate.strip()
                            and not estimate.casefold().startswith("scenario estimate:")
                            and not self._evidence_supports_text(
                                estimate, item.get("evidence_quotes")
                            )
                        ):
                            accepted_item.pop("estimatedRevenue", None)
                            accepted_item.pop("estimated_revenue", None)
                    if key == "competitors":
                        for field_name in ("strengths", "weaknesses"):
                            values = accepted_item.get(field_name)
                            if isinstance(values, list):
                                accepted_item[field_name] = [
                                    value for value in values
                                    if self._evidence_supports_text(
                                        value, item.get("evidence_quotes")
                                    )
                                ]
                        competitor_swot = accepted_item.get("swot")
                        if isinstance(competitor_swot, dict):
                            accepted_item["swot"] = {
                                field_name: [
                                    claim for claim in claims
                                    if self._evidence_supports_text(
                                        claim, item.get("evidence_quotes")
                                    )
                                ]
                                for field_name in (
                                    "strengths", "weaknesses",
                                    "opportunities", "threats",
                                )
                                if isinstance(
                                    claims := competitor_swot.get(field_name), list
                                )
                            }
                    if key in {"pricingTiers", "pricing_tiers"}:
                        for field_name in ("features",):
                            values = accepted_item.get(field_name)
                            if isinstance(values, list):
                                accepted_item[field_name] = [
                                    value for value in values
                                    if self._evidence_supports_text(
                                        value, item.get("evidence_quotes")
                                    )
                                ]
                    if key == "products":
                        features = accepted_item.get("features")
                        accepted_features = []
                        if isinstance(features, list):
                            for feature in features:
                                if not isinstance(feature, dict):
                                    continue
                                feature_urls = feature.get("evidence_urls")
                                feature_quotes = feature.get("evidence_quotes")
                                if (
                                    self._has_valid_evidence_urls(
                                        feature_urls, source_urls
                                    )
                                    and self._has_valid_evidence_quotes(
                                        feature_quotes, feature_urls, source_context
                                    )
                                    and self._evidence_supports_text(
                                        feature.get("name"), feature_quotes
                                    )
                                ):
                                    accepted_feature = dict(feature)
                                    for field_name in ("description", "maturity"):
                                        value = accepted_feature.get(field_name)
                                        if (
                                            isinstance(value, str)
                                            and value.strip()
                                            and not self._evidence_supports_text(
                                                value, feature_quotes
                                            )
                                        ):
                                            accepted_feature.pop(field_name, None)
                                    adoption = accepted_feature.get("adoption")
                                    if (
                                        adoption is not None
                                        and not self._evidence_supports_number(
                                            adoption,
                                            feature_urls,
                                            source_context,
                                            feature_quotes,
                                        )
                                    ):
                                        accepted_feature.pop("adoption", None)
                                    accepted_features.append(accepted_feature)
                        accepted_item["features"] = accepted_features
                    if key in {"reports"}:
                        sections = accepted_item.get("sections")
                        if isinstance(sections, list):
                            accepted_item["sections"] = [
                                section for section in sections
                                if isinstance(section, dict)
                                and self._evidence_supports_text(
                                    section.get("heading"),
                                    item.get("evidence_quotes"),
                                )
                                and self._evidence_supports_text(
                                    section.get("body"),
                                    item.get("evidence_quotes"),
                                )
                            ]
                    numeric_fields = {
                        "competitors": ("marketShare", "market_share", "growthRate", "growth_rate"),
                        "products": ("startingPrice", "starting_price"),
                        "pricingTiers": ("priceMonthly", "price_monthly"),
                        "pricing_tiers": ("priceMonthly", "price_monthly"),
                        "metric_cards": ("value", "change"),
                        "reports": ("pages",),
                        "charts": (),
                        "visualizations": (),
                    }.get(key, ())
                    for field_name in numeric_fields:
                        number = accepted_item.get(field_name)
                        if (
                            number is not None
                            and not self._evidence_supports_number(
                                number,
                                item.get("evidence_urls"),
                                source_context,
                                item.get("evidence_quotes"),
                                percent=field_name in {
                                    "marketShare", "market_share",
                                    "growthRate", "growth_rate",
                                },
                            )
                        ):
                            accepted_item.pop(field_name, None)
                    if key in {"competitors"}:
                        for field_name in ("market_share", "growth_rate"):
                            if field_name in accepted_item:
                                canonical = (
                                    "marketShare" if field_name == "market_share"
                                    else "growthRate"
                                )
                                accepted_item.setdefault(canonical, accepted_item[field_name])
                                accepted_item.pop(field_name, None)
                    if key in {"products"} and "starting_price" in accepted_item:
                        accepted_item.setdefault(
                            "startingPrice", accepted_item.pop("starting_price")
                        )
                    if key in {"pricingTiers", "pricing_tiers"} and "price_monthly" in accepted_item:
                        accepted_item.setdefault(
                            "priceMonthly", accepted_item.pop("price_monthly")
                        )
                accepted.append(accepted_item)
            return accepted

        summary_evidence_valid = not evidence_required or self._has_valid_evidence_urls(
            llm_response.get("summary_evidence_urls"), source_urls
        ) and self._has_valid_evidence_quotes(
            llm_response.get("summary_evidence_quotes"),
            llm_response.get("summary_evidence_urls"),
            source_context,
        )
        business_summary_supported = summary_evidence_valid and (
            not evidence_required or self._evidence_supports_text(
            llm_response.get("business_summary"),
            llm_response.get("summary_evidence_quotes"),
            )
        )
        executive_summary_supported = summary_evidence_valid and (
            not evidence_required or self._evidence_supports_text(
            llm_response.get("executive_summary"),
            llm_response.get("summary_evidence_quotes"),
            )
        )
        positioning_supported = not evidence_required or self._has_valid_evidence_urls(
            llm_response.get("positioning_evidence_urls"), source_urls
        ) and self._has_valid_evidence_quotes(
            llm_response.get("positioning_evidence_quotes"),
            llm_response.get("positioning_evidence_urls"),
            source_context,
        ) and self._evidence_supports_text(
            llm_response.get("positioning"),
            llm_response.get("positioning_evidence_quotes"),
        )
        raw_swot = llm_response.get("swot")
        swot_claims = [
            raw_swot.get(field)
            for field in ("strengths", "weaknesses", "opportunities", "threats")
        ] if isinstance(raw_swot, dict) else []
        swot_supported = not evidence_required or (
            self._has_valid_evidence_urls(
            llm_response.get("swot_evidence_urls"), source_urls
            )
            and self._has_valid_evidence_quotes(
            llm_response.get("swot_evidence_quotes"),
            llm_response.get("swot_evidence_urls"),
            source_context,
            )
            and all(
                isinstance(claims, list)
                and all(
                    self._evidence_supports_text(
                        claim, llm_response.get("swot_evidence_quotes")
                    )
                    for claim in claims
                )
                for claims in swot_claims
            )
        )

        validated_competitors = records(
            "competitors", require_name_evidence=True
        )
        if evidence_required:
            for competitor in validated_competitors:
                competitor["id"] = self._slugify(str(competitor.get("name") or ""))
        competitor_ids = {
            str(competitor.get("id") or "")
            for competitor in validated_competitors
        }
        validated_products = records("products")
        validated_pricing = records("pricingTiers") or records("pricing_tiers")
        validated_market_gaps = records("marketGaps") or records("market_gaps")
        validated_insights = records("insights")
        validated_recommendations = records("recommendations")
        validated_action_plan = records("action_plan")
        if evidence_required:
            for record in [*validated_products, *validated_pricing]:
                competitor_id = record.get(
                    "competitorId", record.get("competitor_id")
                )
                if (
                    competitor_id is not None
                    and self._slugify(str(competitor_id)) not in competitor_ids
                ):
                    record.pop("competitorId", None)
                    record.pop("competitor_id", None)

        # Build the BusinessProfile from the form (LangGraph is not
        # allowed to invent fields that contradict the user's input).
        profile = BusinessProfile(
            business_name=form_input.business_name,
            idea=form_input.idea,
            industry=form_input.industry,
            products_services=form_input.products_services or [],
            target_customers=form_input.target_customers or "",
            geography=form_input.geography or "",
            pricing=form_input.pricing or "",
            business_model=form_input.business_model or "",
            competitors=form_input.competitors or [],
            differentiators=form_input.differentiators or "",
            research_goals=form_input.research_goals or [],
            user_query=form_input.user_query or "",
            summary=(
                str(llm_response.get("business_summary") or "")
                if business_summary_supported else ""
            ),
        )

        # LangGraph output hardening: a scalar where a list/dict is
        # expected must degrade to empty, not crash response
        # construction (a string "gaps" would otherwise iterate
        # into single characters) — task: never trust LLM shape.
        market_info_raw = llm_response.get("market_info")
        market_info: dict[str, Any] = {}
        if isinstance(market_info_raw, dict):
            if not evidence_required:
                market_info = market_info_raw
            else:
                urls = llm_response.get("market_info_evidence_urls")
                quotes = llm_response.get("market_info_evidence_quotes")
                if self._has_valid_evidence_urls(urls, source_urls) and self._has_valid_evidence_quotes(
                    quotes, urls, source_context
                ):
                    for key, value in market_info_raw.items():
                        if isinstance(value, str) and self._evidence_supports_text(value, quotes):
                            market_info[key] = value
                        elif isinstance(value, (int, float)) and self._evidence_supports_number(
                            value,
                            urls,
                            source_context,
                            quotes,
                            percent=("growth" in key.casefold() or "share" in key.casefold()),
                        ):
                            market_info[key] = value

        return AnalysisResult(
            business_summary=(
                str(llm_response.get("business_summary") or "")
                if business_summary_supported else ""
            ),
            profile=profile,
            executive_summary=(
                str(llm_response.get("executive_summary") or "")
                if executive_summary_supported else ""
            ),
            market_info=market_info,
            positioning=(
                str(llm_response.get("positioning") or "")
                if positioning_supported else ""
            ),
            gaps=(
                self._string_list(llm_response.get("gaps"))
                if not evidence_required
                else [str(item.get("title")) for item in validated_market_gaps if item.get("title")]
            ),
            opportunities=(
                self._string_list(llm_response.get("opportunities"))
                if not evidence_required
                else [
                    str(item.get("title")) for item in validated_insights
                    if item.get("title") and str(item.get("category") or "").casefold() == "opportunity"
                ]
            ),
            risks=(
                self._string_list(llm_response.get("risks"))
                if not evidence_required
                else [
                    str(item.get("title")) for item in validated_insights
                    if item.get("title") and str(item.get("category") or "").casefold() == "risk"
                ]
            ),
            competitors=[
                self._to_competitor(c)
                for c in validated_competitors
                if isinstance(c.get("name"), str) and c["name"].strip()
            ],
            products=[
                self._to_product(p)
                for p in validated_products
            ],
            pricing_tiers=[
                self._to_pricing_tier(p)
                for p in validated_pricing
            ],
            market_gaps=[
                self._to_market_gap(g)
                for g in validated_market_gaps
            ],
            insights=[
                self._to_insight(i)
                for i in validated_insights
            ],
            recommendations=[
                self._to_insight(r, category="Recommendation")
                for r in validated_recommendations
            ],
            action_plan=[
                self._to_action_item(a)
                for a in validated_action_plan
            ],
            reports=[
                self._to_report(r)
                for r in records("reports")
                if isinstance(r.get("title"), str) and r["title"].strip()
            ],
            report=(
                str(llm_response.get("report") or "")
                if not evidence_required else ""
            ),
            charts=(
                []
                if evidence_required
                else self._sanitize_charts(
                    records("visualizations") or records("charts")
                )
            ),
            metric_cards=self._sanitize_metric_cards(
                records("metric_cards")
            ),
            swot=(
                self._to_swot(llm_response.get("swot"))
                if swot_supported else SWOT()
            ),
            comparisons=[
                self._to_comparison(c)
                for c in records("comparisons")
            ],
            sources=self._sanitize_sources(
                llm_response.get("sources"), research
            ),
            metadata=Metadata(
                model_used=(
                    f"{llm_response.get('provider')}/{llm_response.get('model')}"
                    if llm_response.get("provider") and llm_response.get("model")
                    else "llm-brain"
                ),
                processing_time_ms=processing_time_ms,
                research=research_metadata or {},
            ),
            businessName=form_input.business_name,
            industry=form_input.industry,
            idea=form_input.idea,
            targetCustomers=form_input.target_customers,
            geography=form_input.geography,
            pricing=form_input.pricing,
            businessModel=form_input.business_model,
            differentiators=form_input.differentiators,
            researchGoals=form_input.research_goals or [],
        )

    # ── LLM-response mappers (old + new key styles) ────────────
    def _to_competitor(self, c: dict[str, Any]) -> Competitor:
        name = str(c.get("name") or "")
        return Competitor(
            id=str(c.get("id") or "") or self._slugify(name),
            name=name,
            logoColor=(
                str(c.get("logoColor") or c.get("logo_color") or "")
                or self._color_for(name)
            ),
            description=str(c.get("description") or ""),
            funding=(
                str(c["funding"]) if c.get("funding") is not None else None
            ),
            founded=(
                str(c["founded"]) if c.get("founded") is not None else None
            ),
            hq=(
                str(c.get("hq") or c.get("headquarters"))
                if (c.get("hq") is not None or c.get("headquarters") is not None)
                else None
            ),
            marketShare=self._optional_float(
                c.get("marketShare", c.get("market_share"))
            ),
            growthRate=self._optional_float(
                c.get("growthRate", c.get("growth_rate"))
            ),
            pricingTier=str(
                c.get("pricingTier")
                or c.get("pricing_tier")
                or c.get("pricing")
                or ""
            ),
            marketPosition=str(
                c.get("marketPosition") or c.get("market_position") or ""
            ),
            strengths=[
                str(s) for s in c.get("strengths") or []
            ],
            weaknesses=[
                str(s) for s in c.get("weaknesses") or []
            ],
            swot=self._to_swot(c.get("swot")),
            explanation=self._to_explanation(c.get("explanation")),
            status=str(c.get("status") or "complete"),
        )

    def _to_product(self, p: dict[str, Any]) -> Product:
        competitor_id = str(p.get("competitorId") or p.get("competitor_id") or "")
        product_name = str(p.get("name") or "")
        features = [
            ProductFeature(
                id=str(f.get("id") or "") or self._slugify(str(f.get("name") or "")),
                name=str(f.get("name") or ""),
                description=str(f.get("description") or ""),
                maturity=(
                    str(f.get("maturity"))
                    if f.get("maturity") is not None else None
                ),
                adoption=self._optional_float(f.get("adoption")),
            )
            for f in p.get("features") or []
            if isinstance(f, dict)
        ]
        starting = p.get("startingPrice", p.get("starting_price"))
        return Product(
            id=str(p.get("id") or "") or self._slugify(f"{competitor_id}-{product_name}"),
            competitorId=competitor_id,
            name=product_name,
            tagline=str(p.get("tagline") or ""),
            category=str(p.get("category") or ""),
            pricingModel=str(p.get("pricingModel") or p.get("pricing_model") or ""),
            startingPrice=(
                float(starting)
                if isinstance(starting, (int, float))
                else None
            ),
            features=features,
            status=str(p.get("status") or "complete"),
        )

    def _to_pricing_tier(self, p: dict[str, Any]) -> PricingTier:
        price = p.get("priceMonthly", p.get("price_monthly"))
        competitor_id = str(p.get("competitorId") or p.get("competitor_id") or "")
        tier_name = str(p.get("name") or "")
        if isinstance(price, bool):
            price = None
        elif isinstance(price, (int, float)) and math.isfinite(float(price)):
            price = float(price)
        elif price is not None and not isinstance(price, str):
            price = None
        return PricingTier(
            id=str(p.get("id") or "") or self._slugify(f"{competitor_id}-{tier_name}"),
            competitorId=competitor_id,
            name=tier_name,
            priceMonthly=price,
            billing=str(p.get("billing") or "monthly"),
            features=[str(f) for f in p.get("features") or []],
            bestFor=str(p.get("bestFor") or p.get("best_for") or ""),
            pricingModel=str(p.get("pricingModel") or p.get("pricing_model") or ""),
            highlighted=bool(p.get("highlighted", False)),
        )

    def _to_market_gap(self, g: dict[str, Any]) -> MarketGap:
        title = str(g.get("title") or "")
        return MarketGap(
            id=str(g.get("id") or "") or self._slugify(title),
            title=title,
            description=str(g.get("description") or ""),
            opportunityScore=self._optional_float(g.get("opportunityScore", g.get("opportunity_score"))),
            difficultyScore=self._optional_float(g.get("difficultyScore", g.get("difficulty_score"))),
            estimatedRevenue=str(g.get("estimatedRevenue") or g.get("estimated_revenue") or ""),
            affectedSegments=[
                str(s) for s in g.get("affectedSegments") or g.get("affected_segments") or []
            ],
        )

    def _to_insight(
        self, i: dict[str, Any], category: str = ""
    ) -> InsightItem:
        return InsightItem(
            id=str(i.get("id") or "") or self._slugify(str(i.get("title") or "")),
            title=str(i.get("title") or ""),
            summary=str(i.get("summary") or i.get("description") or ""),
            detail=str(i.get("detail") or i.get("description") or ""),
            category=self._canon(
                category or i.get("category"), INSIGHT_CATEGORIES, "Insight"
            ),
            impact=self._canon(
                i.get("impact") or i.get("importance") or i.get("priority"),
                IMPACT_LEVELS,
                "Medium",
            ),
            confidence=self._optional_float(i.get("confidence")),
            relatedCompetitors=[
                str(s)
                for s in (
                    i.get("relatedCompetitors")
                    or i.get("related_competitors")
                    or []
                )
            ],
            explanation=str(i.get("explanation") or ""),
        )

    def _to_action_item(self, a: dict[str, Any]) -> ActionPlanItem:
        raw_priority = str(a.get("priority") or "medium").strip()
        if raw_priority in PRIORITIES:
            priority = raw_priority
        else:
            priority = {
                "high": "P0",
                "medium": "P1",
                "low": "P2",
            }.get(raw_priority.lower(), "P1")
        return ActionPlanItem(
            id=str(a.get("id") or "") or self._slugify(str(a.get("title") or a.get("action") or "")),
            title=str(a.get("title") or a.get("action") or ""),
            description=str(a.get("description") or a.get("expected_outcome") or ""),
            rationale=str(a.get("rationale") or ""),
            owner=str(a.get("owner") or ""),
            priority=priority,
            horizon=str(a.get("horizon") or ""),
            effort=str(a.get("effort") or ""),
            impact=str(a.get("impact") or a.get("priority") or ""),
        )

    def _to_report(self, r: dict[str, Any]) -> Report:
        sections = [
            ReportSection(
                heading=str(s.get("heading") or ""),
                body=str(s.get("body") or ""),
            )
            for s in r.get("sections") or []
            if isinstance(s, dict)
        ]
        pages = r.get("pages")
        return Report(
            id=str(r.get("id") or ""),
            title=str(r.get("title") or ""),
            summary=str(r.get("summary") or ""),
            type=str(r.get("type") or ""),
            date=str(r.get("date") or ""),
            pages=(
                int(pages)
                if isinstance(pages, (int, float))
                and not isinstance(pages, bool)
                and math.isfinite(float(pages))
                else None
            ),
            sections=sections,
        )

    def _to_swot(self, raw: Any) -> SWOT:
        """Accept both string arrays (new) and SWOTItem lists (old)."""
        if not isinstance(raw, dict):
            return SWOT()
        return SWOT(
            strengths=self._swot_list(raw.get("strengths")),
            weaknesses=self._swot_list(raw.get("weaknesses")),
            opportunities=self._swot_list(raw.get("opportunities")),
            threats=self._swot_list(raw.get("threats")),
        )

    @staticmethod
    def _swot_list(raw: Any) -> list[str]:
        if not isinstance(raw, list):
            return []
        out: list[str] = []
        for item in raw:
            if isinstance(item, str):
                if item.strip():
                    out.append(item)
            elif isinstance(item, dict) and item.get("point"):
                out.append(str(item["point"]))
        return out

    @staticmethod
    def _string_list(raw: Any) -> list[str]:
        """String-list coercion for LangGraph fields.

        Only real lists are accepted; a scalar (e.g. the string
        "big market" where a list was expected) degrades to empty
        rather than iterating into single characters.
        """
        if not isinstance(raw, list):
            return []
        return [str(x) for x in raw if x is not None]

    def _to_explanation(self, raw: Any) -> Explanation | None:
        """Accept an Explanation dict or a plain string."""
        if raw is None or raw == "":
            return None
        if isinstance(raw, dict):
            sources = [
                self._to_source(s, idx)
                for idx, s in enumerate(raw.get("sources") or [])
            ]
            return Explanation(
                summary=str(raw.get("summary") or ""),
                whyItMatters=[
                    str(s)
                    for s in (
                        raw.get("whyItMatters")
                        or raw.get("why_it_matters")
                        or []
                    )
                ],
                evidence=[
                    EvidenceItem(
                        label=str(e.get("label") or ""),
                        detail=str(e.get("detail") or ""),
                    )
                    for e in raw.get("evidence") or []
                    if isinstance(e, dict)
                ],
                sources=[s for s in sources if s is not None],
            )
        return Explanation(summary=str(raw))

    def _to_comparison(self, c: dict[str, Any]) -> ComparisonTable:
        return ComparisonTable(
            title=str(c.get("title") or ""),
            entities=[str(e) for e in c.get("entities") or []],
            rows=[
                ComparisonRow(
                    feature=str(r.get("feature") or ""),
                    values={
                        str(k): str(v)
                        for k, v in (r.get("values") or {}).items()
                    },
                )
                for r in c.get("rows") or []
                if isinstance(r, dict)
            ],
            explanation=str(c.get("explanation") or ""),
        )

    # ── Lookup helpers ─────────────────────────────────────────
    def _to_lookup_competitor(
        self,
        slug: str,
        name: str,
        profile: dict[str, Any],
        source: str,
    ) -> LookupCompetitor:
        """Build a §5.2 LookupCompetitor from a profile dict.

        `profile` may come from the current analysis (camelCase
        competitor shape) or from LangGraph extraction (§5.1 schema)
        — both share the same field names.
        """
        lookup_confidence = None
        if source == "web":
            raw_conf = profile.get(
                "confidence", profile.get("lookupConfidence")
            )
            if raw_conf is not None:
                lookup_confidence = clamp_score(raw_conf)
        sources = [
            self._to_source(s, idx)
            for idx, s in enumerate(profile.get("sources") or [])
        ]
        return LookupCompetitor(
            id=slug,
            name=str(profile.get("name") or name),
            source=source,
            lookupConfidence=lookup_confidence,
            profile=LookupProfile(
                description=str(profile.get("description") or ""),
                pricingTier=str(
                    profile.get("pricingTier")
                    or profile.get("pricing_tier")
                    or ""
                ),
                marketPosition=str(
                    profile.get("marketPosition")
                    or profile.get("market_position")
                    or ""
                ),
                # Evidence-backed metrics: None when the extraction
                # did not find a value — never defaulted to 0.
                marketShare=self._optional_float(
                    profile.get("marketShare")
                    if "marketShare" in profile
                    else profile.get("market_share")
                ),
                growthRate=self._optional_float(
                    profile.get("growthRate")
                    if "growthRate" in profile
                    else profile.get("growth_rate")
                ),
                strengths=[
                    str(s) for s in profile.get("strengths") or []
                ][:3],
                weaknesses=[
                    str(s) for s in profile.get("weaknesses") or []
                ][:3],
                funding=(
                    str(profile["funding"])
                    if profile.get("funding") is not None
                    else None
                ),
                founded=(
                    str(profile["founded"])
                    if profile.get("founded") is not None
                    else None
                ),
                hq=(
                    str(profile.get("hq"))
                    if profile.get("hq") is not None
                    else None
                ),
            ),
            sources=[s for s in sources if s is not None],
        )

    def _lookup_to_competitor(self, lc: LookupCompetitor) -> Competitor:
        """Convert a looked-up entity into a full Competitor so a
        `refine` can merge it into the analysis data."""
        p = lc.profile
        return Competitor(
            id=lc.id,
            name=lc.name,
            logoColor=self._color_for(lc.name),
            description=p.description,
            funding=p.funding,
            founded=p.founded,
            hq=p.hq,
            # Only overwrite with evidence-backed values; the
            # Competitor contract defaults unknown shares to 0
            # (PARSER.md §4.1) but we must not turn None into 0
            # when a real value exists upstream.
            marketShare=p.marketShare,
            growthRate=p.growthRate,
            pricingTier=p.pricingTier,
            marketPosition=p.marketPosition or "unknown",
            strengths=p.strengths,
            weaknesses=p.weaknesses,
            status=(
                "complete"
                if lc.lookupConfidence is None or lc.lookupConfidence >= 40
                else "partial"
            ),
            explanation=(
                Explanation(summary=p.description, sources=lc.sources)
                if p.description or lc.sources
                else None
            ),
        )

    async def _compare_summary(
        self,
        entities: list[LookupCompetitor],
        current_analysis: dict[str, Any] | None,
        session_id: str | None,
    ) -> str:
        """Ask LangGraph to synthesize a comparison summary."""
        try:
            summary = await self.model_client.compare(
                [
                    {
                        "id": e.id,
                        "name": e.name,
                        "source": e.source,
                        "profile": e.profile.model_dump(),
                    }
                    for e in entities
                ],
                current_context=current_analysis or {},
                session_id=session_id,
            )
            if summary:
                return summary
        except LLMError as e:
            logger.warning("compare_summary_failed", error=str(e))
        # Mechanical fallback — data plumbing, not reasoning.
        return "Comparison of " + " vs ".join(e.name for e in entities)

    # ── Sanitizers ─────────────────────────────────────────────
    # ── Research → response mapping ────────────────────────────

    @staticmethod
    def _compact_source_record(raw: Any) -> dict[str, Any] | None:
        if not isinstance(raw, dict):
            return None
        url = str(raw.get("url") or raw.get("source") or "").strip()
        title = str(raw.get("title") or "").strip()
        if not url and not title:
            return None
        return {
            "url": url,
            "title": title,
            "publisher": str(raw.get("publisher") or ""),
            "date": str(raw.get("date") or ""),
            "snippet": str(raw.get("snippet") or "")[:600],
        }

    def _compact_research_for_llm(
        self,
        research: dict[str, Any] | None,
        research_metadata: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Replace full scraped bodies with compact, verified evidence.

        The extraction/verification stages already consumed the full
        Markdown. Sending it again to the synthesis LLM wastes tokens
        and risks the model re-deriving unverified numbers.
        """
        research = research if isinstance(research, dict) else {}
        metadata = (
            research_metadata if isinstance(research_metadata, dict) else {}
        )
        excerpts_by_url: dict[str, list[str]] = {}
        for item in metadata.get("evidence") or []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("source_url") or "").strip()
            if not url:
                continue
            excerpts_by_url[url] = [
                str(excerpt)[:500]
                for excerpt in (item.get("excerpts") or [])[:3]
            ]

        results: dict[str, Any] = {}
        raw_results = research.get("results")
        if isinstance(raw_results, dict):
            for topic, item in raw_results.items():
                if not isinstance(item, dict):
                    continue
                sources = [
                    compact
                    for compact in (
                        self._compact_source_record(source)
                        for source in item.get("sources") or []
                    )
                    if compact is not None
                ][:10]
                results[str(topic)] = {
                    "sources": sources,
                    "stats": item.get("stats") or {},
                    "query": str(item.get("query") or ""),
                }

        crawled: list[dict[str, Any]] = []
        raw_block = research.get("raw")
        if isinstance(raw_block, dict):
            for item in raw_block.get("crawled_contents") or []:
                if not isinstance(item, dict):
                    continue
                url = str(item.get("url") or "").strip()
                crawled.append(
                    {
                        "url": url,
                        "title": str(item.get("title") or ""),
                        "published_date": str(item.get("published_date") or ""),
                        "verification_status": str(
                            item.get("verification_status") or ""
                        ),
                        "relevance_score": item.get("relevance_score"),
                        "excerpts": excerpts_by_url.get(url, [])[:3],
                    }
                )

        search_results = [
            compact
            for compact in (
                self._compact_source_record(item)
                for item in (
                    (raw_block or {}).get("search_results") or []
                    if isinstance(raw_block, dict)
                    else []
                )
            )
            if compact is not None
        ][:10]

        return {
            "results": results,
            "raw": {
                "search_results": search_results,
                "crawled_contents": crawled,
            },
        }

    def _merge_research_charts(
        self,
        existing: list[ChartData],
        derived: list[ChartData],
    ) -> list[ChartData]:
        """Append research graphs without duplicating LLM charts."""
        out = list(existing)
        seen = {
            (chart.title.strip().lower(), chart.kind.strip().lower())
            for chart in out
        }
        for chart in derived:
            key = (chart.title.strip().lower(), chart.kind.strip().lower())
            if key in seen:
                continue
            out.append(chart)
            seen.add(key)
        return out

    def _charts_from_research(
        self,
        research_metadata: dict[str, Any] | None,
    ) -> list[ChartData]:
        """Convert verified graph-generator output into ChartData."""
        if not isinstance(research_metadata, dict):
            return []
        charts: list[ChartData] = []
        for graph in (research_metadata.get("graphs") or [])[:5]:
            if not isinstance(graph, dict):
                continue
            kind = str(graph.get("graph_type") or graph.get("kind") or "bar").lower()
            if kind not in {"bar", "line", "pie", "scatter"}:
                continue
            series: list[ChartSeries] = []
            total_points = 0
            for index, raw_series in enumerate(graph.get("series") or []):
                if not isinstance(raw_series, dict):
                    continue
                name = str(
                    raw_series.get("name") or f"series-{index + 1}"
                ).strip()
                points: list[ChartPoint] = []
                for point_index, raw_point in enumerate(
                    raw_series.get("data") or []
                ):
                    if not isinstance(raw_point, dict):
                        continue
                    value = raw_point.get("value")
                    if (
                        not isinstance(value, (int, float))
                        or isinstance(value, bool)
                        or not math.isfinite(float(value))
                    ):
                        # Missing values stay missing; no zero fill.
                        continue
                    label = str(
                        raw_point.get("period")
                        or raw_point.get("label")
                        or f"point-{point_index + 1}"
                    )
                    x_value = raw_point.get("x")
                    points.append(
                        ChartPoint(
                            label=label,
                            value=float(value),
                            color=self._color_for(name),
                            x=(
                                float(x_value)
                                if isinstance(x_value, (int, float))
                                and not isinstance(x_value, bool)
                                and math.isfinite(float(x_value))
                                else None
                            ),
                        )
                    )
                if not points:
                    continue
                total_points += len(points)
                series.append(
                    ChartSeries(
                        id=self._slugify(name) or f"series-{index + 1}",
                        name=name,
                        color=self._color_for(name),
                        points=points,
                    )
                )
            if total_points < 2 or not series:
                continue
            if kind == "pie":
                if len(series) > 1:
                    continue
                values = [point.value for point in series[0].points]
                if any(value < 0 for value in values) or sum(values) <= 0:
                    continue
            y_label = str(graph.get("y_label") or "").strip()
            units = str(graph.get("units") or "").strip()
            if units and units.lower() not in y_label.lower():
                y_label = f"{y_label} ({units})".strip()
            charts.append(
                ChartData(
                    title=str(graph.get("title") or "").strip() or "Research chart",
                    kind=kind,
                    xLabel=str(graph.get("x_label") or "").strip(),
                    yLabel=y_label,
                    series=series,
                )
            )
        return charts

    def _comparisons_from_competitors(
        self,
        competitors: list[Competitor],
    ) -> list[ComparisonTable]:
        """Build a comparison table from source-validated competitor data."""
        entities = [competitor.name for competitor in competitors if competitor.name]
        if len(entities) < 2:
            return []
        rows: list[ComparisonRow] = []
        row_specs = (
            ("Market share", lambda c: f"{c.marketShare:g}%" if c.marketShare is not None else ""),
            ("YoY growth", lambda c: f"{c.growthRate:g}%" if c.growthRate is not None else ""),
            ("Pricing tier", lambda c: c.pricingTier),
            ("Market position", lambda c: c.marketPosition),
            ("Strengths", lambda c: "; ".join(c.strengths)),
            ("Weaknesses", lambda c: "; ".join(c.weaknesses)),
        )
        for feature, render in row_specs:
            values = {
                competitor.name: value
                for competitor in competitors
                if competitor.name
                and (value := str(render(competitor) or "").strip())
            }
            if len(values) >= 2:
                rows.append(ComparisonRow(feature=feature, values=values))
        if not rows:
            return []
        return [ComparisonTable(
            title="Competitor Comparison",
            entities=entities,
            rows=rows,
            explanation=(
                "Values are assembled from competitor fields that passed "
                "source validation; unavailable values are omitted."
            ),
        )]

    def _comparisons_from_research(
        self,
        research_metadata: dict[str, Any] | None,
    ) -> list[ComparisonTable]:
        """Build tables from verified claims when LangGraph returned none."""
        if not isinstance(research_metadata, dict):
            return []
        claims = [
            claim
            for claim in research_metadata.get("numerical_claims") or []
            if isinstance(claim, dict)
        ]
        grouped: dict[str, list[dict[str, Any]]] = {}
        for claim in claims:
            value = claim.get("value")
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(float(value))
            ):
                continue
            entity = str(claim.get("entity") or "").strip()
            metric = str(claim.get("metric_name") or "").strip()
            if not entity or not metric:
                continue
            grouped.setdefault(metric.lower(), []).append(claim)

        tables: list[ComparisonTable] = []
        for metric, metric_claims in grouped.items():
            entities = list(
                dict.fromkeys(
                    str(claim.get("entity"))
                    for claim in metric_claims
                    if claim.get("entity")
                )
            )
            if len(entities) < 2 and len({
                str(claim.get("reporting_period") or "")
                for claim in metric_claims
            }) < 2:
                continue
            rows: list[ComparisonRow] = []
            periods = list(
                dict.fromkeys(
                    str(claim.get("reporting_period") or "Reported")
                    for claim in metric_claims
                )
            )
            for period in periods[:10]:
                values: dict[str, str] = {}
                for claim in metric_claims:
                    claim_period = str(
                        claim.get("reporting_period") or "Reported"
                    )
                    if claim_period != period:
                        continue
                    value = claim.get("value")
                    unit = str(claim.get("unit") or "").strip()
                    rendered = f"{float(value):g}"
                    if unit:
                        rendered = f"{rendered} {unit}"
                    values[str(claim.get("entity"))] = rendered
                if len(values) >= 2:
                    rows.append(ComparisonRow(feature=period, values=values))
            if not rows:
                continue
            tables.append(
                ComparisonTable(
                    title=f"{metric.replace('_', ' ').title()} comparison",
                    entities=entities,
                    rows=rows,
                    explanation=(
                        "Derived only from verified numerical claims; values "
                        "are shown as reported by the cited sources."
                    ),
                )
            )
            if len(tables) >= 3:
                break
        return tables

    def _research_context_from_analysis(
        self,
        current_analysis: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Extract compact, reusable research context from an analysis."""
        if not isinstance(current_analysis, dict):
            return {}
        metadata = current_analysis.get("metadata")
        research = (
            metadata.get("research")
            if isinstance(metadata, dict)
            else current_analysis.get("research")
        )
        if not isinstance(research, dict) or not research:
            return {}
        # Accept both the full provenance shape (numerical_claims /
        # evidence) and the compact context_update shape (verified_claims /
        # sources) so echoed-back context round-trips.
        claims = [
            claim
            for claim in (
                research.get("numerical_claims")
                or research.get("verified_claims")
                or []
            )
            if isinstance(claim, dict)
        ][:12]
        graphs = [
            graph
            for graph in research.get("graphs") or []
            if isinstance(graph, dict)
        ][:5]
        sources = [
            {
                "title": str(
                    item.get("source_title") or item.get("title") or ""
                ),
                "url": str(item.get("source_url") or item.get("url") or ""),
            }
            for item in (
                research.get("evidence") or research.get("sources") or []
            )
            if isinstance(item, dict)
            and (item.get("source_url") or item.get("url"))
        ][:5]
        return {
            "questions": [
                str(question.get("question"))
                for question in research.get("questions") or []
                if isinstance(question, dict) and question.get("question")
            ],
            "search_queries": [
                str(query)
                for query in research.get("search_queries") or []
                if str(query).strip()
            ],
            "verified_claims": [
                {
                    "entity": claim.get("entity"),
                    "metric_name": claim.get("metric_name"),
                    "value": claim.get("value"),
                    "unit": claim.get("unit"),
                    "reporting_period": claim.get("reporting_period"),
                    "geography": claim.get("geography"),
                    "source_url": claim.get("source_url"),
                }
                for claim in claims
            ],
            "graphs": [
                {
                    "title": graph.get("title"),
                    "graph_type": graph.get("graph_type"),
                    "units": graph.get("units"),
                    "completeness": graph.get("completeness"),
                }
                for graph in graphs
            ],
            "sources": sources,
            "pages_scraped": research.get("pages_scraped", 0),
            "graph_generation_status": research.get(
                "graph_generation_status"
            ),
            "status": research.get("status"),
            "stages": research.get("stages") or {},
        }

    def _merge_research_contexts(
        self,
        prior: dict[str, Any] | None,
        fresh: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Accumulate prior and fresh research context without duplicates."""
        prior = prior if isinstance(prior, dict) else {}
        fresh = fresh if isinstance(fresh, dict) else {}
        if not prior:
            return dict(fresh)
        if not fresh:
            return dict(prior)

        def unique(items: list[Any], key: str) -> list[Any]:
            seen: set[Any] = set()
            out: list[Any] = []
            for item in items:
                if not isinstance(item, dict):
                    continue
                marker = (
                    str(item.get(key) or "").strip().lower(),
                    str(item.get("value") or ""),
                    str(item.get("reporting_period") or ""),
                )
                if marker in seen:
                    continue
                seen.add(marker)
                out.append(item)
            return out

        merged = dict(prior)
        merged["questions"] = list(
            dict.fromkeys(
                str(item)
                for item in (prior.get("questions") or [])
                + (fresh.get("questions") or [])
            )
        )
        merged["search_queries"] = list(
            dict.fromkeys(
                str(item)
                for item in (prior.get("search_queries") or [])
                + (fresh.get("search_queries") or [])
            )
        )
        merged["verified_claims"] = unique(
            list(prior.get("verified_claims") or [])
            + list(fresh.get("verified_claims") or []),
            "metric_name",
        )
        merged["graphs"] = unique(
            list(prior.get("graphs") or []) + list(fresh.get("graphs") or []),
            "title",
        )
        merged["sources"] = unique(
            list(prior.get("sources") or []) + list(fresh.get("sources") or []),
            "url",
        )
        merged["pages_scraped"] = int(prior.get("pages_scraped") or 0) + int(
            fresh.get("pages_scraped") or 0
        )
        for key in ("graph_generation_status", "status"):
            if fresh.get(key) is not None:
                merged[key] = fresh[key]
        merged["stages"] = {
            **(prior.get("stages") or {}),
            **(fresh.get("stages") or {}),
        }
        return merged

    def _sources_from_research_context(
        self,
        research_context: dict[str, Any] | None,
    ) -> list[Source]:
        if not isinstance(research_context, dict):
            return []
        out: list[Source] = []
        seen: set[str] = set()
        for item in research_context.get("sources") or []:
            source = self._to_source(item, len(out))
            if source is None or not source.url or source.url in seen:
                continue
            seen.add(source.url)
            out.append(source)
        for claim in research_context.get("verified_claims") or []:
            if not isinstance(claim, dict):
                continue
            url = str(claim.get("source_url") or "").strip()
            if not url or url in seen:
                continue
            seen.add(url)
            out.append(
                Source(
                    id=f"source-{len(out) + 1}",
                    title=str(claim.get("metric_name") or url),
                    url=url,
                )
            )
        return out

    def _sanitize_charts(self, raw: Any) -> list[ChartData]:
        """Drop charts whose data is empty. Never fabricate values."""
        if not isinstance(raw, list):
            return []
        out: list[ChartData] = []
        for c in raw:
            if not isinstance(c, dict):
                continue
            chart = self._to_chart(c)
            if chart is None:
                continue
            # Must have data to be renderable.
            has_data = any(
                bool(s.points) for s in chart.series
            )
            if not has_data:
                continue
            out.append(chart)
        return out

    def _to_chart(self, c: dict[str, Any]) -> ChartData | None:
        """Map an LangGraph chart into the PARSER.md §2.9 ChartData.

        Accepts the current shape (`kind` + `series[].points`) and
        the legacy shape (`chart_type` + `labels` + `datasets`).
        """
        if "series" in c or "kind" in c:
            series = [
                self._to_chart_series(s)
                for s in c.get("series") or []
                if isinstance(s, dict)
            ]
            return ChartData(
                title=str(c.get("title") or ""),
                kind=str(c.get("kind") or ""),
                xLabel=str(c.get("xLabel") or c.get("x_label") or ""),
                yLabel=str(c.get("yLabel") or c.get("y_label") or ""),
                series=[s for s in series if s is not None],
            )

        # Legacy shape: chart_type, labels, datasets.
        kind = str(c.get("chart_type") or "")
        labels = [str(x) for x in c.get("labels") or []]
        series: list[ChartSeries] = []
        for i, ds in enumerate(c.get("datasets") or []):
            if not isinstance(ds, dict):
                continue
            data = ds.get("data")
            if data is None:
                data = ds.get("values") or []
            name = str(ds.get("name") or ds.get("label") or f"series-{i + 1}")
            points = [
                ChartPoint(
                    label=labels[j] if j < len(labels) else f"point-{j + 1}",
                    value=float(v),
                )
                for j, v in enumerate(data)
                if isinstance(v, (int, float)) and not isinstance(v, bool)
                and math.isfinite(float(v))
            ]
            series.append(
                ChartSeries(
                    id=self._slugify(name) or f"series-{i + 1}",
                    name=name,
                    color=str(ds.get("color") or self._color_for(name)),
                    points=points,
                )
            )
        return ChartData(
            title=str(c.get("title") or ""),
            kind=kind,
            xLabel=str(c.get("xLabel") or c.get("x_label") or ""),
            yLabel=str(c.get("yLabel") or c.get("y_label") or ""),
            series=series,
        )

    @staticmethod
    def _to_chart_series(s: dict[str, Any]) -> ChartSeries | None:
        points = []
        for point in s.get("points") or []:
            if not isinstance(point, dict):
                continue
            value = point.get("value")
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(float(value))
            ):
                continue
            points.append(
                ChartPoint(
                    label=str(point.get("label") or ""),
                    value=float(value),
                    color=point.get("color") or None,
                )
            )
        return ChartSeries(
            id=str(s.get("id") or ""),
            name=str(s.get("name") or ""),
            color=str(s.get("color") or ""),
            points=points,
        )

    def _sanitize_metric_cards(self, raw: Any) -> list[MetricCard]:
        """Drop metric cards missing a numeric value."""
        if not isinstance(raw, list):
            return []
        out: list[MetricCard] = []
        for c in raw:
            if not isinstance(c, dict):
                continue
            value = c.get("value")
            if (
                not isinstance(value, (int, float))
                or isinstance(value, bool)
                or not math.isfinite(float(value))
            ):
                continue
            try:
                out.append(
                    MetricCard(
                        label=str(c.get("label") or ""),
                        value=float(value),
                        unit=str(c.get("unit") or ""),
                        change=(
                            float(c["change"])
                            if isinstance(c.get("change"), (int, float))
                            else None
                        ),
                        explanation=str(c.get("explanation") or ""),
                    )
                )
            except Exception:
                continue
        return out

    def _sanitize_sources(
        self,
        _llm_sources: Any,
        research: dict[str, Any],
    ) -> list[Source]:
        """Return source records that were actually returned by the research module."""
        out: list[Source] = []
        source_data = self._provider_source_data(research)
        for item in source_data.values():
            out.append(item["source"])
        return out

    def _provider_source_data(
        self,
        research: dict[str, Any] | None,
    ) -> dict[str, dict[str, Any]]:
        """Index provider source metadata and fetched text by its actual URL."""
        if not isinstance(research, dict):
            return {}
        by_url: dict[str, dict[str, Any]] = {}

        def add(raw: Any, content: Any = "") -> None:
            source = self._to_source(raw, len(by_url))
            if source is None or not source.url:
                return
            normalized_url = self._normalize_evidence_url(source.url)
            if not normalized_url:
                return
            entry = by_url.setdefault(
                normalized_url,
                {"source": source, "text": ""},
            )
            pieces = [
                source.title,
                source.publisher or "",
                source.snippet or "",
                content if isinstance(content, str) else "",
            ]
            entry["text"] = " ".join(
                part for part in [entry["text"], *pieces] if part
            )

        raw_results = research.get("results")
        topics = (
            raw_results.values()
            if isinstance(raw_results, dict)
            else research.values()
        )
        for topic in topics:
            if not isinstance(topic, dict):
                continue
            for item in topic.get("sources") or []:
                add(item)
            for item in topic.get("crawled") or []:
                add(item, item.get("content") if isinstance(item, dict) else "")

        raw = research.get("raw")
        if isinstance(raw, dict):
            for item in raw.get("search_results") or []:
                add(item)
            for item in raw.get("crawled_contents") or []:
                add(item, item.get("content") if isinstance(item, dict) else "")
        return by_url

    @staticmethod
    def _normalize_evidence_url(value: Any) -> str:
        if not isinstance(value, str):
            return ""
        try:
            parsed = urlsplit(value.strip())
            if (
                parsed.scheme.lower() not in {"http", "https"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
            ):
                return ""
            host = parsed.hostname.casefold().rstrip(".")
            if host.startswith("www."):
                host = host[4:]
            port = parsed.port
        except ValueError:
            return ""
        netloc = host if port is None or port == (443 if parsed.scheme.lower() == "https" else 80) else f"{host}:{port}"
        path = parsed.path.rstrip("/") or "/"
        ignored_query_prefixes = ("utm_",)
        ignored_query_keys = {"fbclid", "gclid", "mc_cid", "mc_eid"}
        query = urlencode(
            sorted(
                (key, item)
                for key, item in parse_qsl(parsed.query, keep_blank_values=True)
                if key.casefold() not in ignored_query_keys
                and not key.casefold().startswith(ignored_query_prefixes)
            ),
            doseq=True,
        )
        return urlunsplit((parsed.scheme.lower(), netloc, path, query, ""))

    @staticmethod
    def _has_valid_evidence_urls(
        value: Any,
        known_urls: set[str],
    ) -> bool:
        return (
            isinstance(value, list)
            and bool(value)
            and all(
                isinstance(url, str)
                and Orchestrator._normalize_evidence_url(url) in known_urls
                for url in value
            )
        )

    def _has_valid_evidence_quotes(
        self,
        quotes: Any,
        evidence_urls: Any,
        source_context: dict[str, dict[str, Any]],
    ) -> bool:
        if not isinstance(quotes, list) or not quotes:
            return False
        normalized_urls = [
            self._normalize_evidence_url(url)
            for url in evidence_urls
            if isinstance(url, str)
        ] if isinstance(evidence_urls, list) else []
        if not normalized_urls or any(url not in source_context for url in normalized_urls):
            return False
        source_text = " ".join(
            str(source_context[url].get("text") or "")
            for url in normalized_urls
        )
        normalized_source = re.sub(r"[^a-z0-9]", "", source_text.casefold())
        for quote in quotes:
            if not isinstance(quote, str):
                return False
            normalized_quote = re.sub(r"[^a-z0-9]", "", quote.casefold())
            if len(normalized_quote) < 20 or normalized_quote not in normalized_source:
                return False
        return True

    @staticmethod
    def _evidence_supports_text(value: Any, quotes: Any) -> bool:
        if not isinstance(value, str) or not value.strip():
            return False
        if not isinstance(quotes, list) or not quotes:
            return False
        claim_words = {
            word
            for word in re.findall(r"[a-z0-9]+", value.casefold())
            if len(word) > 2
            and word not in {
                "the", "and", "for", "with", "from", "that", "this",
                "are", "was", "were", "has", "have", "had", "its",
                "their", "they", "you", "your", "into", "than", "then",
                "but", "not", "can", "will", "may", "per",
            }
        }
        if not claim_words:
            return False
        quote_words = {
            word
            for quote in quotes
            if isinstance(quote, str)
            for word in re.findall(r"[a-z0-9]+", quote.casefold())
        }
        return bool(claim_words & quote_words) and (
            len(claim_words & quote_words) / len(claim_words) >= 0.67
        )

    @staticmethod
    def _evidence_supports_numeric_mentions(value: Any, quotes: Any) -> bool:
        """Require every numeric claim in analytical prose to appear in evidence."""
        if not isinstance(value, str):
            return False
        quote_text = " ".join(
            quote for quote in quotes if isinstance(quote, str)
        ) if isinstance(quotes, list) else ""
        normalize = lambda text: re.sub(r"[^a-z0-9]", "", text.casefold())
        source_numbers = {
            normalize(match)
            for match in re.findall(
                r"(?<![a-z])(?:[$₹€£]\s*)?\d[\d,.]*(?:\s*(?:%|[kmb]|crore|cr|lakh|lakhs|million|billion))?",
                quote_text,
                re.IGNORECASE,
            )
        }
        claim_numbers = {
            normalize(match)
            for match in re.findall(
                r"(?<![a-z])(?:[$₹€£]\s*)?\d[\d,.]*(?:\s*(?:%|[kmb]|crore|cr|lakh|lakhs|million|billion))?",
                value,
                re.IGNORECASE,
            )
        }
        return claim_numbers.issubset(source_numbers)

    def _evidence_supports_number(
        self,
        value: Any,
        evidence_urls: Any,
        source_context: dict[str, dict[str, Any]],
        quotes: Any,
        *,
        percent: bool = False,
    ) -> bool:
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(float(value))
        ):
            return False
        normalized_urls = [
            self._normalize_evidence_url(url)
            for url in evidence_urls
            if isinstance(url, str)
        ] if isinstance(evidence_urls, list) else []
        if not normalized_urls or any(url not in source_context for url in normalized_urls):
            return False
        text = " ".join(
            quote for quote in quotes if isinstance(quote, str)
        ).casefold() if isinstance(quotes, list) else ""
        number = float(value)
        if number == 0:
            if percent:
                return bool(re.search(r"\b0(?:\.0+)?\s*%", text))
            return bool(
                re.search(r"\bfree\b", text)
                or re.search(r"[$₹€£]\s*0(?:\.0+)?\b", text)
            )
        candidates = {f"{number:g}"}
        if number.is_integer():
            candidates.add(f"{int(number):,}")
        for candidate in candidates:
            token = rf"(?<![\d.]){re.escape(candidate)}(?![\d.])"
            if percent:
                token += r"\s*%"
            if re.search(token, text):
                return True
        return False

    def _evidence_mentions(
        self,
        name: str,
        evidence_urls: Any,
        source_context: dict[str, dict[str, Any]],
    ) -> bool:
        if not self._has_valid_evidence_urls(evidence_urls, set(source_context)):
            return False
        needle = name.casefold().strip()
        normalized_needle = re.sub(r"[^a-z0-9]", "", needle)
        if not needle:
            return False
        for url in evidence_urls:
            normalized_url = self._normalize_evidence_url(url)
            text = str(source_context[normalized_url].get("text") or "").casefold()
            normalized_text = re.sub(r"[^a-z0-9]", "", text)
            if needle in text or (
                normalized_needle and normalized_needle in normalized_text
            ):
                return True
        return False

    @staticmethod
    def _merge_sources(
        existing: list[Source],
        additional: list[Source],
    ) -> list[Source]:
        merged: list[Source] = []
        seen: set[str] = set()
        for source in existing + additional:
            key = source.url or source.title or source.id
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            merged.append(source)
        return merged

    def _to_source(self, raw: Any, idx: int) -> Source | None:
        """Map an LangGraph/research source into PARSER.md §2.10."""
        if isinstance(raw, str):
            if not raw.strip():
                return None
            return Source(
                id=f"source-{idx + 1}",
                title=raw.strip(),
                url=raw.strip(),
            )
        if not isinstance(raw, dict):
            return None
        url = str(raw.get("url") or raw.get("source") or "")
        title = str(raw.get("title") or raw.get("source") or "")
        if not url and not title:
            return None
        return Source(
            id=(
                str(raw.get("id") or "")
                or self._slugify(title)
                or f"source-{idx + 1}"
            ),
            title=title,
            url=url,
            publisher=str(raw.get("publisher") or ""),
            date=str(raw.get("date") or ""),
            snippet=str(raw.get("snippet") or ""),
        )
