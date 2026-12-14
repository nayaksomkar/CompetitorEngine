"""
Lightweight multi-provider web research module.

This module calls external research provider APIs directly.
Provider integrations:

  * Jina AI       — Search (``s.jina.ai``) + Reader (``r.jina.ai``)
  * Firecrawl     — Search (``api.firecrawl.dev/v2/search``)
  * Crawl4AI      — Scrape (``api.crawl4ai.com/tools/scrape``)

All fetching happens on the providers' infrastructure. There is no
local browser, no Playwright/Selenium, no separate container and no
background worker.

Pipeline (bounded, one request at a time):

  1. LangGraph plans up to eight dashboard-focused research questions.
  2. Each question is searched with Jina Search. Firecrawl Search is
     used only when Jina fails or returns too few usable results.
  3. Up to eight unique pages (one per domain where possible) are
     selected by source quality, then scraped with Jina Reader.
     Crawl4AI is used only as a fallback for a page Reader could not
     extract.
  4. LangGraph verifies numerical claims against the scraped Markdown.
  5. LangGraph turns *verified* claims into graph-ready data, which is
     validated against a strict schema before being returned.

Provider failures never crash the analysis: the module returns a
partial result with failure metadata instead.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import re
import time
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse

import httpx
import structlog

from app.config import settings
from app.services.langgraph_client import (
    LangGraphClient,
    _parse_json_reply,
    get_default_model_client,
)

logger = structlog.get_logger(__name__)


# ── Hard backend limits ─────────────────────────────────────────
# The environment may lower these but must not raise them: UI values
# can never bypass the backend-enforced free-tier budget.
HARD_MAX_QUESTIONS = 2
HARD_MAX_RESULTS = 2
HARD_MAX_PAGES = 2
HARD_MAX_RETRIES = 1

# Max bytes read from a single provider response. Provider SDKs are
# deliberately avoided; a bounded stream keeps Render memory flat.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_MARKDOWN_CHARS = 60_000
MAX_LLM_SOURCE_CHARS = 8_000
MAX_CLAIMS = 40
MAX_GRAPHS = 5

# Financial-relevance matching for the verifier's source window.
_FINANCIAL_KEYWORD_RE = re.compile(
    r"(revenue|net sales|sales|income|profit|margin|growth|market size|market share|"
    r"earnings|ebitda|operating|fiscal|quarter|full[- ]year|announced|"
    r"employees|customers|units sold|guidance|outlook|subscription|"
    r"arr|mrr|valuation|funding|raised|price|pricing|cost|rating|reviews?|"
    r"stores|users|orders|units|cagr)",
    re.IGNORECASE,
)
_NUMERIC_VALUE_RE = re.compile(
    r"(?:[$€£¥₹]\s?[\d.,]+|\b\d+(?:[.,]\d+)?\s?(?:%|percent|"
    r"million|billion|crore|lakh|ml|kg|grams?|units?|stores?|reviews?)?\b)",
    re.IGNORECASE,
)
_MONEY_RE = re.compile(
    r"([$€£¥₹]\s?[\d.,]+|\b\d[\d.,]*\s?%|\b\d[\d.,]{2,}\b)"
)
_NUMERIC_CONTEXT_RE = re.compile(
    r"\b(revenue|sales|income|profit|margin|growth|cagr|market size|market share|"
    r"price|pricing|cost|rating|reviews?|customers|users|units|stores|employees|"
    r"headcount|funding|valuation|arr|mrr|million|billion|crore|lakh|"
    r"percent|quarter|fiscal year|stars?)\b|"
    r"(?<=\d)(?:ml|millilit(?:er|re)s?|kg|grams?|g|units?)\b|"
    r"[$€£¥₹%]",
    re.IGNORECASE,
)

MIN_CONTENT_CHARS = 160
MIN_CONTENT_WORDS = 25

# ── Provider endpoints ──────────────────────────────────────────
JINA_SEARCH_URL = "https://s.jina.ai/"
JINA_READER_URL = "https://r.jina.ai/"
FIRECRAWL_SEARCH_URL = "https://api.firecrawl.dev/v2/search"
CRAWL4AI_SCRAPE_URL = "https://api.crawl4ai.com/tools/scrape"

# Search request timeout used by the orchestrator's bounded lookup budget.
LOOKUP_HTTP_TIMEOUT_S = 60


class ResearchError(Exception):
    """Raised when research fails unrecoverably for a lookup."""


@dataclass(frozen=True)
class ResearchLimits:
    max_questions: int
    results_per_question: int
    max_pages: int
    max_retries: int
    search_timeout: float
    scrape_timeout: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "max_questions": self.max_questions,
            "results_per_question": self.results_per_question,
            "max_pages": self.max_pages,
            "max_retries": self.max_retries,
            "search_timeout": self.search_timeout,
            "scrape_timeout": self.scrape_timeout,
        }


def research_limits() -> ResearchLimits:
    """Return runtime limits, clamped to the backend hard caps."""
    return ResearchLimits(
        max_questions=max(1, min(int(settings.research_max_questions), HARD_MAX_QUESTIONS)),
        results_per_question=max(
            1, min(int(settings.research_results_per_question), HARD_MAX_RESULTS)
        ),
        max_pages=max(1, min(int(settings.research_max_pages), HARD_MAX_PAGES)),
        max_retries=max(0, min(int(settings.research_max_retries), HARD_MAX_RETRIES)),
        search_timeout=float(settings.research_search_timeout),
        scrape_timeout=float(settings.research_scrape_timeout),
    )


# Import-time aliases kept for anything that imported the old module
# constants directly. Runtime code uses ``research_limits()``.
MAX_QUESTIONS = research_limits().max_questions
RESULTS_PER_QUESTION = research_limits().results_per_question
MAX_PAGES = research_limits().max_pages
MAX_RETRIES = research_limits().max_retries
SEARCH_TIMEOUT = research_limits().search_timeout
SCRAPE_TIMEOUT = research_limits().scrape_timeout


# ── Normalized research models ──────────────────────────────────

@dataclass
class ResearchQuestion:
    """A focused, measurable research question from the planner."""

    question: str
    search_query: str
    target_entities: list[str] = field(default_factory=list)
    metrics: list[str] = field(default_factory=list)
    expected_units: list[str] = field(default_factory=list)
    geographic_scope: str = "global"
    time_period: str = "recent"
    intended_comparison: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "question": self.question,
            "search_query": self.search_query,
            "target_entities": self.target_entities,
            "metrics": self.metrics,
            "expected_units": self.expected_units,
            "geographic_scope": self.geographic_scope,
            "time_period": self.time_period,
            "intended_comparison": self.intended_comparison,
        }


@dataclass
class SearchResult:
    """Normalized search result from any provider."""

    url: str
    title: str
    snippet: str
    source: str  # "jina" | "firecrawl"
    metadata: dict[str, Any] = field(default_factory=dict)
    question: str = ""


@dataclass
class ScrapedPage:
    """Normalized, cleaned page content."""

    url: str
    title: str
    markdown: str
    source: str  # "jina_reader" | "crawl4ai"
    requested_url: str = ""  # URL originally requested (before redirects)
    success: bool = True
    error: str | None = None
    # Verification metadata (filled by _prepare_page)
    published_date: str = ""
    content_hash: str = ""
    relevance_score: float = 0.0
    verification_status: str = "unverified"  # verified | unverified | duplicate | failed
    excerpts: list[str] = field(default_factory=list)
    source_type: str = "other"
    research_question: str = ""


@dataclass
class NumericalClaim:
    """A verified numerical claim with full traceability."""

    metric_name: str
    value: float | str
    unit: str
    currency: str | None
    entity: str
    reporting_period: str
    source_url: str
    source_title: str
    source_excerpt: str
    claim_type: str  # reported | estimate | forecast | calculated | qualitative
    confidence: int = 0
    geography: str = ""
    publication_date: str = ""
    # Set to "verified" only after _validate_claims has checked the
    # excerpt against the scraped page text and the source URL.
    verification_status: str = "verified"

    def as_dict(self) -> dict[str, Any]:
        return {
            "metric_name": self.metric_name,
            "value": self.value,
            "unit": self.unit,
            "currency": self.currency,
            "entity": self.entity,
            "reporting_period": self.reporting_period,
            "geography": self.geography,
            "source_url": self.source_url,
            "source_title": self.source_title,
            "source_excerpt": self.source_excerpt,
            "publication_date": self.publication_date,
            "claim_type": self.claim_type,
            "confidence": self.confidence,
            "verification_status": self.verification_status,
        }


@dataclass
class EvidenceSource:
    """Normalized evidence record for one scraped source."""

    source_title: str
    source_url: str
    source_type: str
    markdown: str
    excerpts: list[str]
    numerical_claims: list[dict[str, Any]]
    metric_names: list[str]
    numeric_values: list[float]
    units: list[str]
    currencies: list[str]
    reporting_periods: list[str]
    publication_date: str
    extraction_status: str
    verification_status: str

    def compact(self) -> dict[str, Any]:
        """Response-safe form: excerpts and claims, no full page body."""
        return {
            "source_title": self.source_title,
            "source_url": self.source_url,
            "source_type": self.source_type,
            "extracted_markdown_chars": len(self.markdown),
            "excerpts": self.excerpts,
            "numerical_claims": self.numerical_claims,
            "metric_names": self.metric_names,
            "numeric_values": self.numeric_values,
            "units": self.units,
            "currencies": self.currencies,
            "reporting_periods": self.reporting_periods,
            "publication_date": self.publication_date,
            "extraction_status": self.extraction_status,
            "verification_status": self.verification_status,
        }


@dataclass
class GraphData:
    """Validated, graph-ready structured data."""

    title: str
    graph_type: str  # "bar" | "line" | "pie" | "scatter"
    x_label: str
    y_label: str
    series: list[dict[str, Any]]
    units: str
    reporting_periods: list[str]
    source_refs: list[str]
    interpretation: str
    completeness: str  # "complete" | "partial" | "insufficient"

    def as_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "graph_type": self.graph_type,
            "x_label": self.x_label,
            "y_label": self.y_label,
            "series": self.series,
            "units": self.units,
            "reporting_periods": self.reporting_periods,
            "source_refs": self.source_refs,
            "interpretation": self.interpretation,
            "completeness": self.completeness,
        }


@dataclass
class ResearchResult:
    """Complete research output (kept for callers that want a typed view)."""

    questions: list[ResearchQuestion]
    searches_performed: int
    pages_selected: int
    pages_scraped: int
    pages_failed: int
    providers_used: list[str]
    numerical_claims: list[NumericalClaim]
    graphs: list[GraphData]
    graph_generation_status: str
    raw_sources: list[dict[str, Any]]
    raw_scraped: list[ScrapedPage]
    provider_failures: list[dict[str, Any]] = field(default_factory=list)
    evidence: list[EvidenceSource] = field(default_factory=list)


# ── Provider adapters ───────────────────────────────────────────

class _BaseProvider:
    """Shared bounded HTTP plumbing for the three providers."""

    name = "provider"

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key
        self._client: httpx.AsyncClient | None = None
        self.last_error: str | None = None
        self.last_status: int | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            headers = {"Accept": "application/json", "Content-Type": "application/json"}
            if self.api_key:
                headers["Authorization"] = f"Bearer {self.api_key}"
            self._client = httpx.AsyncClient(
                headers=headers,
                timeout=httpx.Timeout(30.0, connect=10.0),
                limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
            )
        return self._client

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    async def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> Any | None:
        """Fetch JSON with a hard response-size cap (streamed, not buffered)."""
        client = await self._get_client()
        self.last_error = None
        self.last_status = None
        try:
            async with client.stream(
                method,
                url,
                params=params,
                json=json_body,
                headers=extra_headers,
                timeout=timeout or 30.0,
            ) as response:
                self.last_status = response.status_code
                if response.status_code >= 400:
                    body = b""
                    async for chunk in response.aiter_bytes():
                        body += chunk
                        if len(body) >= 2048:
                            break
                    message = body.decode("utf-8", "replace")[:300]
                    self.last_error = f"HTTP {response.status_code}: {message}"
                    return None

                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_RESPONSE_BYTES:
                        self.last_error = (
                            f"response exceeded {MAX_RESPONSE_BYTES} bytes"
                        )
                        return None
                    chunks.append(chunk)
        except httpx.TimeoutException as exc:
            self.last_error = f"timeout: {exc}"
            return None
        except httpx.HTTPError as exc:
            self.last_error = f"transport error: {exc}"
            return None
        except Exception as exc:  # defensive: provider failure must not crash
            self.last_error = f"unexpected error: {exc}"
            return None

        if not chunks:
            self.last_error = "empty response"
            return None
        try:
            return json.loads(b"".join(chunks))
        except ValueError:
            self.last_error = "invalid JSON response"
            return None


def _items_from_payload(payload: Any) -> list[dict[str, Any]]:
    """Extract a list of result dicts from provider-specific envelopes."""
    if not isinstance(payload, dict):
        return []
    for key in ("data", "results", "items"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
        if isinstance(value, dict):
            for nested_key in ("results", "items", "data", "web", "pages"):
                nested = value.get(nested_key)
                if isinstance(nested, list):
                    return [item for item in nested if isinstance(item, dict)]
            if "url" in value or "content" in value or "markdown" in value:
                return [value]
    for key in ("results", "items"):
        value = payload.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


class JinaProvider(_BaseProvider):
    """Jina AI Search (primary) and Reader (primary extraction)."""

    name = "jina"

    def __init__(self, api_key: str | None = None):
        super().__init__(api_key if api_key is not None else settings.jina_api_key)

    async def search(
        self, query: str, max_results: int | None = None
    ) -> list[SearchResult]:
        limit = max(1, min(int(max_results or RESULTS_PER_QUESTION), HARD_MAX_RESULTS))
        query = (query or "")[:500]
        headers = {"X-Respond-With": "no-content"}
        timeout = research_limits().search_timeout

        payload = await self._request_json(
            "GET",
            JINA_SEARCH_URL,
            params={"q": query, "num": limit},
            extra_headers=headers,
            timeout=timeout,
        )
        # The owner's integration pattern also supports POST. Use it
        # only for transient 5xx/transport failures; retrying auth or
        # rate-limit failures would waste the free-tier budget.
        if payload is None and (
            self.last_status is None or self.last_status >= 500
        ):
            payload = await self._request_json(
                "POST",
                JINA_SEARCH_URL,
                params={"q": query, "num": limit},
                json_body={"q": query, "num": limit},
                extra_headers=headers,
                timeout=timeout,
            )

        results: list[SearchResult] = []
        for item in _items_from_payload(payload)[:limit]:
            url = item.get("url") or item.get("link")
            if not isinstance(url, str) or not _is_http_url(url):
                continue
            results.append(
                SearchResult(
                    url=url,
                    title=str(item.get("title") or "").strip(),
                    snippet=str(
                        item.get("description")
                        or item.get("snippet")
                        or item.get("content")
                        or ""
                    ).strip(),
                    source=self.name,
                    metadata={
                        "published_time": item.get("publishedTime")
                        or item.get("published_time")
                        or "",
                        "provider_status": self.last_status,
                    },
                )
            )
        return results

    async def read(self, url: str) -> ScrapedPage:
        """Extract Markdown for one URL with Jina Reader."""
        timeout = research_limits().scrape_timeout
        headers = {
            "X-Respond-With": "markdown",
            "X-Max-Tokens": "8000",
            "X-Timeout": str(max(5, min(int(timeout), 180))),
            "X-Retain-Images": "none",
            "X-Retain-Links": "text",
        }
        payload = await self._request_json(
            "GET",
            f"{JINA_READER_URL}{url}",
            extra_headers=headers,
            timeout=timeout,
        )
        if payload is None:
            return ScrapedPage(
                url=url,
                title=_title_from_url(url),
                markdown="",
                source="jina_reader",
                success=False,
                error=self.last_error or "reader returned no data",
            )

        item: dict[str, Any] = {}
        data = payload.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            item = data[0]
        elif isinstance(data, dict):
            item = data

        content = (
            item.get("content")
            or item.get("markdown")
            or item.get("text")
            or ""
        )
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        http_status = item.get("httpStatus") or item.get("status")
        if isinstance(http_status, int) and http_status >= 400:
            return ScrapedPage(
                url=url,
                title=str(item.get("title") or _title_from_url(url)),
                markdown="",
                source="jina_reader",
                success=False,
                error=f"target returned HTTP {http_status}",
            )

        return ScrapedPage(
            url=str(item.get("finalUrl") or item.get("url") or url),
            title=str(item.get("title") or metadata.get("title") or _title_from_url(url)),
            markdown=str(content),
            source="jina_reader",
            success=bool(str(content).strip()),
            published_date=str(
                item.get("publishedTime")
                or metadata.get("publishedTime")
                or metadata.get("date")
                or ""
            ),
            error=None if str(content).strip() else "reader returned empty content",
            source_type=_source_type(url, str(item.get("title") or "")),
        )


class FirecrawlProvider(_BaseProvider):
    """Firecrawl v2 Search (fallback search provider)."""

    name = "firecrawl"

    def __init__(self, api_key: str | None = None):
        super().__init__(api_key if api_key is not None else settings.firecrawl_api_key)

    async def search(
        self,
        query: str,
        max_results: int | None = None,
        *,
        include_content: bool = False,
    ) -> list[SearchResult]:
        limit = max(1, min(int(max_results or RESULTS_PER_QUESTION), HARD_MAX_RESULTS))
        if not self.api_key:
            self.last_error = "FIRECRAWL_API_KEY is not configured"
            return []

        body: dict[str, Any] = {
            "query": (query or "")[:500],
            "limit": limit,
            "sources": ["web"],
            "safe": True,
            "ignoreInvalidURLs": True,
            "timeout": int(research_limits().search_timeout * 1000),
        }
        # Current v2 API nests main-content filtering in scrapeOptions.
        # Search intentionally does NOT request scraping by default so
        # it cannot bypass the three-page scrape budget.
        if include_content:
            body["scrapeOptions"] = {
                "onlyMainContent": True,
                "formats": [{"type": "markdown"}],
                "parsers": ["pdf"],
            }

        payload = await self._request_json(
            "POST",
            FIRECRAWL_SEARCH_URL,
            json_body=body,
            timeout=research_limits().search_timeout,
        )
        if payload is None:
            return []

        data = payload.get("data") if isinstance(payload, dict) else None
        if isinstance(data, dict):
            raw_items = data.get("web") or []
        elif isinstance(data, list):
            raw_items = data
        else:
            raw_items = _items_from_payload(payload)

        results: list[SearchResult] = []
        for item in raw_items[:limit]:
            if not isinstance(item, dict):
                continue
            url = item.get("url")
            if not isinstance(url, str) or not _is_http_url(url):
                continue
            metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
            results.append(
                SearchResult(
                    url=url,
                    title=str(item.get("title") or metadata.get("title") or "").strip(),
                    snippet=str(
                        item.get("description")
                        or item.get("snippet")
                        or item.get("markdown")
                        or ""
                    ).strip()[:1200],
                    source=self.name,
                    metadata={
                        "published_time": item.get("publishedTime")
                        or item.get("date")
                        or metadata.get("publishedTime")
                        or "",
                        "provider_status": self.last_status,
                        "content": item.get("markdown") or None,
                    },
                )
            )
        return results


class Crawl4AIProvider(_BaseProvider):
    """Crawl4AI Cloud scrape (conditional extraction fallback)."""

    name = "crawl4ai"

    def __init__(self, api_key: str | None = None):
        super().__init__(api_key if api_key is not None else settings.crawl4ai_api_key)

    async def scrape(self, url: str) -> ScrapedPage:
        if not self.api_key:
            return ScrapedPage(
                url=url,
                title=_title_from_url(url),
                markdown="",
                source="crawl4ai",
                success=False,
                error="CRAWL4AI_API_KEY is not configured",
            )

        timeout = research_limits().scrape_timeout
        body = {
            "url": url,
            "format": "md",
            "timeout": max(5, min(int(timeout), 120)),
        }
        payload = await self._request_json(
            "POST",
            CRAWL4AI_SCRAPE_URL,
            json_body=body,
            timeout=timeout + 5,
        )
        if payload is None:
            return ScrapedPage(
                url=url,
                title=_title_from_url(url),
                markdown="",
                source="crawl4ai",
                success=False,
                error=self.last_error or "scrape returned no data",
            )

        data = payload.get("data") if isinstance(payload, dict) else {}
        if not isinstance(data, dict):
            data = {}
        markdown = data.get("markdown") or data.get("content") or data.get("text") or ""
        if data.get("ok") is False:
            return ScrapedPage(
                url=url,
                title=_title_from_url(url),
                markdown="",
                source="crawl4ai",
                success=False,
                error=str(data.get("reason") or "crawl4ai reported failure"),
            )

        title = (
            data.get("title")
            or _title_from_markdown(str(markdown))
            or _title_from_url(url)
        )
        return ScrapedPage(
            url=str(data.get("final_url") or url),
            title=str(title),
            markdown=str(markdown),
            source="crawl4ai",
            success=bool(str(markdown).strip()),
            published_date=str(
                (data.get("metadata") or {}).get("publishedTime")
                if isinstance(data.get("metadata"), dict)
                else ""
            ),
            error=None if str(markdown).strip() else "crawl4ai returned empty markdown",
            source_type=_source_type(url, str(title)),
        )


# ── Content normalization and verification ──────────────────────

_BOILERPLATE_RE = re.compile(
    r"(we use cookies|accept all cookies|cookie policy|cookie settings|"
    r"subscribe to our newsletter|sign up for our newsletter|"
    r"already a subscriber|log in|sign in|privacy policy|"
    r"terms of (use|service)|all rights reserved|skip to (main )?content|"
    r"javascript is disabled|enable javascript|advertisement|"
    r"share on (facebook|twitter|linkedin)|follow us on)",
    re.IGNORECASE,
)
_LINK_ONLY_RE = re.compile(r"^\s*(?:[-*+>]|\d+\.)?\s*\[[^\]]*\]\([^)]*\)\s*$")
_IMAGE_ONLY_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_TABLE_RULE_RE = re.compile(r"^\s*\|?[\s|:\-]+\|?\s*$")
_STOPWORDS = {
    "the", "and", "for", "with", "from", "that", "this", "these", "those",
    "what", "which", "when", "where", "who", "whom", "whose", "why", "how",
    "has", "have", "had", "was", "were", "are", "is", "be", "been", "being",
    "a", "an", "of", "in", "on", "at", "to", "by", "as", "or", "its", "it",
    "their", "our", "your", "company", "companies", "competitor", "competitors",
    "market", "industry", "annual", "year", "years", "over", "last", "past",
    "research", "compare", "comparison", "data", "report", "reports",
}

# Higher score wins. Official filings first, then research, then news.
_SOURCE_HINTS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"(sec\.gov|annualreports\.com|investor\.|/investors?/|ir\.)", re.I), 100),
    (re.compile(r"(\.gov|\.gov\.|europa\.eu|oecd\.org|worldbank\.org)", re.I), 90),
    (re.compile(
        r"(statista|gartner|forrester|mckinsey|deloitte|pwc|kpmg|"
        r"ibisworld|euromonitor|nielsen|grandviewresearch|"
        r"marketresearch|researchandmarkets|idc\.com)",
        re.I,
    ), 80),
    (re.compile(r"(annual[-_ ]?report|financial[-_ ]?report|10-k|20-f|earnings)", re.I), 75),
    (re.compile(
        r"(reuters|bloomberg|ft\.com|wsj\.com|cnbc|forbes|economist|"
        r"business-standard|economictimes|livemint|thehindu|financialexpress)",
        re.I,
    ), 60),
    (re.compile(r"(wikipedia\.org|britannica\.com)", re.I), 20),
    (re.compile(
        r"(reddit|quora|pinterest|youtube|facebook|instagram|tiktok|"
        r"x\.com|twitter|linkedin\.com/posts)",
        re.I,
    ), -60),
)

_DOMAIN_JUNK = re.compile(
    r"(pinterest\.|quora\.|reddit\.|youtube\.|facebook\.|instagram\.|tiktok\.)",
    re.I,
)


def _title_from_url(url: str) -> str:
    try:
        host = urlparse(url).hostname or url
    except ValueError:
        host = url
    return host[4:] if host.startswith("www.") else host


def _title_from_markdown(markdown: str) -> str:
    for line in markdown.splitlines()[:40]:
        match = re.match(r"^\s{0,3}#{1,2}\s+(.{2,160})\s*$", line)
        if match:
            return match.group(1).strip()
    return ""


def _source_type(url: str, title: str = "") -> str:
    haystack = f"{url} {title}"
    if re.search(r"(sec\.gov|annualreports|10-k|20-f|annual[-_ ]?report|filing)", haystack, re.I):
        return "filing"
    if re.search(r"(investor|\bir\.)", haystack, re.I):
        return "investor_relations"
    if re.search(r"(statista|gartner|forrester|mckinsey|deloitte|pwc|ibisworld|euromonitor|research)", haystack, re.I):
        return "industry_research"
    if re.search(r"(reuters|bloomberg|ft\.com|wsj|cnbc|forbes|economist|news)", haystack, re.I):
        return "news"
    if re.search(r"(\.gov|worldbank|oecd)", haystack, re.I):
        return "government"
    return "web"


def _is_http_url(url: str) -> bool:
    try:
        parsed = urlparse(url.strip())
        return parsed.scheme in ("http", "https") and bool(parsed.hostname)
    except ValueError:
        return False


def normalize_url(url: str) -> str:
    """Canonical URL used for deduplication and claim traceability."""
    if not url or not isinstance(url, str):
        return ""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    host = parsed.hostname.lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    path = parsed.path.rstrip("/") or "/"
    # Drop tracking parameters but keep meaningful query parameters.
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parsed.query, keep_blank_values=False)
        if not key.lower().startswith(("utm_", "fbclid", "gclid", "mc_"))
    ]
    query = urlencode(query_pairs)
    return f"{parsed.scheme.lower()}://{host}{path}" + (f"?{query}" if query else "")


def _tokens(text: str) -> list[str]:
    return [
        token
        for token in re.findall(r"[a-z0-9]+", (text or "").lower())
        if len(token) > 1 and token not in _STOPWORDS
    ]


def clean_markdown(markdown: str) -> str:
    """Remove obvious boilerplate while preserving numbers and units."""
    text = (markdown or "").replace("\r\n", "\n").replace("\r", "\n")
    text = _IMAGE_ONLY_RE.sub("", text)
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", text, flags=re.I | re.S)
    cleaned_lines: list[str] = []
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            if cleaned_lines and cleaned_lines[-1] != "":
                cleaned_lines.append("")
            continue
        if _BOILERPLATE_RE.search(stripped) and len(stripped) < 400:
            continue
        if _LINK_ONLY_RE.match(stripped):
            continue
        if _TABLE_RULE_RE.match(stripped) and "|" in stripped:
            continue
        cleaned_lines.append(line.rstrip())
    cleaned = "\n".join(cleaned_lines)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned[:MAX_MARKDOWN_CHARS]


def _content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()


def _is_meaningful_content(text: str) -> bool:
    if len(text) < MIN_CONTENT_CHARS:
        return False
    words = re.findall(r"\w+", text)
    if len(words) < MIN_CONTENT_WORDS:
        return False
    alpha = sum(1 for token in words if any(ch.isalpha() for ch in token))
    return alpha >= MIN_CONTENT_WORDS // 2


def _relevance_score(text: str, question: ResearchQuestion) -> float:
    needles = set(
        _tokens(
            " ".join(
                [
                    question.question,
                    question.search_query,
                    " ".join(question.target_entities),
                    " ".join(question.metrics),
                ]
            )
        )
    )
    if not needles:
        return 0.0
    haystack = set(_tokens(text[:30_000]))
    if not haystack:
        return 0.0
    matched = needles & haystack
    return round(len(matched) / max(1, min(len(needles), 8)), 3)


def _has_numerical_data(text: str) -> bool:
    """Require a numeric value and a metric/unit context, not a bare year."""
    return bool(
        _NUMERIC_VALUE_RE.search(text or "")
        and _NUMERIC_CONTEXT_RE.search(text or "")
    )


def _extract_excerpts(markdown: str, question: ResearchQuestion, limit: int = 5) -> list[str]:
    needles = set(_tokens(" ".join(question.metrics + question.target_entities)))
    candidates: list[tuple[float, str]] = []
    for raw in re.split(r"(?<=[.!?])\s+|\n+", markdown):
        sentence = re.sub(r"\s+", " ", raw).strip(" -*#\t")
        if not (20 <= len(sentence) <= 500):
            continue
        lower = sentence.lower()
        score = 0.0
        if _has_numerical_data(sentence):
            score += 3.0
        if re.search(r"[$€£¥₹%]|\b(usd|eur|gbp|inr|million|billion|percent|cagr)\b", lower):
            score += 1.0
        if needles and any(needle in lower for needle in needles):
            score += 2.0
        if score > 0 and _has_numerical_data(sentence):
            candidates.append((score, sentence))
    candidates.sort(key=lambda item: item[0], reverse=True)
    excerpts: list[str] = []
    for _, sentence in candidates:
        if sentence not in excerpts:
            excerpts.append(sentence)
        if len(excerpts) >= limit:
            break
    return excerpts


def _prepare_page(
    page: ScrapedPage,
    search_result: SearchResult,
    question: ResearchQuestion,
) -> ScrapedPage:
    """Clean, verify relevance and de-duplicate one scraped page."""
    if not page.success:
        return replace(
            page,
            requested_url=page.requested_url or search_result.url,
            success=False,
            verification_status="failed",
            source_type=_source_type(search_result.url, search_result.title),
        )

    cleaned = clean_markdown(page.markdown)
    if not _is_meaningful_content(cleaned):
        return replace(
            page,
            requested_url=page.requested_url or search_result.url,
            markdown=cleaned,
            success=False,
            error=page.error or "content too thin to use as evidence",
            verification_status="unverified",
            source_type=_source_type(search_result.url, search_result.title),
        )

    relevance = _relevance_score(
        f"{page.title}\n{search_result.title}\n{search_result.snippet}\n{cleaned}",
        question,
    )
    excerpts = _extract_excerpts(cleaned, question)
    numerical = bool(excerpts)
    status = "verified" if relevance > 0 and numerical else "unverified"
    return replace(
        page,
        markdown=cleaned,
        requested_url=page.requested_url or search_result.url,
        title=page.title or search_result.title or _title_from_url(search_result.url),
        published_date=page.published_date
        or str(search_result.metadata.get("published_time") or ""),
        content_hash=_content_hash(cleaned),
        relevance_score=relevance,
        verification_status=status,
        excerpts=excerpts,
        error=(
            page.error
            if numerical or page.error
            else "no relevant numerical evidence found on page"
        ),
        source_type=_source_type(search_result.url, page.title),
    )


def _normalize_match_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").lower()).strip()


def _coerce_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        # Accept common real-world representations without inventing
        # precision: "$15M", "15 million", "1,500", "(2.5)%", "USD 15".
        raw = raw.replace(",", "").replace("_", "").replace(" ", "")
        raw = re.sub(
            r"^(?:usd|eur|gbp|inr|jpy|cad|aud|chf|rmb|cny)",
            "",
            raw,
            flags=re.I,
        )
        raw = re.sub(
            r"(?:usd|eur|gbp|inr|jpy|cad|aud|chf|rmb|cny)$",
            "",
            raw,
            flags=re.I,
        )
        raw = re.sub(r"[$€£¥₹]", "", raw)
        raw = raw.rstrip("%")
        negative = raw.startswith("(") and raw.endswith(")")
        if negative:
            raw = raw[1:-1]
        if not raw:
            return None
        match = re.fullmatch(
            r"[-+]?(?:\d+(?:\.\d+)?|\.\d+)"
            r"(k|m|b|t|thousand|million|billion|trillion|mn|bn)?",
            raw,
            flags=re.I,
        )
        if not match:
            return None
        number = float(re.match(r"[-+]?(?:\d+(?:\.\d+)?|\.\d+)", raw).group(0))
        suffix = (match.group(1) or "").lower()
        multiplier = {
            "k": 1_000,
            "m": 1_000_000,
            "mn": 1_000_000,
            "b": 1_000_000_000,
            "bn": 1_000_000_000,
            "t": 1_000_000_000_000,
            "thousand": 1_000,
            "million": 1_000_000,
            "billion": 1_000_000_000,
            "trillion": 1_000_000_000_000,
        }
        number *= multiplier.get(suffix, 1)
        if negative:
            number = -abs(number)
        return number if math.isfinite(number) else None
    return None


def _claim_value_is_supported(claim: NumericalClaim, pages: dict[str, ScrapedPage]) -> bool:
    key = normalize_url(claim.source_url)
    page = pages.get(key) or next(
        (
            candidate
            for url, candidate in pages.items()
            if url.rstrip("/") == key.rstrip("/")
        ),
        None,
    )
    if page is None or not page.markdown:
        return False
    if claim.claim_type not in {"reported", "estimate", "forecast", "calculated"}:
        return False
    if claim.confidence < 50:
        return False
    excerpt = _normalize_match_text(claim.source_excerpt)
    if len(excerpt) < 10:
        return False
    if excerpt not in _normalize_match_text(page.markdown):
        return False
    return True


def _claim_matches_question(
    claim: NumericalClaim,
    question: ResearchQuestion,
) -> bool:
    """Keep only metrics for the named entity and metric being researched."""
    entity = re.sub(r"[^a-z0-9]+", " ", claim.entity.casefold()).strip()
    compact_entity = entity.replace(" ", "")
    targets = [
        re.sub(r"[^a-z0-9]+", " ", target.casefold()).strip()
        for target in question.target_entities
    ]
    targets = [target for target in targets if target]
    if targets:
        exact_entity_match = any(
            target in entity
            or entity in target
            or target.replace(" ", "") in compact_entity
            or compact_entity in target.replace(" ", "")
            for target in targets
        )
        generic = {
            "the", "and", "of", "in", "at", "for", "inc", "ltd",
            "limited", "company", "brand", "india", "indian", "market",
            "industry", "segment", "category", "premium", "fragrance",
            "beauty", "perfume", "cosmetics",
        }
        entity_words = set(entity.split()) - generic
        target_words = {
            word
            for target in targets
            for word in target.split()
            if word not in generic
        }
        if not exact_entity_match and not (entity_words & target_words):
            return False

    metric_words = set(re.findall(r"[a-z0-9]+", claim.metric_name.casefold()))
    expected_words = {
        word
        for metric in question.metrics
        for word in re.findall(r"[a-z0-9]+", metric.casefold())
    }
    generic_metric_words = {
        "the", "and", "of", "in", "at", "for", "number", "total",
        "reported", "value", "data", "annual", "market", "count",
    }
    metric_words -= generic_metric_words
    expected_words -= generic_metric_words
    if expected_words and not (metric_words & expected_words):
        return False
    return True


def _validate_claims(
    raw_claims: Any,
    pages: list[ScrapedPage],
    questions: list[ResearchQuestion] | None = None,
) -> list[NumericalClaim]:
    if not isinstance(raw_claims, list):
        return []
    pages_by_url: dict[str, ScrapedPage] = {}
    for page in pages:
        for candidate_url in (page.url, page.requested_url):
            key = normalize_url(candidate_url)
            if key:
                pages_by_url[key] = page
    accepted: list[NumericalClaim] = []
    seen: set[tuple[Any, ...]] = set()
    for item in raw_claims[:MAX_CLAIMS]:
        if not isinstance(item, dict):
            continue
        value = _coerce_number(item.get("value"))
        if value is None:
            continue
        claim_type = str(item.get("claim_type") or "reported").strip().lower()
        try:
            confidence = int(float(item.get("confidence", 0)))
        except (TypeError, ValueError):
            confidence = 0
        claim = NumericalClaim(
            metric_name=str(item.get("metric_name") or "").strip(),
            value=value,
            unit=str(item.get("unit") or "").strip(),
            currency=(
                str(item.get("currency")).strip()
                if item.get("currency") not in (None, "")
                else None
            ),
            entity=str(item.get("entity") or "").strip(),
            reporting_period=str(item.get("reporting_period") or "").strip(),
            geography=str(item.get("geography") or "").strip(),
            source_url=str(item.get("source_url") or "").strip(),
            source_title=str(item.get("source_title") or "").strip(),
            source_excerpt=str(item.get("source_excerpt") or "").strip(),
            publication_date=str(item.get("publication_date") or "").strip(),
            claim_type=claim_type,
            confidence=confidence,
            verification_status="pending",
        )
        if not claim.metric_name or not claim.entity or not claim.source_url:
            continue
        if not _claim_value_is_supported(claim, pages_by_url):
            continue
        if questions:
            source_page = pages_by_url.get(normalize_url(claim.source_url))
            scoped_questions = [
                question for question in questions
                if not source_page or not source_page.research_question
                or question.question == source_page.research_question
            ]
            if scoped_questions and not any(
                _claim_matches_question(claim, question)
                for question in scoped_questions
            ):
                continue
        claim.verification_status = "verified"
        key = (
            claim.entity.lower(),
            claim.metric_name.lower(),
            claim.reporting_period.lower(),
            round(float(claim.value), 6),
            claim.unit.lower(),
            claim.currency,
            normalize_url(claim.source_url),
        )
        if key in seen:
            continue
        seen.add(key)
        accepted.append(claim)
    return accepted


# ── LLM research planner ────────────────────────────────────────

PLANNER_PROMPT = """You are a research planner for competitive analysis.
Understand the user's request, the existing session context and the
verified research already collected. Decide what information is still
missing, then produce at most {max_questions} focused research questions
that can yield measurable, comparable evidence.

Business context:
{business_context}

Existing session / analysis context (may be empty):
{existing_context}

Already researched (do not repeat these questions or queries):
{prior_research}

User request: {user_message}

Return ONLY valid JSON with this exact structure:
{{
  "research_needed": true,
  "reason": "one sentence explaining what is missing",
  "questions": [
    {{
      "question": "How has Company A's annual revenue changed over the last three years?",
      "search_query": "Company A annual revenue 2022 2023 2024",
      "target_entities": ["Company A"],
      "metrics": ["revenue"],
      "expected_units": ["USD"],
      "geographic_scope": "global",
      "time_period": "2022-2024",
      "intended_comparison": "year-over-year trend"
    }}
  ]
}}

Rules:
- If the existing context already contains sufficient reliable evidence,
  set "research_needed" to false and return an empty questions list.
- Never repeat a question or search query listed under "Already researched".
- Maximum {max_questions} questions. Prefer fewer, well-scoped questions.
- For a full competitive dashboard, cover these evidence areas when
  applicable: (1) market size, growth, geography and period; (2) named
  competitors' positioning and market-share evidence; (3) official product
  catalogs and current prices; (4) product features and adoption only where
  published; (5) customer needs, reviews and underserved segments; and
  (6) competitor strengths, weaknesses and strategic moves. Use official
  brand sources for products/prices and independent sources for market-wide
  metrics. Spread questions across the requested entities and evidence
  areas instead of spending every question on general market descriptions.
- A missing metric is acceptable. Never invent a value to fill a dashboard
  card or chart.
- For a full overview with several named competitors, normally use six to
  eight questions: include at least one targeted official product/pricing
  query for each competitor where possible, and reserve questions for
  market-level and customer evidence.
- Every question must target at least one numerical metric and name the
  unit or counting basis and reporting period. Prefer reported revenue,
  market size/share, growth/CAGR, prices, ratings/review counts, headcount,
  funding, valuation, store counts or units sold. Avoid qualitative-only
  questions; customer needs should be framed as measurable ratings, review
  counts, survey results or percentages.
- Each question must include a concrete web search query.
- Identify the user's intent, companies, industry, market, geography and
  relevant time period from the context.
- Avoid generic description questions when the user wants a comparison.
- Do not invent companies, numbers or sources.
"""


def _as_string_list(value: Any, limit: int = 10) -> list[str]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value[:limit] if str(item).strip()]


@dataclass
class PlannerOutcome:
    """Structured result of the LLM research-planning stage."""

    questions: list[ResearchQuestion] = field(default_factory=list)
    research_needed: bool = True
    reason: str = ""
    mode: str = "llm"  # llm | fallback | skipped


def _compact_for_prompt(value: Any, limit: int = 3000) -> str:
    try:
        text = json.dumps(value, default=str)
    except (TypeError, ValueError):
        text = str(value)
    return text[:limit]


async def plan_research(
    model_client: LangGraphClient,
    business_context: dict[str, Any],
    user_message: str,
    session_id: str,
    max_questions: int | None = None,
    *,
    existing_context: dict[str, Any] | None = None,
    prior_research: dict[str, Any] | None = None,
) -> PlannerOutcome:
    """Ask LangGraph for structured, measurable research questions.

    The planner sees both the session context and the evidence already
    collected so it can avoid repeating completed research. A planner
    failure returns ``research_needed=True`` with no questions so the
    caller can fall back to deterministic questions instead of silently
    skipping research.
    """
    limits = research_limits()
    limit = max(1, min(int(max_questions or limits.max_questions), HARD_MAX_QUESTIONS))
    prompt = PLANNER_PROMPT.format(
        max_questions=limit,
        business_context=_compact_for_prompt(business_context, 2500),
        existing_context=_compact_for_prompt(existing_context or {}, 3000),
        prior_research=_compact_for_prompt(prior_research or {}, 3000),
        user_message=(user_message or "")[:1000],
    )
    try:
        reply = await model_client.chat(
            {
                "task": "research_plan",
                "prompt": prompt,
                "session_id": f"{session_id}-plan",
            }
        )
        data = _parse_json_reply(reply.get("answer") or "", what="research plan")
    except Exception as exc:  # defensive: planner failure must not crash
        logger.warning("research_planner_failed", error=str(exc))
        return PlannerOutcome(questions=[], research_needed=True, mode="fallback")

    if not isinstance(data, dict):
        return PlannerOutcome(questions=[], research_needed=True, mode="fallback")

    raw_needed = data.get("research_needed")
    research_needed = True if raw_needed is None else bool(raw_needed)
    reason = str(data.get("reason") or "").strip()

    raw_questions = data.get("questions")
    if raw_questions is None:
        raw_questions = data.get("research_questions")
    if not isinstance(raw_questions, list):
        raw_questions = []

    questions: list[ResearchQuestion] = []
    seen_queries: set[str] = {
        str(item).strip().lower()
        for item in (prior_research or {}).get("search_queries", [])
        if str(item).strip()
    }
    for item in raw_questions:
        if not isinstance(item, dict):
            continue
        question_text = str(item.get("question") or "").strip()
        search_query = str(item.get("search_query") or item.get("query") or "").strip()
        if not question_text:
            continue
        if not search_query:
            search_query = question_text
        query_key = search_query.lower()
        if query_key in seen_queries:
            continue
        seen_queries.add(query_key)
        questions.append(
            ResearchQuestion(
                question=question_text,
                search_query=search_query,
                target_entities=_as_string_list(item.get("target_entities")),
                metrics=_as_string_list(item.get("metrics")),
                expected_units=_as_string_list(item.get("expected_units")),
                geographic_scope=str(item.get("geographic_scope") or "global"),
                time_period=str(item.get("time_period") or "recent"),
                intended_comparison=str(item.get("intended_comparison") or ""),
            )
        )
        if len(questions) >= limit:
            break
    return PlannerOutcome(
        questions=questions,
        research_needed=True if questions else research_needed,
        reason=reason,
        mode="llm",
    )


# ── LLM numerical evidence verification ─────────────────────────

VERIFIER_PROMPT = """You are a numerical evidence verifier for competitive analysis.
Examine the collected Markdown sources and extract only numerical facts
that are explicitly supported by the source text.

Sources:
{sources}

Research questions:
{questions}

Return ONLY valid JSON with this exact structure:
{{
  "claims": [
    {{
      "metric_name": "annual_revenue",
      "value": 15000000,
      "unit": "USD",
      "currency": "USD",
      "entity": "Company A",
      "reporting_period": "FY2023",
      "geography": "global",
      "source_url": "https://example.com/report",
      "source_title": "Company A Annual Report 2023",
      "source_excerpt": "Revenue for FY2023 was $15M",
      "publication_date": "2024-03-15",
      "claim_type": "reported",
      "confidence": 90
    }}
  ]
}}

Rules:
- Extract ONLY facts with a clear entity, metric, value and reporting period.
- claim_type must be one of: reported, estimate, forecast, calculated,
  qualitative.
- Only include claims with confidence >= 50.
- Every claim MUST include a source_excerpt copied verbatim from the cited
  source. Unsupported claims must be omitted.
- Preserve currency symbols, units, percentages, periods and geography
  exactly as reported.
- Use an empty string for geography or publication_date when the source
  does not state them. Never guess.
- Do NOT fabricate, interpolate or silently convert incomparable metrics.
- If information is unavailable, omit it rather than inventing a value.
- Maximum 20 claims.
"""


def _financial_window(markdown: str, limit: int = MAX_LLM_SOURCE_CHARS) -> str:
    """Bounded, relevance-focused slice of a page for the verifier.

    Long filings (10-Ks, annual reports) bury financial data far past
    the first characters, so a plain head slice often shows the LLM
    only a cover page. Keep a short header for entity/period context,
    then the lines that pair financial terms with numbers — in
    document order, with one line of surrounding context — up to the
    same hard char budget. The cap never grows.
    """
    markdown = markdown or ""
    if len(markdown) <= limit:
        return markdown
    lines = markdown.splitlines()
    header = "\n".join(lines[:20])[:800]
    out: list[str] = []
    used: set[int] = set()
    total = len(header) + 2
    for i, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        if not (_MONEY_RE.search(line) and _FINANCIAL_KEYWORD_RE.search(line)):
            continue
        context = "\n".join(lines[max(0, i - 1): i + 2])
        if total + len(context) + 1 > limit:
            break
        if any(abs(i - u) <= 1 for u in used):
            continue
        used.add(i)
        out.append(context)
        total += len(context) + 1
    if not out:
        return markdown[:limit]
    return header + "\n" + "\n".join(out)


async def verify_numerical_evidence(
    model_client: LangGraphClient,
    scraped_pages: list[ScrapedPage],
    questions: list[ResearchQuestion],
    session_id: str,
) -> list[NumericalClaim]:
    """Extract and locally verify numerical claims from scraped Markdown."""
    source_blocks: list[str] = []
    for page in scraped_pages:
        if page.success and page.markdown:
            source_blocks.append(
                f"SOURCE: {page.title} ({page.url})\n"
                f"{_financial_window(page.markdown, MAX_LLM_SOURCE_CHARS)}\n---"
            )
    if not source_blocks:
        return []

    questions_text = "\n".join(
        f"- {question.question} "
        f"(entities: {', '.join(question.target_entities) or 'unspecified'}; "
        f"metrics: {', '.join(question.metrics) or 'unspecified'})"
        for question in questions
    )
    prompt = VERIFIER_PROMPT.format(
        sources="\n".join(source_blocks),
        questions=questions_text,
    )

    try:
        reply = await model_client.chat(
            {
                "task": "verify_numerical_evidence",
                "prompt": prompt,
                "session_id": f"{session_id}-verify",
            }
        )
        data = _parse_json_reply(reply.get("answer") or "", what="numerical evidence")
    except Exception as exc:  # defensive: verifier failure must not crash
        logger.warning("evidence_verifier_failed", error=str(exc))
        return []

    raw_claims = data.get("claims")
    if raw_claims is None:
        raw_claims = data.get("numerical_claims")
    claims = _validate_claims(raw_claims, scraped_pages, questions)
    logger.info("numerical_claims_verified", accepted=len(claims))
    return claims


# ── LLM graph data generation (strict schema) ───────────────────

GRAPH_GENERATOR_PROMPT = """You are a graph data generator for competitive analysis.
Use ONLY the verified numerical claims below. Do not add, estimate,
interpolate or scale values.

Verified claims:
{claims}

User request context:
{user_context}

Return ONLY valid JSON with this exact structure:
{{
  "graphs": [
    {{
      "title": "Annual Revenue Comparison 2022-2024",
      "graph_type": "bar",
      "x_label": "Company",
      "y_label": "Revenue (USD)",
      "series": [
        {{
          "name": "Company A",
          "data": [
            {{"period": "2022", "value": 10000000}},
            {{"period": "2023", "value": 12000000}},
            {{"period": "2024", "value": 15000000}}
          ]
        }}
      ],
      "units": "USD",
      "reporting_periods": ["2022", "2023", "2024"],
      "source_refs": ["https://example.com/report1"],
      "interpretation": "Company A shows steady revenue growth.",
      "completeness": "complete"
    }}
  ]
}}

Rules:
- Supported types: bar, line, pie, scatter.
- NEVER invent values; every data point must equal a verified claim.
- NEVER mix different units without normalising and explaining it.
- NEVER compare different reporting periods without explaining the difference.
- NEVER use estimates or forecasts as reported values.
- Pie charts only when values are valid parts of a whole (percentages or a
  set summing to ~100).
- Preserve missing values; never replace them with zero.
- Every graph must cite at least one source_ref from the claims.
- If the evidence is insufficient, return {{"graphs": []}}.
- Maximum 5 graphs.
"""


async def generate_graph_data(
    model_client: LangGraphClient,
    claims: list[NumericalClaim],
    user_context: str,
    session_id: str,
) -> list[GraphData]:
    """Ask LangGraph for graph-ready data, then validate it strictly."""
    if not claims:
        return []

    claims_text = "\n".join(
        f"- {claim.entity} | {claim.metric_name} | {claim.value} {claim.unit} "
        f"| {claim.reporting_period or 'period unspecified'} "
        f"| geo={claim.geography or 'unspecified'} "
        f"| published={claim.publication_date or 'unspecified'} "
        f"| {claim.claim_type} | conf={claim.confidence} "
        f"| status={claim.verification_status} "
        f"| src={claim.source_url}"
        for claim in claims
    )
    prompt = GRAPH_GENERATOR_PROMPT.format(
        claims=claims_text,
        user_context=(user_context or "")[:1500],
    )
    try:
        reply = await model_client.chat(
            {
                "task": "generate_graph_data",
                "prompt": prompt,
                "session_id": f"{session_id}-graph",
            }
        )
        data = _parse_json_reply(reply.get("answer") or "", what="graph data")
    except Exception as exc:  # defensive: graph stage failure must not crash
        logger.warning("graph_generator_failed", error=str(exc))
        return []

    graphs = _validate_graphs(data.get("graphs"), claims)
    logger.info(
        "graphs_generated",
        accepted=len(graphs),
        raw=len(data.get("graphs") or []),
    )
    return graphs


def _norm_unit(unit: str) -> str:
    return re.sub(r"[^a-z%]", "", (unit or "").lower())


def _units_compatible(graph_unit: str, claim_unit: str) -> bool:
    left, right = _norm_unit(graph_unit), _norm_unit(claim_unit)
    if not left or not right:
        return True
    return left == right or left in right or right in left


def _period_tokens(text: str) -> set[str]:
    """Extract comparable period tokens from labels like FY2024 or Q1 2024."""
    lower = (text or "").lower()
    tokens = set(re.findall(r"(?:19|20)\d{2}|q[1-4]|h[1-2]", lower))
    tokens |= {
        f"20{year}" for year in re.findall(r"\bfy\s*(\d{2})(?!\d)", lower)
    }
    return tokens


def _periods_compatible(label: str, claim_period: str) -> bool:
    if not label or not claim_period:
        return True
    label_tokens = _period_tokens(label)
    claim_tokens = _period_tokens(claim_period)
    if label_tokens and claim_tokens:
        return bool(label_tokens & claim_tokens)
    # A period label must not be attached to a claim with no period at all.
    return not label_tokens


def _series_claim_compatible(series_name: str, claim: NumericalClaim) -> bool:
    name = (series_name or "").strip()
    if not name or not any(ch.isalpha() for ch in name):
        return True
    name_tokens = set(_tokens(name))
    if not name_tokens:
        return True
    claim_tokens = set(_tokens(f"{claim.entity} {claim.metric_name}"))
    return bool(name_tokens & claim_tokens)


def _matching_claims(
    value: float,
    series_name: str,
    label: str,
    claims_by_value: dict[float, list[NumericalClaim]],
) -> list[NumericalClaim]:
    candidates: list[NumericalClaim] = []
    for rounded, claim_list in claims_by_value.items():
        if math.isclose(value, rounded, rel_tol=1e-6, abs_tol=1e-6):
            candidates.extend(claim_list)
    return [
        claim
        for claim in candidates
        if _series_claim_compatible(series_name, claim)
        and _periods_compatible(label, claim.reporting_period)
    ]


def _validate_graphs(raw_graphs: Any, claims: list[NumericalClaim]) -> list[GraphData]:
    if not isinstance(raw_graphs, list):
        return []

    claims_by_value: dict[float, list[NumericalClaim]] = {}
    for claim in claims:
        numeric = _coerce_number(claim.value)
        if numeric is None:
            continue
        claims_by_value.setdefault(round(numeric, 6), []).append(claim)

    allowed_urls = {normalize_url(claim.source_url) for claim in claims if claim.source_url}
    verified: list[GraphData] = []
    for raw in raw_graphs[:MAX_GRAPHS]:
        if not isinstance(raw, dict):
            continue
        graph_type = str(raw.get("graph_type") or raw.get("type") or "").strip().lower()
        if graph_type not in {"bar", "line", "pie", "scatter"}:
            continue
        raw_series = raw.get("series")
        if not isinstance(raw_series, list) or not raw_series:
            continue

        graph_units = str(raw.get("units") or "").strip()
        series: list[dict[str, Any]] = []
        periods: list[str] = []
        total_points = 0
        dropped_points = 0
        has_missing = False

        for raw_serie in raw_series:
            if not isinstance(raw_serie, dict):
                continue
            name = str(
                raw_serie.get("name")
                or raw_serie.get("label")
                or raw_serie.get("id")
                or ""
            ).strip()
            raw_points = (
                raw_serie.get("data")
                or raw_serie.get("points")
                or raw_serie.get("values")
            )
            if not isinstance(raw_points, list):
                continue
            points: list[dict[str, Any]] = []
            for raw_point in raw_points:
                if isinstance(raw_point, (int, float)) and not isinstance(raw_point, bool):
                    label, value, x_value = "", raw_point, None
                elif isinstance(raw_point, dict):
                    label = str(
                        raw_point.get("period")
                        or raw_point.get("label")
                        or raw_point.get("category")
                        or raw_point.get("x_label")
                        or ""
                    ).strip()
                    value = raw_point.get("value", raw_point.get("y"))
                    x_value = raw_point.get("x")
                else:
                    dropped_points += 1
                    continue

                numeric = _coerce_number(value)
                if numeric is None:
                    # Preserve explicit missing values instead of
                    # turning them into zero or silently deleting them.
                    is_missing = (
                        value is None
                        or (
                            isinstance(value, str)
                            and value.strip().lower()
                            in {"", "n/a", "na", "-", "--", "null", "none"}
                        )
                    )
                    if is_missing and label:
                        points.append({"period": label, "value": None})
                        has_missing = True
                        if label not in periods:
                            periods.append(label)
                    else:
                        dropped_points += 1
                    continue

                if not _matching_claims(
                    numeric, name, label, claims_by_value
                ):
                    dropped_points += 1
                    continue
                point: dict[str, Any] = {"period": label, "value": numeric}
                if graph_type == "scatter":
                    x_numeric = _coerce_number(x_value)
                    if x_numeric is None or not _matching_claims(
                        x_numeric, name, label, claims_by_value
                    ):
                        dropped_points += 1
                        continue
                    point["x"] = x_numeric
                points.append(point)
                total_points += 1
                if label and label not in periods:
                    periods.append(label)
            if points:
                series.append({"name": name, "data": points})

        if not series or total_points < 2:
            continue

        # Resolve units and source references from claims that match
        # the series entity and point period, not merely the value.
        matched_claims: list[NumericalClaim] = []
        for serie in series:
            for point in serie["data"]:
                if point["value"] is None:
                    continue
                matched_claims.extend(
                    _matching_claims(
                        point["value"],
                        serie["name"],
                        point["period"],
                        claims_by_value,
                    )
                )
        matched_claims = list({id(claim): claim for claim in matched_claims}.values())
        if not matched_claims:
            continue
        if not graph_units:
            graph_units = next(
                (claim.unit or claim.currency or "" for claim in matched_claims if claim.unit or claim.currency),
                "",
            )
        if not graph_units:
            continue
        if not all(
            _units_compatible(graph_units, claim.unit or claim.currency or "")
            for claim in matched_claims
        ):
            continue

        source_refs = [
            str(ref)
            for ref in (raw.get("source_refs") or [])
            if normalize_url(str(ref)) in allowed_urls
        ]
        if not source_refs:
            source_refs = list(
                dict.fromkeys(
                    claim.source_url for claim in matched_claims if claim.source_url
                )
            )
        if not source_refs:
            continue

        if graph_type == "pie":
            if has_missing:
                continue
            values = [point["value"] for serie in series for point in serie["data"]]
            if any(value <= 0 for value in values):
                continue
            # Slices must be genuinely parts of a whole (roughly 100%).
            if not math.isclose(sum(values), 100.0, rel_tol=0.02, abs_tol=1.5):
                continue

        raw_completeness = str(raw.get("completeness") or "partial").strip().lower()
        if raw_completeness == "insufficient":
            continue
        completeness = (
            "complete"
            if raw_completeness == "complete" and not has_missing and dropped_points == 0
            else "partial"
        )

        interpretation = str(raw.get("interpretation") or "").strip()
        if not interpretation:
            if len(periods) > 1:
                interpretation = (
                    "Values are reported for different periods: "
                    + ", ".join(periods)
                    + "."
                )
            else:
                interpretation = "Values are taken from the cited sources."
        elif has_missing or dropped_points:
            interpretation = (
                interpretation.rstrip()
                + " Missing or unverifiable values were omitted rather than filled in."
            )

        verified.append(
            GraphData(
                title=str(raw.get("title") or "").strip() or "Untitled graph",
                graph_type=graph_type,
                x_label=str(raw.get("x_label") or "").strip(),
                y_label=str(raw.get("y_label") or "").strip(),
                series=series,
                units=graph_units,
                reporting_periods=periods,
                source_refs=source_refs,
                interpretation=interpretation,
                completeness=completeness,
            )
        )
        if len(verified) >= MAX_GRAPHS:
            break
    return verified


def _build_evidence(
    pages: list[ScrapedPage],
    claims: list[NumericalClaim],
) -> list[EvidenceSource]:
    claims_by_url: dict[str, list[NumericalClaim]] = {}
    for claim in claims:
        claims_by_url.setdefault(normalize_url(claim.source_url), []).append(claim)

    evidence: list[EvidenceSource] = []
    for page in pages:
        if not page.success:
            continue
        page_claims: list[NumericalClaim] = []
        for candidate_url in (page.url, page.requested_url):
            page_claims.extend(
                claims_by_url.get(normalize_url(candidate_url), [])
            )
        page_claims = list({id(claim): claim for claim in page_claims}.values())
        evidence.append(
            EvidenceSource(
                source_title=page.title,
                source_url=page.url,
                source_type=page.source_type,
                markdown=page.markdown,
                excerpts=page.excerpts,
                numerical_claims=[claim.as_dict() for claim in page_claims],
                metric_names=list(
                    dict.fromkeys(claim.metric_name for claim in page_claims)
                ),
                numeric_values=[
                    float(claim.value)
                    for claim in page_claims
                    if isinstance(claim.value, (int, float))
                ],
                units=list(
                    dict.fromkeys(claim.unit for claim in page_claims if claim.unit)
                ),
                currencies=list(
                    dict.fromkeys(
                        claim.currency for claim in page_claims if claim.currency
                    )
                ),
                reporting_periods=list(
                    dict.fromkeys(
                        claim.reporting_period
                        for claim in page_claims
                        if claim.reporting_period
                    )
                ),
                publication_date=page.published_date,
                extraction_status=page.verification_status,
                verification_status=page.verification_status,
            )
        )
    return evidence


# ── Unified research client ─────────────────────────────────────

def build_analysis_brief(
    research_metadata: dict[str, Any] | None,
    *,
    max_claims: int = 40,
    max_graphs: int = 5,
    max_evidence: int = 3,
) -> dict[str, Any]:
    """Compile verified research into a compact brief for the LLM.

    This is the boundary between extraction and qualitative analysis:
    the final LLM sees verified claims, graph summaries and short
    excerpts — never entire scraped pages.
    """
    if not isinstance(research_metadata, dict):
        return {}
    claims = [
        claim
        for claim in research_metadata.get("numerical_claims") or []
        if isinstance(claim, dict)
    ][:max_claims]
    compact_claims = [
        {
            "entity": claim.get("entity"),
            "metric_name": claim.get("metric_name"),
            "value": claim.get("value"),
            "unit": claim.get("unit"),
            "currency": claim.get("currency"),
            "reporting_period": claim.get("reporting_period"),
            "geography": claim.get("geography"),
            "claim_type": claim.get("claim_type"),
            "confidence": claim.get("confidence"),
            "verification_status": claim.get("verification_status"),
            "source_url": claim.get("source_url"),
            "source_excerpt": str(claim.get("source_excerpt") or "")[:400],
        }
        for claim in claims
    ]
    graphs = [
        {
            "title": graph.get("title"),
            "graph_type": graph.get("graph_type") or graph.get("kind"),
            "units": graph.get("units"),
            "reporting_periods": graph.get("reporting_periods") or [],
            "interpretation": graph.get("interpretation"),
            "completeness": graph.get("completeness"),
            "series": [
                {
                    "name": serie.get("name"),
                    "data": [
                        point
                        for point in (serie.get("data") or [])[:20]
                        if isinstance(point, dict)
                    ],
                }
                for serie in graph.get("series") or []
                if isinstance(serie, dict)
            ],
            "source_refs": graph.get("source_refs") or [],
        }
        for graph in (research_metadata.get("graphs") or [])[:max_graphs]
        if isinstance(graph, dict)
    ]
    evidence = [
        {
            "source_title": item.get("source_title"),
            "source_url": item.get("source_url"),
            "publication_date": item.get("publication_date"),
            "verification_status": item.get("verification_status"),
            "excerpts": [
                str(excerpt)[:400]
                for excerpt in (item.get("excerpts") or [])[:3]
            ],
        }
        for item in (research_metadata.get("evidence") or [])[:max_evidence]
        if isinstance(item, dict)
    ]
    questions = [
        str(question.get("question"))
        for question in research_metadata.get("questions") or []
        if isinstance(question, dict) and question.get("question")
    ]
    return {
        "questions": questions,
        "verified_claims": compact_claims,
        "graphs": graphs,
        "evidence": evidence,
        "graph_generation_status": research_metadata.get(
            "graph_generation_status"
        ),
        "stages": research_metadata.get("stages") or {},
        "status": research_metadata.get("status"),
        "partial": research_metadata.get("partial", False),
        "instruction": (
            "Use verified_claims as facts. Clearly label any inference, "
            "recommendation or interpretation that goes beyond them."
        ),
    }


class ResearchClient:
    """Single research interface used by the orchestrator.

    The public ``research`` / ``search_company`` methods call external
    research provider APIs. Providers are injected for testability.
    """

    def __init__(
        self,
        *,
        model_client: LangGraphClient | None = None,
        jina: JinaProvider | None = None,
        firecrawl: FirecrawlProvider | None = None,
        crawl4ai: Crawl4AIProvider | None = None,
    ):
        self.jina = jina or JinaProvider()
        self.firecrawl = firecrawl or FirecrawlProvider()
        self.crawl4ai = crawl4ai or Crawl4AIProvider()
        self.model_client = model_client or get_default_model_client()
    async def close(self) -> None:
        await asyncio.gather(
            self.jina.close(),
            self.firecrawl.close(),
            self.crawl4ai.close(),
        )

    # ── Search ──────────────────────────────────────────────

    @staticmethod
    def _dedupe_results(results: list[SearchResult]) -> list[SearchResult]:
        by_url: dict[str, SearchResult] = {}
        for result in results:
            key = normalize_url(result.url)
            if not key or _DOMAIN_JUNK.search(result.url):
                continue
            existing = by_url.get(key)
            if existing is None:
                by_url[key] = result
                continue
            # Prefer the richer snippet but keep the first question.
            if len(result.snippet) > len(existing.snippet):
                existing.snippet = result.snippet
            if not existing.title and result.title:
                existing.title = result.title
        return list(by_url.values())

    async def _search_with_fallback(
        self,
        query: str,
        *,
        max_results: int | None = None,
        question: ResearchQuestion | None = None,
    ) -> tuple[list[SearchResult], list[dict[str, Any]]]:
        """Jina first; Firecrawl only when Jina is insufficient/fails."""
        limits = research_limits()
        limit = max(1, min(int(max_results or limits.results_per_question), HARD_MAX_RESULTS))
        failures: list[dict[str, Any]] = []

        jina_results = await self.jina.search(query, max_results=limit)
        if not jina_results and self.jina.last_error:
            failures.append(
                {
                    "stage": "search",
                    "provider": "jina",
                    "error": self.jina.last_error[:240],
                }
            )
        if len(jina_results) >= limit:
            for result in jina_results:
                result.question = question.question if question else ""
            return jina_results[:limit], failures

        remaining = max(1, limit - len(jina_results))
        firecrawl_results = await self.firecrawl.search(query, max_results=remaining)
        if not firecrawl_results and self.firecrawl.last_error:
            failures.append(
                {
                    "stage": "search",
                    "provider": "firecrawl",
                    "error": self.firecrawl.last_error[:240],
                }
            )
        combined = self._dedupe_results(jina_results + firecrawl_results)[:limit]
        for result in combined:
            result.question = question.question if question else ""
        return combined, failures

    # ── Page selection ───────────────────────────────────────

    @staticmethod
    def _source_quality(result: SearchResult) -> int:
        haystack = f"{result.url} {result.title}"
        score = 0
        for pattern, weight in _SOURCE_HINTS:
            if pattern.search(haystack):
                score += weight
        if score == 0:
            score += 10
        return score

    def _select_pages(
        self,
        results: list[SearchResult],
        questions: list[ResearchQuestion],
        max_pages: int,
    ) -> list[SearchResult]:
        """Pick the most relevant, independent pages before scraping."""
        # Search results without a numeric metric signal are not eligible for
        # page reads. The caller performs one numeric-focused search retry.
        results = [
            result for result in results
            if _has_numerical_data(f"{result.title} {result.snippet}")
        ]
        if not results:
            return []
        question_by_text = {question.question: question for question in questions}
        default_question = questions[0] if questions else None
        scored: list[tuple[float, int, SearchResult]] = []
        for index, result in enumerate(results):
            question = question_by_text.get(result.question) or default_question
            if question is None:
                continue
            relevance = _relevance_score(
                f"{result.title} {result.snippet} {result.url}", question
            )
            if relevance <= 0:
                continue
            score = self._source_quality(result) + (relevance * 50.0)
            scored.append((score, -index, result))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)

        selected: list[SearchResult] = []
        chosen_domains: set[str] = set()

        def add_best_for(question: ResearchQuestion) -> None:
            for _, _, result in scored:
                if result.question != question.question:
                    continue
                domain = (urlparse(result.url).hostname or "").lower()
                if domain in chosen_domains:
                    continue
                selected.append(result)
                chosen_domains.add(domain)
                return

        # Cover distinct planned research areas before spending the page
        # budget on a second result for one topic. Keep sources independent.
        for question in questions:
            if len(selected) >= max_pages:
                break
            add_best_for(question)

        # Fill any remaining slots with the best independent sources.
        for _, _, result in scored:
            if len(selected) >= max_pages:
                break
            domain = (urlparse(result.url).hostname or "").lower()
            if domain in chosen_domains:
                continue
            selected.append(result)
            chosen_domains.add(domain)
        return selected

    @staticmethod
    def _numerical_search_query(question: ResearchQuestion) -> str:
        metrics = " ".join(question.metrics[:3])
        metric_text = metrics.casefold()
        if any(term in metric_text for term in ("price", "pricing", "cost")):
            numeric_terms = "official retail price currency product size figures"
        elif any(term in metric_text for term in ("market", "share", "growth", "cagr")):
            numeric_terms = "reported market size share growth CAGR percentage"
        elif any(term in metric_text for term in ("rating", "review", "sentiment")):
            numeric_terms = "average rating star score review count percentage"
        else:
            numeric_terms = "reported numerical figures values units"
        qualifiers = " ".join(
            item for item in (
                " ".join(question.expected_units),
                question.geographic_scope,
                question.time_period,
            ) if item and item.casefold() not in {"recent", "global"}
        )
        parts = [
            question.search_query,
            numeric_terms,
            metrics,
            qualifiers,
        ]
        return " ".join(dict.fromkeys(
            token for token in " ".join(filter(None, parts)).split()
        ))[:350]

    # ── Scraping ─────────────────────────────────────────────

    async def _scrape_with_fallback(
        self,
        selected: list[SearchResult],
        questions: list[ResearchQuestion],
    ) -> tuple[list[ScrapedPage], int, list[dict[str, Any]]]:
        """Reader first, Crawl4AI only for pages Reader could not use."""
        limits = research_limits()
        question_by_text = {question.question: question for question in questions}
        default_question = questions[0] if questions else ResearchQuestion("", "")
        max_attempts = limits.max_pages + (limits.max_retries * limits.max_pages)
        attempts = 0
        pages: list[ScrapedPage] = []
        failures: list[dict[str, Any]] = []
        seen_hashes: set[str] = set()

        for result in selected:
            question = question_by_text.get(result.question) or default_question

            page = await self.jina.read(result.url)
            attempts += 1
            page = replace(
                _prepare_page(page, result, question),
                research_question=question.question,
            )
            if page.verification_status != "verified":
                failures.append(
                    {
                        "stage": "scrape",
                        "provider": "jina_reader",
                        "url": result.url,
                        "error": page.error or page.verification_status,
                    }
                )
                if (
                    page.error != "no relevant numerical evidence found on page"
                    and limits.max_retries > 0
                    and attempts < max_attempts
                ):
                    fallback = await self.crawl4ai.scrape(result.url)
                    attempts += 1
                    fallback = replace(
                        _prepare_page(fallback, result, question),
                        research_question=question.question,
                    )
                    if fallback.verification_status == "verified" or (
                        page.verification_status != "verified"
                        and fallback.relevance_score >= page.relevance_score
                    ):
                        page = fallback
                    if page.verification_status != "verified":
                        failures.append(
                            {
                                "stage": "scrape",
                                "provider": "crawl4ai",
                                "url": result.url,
                                "error": page.error or page.verification_status,
                            }
                        )

            # Remove duplicate bodies so the same content is never
            # counted (or sent to the LLM) twice.
            if page.content_hash and page.content_hash in seen_hashes:
                page = replace(
                    page,
                    success=False,
                    verification_status="duplicate",
                    error="duplicate content",
                )
            elif page.content_hash:
                seen_hashes.add(page.content_hash)
            pages.append(page)

        return pages, attempts, failures

    # ── Main entry point ─────────────────────────────────────

    def _skipped_research_result(
        self,
        research_types: list[str],
        *,
        user_message: str,
        planner_mode: str,
        reason: str,
        elapsed_ms: int,
    ) -> dict[str, Any]:
        """Response when the planner proves existing context is sufficient."""
        limits = research_limits()
        by_topic = {
            topic: {
                "sources": [],
                "crawled": [],
                "query": "",
                "stats": {
                    "search_results_count": 0,
                    "crawled_pages_count": 0,
                },
            }
            for topic in research_types
        }
        metadata = {
            "research_needed": False,
            "planner_mode": planner_mode,
            "planner_reason": reason,
            "status": "skipped",
            "stages": {
                "planning": "completed",
                "search": "skipped",
                "scraping": "skipped",
                "verification": "skipped",
                "graph_generation": "skipped",
            },
            "questions": [],
            "search_queries": [],
            "searches_performed": 0,
            "pages_selected": 0,
            "pages_scraped": 0,
            "pages_failed": 0,
            "scrape_attempts": 0,
            "providers_used": [],
            "provider_failures": [],
            "numerical_claims_verified": 0,
            "numerical_claims": [],
            "graphs_generated": 0,
            "graphs": [],
            "graph_generation_status": "not_requested",
            "evidence": [],
            "limits": limits.as_dict(),
            "partial": False,
            "user_query": user_message,
            "elapsed_ms": elapsed_ms,
        }
        return {
            "results": by_topic,
            "raw": {"search_results": [], "crawled_contents": []},
            "batch_statuses": {
                topic: {
                    "status": "completed",
                    "duration_ms": elapsed_ms,
                    "accepted": 0,
                    "rejected": 0,
                    "error": "",
                    "attempts": [],
                    "rejected_reasons": {},
                    "skipped": True,
                }
                for topic in research_types
            },
            "_research_metadata": metadata,
        }

    async def research(
        self,
        business: dict[str, Any],
        research_types: list[str],
        *,
        existing_context: dict[str, Any] | None = None,
        prior_research: dict[str, Any] | None = None,
        allow_no_research: bool = False,
    ) -> dict[str, Any]:
        """Run the bounded research pipeline.

        Returns research results plus ``_research_metadata`` for the
        response envelope.

        ``existing_context`` is the session's current analysis/context
        and ``prior_research`` is compact evidence from earlier turns.
        Both are shown to the planner so it can avoid repeating work and
        can return ``research_needed=false`` when the context already
        answers the query (only when ``allow_no_research`` is true).
        """
        start = time.time()
        limits = research_limits()
        session_id = f"research-{int(start * 1000)}"

        business = business or {}
        context = existing_context if isinstance(existing_context, dict) else {}
        prior = prior_research if isinstance(prior_research, dict) else {}
        business_context = {
            "business_name": business.get("business_name")
            or business.get("businessName")
            or business.get("name")
            or "",
            "industry": business.get("industry", ""),
            "idea": business.get("idea", ""),
            "geography": business.get("geography", ""),
            "business_model": business.get("business_model", ""),
            "competitors": _as_string_list(business.get("competitors")),
            "products_services": _as_string_list(business.get("products_services")),
        }
        user_message = str(business.get("user_query") or "").strip()
        if not user_message:
            user_message = " ".join(str(item) for item in research_types).replace("_", " ")

        # 1. Plan up to eight measurable questions using both the
        #    request context and evidence from earlier turns.
        planner = await plan_research(
            self.model_client,
            business_context,
            user_message,
            session_id,
            limits.max_questions,
            existing_context={
                "business": business_context,
                "profile": context.get("profile") or {},
                "competitors": context.get("competitors") or [],
                "executive_summary": str(
                    context.get("executive_summary") or ""
                )[:1500],
                "research_goals": context.get("research_goals") or [],
            },
            prior_research=prior,
        )
        questions = planner.questions
        research_needed = planner.research_needed
        if not research_needed and allow_no_research:
            return self._skipped_research_result(
                research_types,
                user_message=user_message,
                planner_mode=planner.mode,
                reason=planner.reason,
                elapsed_ms=int((time.time() - start) * 1000),
            )

        planner_mode = planner.mode
        if not questions:
            business_name = business_context["business_name"] or "the company"
            industry = business_context["industry"] or "the industry"
            fallback_metrics = {
                "competitor_research": "market share revenue growth percentage",
                "product_research": "official product price INR product size ml",
                "pricing_research": "official retail price INR product size ml",
                "customer_needs": "average rating review count survey percentage",
                "customer_reviews": "average rating review count percentage",
                "market_research": "market size revenue growth CAGR percentage",
                "source_verification": "reported revenue market size price percentage",
                "swot_research": "revenue growth store count customers",
            }
            questions = []
            for topic in research_types[: limits.max_questions]:
                metric = fallback_metrics.get(
                    str(topic), "reported numerical metric value and period"
                )
                questions.append(ResearchQuestion(
                    question=(
                        f"What reported numerical {metric} are available for "
                        f"{business_name} and its competitors in {industry}?"
                    ),
                    search_query=(
                        f"{business_name} {str(topic).replace('_', ' ')} "
                        f"{industry} {metric} figures"
                    ).strip(),
                    target_entities=[business_name]
                    + [str(item) for item in business_context["competitors"][:3]],
                    metrics=metric.split(),
                    expected_units=["number", "percent", "currency or count"],
                    geographic_scope=business_context["geography"] or "global",
                    time_period="recent",
                    intended_comparison="reported numerical comparison",
                ))
            planner_mode = "fallback"
            research_needed = bool(questions)

        # 2. Search (dedupe repeated queries).
        all_results: list[SearchResult] = []
        provider_failures: list[dict[str, Any]] = []
        numeric_search_log: list[dict[str, Any]] = []
        performed_queries: list[str] = []
        searches_performed = 0
        seen_queries: set[str] = set()
        for question in questions[: limits.max_questions]:
            numeric_results: list[SearchResult] = []
            question_queries: list[str] = []
            rejected_non_numeric = 0
            primary_query = self._numerical_search_query(question)
            retry_query = (
                f"{primary_query} official annual report published statistics"
                if limits.max_retries > 0 else ""
            )
            queries = [primary_query]
            if retry_query:
                queries.append(retry_query[:400])
            for query in dict.fromkeys(q.strip() for q in queries if q.strip()):
                query_key = query.casefold()
                if query_key in seen_queries:
                    continue
                if len(numeric_results) >= limits.results_per_question:
                    break
                seen_queries.add(query_key)
                remaining = limits.results_per_question - len(numeric_results)
                results, failures = await self._search_with_fallback(
                    query,
                    max_results=remaining,
                    question=question,
                )
                searches_performed += 1
                performed_queries.append(query)
                question_queries.append(query)
                provider_failures.extend(failures)
                numeric_candidates = [
                    result for result in results
                    if _has_numerical_data(
                        f"{result.title} {result.snippet}"
                    )
                ]
                rejected_non_numeric += len(results) - len(numeric_candidates)
                numeric_results.extend(numeric_candidates)
                numeric_results = self._dedupe_results(numeric_results)[
                    :limits.results_per_question
                ]
                # One numerical result is enough to stop this query path.
                # Avoid extra API calls merely to fill the per-question cap.
                if numeric_results:
                    break

            numeric_search_log.append({
                "question": question.question,
                "queries": question_queries,
                "numeric_results": len(numeric_results),
                "rejected_non_numeric_results": rejected_non_numeric,
            })
            if not numeric_results:
                provider_failures.append({
                    "stage": "numeric_search",
                    "question": question.question,
                    "error": "No result snippet contained a numeric metric after a focused retry",
                })
            all_results.extend(numeric_results)

        all_results = self._dedupe_results(all_results)

        # 3. Select and scrape up to the configured dashboard page cap.
        selected = self._select_pages(all_results, questions, limits.max_pages)
        scraped, scrape_attempts, scrape_failures = await self._scrape_with_fallback(
            selected, questions
        )
        provider_failures.extend(scrape_failures)
        verified_pages = [
            page for page in scraped if page.verification_status == "verified"
        ]
        pages_scraped = len(verified_pages)
        pages_failed = len(selected) - pages_scraped

        # 4. Verify numerical evidence (separate LLM stage).
        claims = await verify_numerical_evidence(
            self.model_client, verified_pages, questions, session_id
        )

        # 5. Generate graph data (separate LLM stage, strict validation).
        user_context = (
            f"Business: {business_context['business_name']} "
            f"({business_context['industry']}). User asked: {user_message}"
        )
        graphs = await generate_graph_data(
            self.model_client, claims, user_context, session_id
        )

        # 6. Normalize compact response structures.
        sources: list[dict[str, Any]] = []
        result_by_url = {
            normalize_url(result.url): result for result in all_results
        }
        crawled_contents = [
            {
                "url": page.url,
                "title": page.title,
                "content": page.markdown[:MAX_MARKDOWN_CHARS],
                "sub_query": "",
                "source": page.url,
                "type": "web",
                "published_date": page.published_date,
                "verification_status": page.verification_status,
                "relevance_score": page.relevance_score,
            }
            for page in verified_pages
        ]
        for page in verified_pages:
            result = result_by_url.get(normalize_url(page.requested_url)) or result_by_url.get(
                normalize_url(page.url)
            )
            sources.append({
                "url": page.url,
                "title": page.title,
                "publisher": (urlparse(page.url).hostname or "").replace("www.", ""),
                "date": page.published_date,
                "snippet": " ".join(page.excerpts)[:1200],
                "sub_query": result.question if result else "",
                "source": page.url,
                "type": "web",
            })

        evidence = _build_evidence(verified_pages, claims)
        providers_used = sorted(
            {
                result.source
                for result in all_results
                if result.source
            }
            | {page.source for page in verified_pages if page.source}
        )
        graph_status = (
            "completed"
            if graphs
            else ("insufficient_evidence" if claims else "no_numerical_evidence")
        )
        partial = bool(provider_failures or pages_failed or not all_results)

        search_stage = (
            "completed"
            if (searches_performed and all_results)
            else ("failed" if searches_performed else "skipped")
        )
        scraping_stage = (
            "completed"
            if (pages_scraped and not pages_failed)
            else ("partial" if pages_scraped else ("failed" if selected else "skipped"))
        )
        verification_stage = (
            "completed"
            if claims
            else ("insufficient_evidence" if pages_scraped else "skipped")
        )
        if not all_results:
            overall_status = "failed" if provider_failures else "partial"
        else:
            overall_status = "partial" if partial else "completed"

        metadata = {
            "research_needed": True,
            "planner_mode": planner_mode,
            "planner_reason": planner.reason,
            "status": overall_status,
            "stages": {
                "planning": "completed" if planner_mode == "llm" else "fallback",
                "search": search_stage,
                "scraping": scraping_stage,
                "verification": verification_stage,
                "graph_generation": graph_status,
            },
            "user_query": user_message,
            "questions": [question.as_dict() for question in questions],
            "search_queries": performed_queries,
            "planned_search_queries": [question.search_query for question in questions],
            "numeric_search": numeric_search_log,
            "searches_performed": searches_performed,
            "pages_selected": len(selected),
            "pages_scraped": pages_scraped,
            "pages_failed": pages_failed,
            "scrape_attempts": scrape_attempts,
            "providers_used": providers_used,
            "provider_failures": provider_failures,
            "numerical_claims_verified": len(claims),
            "numerical_claims": [claim.as_dict() for claim in claims],
            "graphs_generated": len(graphs),
            "graphs": [graph.as_dict() for graph in graphs],
            "graph_generation_status": graph_status,
            "evidence": [item.compact() for item in evidence],
            "limits": limits.as_dict(),
            "partial": partial,
            "elapsed_ms": int((time.time() - start) * 1000),
        }

        # Keep the historical per-topic shape the orchestrator reads.
        by_topic = {
            topic: {
                "sources": sources,
                "crawled": crawled_contents,
                "query": "",
                "stats": {
                    "search_results_count": len(sources),
                    "crawled_pages_count": pages_scraped,
                },
            }
            for topic in research_types
        }
        search_errors = [
            failure
            for failure in provider_failures
            if failure.get("stage") == "search"
        ]
        attempts = [
            {
                "attempt": 1,
                "provider_status": "completed" if all_results else "failed",
                "http_status": None,
                "duration_ms": metadata["elapsed_ms"],
                "accepted": len(sources),
                "rejected": 0,
                "rejected_reasons": {},
                "error": "; ".join(
                    f"{failure.get('provider')}: {failure.get('error')}"
                    for failure in search_errors
                )[:300],
            }
        ]
        batch_statuses = {
            topic: {
                "status": "completed" if all_results else "failed",
                "duration_ms": metadata["elapsed_ms"],
                "accepted": len(sources),
                "rejected": len(provider_failures),
                "error": "" if all_results else "all research providers failed",
                "attempts": attempts,
                "rejected_reasons": {},
            }
            for topic in research_types
        }

        logger.info(
            "research_complete",
            questions=len(questions),
            searches=searches_performed,
            pages_selected=len(selected),
            pages_scraped=pages_scraped,
            claims=len(claims),
            graphs=len(graphs),
            failures=len(provider_failures),
        )

        return {
            "results": by_topic,
            "raw": {
                "search_results": sources,
                "crawled_contents": crawled_contents,
            },
            "batch_statuses": batch_statuses,
            "_research_metadata": metadata,
        }

    # ── Per-company lookup ───────────────────────────────────

    async def search_company(
        self,
        company: str,
        industry: str = "",
        metric: str = "profile",
        max_results: int = 8,
    ) -> list[dict[str, Any]]:
        """Search for one company and return source records.

        This path searches the configured external providers and returns
        source records for the orchestrator to verify and summarize.
        """
        templates = {
            "profile": "{company} company profile {industry}",
            "market_share": "{company} competitors market share {industry}",
            "pricing": "{company} pricing {industry}",
            "funding": "{company} funding headquarters",
        }
        template = templates.get(metric, templates["profile"])
        query = template.format(
            company=company, industry=industry or "the industry"
        ).strip()

        results, failures = await self._search_with_fallback(
            query,
            max_results=max(2, min(int(max_results), 5)),
        )
        if not results and failures:
            detail = "; ".join(
                f"{failure.get('provider')}: {failure.get('error')}"
                for failure in failures
            )
            raise ResearchError(f"Company lookup failed: {detail[:300]}")

        return [
            {
                "url": result.url,
                "title": result.title,
                "snippet": result.snippet,
            }
            for result in results[:5]
        ]
