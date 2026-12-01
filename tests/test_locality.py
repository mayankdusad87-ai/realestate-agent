"""Tests for micro-market matching and comparison-table filtering."""
from locality import filter_rows_to_locality, mentions_locality, source_in_locality


def test_spelling_variants_match():
    for text in (
        "3 BHK in Goregaon West, Mumbai",
        "Project at Goregaon (W)",
        "Goregaon W near Oberoi Mall",
        "https://www.99acres.com/new-projects-in-goregaon-west-mumbai",
    ):
        assert mentions_locality(text, "Goregaon West"), text


def test_other_side_or_other_locality_does_not_match():
    assert not mentions_locality("Goregaon East near highway", "Goregaon West")
    assert not mentions_locality("Malad West, Mumbai", "Goregaon West")
    assert not mentions_locality("Goregaonkar Road", "Goregaon West")


def test_source_in_locality_checks_url_and_page_text():
    assert source_in_locality({"url": "https://x.com/goregaon-west/abc", "title": "t"}, "Goregaon West")
    assert source_in_locality({"title": "t", "page_text": "located in Goregaon (W)"}, "Goregaon West")
    assert not source_in_locality({"title": "Lodha Palava", "snippet": "Dombivli"}, "Goregaon West")


def _row(project, location):
    return {"project": project, "location": location, "basis": "S1"}


def test_filter_keeps_micromarket_rows_and_team_named():
    rows = [
        _row("Oberoi Esquire", "Goregaon West"),
        _row("Lodha Palava", "Dombivli"),          # elsewhere, not named -> drop
        _row("Raymond Ten X", "Thane"),            # elsewhere, but team named it -> keep
        _row("Unnamed Under-Construction Project", "Goregaon West"),  # placeholder -> drop
        _row("Ekta Tripolis", ""),                 # no location -> drop
    ]
    kept, removed = filter_rows_to_locality(rows, "Goregaon West", ["Raymond Ten X"])
    assert [r["project"] for r in kept] == ["Oberoi Esquire", "Raymond Ten X"]
    assert {r["project"] for r in removed} == {
        "Lodha Palava", "Unnamed Under-Construction Project", "Ekta Tripolis",
    }


def test_filter_team_name_match_is_case_and_punctuation_insensitive():
    kept, _ = filter_rows_to_locality([_row("Raymond Ten-X (Phase 2)", "Thane")], "Goregaon West", ["raymond ten x"])
    assert len(kept) == 1
