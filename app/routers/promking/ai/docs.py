"""Embedding documents for Prom-King videos and pornstars (exported to vault-raggae). Studios are not embedded.

Pure text builders live here so they can be tested without Postgres. The export routes stay in
``semantic.py`` (videos) and ``entities.py`` (pornstars).

Pornstar ``description`` columns are almost entirely generated filler
("X is an adult performer (from US, born 1990, latin ethnicity) with 88 cataloged scenes. Also credited as Y."),
so the builder keeps only the facts in them (country, birth year, ethnicity, aliases) and describes the performer
from the catalogue instead; vault-raggae adds the StashDB/TPDB profile.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional

_PERFORMER_TEMPLATE = re.compile(
    r"^\s*(?P<name>.+?) is an adult performer(?: \((?P<facts>[^)]*)\))?(?: with [\d,]+ cataloged scenes)?\."
    r"(?:\s*Also credited as (?P<aliases>.+?)\.?)?\s*$",
    re.S,
)

ALL_SITES = ["fxv", "oneporn", "sexyprn"]


def parse_scene_data(raw: Any) -> Optional[dict[str, Any]]:
    """Scene jsonb is an object for catalogue matches, and a JSON *string* for older raw TPDB rows."""
    val = raw
    for _ in range(2):
        if isinstance(val, dict):
            return val
        if isinstance(val, (str, bytes)):
            try:
                val = json.loads(val)
            except (TypeError, ValueError):
                return None
        else:
            return None
    return val if isinstance(val, dict) else None


def scene_synopsis(sdata: dict[str, Any]) -> str:
    """Catalogue rows keep the synopsis in ``details``; raw TPDB rows in ``description``."""
    for key in ("details", "description"):
        val = sdata.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def scene_tags(sdata: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for t in sdata.get("tags") or []:
        name = t.get("name") if isinstance(t, dict) else t if isinstance(t, str) else None
        if name and str(name).strip():
            out.append(str(name).strip())
    return list(dict.fromkeys(out))


#: Descriptions that say nothing about the video: scraped adverts, cookie banners, attribution lines.
_BOILERPLATE = re.compile(
    r"onlyfans leaks are available|we uses? cookies|use cookies to|cookies policy|scene metadata provided by"
    r"|^\s*learn more\W*$",
    re.I,
)
MAX_TAGS = 30
MAX_DESCRIPTION = 700


def clean_description(text: Any) -> str:
    """The description, or "" when it is boilerplate."""
    desc = re.sub(r"\s+", " ", str(text or "")).strip()
    return "" if not desc or _BOILERPLATE.search(desc) else desc


def build_video_doc(
    *,
    title: str,
    description: str,
    studios: Iterable[str],
    pornstars: Iterable[str],
    categories: Iterable[str],
    scene_data: Any,
    predicted_categories: Iterable[str] = (),
) -> str:
    """Search text V2 (after vault-raggae 0.50.0 for films): the densest signal first.

    Title, then ``Tags:`` (site categories, then catalogue scene tags, then the vision lab's predicted categories,
    de-duplicated, up to ``MAX_TAGS``: human tags always come first), the
    performers and the studio, then one description: the longer of the site's and the catalogue synopsis (never
    both, they are often the same text), boilerplate dropped, cut at ``MAX_DESCRIPTION`` characters on a word."""
    sdata = parse_scene_data(scene_data) or {}
    tags: dict[str, str] = {}
    for t in [*categories, *scene_tags(sdata), *predicted_categories]:
        name = str(t or "").strip()
        if name and name.lower() not in tags:
            tags[name.lower()] = name
    pornstars = list(dict.fromkeys(p for p in pornstars if p))
    studios = list(dict.fromkeys(s for s in studios if s))

    desc = max((clean_description(description), clean_description(scene_synopsis(sdata))), key=len)
    if len(desc) > MAX_DESCRIPTION:
        desc = desc[:MAX_DESCRIPTION].rsplit(" ", 1)[0] + "…"

    parts = [str(title or "").strip()]
    if tags:
        parts.append("Tags: " + ", ".join(list(tags.values())[:MAX_TAGS]))
    if pornstars:
        parts.append("Performers: " + ", ".join(pornstars))
    if studios:
        parts.append("Studio: " + ", ".join(studios))
    parts.append(desc)
    return "\n".join(p for p in parts if p)


def is_described(doc: str) -> bool:
    """A document with more than its title (tags, performers, studio or a description) is worth indexing."""
    return "\n" in doc


def parse_performer_description(desc: Optional[str]) -> dict[str, Any]:
    """Split a performer description into template facts and any real prose."""
    text = str(desc or "").strip()
    out: dict[str, Any] = {"facts": [], "aliases": [], "prose": ""}
    if not text:
        return out
    m = _PERFORMER_TEMPLATE.match(text)
    if not m:
        out["prose"] = text
        return out
    for raw in (m.group("facts") or "").split(","):
        fact = raw.strip()
        if not fact:
            continue
        if fact.lower().startswith("from "):
            out["facts"].append("From " + fact[5:].strip())
        elif fact.lower().startswith("born "):
            out["facts"].append("Born " + fact[5:].strip())
        elif fact.lower().endswith(" ethnicity"):
            out["facts"].append("Ethnicity: " + fact[: -len(" ethnicity")].strip().replace("_", " "))
        else:
            out["facts"].append(fact)
    if m.group("aliases"):
        out["aliases"] = [a.strip() for a in m.group("aliases").split(",") if a.strip()]
    return out


def _line(label: str, values: Iterable[str], limit: int) -> Optional[str]:
    vals = [str(v).strip() for v in values if v and str(v).strip()][:limit]
    return f"{label}: " + ", ".join(vals) if vals else None


def _titles_line(titles: Iterable[str], limit: int = 5) -> Optional[str]:
    vals = [str(t).strip() for t in titles if t and str(t).strip()][:limit]
    return "Scenes: " + "; ".join(vals) if vals else None


def build_pornstar_doc(
    *,
    name: str,
    gender: Optional[str],
    description: Optional[str],
    studios: Iterable[str] = (),
    categories: Iterable[str] = (),
    tags: Iterable[str] = (),
    costars: Iterable[str] = (),
    titles: Iterable[str] = (),
) -> str:
    parsed = parse_performer_description(description)
    g = str(gender or "").strip().lower()
    role = "Adult performer" + (f" ({g})" if g and g != "unknown" else "")
    lines: list[Optional[str]] = [str(name).strip(), role]
    if parsed["facts"]:
        lines.append(". ".join(parsed["facts"]) + ".")
    lines.append(_line("Also known as", parsed["aliases"], 8))
    if parsed["prose"]:
        lines.append(parsed["prose"][:800])
    lines.append(_line("Studios", studios, 6))
    lines.append(_line("Categories", categories, 12))
    lines.append(_line("Tags", tags, 20))
    lines.append(_line("Often with", costars, 6))
    lines.append(_titles_line(titles))
    return "\n".join(x for x in lines if x)


def pick_refs(rows: Iterable[dict[str, Any]], limit: int = 3) -> list[dict[str, str]]:
    """Most frequent (source, id) catalogue refs whose scene name matched the entity's name."""
    best: list[tuple[int, str, str]] = []
    for r in rows:
        src, rid = str(r.get("src") or "").strip(), str(r.get("rid") or "").strip()
        if src and rid:
            best.append((int(r.get("n") or 0), src, rid))
    best.sort(key=lambda t: (-t[0], t[1], t[2]))
    seen: set[tuple[str, str]] = set()
    out: list[dict[str, str]] = []
    for _n, src, rid in best:
        if (src, rid) in seen:
            continue
        seen.add((src, rid))
        out.append({"source": src, "id": rid})
        if len(out) >= limit:
            break
    return out
