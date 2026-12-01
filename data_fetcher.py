"""
Live market data fetching via SerpAPI.

Besides Google result snippets, this module fetches the pages behind the most
useful results, keeps only the passages that carry facts (prices, BHK, carpet
area, RERA numbers, possession dates), numbers every source so the LLM can cite
it, and returns a status payload so the UI can tell the user loudly when the live
fetch produced nothing (instead of silently falling back to a hallucinated report).

The prompt can only carry a small sources block (Groq free-tier TPM budget), so
WHICH sources make it in matters more than how many we fetch. Sources are taken
round-robin across queries, competitor / project / RERA queries first, so the
generic price-guide results can no longer crowd out the pages that actually name
competing projects.
"""
import html
import logging
import re
from concurrent.futures import ThreadPoolExecutor

import requests
import streamlit as st

logger = logging.getLogger(__name__)

from config import (
    CITY_TO_STATE,
    RERA_PORTALS,
    LIVE_DATA_SNIPPET_LIMIT,
    MAX_COMPETITORS,
    MAX_PAGES_TO_FETCH,
    PAGE_FETCH_ENABLED,
    PAGE_FETCH_TIMEOUT,
    PAGE_FETCH_USER_AGENT,
    PAGE_TEXT_CHAR_LIMIT,
    SERPAPI_COUNTRY,
    SERPAPI_LANGUAGE,
    SERPAPI_NUM_RESULTS,
    SERPAPI_TIMEOUT,
    SERPAPI_URL,
    SOURCES_PROMPT_RESERVE,
)

# Query categories, in priority order for page fetching and for the prompt.
# Lower number = more important for the competitor table.
CATEGORY_PRIORITY = {
    "competitor": 0,
    "projects": 1,
    "rera": 2,
    "price": 3,
    "trend": 4,
}


def _build_queries(
    micromarket: str,
    city: str,
    product_type: str,
    competitors: list[str],
    portal: str,
) -> list[tuple[str, str]]:
    """Return (category, query) pairs."""
    queries = [
        ("price", f"property price per sqft {micromarket} {city} {product_type.lower()}"),
        ("projects", f"new residential projects launch {micromarket} {city}"),
        ("projects", f"ongoing under construction projects {micromarket} {city} BHK price carpet area"),
        ("trend", f"real estate market trend {micromarket} {city} latest"),
        ("rera", f"site:{portal} {micromarket} {city} registered project carpet area"),
        ("rera", f"RERA registered projects {micromarket} {city} carpet area possession date"),
        ("rera", f"RERA {city} {micromarket} project registration number possession date delayed"),
    ]

    named = competitors[:MAX_COMPETITORS]
    if not named:
        # Nothing named by the team: add a listing-style query so the model gets
        # real project names to build the comparison table from.
        queries.append(
            ("projects", f"top projects in {micromarket} {city} developer price list 2 3 BHK")
        )

    for comp in named:
        queries.append(("competitor", f"{comp} {city} price sqft carpet area configurations"))
        queries.append(("competitor", f"RERA registration {comp} {city} carpet area possession status"))

    return queries


# Messages SerpAPI returns when a query simply has no organic results. These are
# expected (especially for strict site:/RERA queries) and must not alarm the user.
_BENIGN_SERP_ERRORS = (
    "hasn't returned any results",
    "has not returned any results",
    "no results found",
)


def _is_benign_serp_error(msg: str) -> bool:
    low = msg.lower()
    return any(p in low for p in _BENIGN_SERP_ERRORS)


# Transient network hiccups (a slow/timed-out query). Not a config problem, and
# harmless when other queries still returned data - shown as a quiet note, not red.
_TRANSIENT_SERP_ERRORS = (
    "timed out",
    "timeout",
    "connection",
    "temporarily",
    "max retries",
    "read timed out",
)


def _is_transient_serp_error(msg: str) -> bool:
    low = msg.lower()
    return any(p in low for p in _TRANSIENT_SERP_ERRORS)


def _fetch_organic(query: str, serp_key: str) -> tuple[list[dict], str]:
    """Return (organic_results, error_message). error_message is '' on success."""
    try:
        res = requests.get(
            SERPAPI_URL,
            params={
                "q": query,
                "api_key": serp_key,
                "num": SERPAPI_NUM_RESULTS,
                "gl": SERPAPI_COUNTRY,
                "hl": SERPAPI_LANGUAGE,
            },
            timeout=SERPAPI_TIMEOUT,
        )
        data = res.json()
    except Exception as e:  # network / JSON error
        logger.warning("SerpAPI request failed for %r: %s", query, e)
        return [], f"request failed: {e}"

    # SerpAPI reports problems (bad key, out of searches, etc.) in an "error" field.
    # But it ALSO uses that field for the benign "no results for this query" case,
    # which is normal for strict site:/RERA queries - that is an empty result, not
    # a failure, so we must not surface it as an error banner.
    if isinstance(data, dict) and data.get("error"):
        msg = str(data["error"])
        if _is_benign_serp_error(msg):
            return [], ""
        logger.warning("SerpAPI error for %r: %s", query, msg)
        return [], msg

    return data.get("organic_results", [])[:4], ""


_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_DROP_RE = re.compile(
    r"<(script|style|noscript|template|svg|nav|header|footer)[^>]*>.*?</\1>", re.I | re.S
)


def _html_to_text(raw_html: str) -> str:
    """Very small, dependency-free HTML -> text reducer."""
    no_blocks = _DROP_RE.sub(" ", raw_html)
    no_tags = _TAG_RE.sub(" ", no_blocks)
    text = html.unescape(no_tags)
    return _WS_RE.sub(" ", text).strip()


# Signals that a passage carries the facts the report needs.
_FACT_RE = re.compile(
    r"(₹|rs\.?\s?\d|\binr\b|\d\s?(cr|crore|lakh|lac)\b|per\s?sq\.?\s?ft|/\s?sq\.?\s?ft|psf|"
    r"sq\.?\s?ft|carpet|\bbhk\b|rera|possession|\bP\d{9,}\b|under construction|"
    r"ready to move|new launch)",
    re.I,
)
_FACT_WINDOW = 160  # chars kept on each side of a fact signal


def extract_relevant_text(text: str, limit: int = PAGE_TEXT_CHAR_LIMIT) -> str:
    """
    Keep only the passages around price / config / RERA signals instead of the
    page's first N characters (which are usually menus and headers). Overlapping
    windows are merged; returns '' when the page has no fact signals at all.
    """
    if not text:
        return ""
    spans: list[list[int]] = []
    for m in _FACT_RE.finditer(text):
        start = max(0, m.start() - _FACT_WINDOW)
        end = min(len(text), m.end() + _FACT_WINDOW)
        if spans and start <= spans[-1][1]:
            spans[-1][1] = max(spans[-1][1], end)
        else:
            spans.append([start, end])

    joined = " ... ".join(p for p in (text[a:b].strip() for a, b in spans) if p)
    return joined[:limit]


def _fetch_page_text(url: str) -> str:
    """Fetch a URL and return the fact-bearing passages, or '' on any failure."""
    try:
        res = requests.get(
            url,
            headers={"User-Agent": PAGE_FETCH_USER_AGENT},
            timeout=PAGE_FETCH_TIMEOUT,
        )
        ctype = res.headers.get("Content-Type", "")
        if "html" not in ctype and "text" not in ctype:
            return ""
        return extract_relevant_text(_html_to_text(res.text))
    except Exception as e:
        logger.info("Page fetch failed for %s: %s", url, e)
        return ""


def prioritized_order(sources: list[dict]) -> list[dict]:
    """
    Order sources for the prompt / page fetching: round-robin across queries
    (every query's top hit before any query's second hit), and within each round
    competitor > projects > rera > price > trend.
    """
    return sorted(
        sources,
        key=lambda s: (
            s.get("rank", 0),
            CATEGORY_PRIORITY.get(s.get("category", ""), 9),
            s.get("query_index", 0),
        ),
    )


def _format_source(s: dict) -> str:
    parts = [f"[{s['id']}] {s.get('source') or ''} | {s.get('title') or ''}".strip(" |")]
    if s.get("url"):
        parts.append(f"URL: {s['url']}")
    if s.get("snippet"):
        parts.append(f"Snippet: {s['snippet']}")
    if s.get("page_text"):
        parts.append(f"Page extract: {s['page_text']}")
    return "\n".join(parts)


_SEP = "\n\n---\n\n"


def pack_sources(sources: list[dict], budget: int) -> tuple[str, list[str]]:
    """
    Pack whole source blocks, in priority order, into `budget` characters.
    A block that does not fit is retried without its page extract (the snippet
    alone is still useful) before being skipped. Returns (text, included_ids).
    """
    blocks: list[str] = []
    included: list[str] = []
    used = 0
    for s in prioritized_order(sources):
        if not (s.get("snippet") or s.get("page_text")):
            continue
        sep = len(_SEP) if blocks else 0
        block = _format_source(s)
        if used + sep + len(block) > budget and s.get("page_text"):
            block = _format_source({**s, "page_text": ""})
        if used + sep + len(block) > budget:
            continue
        blocks.append(block)
        included.append(s["id"])
        used += sep + len(block)
    return _SEP.join(blocks), included


@st.cache_data(ttl=3600, show_spinner=False)
def fetch_live_data(
    micromarket: str,
    city: str,
    product_type: str,
    competitors: tuple[str, ...],
    serp_key: str,
) -> dict:
    """
    Returns a dict:
      text         -> formatted, numbered sources block for the prompt ([S1], [S2], ...)
      sources      -> list of source dicts (id, url, source, title, snippet, page_text, ...)
      included_ids -> ids of the sources that made it into `text`
      live_ok      -> True if at least one source carries real content
      stats        -> counts for the UI
      errors       -> SerpAPI error messages encountered (deduped)
    """
    state = CITY_TO_STATE.get(city.lower(), "")
    portal = RERA_PORTALS.get(state, "rera")

    queries = _build_queries(micromarket, city, product_type, list(competitors), portal)

    sources: list[dict] = []
    errors: list[str] = []
    seen_urls: set[str] = set()

    for qi, (category, query) in enumerate(queries):
        organic, err = _fetch_organic(query, serp_key)
        if err and err not in errors:
            errors.append(err)
        rank = 0
        for item in organic:
            url = item.get("link", "")
            key = url or item.get("title", "")
            if key and key in seen_urls:
                continue
            if key:
                seen_urls.add(key)
            sources.append(
                {
                    "id": f"S{len(sources) + 1}",
                    "url": url,
                    "source": item.get("source", ""),
                    "title": item.get("title", ""),
                    "snippet": item.get("snippet", ""),
                    "page_text": "",
                    "category": category,
                    "query_index": qi,
                    "rank": rank,
                }
            )
            rank += 1

    pages_fetched = 0
    if PAGE_FETCH_ENABLED:
        targets = [s for s in prioritized_order(sources) if s["url"]][:MAX_PAGES_TO_FETCH]
        if targets:
            with ThreadPoolExecutor(max_workers=min(6, len(targets))) as pool:
                texts = list(pool.map(_fetch_page_text, [s["url"] for s in targets]))
            for s, text in zip(targets, texts):
                if text:
                    s["page_text"] = text
                    pages_fetched += 1

    live_ok = any(s.get("snippet") or s.get("page_text") for s in sources)

    # Leave room for the RERA findings block that app.py prepends, so the prompt
    # builder's hard cut never chops off the tail of the sources.
    text, included_ids = (
        pack_sources(sources, LIVE_DATA_SNIPPET_LIMIT - SOURCES_PROMPT_RESERVE)
        if live_ok
        else ("", [])
    )

    # Split errors: transient network hiccups (timeouts) are a quiet note; anything
    # else (bad key, quota, etc.) is a real problem worth a red banner.
    transient = [e for e in errors if _is_transient_serp_error(e)]
    critical = [e for e in errors if not _is_transient_serp_error(e)]

    return {
        "text": text,
        "sources": sources,
        "included_ids": included_ids,
        "live_ok": live_ok,
        "stats": {
            "queries": len(queries),
            "sources": len(sources),
            "pages_fetched": pages_fetched,
            "sources_in_prompt": len(included_ids),
        },
        "errors": critical,
        "warnings": transient,
    }
