"""Targeted tests for the internal multi-provider research module.

Providers are replaced with in-memory fakes so these tests never call
Jina, Firecrawl, Crawl4AI, or LangGraph. They lock the important
invariants: bounded limits, fallback order, verbatim claim
traceability, strict graph validation, and metadata exposure.
"""
from __future__ import annotations

import json
from typing import Any

import pytest

from app.schemas.business import FormInput
import app.services.research as research_module
from app.services.research import (
    HARD_MAX_PAGES,
    HARD_MAX_QUESTIONS,
    HARD_MAX_RESULTS,
    NumericalClaim,
    PlannerOutcome,
    ResearchClient,
    ResearchQuestion,
    ScrapedPage,
    SearchResult,
    build_analysis_brief,
    plan_research,
    _coerce_number,
    _prepare_page,
    _validate_claims,
    _validate_graphs,
)


def test_research_limits_cap_questions_and_pages_at_two(monkeypatch):
    monkeypatch.setattr(research_module.settings, "research_max_questions", 8)
    monkeypatch.setattr(research_module.settings, "research_max_pages", 8)

    limits = research_module.research_limits()

    assert limits.max_questions == 2
    assert limits.max_pages == 2


def _json_answer(data: dict[str, Any]) -> dict[str, str]:
    return {"answer": json.dumps(data)}


class FakeLangGraph:
    """Task-dispatching fake for the three research LLM stages."""

    def __init__(
        self,
        plan: dict[str, Any],
        claims: list[dict[str, Any]],
        graphs: list[dict[str, Any]],
    ):
        self.plan = plan
        self.claims = claims
        self.graphs = graphs
        self.tasks: list[str] = []

    async def chat(self, payload: dict[str, Any]) -> dict[str, str]:
        task = str(payload.get("task") or "")
        self.tasks.append(task)
        if task == "research_plan":
            return _json_answer(self.plan)
        if task == "verify_numerical_evidence":
            return _json_answer({"claims": self.claims})
        if task == "generate_graph_data":
            return _json_answer({"graphs": self.graphs})
        return _json_answer({})

    async def close(self) -> None:
        return None


class FakeJina:
    name = "jina"

    def __init__(self, results: list[SearchResult], pages: dict[str, str]):
        self.results = results
        self.pages = pages
        self.last_error: str | None = None
        self.last_status: int | None = 200
        self.search_calls: list[str] = []
        self.read_calls: list[str] = []

    async def search(self, query: str, max_results: int | None = None) -> list[SearchResult]:
        self.search_calls.append(query)
        return list(self.results)[: max_results or len(self.results)]

    async def read(self, url: str) -> ScrapedPage:
        self.read_calls.append(url)
        content = self.pages.get(url)
        if content is None:
            return ScrapedPage(
                url=url,
                requested_url=url,
                title="missing",
                markdown="",
                source="jina_reader",
                success=False,
                error="not found",
            )
        return ScrapedPage(
            url=f"{url}-final",
            requested_url=url,
            title="Acme annual report",
            markdown=content,
            source="jina_reader",
            success=True,
        )

    async def close(self) -> None:
        return None


class FakeFirecrawl:
    name = "firecrawl"

    def __init__(self, results: list[SearchResult]):
        self.results = results
        self.last_error: str | None = None
        self.search_calls: list[str] = []

    async def search(self, query: str, max_results: int | None = None) -> list[SearchResult]:
        self.search_calls.append(query)
        return list(self.results)[: max_results or len(self.results)]

    async def close(self) -> None:
        return None


class FakeCrawl4AI:
    name = "crawl4ai"

    def __init__(self, pages: dict[str, str] | None = None):
        self.pages = pages or {}
        self.last_error: str | None = None
        self.scrape_calls: list[str] = []

    async def scrape(self, url: str) -> ScrapedPage:
        self.scrape_calls.append(url)
        content = self.pages.get(url, "")
        return ScrapedPage(
            url=url,
            requested_url=url,
            title="fallback",
            markdown=content,
            source="crawl4ai",
            success=bool(content),
            error=None if content else "fallback not needed",
        )

    async def close(self) -> None:
        return None


ACME_PAGE = (
    "Acme revenue was $10M in 2022 and $15M in 2023. "
    "Acme revenue was $15M in 2023. "
    "The annual report describes products, customers, and competitive "
    "pressures across several regions. Acme sells to enterprise and "
    "mid-market customers, and management expects continued investment "
    "in distribution and product development throughout the next year."
)
NEWS_PAGE = (
    "Acme reported revenue of $15M for 2023 in its annual report. "
    "Analysts compare Acme with Beta and Gamma, noting that the market "
    "remains competitive. The article explains the company's products, "
    "customer segments, pricing model, and regional footprint in detail."
)

PLAN = {
    "questions": [
        {
            "question": "How did Acme revenue change from 2022 to 2023?",
            "search_query": "Acme revenue 2022 2023",
            "target_entities": ["Acme"],
            "metrics": ["revenue"],
            "expected_units": ["USD"],
            "geographic_scope": "global",
            "time_period": "2022-2023",
            "intended_comparison": "year-over-year",
        }
    ]
}

CLAIMS = [
    {
        "metric_name": "annual_revenue",
        "value": 10000000,
        "unit": "USD",
        "currency": "USD",
        "entity": "Acme",
        "reporting_period": "2022",
        "source_url": "https://acme.com/report",
        "source_title": "Acme annual report",
        "source_excerpt": "Acme revenue was $10M in 2022",
        "claim_type": "reported",
        "confidence": 90,
    },
    {
        "metric_name": "annual_revenue",
        "value": 15000000,
        "unit": "USD",
        "currency": "USD",
        "entity": "Acme",
        "reporting_period": "2023",
        "source_url": "https://acme.com/report",
        "source_title": "Acme annual report",
        "source_excerpt": "Acme revenue was $15M in 2023",
        "claim_type": "reported",
        "confidence": 90,
    },
]

GRAPHS = [
    {
        "title": "Acme annual revenue",
        "graph_type": "line",
        "x_label": "Year",
        "y_label": "Revenue (USD)",
        "series": [
            {
                "name": "Acme",
                "data": [
                    {"period": "2022", "value": 10000000},
                    {"period": "2023", "value": 15000000},
                ],
            }
        ],
        "units": "USD",
        "source_refs": ["https://acme.com/report"],
        "interpretation": "Acme revenue grew from 2022 to 2023.",
        "completeness": "complete",
    }
]


def _client() -> tuple[ResearchClient, FakeLangGraph, FakeJina, FakeFirecrawl, FakeCrawl4AI]:
    llm = FakeLangGraph(PLAN, CLAIMS, GRAPHS)
    jina = FakeJina(
        [
            SearchResult(
                url="https://acme.com/report",
                title="Acme annual report",
                snippet="Acme revenue 2022 2023",
                source="jina",
            )
        ],
        {"https://acme.com/report": ACME_PAGE,
         "https://news.example/acme-revenue": NEWS_PAGE},
    )
    firecrawl = FakeFirecrawl(
        [
            SearchResult(
                url="https://news.example/acme-revenue",
                title="Acme revenue news",
                snippet="Acme revenue 2023",
                source="firecrawl",
            )
        ]
    )
    crawl4ai = FakeCrawl4AI()
    client = ResearchClient(
        model_client=llm,  # type: ignore[arg-type]
        jina=jina,  # type: ignore[arg-type]
        firecrawl=firecrawl,  # type: ignore[arg-type]
        crawl4ai=crawl4ai,  # type: ignore[arg-type]
    )
    return client, llm, jina, firecrawl, crawl4ai


def test_page_selection_requires_numeric_search_evidence():
    client, _, _, _, _ = _client()
    question = ResearchQuestion(
        question="What is Acme revenue?",
        search_query="Acme revenue",
        target_entities=["Acme"],
        metrics=["revenue"],
    )
    results = [
        SearchResult(
            url="https://acme.com/about",
            title="About Acme",
            snippet="Acme provides business software.",
            source="jina",
            question=question.question,
        ),
        SearchResult(
            url="https://acme.com/report",
            title="Acme revenue report",
            snippet="Acme reported revenue of $15M in 2024.",
            source="jina",
            question=question.question,
        ),
    ]
    selected = client._select_pages(results, [question], 2)
    assert [item.url for item in selected] == ["https://acme.com/report"]


def test_scraped_page_without_numeric_metric_is_not_verified():
    question = ResearchQuestion(
        question="Acme revenue",
        search_query="Acme revenue",
        target_entities=["Acme"],
        metrics=["revenue"],
    )
    result = SearchResult(
        url="https://acme.com/about",
        title="Acme company profile",
        snippet="Acme provides enterprise software.",
        source="jina",
    )
    page = ScrapedPage(
        url=result.url,
        title=result.title,
        markdown=(
            "Acme builds enterprise software for businesses and provides "
            "support across multiple product categories and customer markets. "
        ) * 3,
        source="jina_reader",
    )
    prepared = _prepare_page(page, result, question)
    assert prepared.verification_status == "unverified"
    assert prepared.excerpts == []
    assert prepared.error == "no relevant numerical evidence found on page"


@pytest.mark.asyncio
async def test_research_retries_search_with_numeric_query_before_reading_pages():
    class RetryJina(FakeJina):
        def __init__(self):
            super().__init__([], {"https://acme.com/report": ACME_PAGE})

        async def search(self, query, max_results=None):
            self.search_calls.append(query)
            if len(self.search_calls) == 1:
                return [SearchResult(
                    url="https://acme.com/about",
                    title="Acme overview",
                    snippet="Acme provides enterprise software.",
                    source="jina",
                )]
            return [SearchResult(
                url="https://acme.com/report",
                title="Acme revenue report",
                snippet="Acme reported revenue of $15M in 2023.",
                source="jina",
            )]

    llm = FakeLangGraph(PLAN, CLAIMS, GRAPHS)
    jina = RetryJina()
    client = ResearchClient(
        model_client=llm,  # type: ignore[arg-type]
        jina=jina,  # type: ignore[arg-type]
        firecrawl=FakeFirecrawl([]),
        crawl4ai=FakeCrawl4AI(),
    )
    try:
        result = await client.research(
            business={"business_name": "Acme", "industry": "Widgets"},
            research_types=["competitor_research"],
        )
    finally:
        await client.close()

    metadata = result["_research_metadata"]
    assert len(jina.search_calls) == 2
    assert "official annual report published statistics" in jina.search_calls[1]
    assert metadata["numeric_search"][0]["numeric_results"] == 1
    assert metadata["pages_scraped"] == 1
    assert metadata["numerical_claims_verified"] == 2
    assert all("$" in source["snippet"] for source in result["raw"]["search_results"])


@pytest.mark.asyncio
async def test_research_pipeline_bounded_and_metadata_complete():
    client, llm, jina, firecrawl, crawl4ai = _client()
    try:
        result = await client.research(
            business={
                "business_name": "Acme",
                "industry": "Widgets",
                "competitors": ["Beta"],
            },
            research_types=["competitor_research"],
        )
    finally:
        await client.close()

    metadata = result["_research_metadata"]
    assert llm.tasks == [
        "research_plan",
        "verify_numerical_evidence",
        "generate_graph_data",
    ]
    assert len(metadata["questions"]) <= HARD_MAX_QUESTIONS
    assert metadata["searches_performed"] == 1
    assert len(jina.search_calls) == 1
    assert "Acme revenue 2022 2023" in jina.search_calls[0]
    assert "reported numerical figures" in jina.search_calls[0]
    assert firecrawl.search_calls == jina.search_calls
    assert metadata["pages_selected"] <= HARD_MAX_PAGES
    assert metadata["pages_selected"] == 2
    assert metadata["pages_scraped"] == 2
    assert metadata["scrape_attempts"] == 2
    assert crawl4ai.scrape_calls == []

    assert metadata["numerical_claims_verified"] == 2
    assert metadata["graphs_generated"] == 1
    assert metadata["graph_generation_status"] == "completed"
    assert metadata["graphs"][0]["units"] == "USD"
    assert metadata["graphs"][0]["completeness"] == "complete"
    assert "jina" in metadata["providers_used"]
    assert "firecrawl" in metadata["providers_used"]
    assert "jina_reader" in metadata["providers_used"]

    # The wire-compatible shape is still present.
    assert "competitor_research" in result["results"]
    assert result["batch_statuses"]["competitor_research"]["status"] == "completed"


def test_claims_require_verbatim_excerpt_and_scraped_source():
    page = ScrapedPage(
        url="https://acme.com/report-final",
        requested_url="https://acme.com/report",
        title="Acme annual report",
        markdown=ACME_PAGE,
        source="jina_reader",
    )
    good = dict(CLAIMS[0])

    fabricated = dict(good)
    fabricated["source_excerpt"] = "Acme revenue was $99B in 2022"
    assert _validate_claims([fabricated], [page]) == []

    offsite = dict(good)
    offsite["source_url"] = "https://unscraped.example/report"
    assert _validate_claims([offsite], [page]) == []

    low_confidence = dict(good)
    low_confidence["confidence"] = 10
    assert _validate_claims([low_confidence], [page]) == []

    accepted = _validate_claims([good], [page])
    assert len(accepted) == 1
    assert accepted[0].value == 10000000

    unrelated = dict(good)
    unrelated["entity"] = "Dr Sturm"
    question = ResearchQuestion(
        question="Acme revenue in 2022",
        search_query="Acme annual revenue 2022",
        target_entities=["Acme"],
        metrics=["annual revenue"],
    )
    assert _validate_claims([unrelated], [page], [question]) == []
    assert len(_validate_claims([good], [page], [question])) == 1


def _claim(
    value: float,
    period: str,
    entity: str = "Acme",
    *,
    unit: str = "USD",
    metric: str = "annual_revenue",
) -> NumericalClaim:
    return NumericalClaim(
        metric_name=metric,
        value=value,
        unit=unit,
        currency=unit,
        entity=entity,
        reporting_period=period,
        source_url="https://acme.com/report",
        source_title="Acme annual report",
        source_excerpt=f"Acme revenue was {value} in {period}",
        claim_type="reported",
        confidence=90,
    )


def test_graphs_reject_unverified_values_and_bad_pies():
    claims = [_claim(10000000, "2022"), _claim(15000000, "2023")]

    unverified = {
        "title": "Acme revenue",
        "graph_type": "bar",
        "series": [
            {
                "name": "Acme",
                "data": [
                    {"period": "2022", "value": 10000000},
                    {"period": "2023", "value": 99999999},
                ],
            }
        ],
        "units": "USD",
        "source_refs": ["https://acme.com/report"],
        "completeness": "complete",
    }
    assert _validate_graphs([unverified], claims) == []

    pct_claims = [
        _claim(60, "2023", "Acme", unit="%", metric="market_share"),
        _claim(40, "2023", "Beta", unit="%", metric="market_share"),
    ]
    invalid_pie = {
        "title": "Market share",
        "graph_type": "pie",
        "series": [
            {
                "name": "market share",
                "data": [
                    {"period": "Acme", "value": 60},
                    {"period": "Beta", "value": 30},
                ],
            }
        ],
        "units": "%",
        "source_refs": ["https://acme.com/report"],
        "completeness": "complete",
    }
    # 60 + 30 is not a valid 100% whole.
    assert _validate_graphs([invalid_pie], pct_claims) == []

    valid_pie = {
        **invalid_pie,
        "series": [
            {
                "name": "market share",
                "data": [
                    {"period": "Acme", "value": 60},
                    {"period": "Beta", "value": 40},
                ],
            }
        ],
    }
    accepted = _validate_graphs([valid_pie], pct_claims)
    assert len(accepted) == 1
    assert accepted[0].graph_type == "pie"


def test_graphs_preserve_missing_values_and_downgrade_completeness():
    claims = [_claim(10000000, "2022"), _claim(15000000, "2023")]
    graph = {
        "title": "Acme revenue",
        "graph_type": "line",
        "series": [
            {
                "name": "Acme",
                "data": [
                    {"period": "2022", "value": 10000000},
                    {"period": "2023", "value": 15000000},
                    {"period": "2024", "value": None},
                ],
            }
        ],
        "units": "USD",
        "source_refs": ["https://acme.com/report"],
        "completeness": "complete",
    }
    accepted = _validate_graphs([graph], claims)
    assert len(accepted) == 1
    assert accepted[0].series[0]["data"][-1] == {"period": "2024", "value": None}
    assert accepted[0].completeness == "partial"


def test_coerce_number_handles_real_world_formats():
    assert _coerce_number("$15M") == 15000000
    assert _coerce_number("15 million") == 15000000
    assert _coerce_number("1,500") == 1500
    assert _coerce_number("(2.5)%") == -2.5
    assert _coerce_number("USD 15") == 15
    assert _coerce_number("2023-24") is None


def test_research_metadata_is_exposed_on_analysis_result():
    from app.orchestrator import Orchestrator

    orch = Orchestrator(model_client=_NoopLLM(), research_client=_NoopResearch())  # type: ignore[arg-type]
    result = orch._build_analysis_result(
        form_input=FormInput(
            business_name="Acme",
            idea="Widgets for teams",
            industry="Widgets",
        ),
        llm_response={},
        research={},
        processing_time_ms=1,
        research_metadata={"questions": [{"question": "Q"}], "limits": {"max_pages": 3}},
    )
    assert result.metadata.research["questions"][0]["question"] == "Q"
    assert result.metadata.research["limits"]["max_pages"] == 3


class _NoopLLM:
    async def close(self) -> None:
        return None


class _NoopResearch:
    async def close(self) -> None:
        return None


# ── Context-aware planning and reuse ────────────────────────────


@pytest.mark.asyncio
async def test_planner_reports_research_not_needed():
    llm = FakeLangGraph(
        {"research_needed": False, "reason": "context sufficient", "questions": []},
        [],
        [],
    )
    outcome = await plan_research(
        llm,  # type: ignore[arg-type]
        {"business_name": "Acme"},
        "compare Acme and Beta",
        "sess",
        existing_context={"profile": {"business_name": "Acme"}},
        prior_research={"search_queries": ["acme revenue 2022 2023"]},
    )
    assert isinstance(outcome, PlannerOutcome)
    assert outcome.research_needed is False
    assert outcome.questions == []
    assert outcome.reason == "context sufficient"
    assert llm.tasks == ["research_plan"]


@pytest.mark.asyncio
async def test_planner_failure_falls_back_without_raising():
    class FailingLLM:
        async def chat(self, payload):
            raise RuntimeError("llm down")

        async def close(self):
            return None

    outcome = await plan_research(
        FailingLLM(),  # type: ignore[arg-type]
        {"business_name": "Acme"},
        "compare Acme and Beta",
        "sess",
    )
    assert outcome.mode == "fallback"
    assert outcome.questions == []
    assert outcome.research_needed is True


@pytest.mark.asyncio
async def test_research_skipped_when_context_is_sufficient():
    plan = {"research_needed": False, "reason": "already answered", "questions": []}
    llm = FakeLangGraph(plan, CLAIMS, GRAPHS)
    jina = FakeJina(
        [SearchResult(url="https://acme.com/report", title="t", snippet="s", source="jina")],
        {"https://acme.com/report": ACME_PAGE},
    )
    firecrawl = FakeFirecrawl([])
    crawl4ai = FakeCrawl4AI()
    client = ResearchClient(model_client=llm, jina=jina, firecrawl=firecrawl, crawl4ai=crawl4ai)
    try:
        result = await client.research(
            business={"business_name": "Acme", "user_query": "revenue?"},
            research_types=["competitor_research"],
            existing_context={"profile": {"business_name": "Acme"}},
            allow_no_research=True,
        )
    finally:
        await client.close()

    metadata = result["_research_metadata"]
    assert metadata["status"] == "skipped"
    assert metadata["research_needed"] is False
    assert metadata["stages"]["search"] == "skipped"
    assert jina.search_calls == []
    assert firecrawl.search_calls == []
    assert crawl4ai.scrape_calls == []
    # Only the planner ran — no verification or graph LLM calls.
    assert llm.tasks == ["research_plan"]


@pytest.mark.asyncio
async def test_planner_avoids_repeating_prior_queries():
    llm = FakeLangGraph(PLAN, CLAIMS, GRAPHS)
    jina = FakeJina(
        [SearchResult(url="https://acme.com/report", title="t", snippet="s", source="jina")],
        {"https://acme.com/report": ACME_PAGE},
    )
    firecrawl = FakeFirecrawl([])
    crawl4ai = FakeCrawl4AI()
    client = ResearchClient(model_client=llm, jina=jina, firecrawl=firecrawl, crawl4ai=crawl4ai)
    try:
        result = await client.research(
            business={"business_name": "Acme", "user_query": "revenue again"},
            research_types=["competitor_research"],
            prior_research={
                "search_queries": ["acme revenue 2022 2023"],
                "questions": [PLAN["questions"][0]["question"]],
            },
        )
    finally:
        await client.close()

    metadata = result["_research_metadata"]
    # The planner question was deduped away, so deterministic fallback
    # questions ran instead — with a different, numerical-focused query.
    assert metadata["planner_mode"] == "fallback"
    assert "Acme revenue 2022 2023" not in metadata["search_queries"]
    assert len(jina.search_calls) == 2
    assert jina.search_calls == metadata["search_queries"]
    assert "market share" in jina.search_calls[1]
    assert jina.read_calls == []


def test_build_analysis_brief_is_compact_and_bounded():
    metadata = {
        "questions": [{"question": "Q1"}],
        "numerical_claims": [claim.as_dict() for claim in (_claim(10, "2022"),)],
        "graphs": [graph.as_dict() for graph in _validate_graphs(GRAPHS, [_claim(10000000, "2022"), _claim(15000000, "2023")])],
        "evidence": [
            {
                "source_title": "Acme annual report",
                "source_url": "https://acme.com/report",
                "publication_date": "",
                "verification_status": "verified",
                "excerpts": ["x" * 1000],
            }
        ],
        "graph_generation_status": "completed",
        "stages": {"verification": "completed"},
        "status": "completed",
        "partial": False,
    }
    brief = build_analysis_brief(metadata)
    assert brief["questions"] == ["Q1"]
    assert brief["verified_claims"][0]["entity"] == "Acme"
    assert brief["verified_claims"][0]["verification_status"] == "verified"
    assert len(brief["verified_claims"][0]["source_excerpt"]) <= 400
    assert brief["graphs"][0]["graph_type"] == "line"
    assert len(brief["evidence"][0]["excerpts"][0]) <= 400
    assert "label any inference" in brief["instruction"]
    # No raw page bodies ever leak into the brief.
    assert "markdown" not in json.dumps(brief)


def test_orchestrator_maps_research_to_charts_tables_and_context():
    from app.orchestrator import Orchestrator

    orch = Orchestrator(model_client=_NoopLLM(), research_client=_NoopResearch())  # type: ignore[arg-type]
    acme_claims = [_claim(10000000, "2022"), _claim(15000000, "2023")]
    cross_entity_claims = [
        _claim(15000000, "2023"),
        _claim(14000000, "2023", "Beta"),
    ]
    chart_metadata = {
        "graphs": [
            graph.as_dict()
            for graph in _validate_graphs(GRAPHS, acme_claims)
        ],
        "numerical_claims": [claim.as_dict() for claim in acme_claims],
    }
    table_metadata = {
        "graphs": [],
        "numerical_claims": [
            claim.as_dict() for claim in cross_entity_claims
        ],
    }

    charts = orch._charts_from_research(chart_metadata)
    assert len(charts) == 1
    assert charts[0].kind == "line"
    assert charts[0].series[0].name == "Acme"
    assert [p.value for p in charts[0].series[0].points] == [10000000, 15000000]

    tables = orch._comparisons_from_research(table_metadata)
    assert tables and tables[0].entities == ["Acme", "Beta"]

    # Round trip: analysis → compact context → echoed back → merged.
    prior = orch._research_context_from_analysis(
        {"metadata": {"research": chart_metadata}}
    )
    assert prior["verified_claims"][0]["source_url"] == "https://acme.com/report"
    # The compact shape (context_update.research) re-extracts too.
    echoed = orch._research_context_from_analysis(
        {"metadata": {"research": prior}}
    )
    assert echoed["verified_claims"] == prior["verified_claims"]
    assert echoed["sources"] == prior["sources"]
    merged = orch._merge_research_contexts(prior, prior)
    assert len(merged["verified_claims"]) == len(prior["verified_claims"])
    assert merged["pages_scraped"] == prior["pages_scraped"]


@pytest.mark.asyncio
async def test_chat_reuses_context_without_repeat_research():
    """When the planner says context is sufficient, chat answers from
    the accumulated research context and no provider call is made."""
    from unittest.mock import AsyncMock

    from app.orchestrator import Orchestrator
    from app.services.langgraph_client import LangGraphClient

    plan = {"research_needed": False, "reason": "already answered", "questions": []}
    llm = FakeLangGraph(plan, CLAIMS, GRAPHS)
    jina = FakeJina(
        [SearchResult(url="https://acme.com/report", title="t", snippet="s", source="jina")],
        {"https://acme.com/report": ACME_PAGE},
    )
    research_client = ResearchClient(
        model_client=llm, jina=jina, firecrawl=FakeFirecrawl([]), crawl4ai=FakeCrawl4AI()
    )

    orchestrator_llm = AsyncMock(spec=LangGraphClient)
    orchestrator_llm.chat = AsyncMock(
        side_effect=[
            {  # decide_research_need
                "needs_research": True,
                "research_plan": ["competitor_research"],
                "wants_visualizations": False,
            },
            {"answer": "Answered from verified context", "sources": []},
        ]
    )

    orch = Orchestrator(model_client=orchestrator_llm, research_client=research_client)  # type: ignore[arg-type]
    prior_research = {
        "questions": ["How did Acme revenue change?"],
        "search_queries": ["acme revenue 2022 2023"],
        "verified_claims": [
            {
                "entity": "Acme",
                "metric_name": "annual_revenue",
                "value": 15000000,
                "unit": "USD",
                "reporting_period": "2023",
                "geography": "",
                "source_url": "https://acme.com/report",
            }
        ],
        "graphs": [],
        "sources": [{"title": "Acme annual report", "url": "https://acme.com/report"}],
        "pages_scraped": 1,
        "graph_generation_status": "not_requested",
        "status": "completed",
        "stages": {},
    }
    try:
        response = await orch.chat(
            session_id="sid",
            message="Why did revenue grow?",
            # The UI echoes the compact research context back with the
            # analysis (same shape as context_update.research).
            current_analysis={"metadata": {"research": prior_research}},
        )
    finally:
        await research_client.close()

    assert response.answer == "Answered from verified context"
    # No provider search happened; only the planner task ran.
    assert jina.search_calls == []
    assert llm.tasks == ["research_plan"]
    # The prior evidence was carried into the answer payload and response.
    answer_payload = orchestrator_llm.chat.await_args_list[1].args[0]
    assert answer_payload["research_context"]["verified_claims"][0]["entity"] == "Acme"
    assert response.research["status"] == "skipped"
    assert response.research_context["verified_claims"][0]["entity"] == "Acme"
    assert response.sources[0].url == "https://acme.com/report"


def test_financial_window_keeps_cap_and_prefers_financial_lines():
    from app.services.research import MAX_LLM_SOURCE_CHARS, _financial_window

    filler = "Legal boilerplate and navigation text without numbers. " * 200
    revenue_line = "| Net sales | $191.5 million | $194.0 million |"
    context_line = "Management discussed full year results and outlook."
    markdown = "\n".join(
        [f"# 10-K cover page {i}" for i in range(30)]
        + [filler]
        + [context_line, revenue_line, context_line]
        + [filler]
    )
    window = _financial_window(markdown, MAX_LLM_SOURCE_CHARS)
    # Hard cap preserved.
    assert len(window) <= MAX_LLM_SOURCE_CHARS
    # The financial line survived even though it sits far past the head.
    assert "$191.5 million" in window
    assert "full year results" in window

    # Short pages pass through untouched.
    assert _financial_window("short page", 8000) == "short page"
