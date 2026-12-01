"""
Micro-market (locality) matching.

Competitors must come from the developer's own micro-market, so we need to tell
whether a piece of text - a search result, a page, a table cell - is about that
locality. Text is reduced to canonical tokens so common spellings match:
"Goregaon West", "Goregaon (W)", "Goregaon W", "goregaon-west" are all the same
place, while "Goregaon East" is not.
"""
import re

_DIRECTIONS = {
    "west": "w", "east": "e", "north": "n", "south": "s",
    "w": "w", "e": "e", "n": "n", "s": "s",
}
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _tokens(text: str) -> list[str]:
    toks = _NON_ALNUM.sub(" ", (text or "").lower()).split()
    return [_DIRECTIONS.get(t, t) for t in toks]


def mentions_locality(text: str, micromarket: str) -> bool:
    """True if `text` names `micromarket` (as a whole-token sequence)."""
    target = _tokens(micromarket)
    if not target:
        return False
    hay = _tokens(text)
    n = len(target)
    return any(hay[i:i + n] == target for i in range(len(hay) - n + 1))


def source_in_locality(source: dict, micromarket: str) -> bool:
    """True if a fetched search result names the micro-market anywhere."""
    blob = " ".join(
        str(source.get(k, "")) for k in ("url", "title", "snippet", "page_text")
    )
    return mentions_locality(blob, micromarket)


def _named_by_team(project: str, competitors: list[str]) -> bool:
    p = " ".join(_tokens(project))
    for c in competitors:
        c_norm = " ".join(_tokens(c))
        if c_norm and (c_norm in p or p in c_norm):
            return True
    return False


_PLACEHOLDER = re.compile(r"\b(unnamed|generic|unknown|various|other|tbd|n/?a)\b", re.I)


def filter_rows_to_locality(
    rows: list[dict], micromarket: str, competitors: list[str]
) -> tuple[list[dict], list[dict]]:
    """
    Split comparison-table rows into (kept, removed).

    Kept: projects the team named (always), or projects whose Location cell names
    the micro-market. Removed: projects placed elsewhere, with no location, or
    with placeholder names like "Unnamed Under-Construction Project".
    """
    kept, removed = [], []
    for r in rows:
        project = r.get("project", "")
        if _named_by_team(project, competitors):
            kept.append(r)
        elif _PLACEHOLDER.search(project):
            removed.append(r)
        elif mentions_locality(r.get("location", ""), micromarket):
            kept.append(r)
        else:
            removed.append(r)
    return kept, removed
