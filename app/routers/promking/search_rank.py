"""
Ranked keyword search for the tube catalogue.

The old public keyword search matched a video when *any* query word appeared in
its title or in *any* linked term name, then sorted by views: a two-word query
was an OR of two substrings, so every video in a broadly-named category matched
and relevance played no part. Only hybrid search worked, because the vector
list pulled the true hit up.

This module scores four fields at the same weight — title, performer names,
studio names, category names — and requires every meaningful query word to be
found somewhere across them (callers fall back to "any word" when that finds
nothing). Descriptions and other metadata are deliberately left out: they only
feed the vectors.

Per field:  exact name/title = 4, phrase = 3, all words = 2, some = fraction.
Video score = best field + 0.5 x the other fields, so matching two fields beats one.

It also lifts dates out of the query ("beach 2021", "march 2024",
"last month") into a release-date range.
"""
from __future__ import annotations

import calendar
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Optional

STOP_WORDS = {
    "the", "a", "an", "of", "in", "and", "on", "at", "for", "to",
    "with", "by", "from", "is", "or", "it", "as", "be", "this", "that",
}

_MONTHS = {name.lower(): i for i, name in enumerate(calendar.month_name) if name}
_MONTHS.update({name.lower(): i for i, name in enumerate(calendar.month_abbr) if name})
_MONTHS["sept"] = 9


@dataclass
class ParsedQuery:
    text: str                      # the query with date expressions removed
    date_from: Optional[date] = None
    date_to: Optional[date] = None  # inclusive
    date_label: Optional[str] = None


def _month_range(y: int, m: int) -> tuple[date, date]:
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def parse_query_dates(q: str, today: Optional[date] = None) -> ParsedQuery:
    """Find one date expression in the query and return the remaining text plus a range.

    A bare 4-digit number counts as a year only between 1990 and next year, and not
    when it is a resolution ("1080p", "2160p") or part of a longer token.
    """
    today = today or datetime.now(timezone.utc).date()
    text = f" {q} "
    max_year = today.year + 1

    def done(match: re.Match, start: date, end: date, label: str) -> ParsedQuery:
        rest = (text[: match.start()] + " " + text[match.end():]).strip()
        return ParsedQuery(re.sub(r"\s+", " ", rest), start, end, label)

    # Relative expressions.
    m = re.search(r"(?i)(?<!\w)(today|yesterday|this week|last week|this month|last month|this year|last year)(?!\w)", text)
    if m:
        k = m.group(1).lower()
        if k == "today":
            return done(m, today, today, "today")
        if k == "yesterday":
            y = today - timedelta(days=1)
            return done(m, y, y, "yesterday")
        if k == "this week":
            return done(m, today - timedelta(days=today.weekday()), today, "this week")
        if k == "last week":
            start = today - timedelta(days=today.weekday() + 7)
            return done(m, start, start + timedelta(days=6), "last week")
        if k == "this month":
            return done(m, today.replace(day=1), today, "this month")
        if k == "last month":
            first = today.replace(day=1) - timedelta(days=1)
            s, e = _month_range(first.year, first.month)
            return done(m, s, e, "last month")
        if k == "this year":
            return done(m, date(today.year, 1, 1), today, "this year")
        return done(m, date(today.year - 1, 1, 1), date(today.year - 1, 12, 31), "last year")

    # Full dates: 2024-03-15, 15.03.2024 (KVS sites), 03/15/2024.
    m = re.search(r"(?<![\w.])(\d{4})-(\d{1,2})-(\d{1,2})(?![\w.])", text)
    if m:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return done(m, d, d, d.isoformat())
        except ValueError:
            pass
    m = re.search(r"(?<![\w./])(\d{1,2})[./](\d{1,2})[./](\d{4})(?![\w./])", text)
    if m:
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        day, month = (a, b) if "." in m.group(0) or a > 12 else (b, a)
        try:
            d = date(y, month, day)
            return done(m, d, d, d.isoformat())
        except ValueError:
            pass

    # Month + year: "march 2024", "mar 2024", "03/2024", "2024-03".
    m = re.search(r"(?i)(?<!\w)([a-z]{3,9})\.?\s+(\d{4})(?!\w)", text)
    if m and m.group(1).lower() in _MONTHS and 1990 <= int(m.group(2)) <= max_year:
        s, e = _month_range(int(m.group(2)), _MONTHS[m.group(1).lower()])
        return done(m, s, e, f"{calendar.month_name[s.month]} {s.year}")
    m = re.search(r"(?<![\w/.-])(\d{1,2})/(\d{4})(?![\w/])|(?<![\w-])(\d{4})-(\d{1,2})(?![\w-])", text)
    if m:
        y, mo = (int(m.group(2)), int(m.group(1))) if m.group(1) else (int(m.group(3)), int(m.group(4)))
        if 1 <= mo <= 12 and 1990 <= y <= max_year:
            s, e = _month_range(y, mo)
            return done(m, s, e, f"{calendar.month_name[mo]} {y}")

    # Year range then single year.
    m = re.search(r"(?<![\w-])(\d{4})\s*(?:-|to|–)\s*(\d{4})(?![\w-])", text)
    if m:
        a, b = sorted((int(m.group(1)), int(m.group(2))))
        if 1990 <= a and b <= max_year:
            return done(m, date(a, 1, 1), date(b, 12, 31), f"{a}–{b}")
    m = re.search(r"(?<![\w.-])(\d{4})(?![\w.-])", text)
    if m and 1990 <= int(m.group(1)) <= max_year:
        y = int(m.group(1))
        return done(m, date(y, 1, 1), date(y, 12, 31), str(y))

    return ParsedQuery(q.strip())


def keyword_parts(q: str) -> tuple[str, list[str]]:
    """(phrase, words): the lowercased query with punctuation folded to spaces, and
    its meaningful words (stop words and 1-letter tokens dropped, de-duplicated)."""
    phrase = re.sub(r"[^a-z0-9]+", " ", q.lower()).strip()
    words: list[str] = []
    for w in phrase.split():
        if len(w) < 2 or w in STOP_WORDS:
            continue
        w = _light_stem(w)
        if w not in words:
            words.append(w)
    return phrase, words


def _light_stem(w: str) -> str:
    """Fold simple plurals so a substring match covers both forms
    ("blondes" -> "blonde" matches "Blonde" and "Blondes")."""
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"  # "pussies" -> "pussy" (matches "pussy"; "pussies" only via tsvector)
    if len(w) > 4 and w.endswith("es") and w[-3] in "sxz":
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


# The three kinds of names linked to a video: alias, link table, name table, link column.
_TERM_FIELDS = (
    ("kw_ps", "video_pornstars", "pornstars", "pornstar_id"),
    ("kw_st", "video_studios", "studios", "studio_id"),
    ("kw_ca", "video_categories", "categories", "category_id"),
)


@dataclass
class KeywordSql:
    joins: str     # one row per video for each kind of name that matches something
    coverage: str  # every word is found in the title or in a linked name, at least one in a name that may add videos
    adds: str      # a linked name that may add videos has one of the words
    rank: str      # the relevance score described in the module docstring


def build_keyword_sql(
    phrase: str, words: list[str], add_param: Callable[[object], str], performer_ok: str = "true"
) -> KeywordSql:
    """Joins and expressions that score `videos` rows for a search.

    Works from the names to the videos: the few performers, studios and categories
    whose name matches come first (trigram index), then the videos linked to them.
    Looking up the names of each candidate video instead took seconds for a word
    that thousands of videos share (Sat, 26 Dec 2026).

    Every parameter is used in `joins`, so the same parameter list is valid for the
    list, the count and the existence check. Postgres rejects a statement that is
    sent a parameter it never mentions.

    performer_ok: SQL condition on `kt` for performers that may bring a video into
    the results (the site's gender setting). Names that don't meet it, or that are
    marked undesirable, still count for the words, but not on their own.
    """
    p_exact = add_param(phrase)
    p_phrase = add_param(f"%{phrase}%")
    p_words = [add_param(f"%{w}%") for w in words]
    p_any = add_param([f"%{w}%" for w in words] + [f"%{phrase}%"])
    n = len(words)

    def score(exact: str, has_phrase: str, has_words: list[str]) -> str:
        hits = " + ".join(f"(CASE WHEN {h} THEN 1 ELSE 0 END)" for h in has_words)
        return (
            f"(CASE WHEN {exact} THEN 4.0 WHEN {has_phrase} THEN 3.0 "
            f"WHEN ({hits}) >= {n} THEN 2.0 ELSE ({hits})::float / {n} END)"
        )

    joins = []
    for alias, link, names, column in _TERM_FIELDS:
        flags = ", ".join(f"lower(kt.name) LIKE {p} AS w{i}" for i, p in enumerate(p_words))
        found = ", ".join(f"bool_or(km.w{i}) AS w{i}" for i in range(n))
        any_word = " OR ".join(f"km.w{i}" for i in range(n))
        may_add = "kt.undesirable = false" + (f" AND {performer_ok}" if names == "pornstars" else "")
        field_score = score("bool_or(km.ex)", "bool_or(km.ph)", [f"bool_or(km.w{i})" for i in range(n)])
        joins.append(
            f"""LEFT JOIN (
            SELECT kl.video_id, {found}, bool_or(km.may_add AND ({any_word})) AS adds, {field_score} AS score
              FROM (SELECT kt.id, lower(kt.name) = {p_exact} AS ex, lower(kt.name) LIKE {p_phrase} AS ph,
                           ({may_add}) AS may_add, {flags}
                      FROM {names} kt
                     WHERE kt.name ILIKE ANY({p_any}::text[]) AND kt.deleted_at IS NULL AND kt.disabled = false) km
              JOIN {link} kl ON kl.{column} = km.id
             GROUP BY kl.video_id
        ) {alias} ON {alias}.video_id = videos.id"""
        )

    title = "lower(videos.title)"
    coverage = " AND ".join(
        "(" + " OR ".join([f"{title} LIKE {p}"] + [f"COALESCE({alias}.w{i}, false)" for alias, *_ in _TERM_FIELDS]) + ")"
        for i, p in enumerate(p_words)
    )
    in_title = [f"{title} LIKE {p}" for p in p_words]
    adds = [f"COALESCE({alias}.adds, false)" for alias, *_ in _TERM_FIELDS]
    linked = "(" + " OR ".join(adds) + ")"
    coverage += f" AND ({' OR '.join(in_title + adds)})"
    fields = [score(f"{title} = {p_exact}", f"{title} LIKE {p_phrase}", in_title)]
    fields += [f"COALESCE({alias}.score, 0)" for alias, *_ in _TERM_FIELDS]
    best = f"GREATEST({', '.join(fields)})"
    rank = f"({best} + 0.5 * (({' + '.join(fields)}) - {best}))"
    return KeywordSql("\n        ".join(joins), f"({coverage})", linked, rank)
