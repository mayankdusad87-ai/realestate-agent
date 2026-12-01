"""Tests for source selection: which fetched sources reach the prompt."""
from data_fetcher import (
    _build_queries,
    extract_relevant_text,
    pack_sources,
    prioritized_order,
)


def _src(i, category, qi, rank, snippet="snip", page_text=""):
    return {
        "id": f"S{i}",
        "url": f"https://x.com/{i}",
        "source": "x",
        "title": f"title {i}",
        "snippet": snippet,
        "page_text": page_text,
        "category": category,
        "query_index": qi,
        "rank": rank,
    }


def _price_heavy_sources():
    # 4 price-guide hits from query 0, then project + RERA hits from later queries
    srcs = [_src(i + 1, "price", 0, i, page_text="x" * 700) for i in range(4)]
    srcs += [_src(5, "projects", 1, 0, snippet="Oberoi Esquire 3 BHK 1,200 sqft")]
    srcs += [_src(6, "projects", 1, 1, snippet="Ekta Tripolis 2 BHK")]
    srcs += [_src(7, "rera", 4, 0, snippet="RERA P51800000947 possession 2027")]
    return srcs


def test_round_robin_puts_project_and_rera_hits_before_second_price_hit():
    order = [s["id"] for s in prioritized_order(_price_heavy_sources())]
    # rank-0 round first: projects (S5), rera (S7), price (S1); then rank-1 round
    assert order[:3] == ["S5", "S7", "S1"]
    assert order.index("S6") < order.index("S2")


def test_pack_keeps_project_sources_under_tight_budget():
    text, ids = pack_sources(_price_heavy_sources(), budget=1500)
    assert "S5" in ids and "S7" in ids and "S6" in ids
    assert "Oberoi Esquire" in text
    assert len(text) <= 1500


def test_pack_drops_page_extract_before_dropping_source():
    s = _src(1, "projects", 0, 0, snippet="short", page_text="y" * 2000)
    text, ids = pack_sources([s], budget=300)
    assert ids == ["S1"]
    assert "Page extract" not in text


def test_pack_skips_empty_sources():
    text, ids = pack_sources([_src(1, "price", 0, 0, snippet="")], budget=1000)
    assert ids == [] and text == ""


def test_extract_relevant_text_skips_menu_boilerplate():
    menu = "Home Buy Rent Sell Login Sign up Post Property " * 40
    fact = "Oberoi Esquire offers 3 BHK apartments of 1,250 sq ft carpet at Rs 32,000 per sq ft."
    out = extract_relevant_text(menu + fact + " " + menu, limit=700)
    assert "3 BHK" in out and "32,000 per sq ft" in out
    # only the window around the fact survives, not 3,700 chars of menu
    assert len(out) < 500


def test_extract_relevant_text_empty_when_no_facts():
    assert extract_relevant_text("Home About Contact Careers " * 20) == ""


def test_in_locality_sources_come_first():
    a = _src(1, "projects", 0, 0)
    a["in_locality"] = False
    b = _src(2, "price", 3, 2)
    b["in_locality"] = True
    assert [s["id"] for s in prioritized_order([a, b])] == ["S2", "S1"]


def test_queries_quote_the_micromarket():
    qs = _build_queries("Goregaon West", "Mumbai", "Residential", [], "portal")
    assert all('"Goregaon West"' in q for c, q in qs if c in ("projects", "price", "trend"))


def test_listing_query_added_only_without_named_competitors():
    no_comp = _build_queries("Goregaon West", "Mumbai", "Residential", [], "portal")
    with_comp = _build_queries("Goregaon West", "Mumbai", "Residential", ["Oberoi Esquire"], "portal")
    assert any(q.startswith("top residential projects in") for _, q in no_comp)
    assert not any(q.startswith("top ") for _, q in with_comp)
    assert sum(1 for c, _ in with_comp if c == "competitor") == 2


def test_fetch_live_data_keeps_offlocality_projects_out_of_prompt(monkeypatch):
    import data_fetcher

    def fake_organic(query, key):
        if "projects" in query and "top" not in query:
            return [
                {"link": "https://a.com/goregaon-west/oberoi", "title": "Oberoi Esquire",
                 "snippet": "3 BHK in Goregaon West at Rs 32,000 per sq ft"},
                {"link": "https://b.com/dombivli/palava", "title": "Lodha Palava",
                 "snippet": "2 BHK in Dombivli at Rs 9,000 per sq ft"},
            ], ""
        return [], ""

    monkeypatch.setattr(data_fetcher, "_fetch_organic", fake_organic)
    monkeypatch.setattr(data_fetcher, "_fetch_page_text", lambda url: "")
    out = data_fetcher.fetch_live_data.__wrapped__(
        "Goregaon West", "Mumbai", "Residential", (), "key"
    )
    assert "Oberoi Esquire" in out["text"]
    assert "Lodha Palava" not in out["text"]
    assert out["stats"]["off_locality_dropped"] >= 1
