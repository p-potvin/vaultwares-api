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


# One row per video with its four searchable fields, lowercased. Term fields are
# " | a | b | " so an exact name can be matched as "| name |".
def keyword_fields_sql(id_expr: str) -> str:
    return f"""(
            SELECT lower(kv.title) AS t,
                   COALESCE((SELECT ' | ' || string_agg(lower(kp.name), ' | ') || ' | '
                               FROM video_pornstars kvp JOIN pornstars kp ON kp.id = kvp.pornstar_id
                              WHERE kvp.video_id = {id_expr} AND kp.deleted_at IS NULL AND kp.disabled = false), '') AS ps,
                   COALESCE((SELECT ' | ' || string_agg(lower(ks.name), ' | ') || ' | '
                               FROM video_studios kvs JOIN studios ks ON ks.id = kvs.studio_id
                              WHERE kvs.video_id = {id_expr} AND ks.deleted_at IS NULL AND ks.disabled = false), '') AS st,
                   COALESCE((SELECT ' | ' || string_agg(lower(kc.name), ' | ') || ' | '
                               FROM video_categories kvc JOIN categories kc ON kc.id = kvc.category_id
                              WHERE kvc.video_id = {id_expr} AND kc.deleted_at IS NULL AND kc.disabled = false), '') AS ca
              FROM videos kv WHERE kv.id = {id_expr}
        )"""


# Joined onto the outer `videos` row for ranking (ORDER BY only, so it is
# computed for matching rows, never for the whole table).
KEYWORD_LATERAL = f"LEFT JOIN LATERAL {keyword_fields_sql('videos.id')} kw ON true"


def build_keyword_coverage(words: list[str], add_param: Callable[[object], str], alias: str = "kw") -> str:
    """Every word is found in at least one field of the lateral row.

    Adds only the parameters it uses: Postgres rejects a statement that is sent a
    parameter it never mentions ("could not determine data type of parameter $n").
    """
    params = [add_param(f"%{w}%") for w in words]
    clauses = [
        f"({alias}.t LIKE {p} OR {alias}.ps LIKE {p} OR {alias}.st LIKE {p} OR {alias}.ca LIKE {p})" for p in params
    ]
    return "(" + " AND ".join(clauses) + ")" if clauses else "TRUE"


def build_keyword_rank(
    phrase: str,
    words: list[str],
    add_param: Callable[[object], str],
    alias: str = "kw",
) -> tuple[str, str]:
    """(rank_sql, anchor_sql) over the `kw` lateral row.

    rank_sql: the relevance score described in the module docstring.
    anchor_sql: always true; put it in the WHERE clause. It mentions every rank
    parameter, so the same parameter list also works for queries that don't order
    by relevance (counts, existence checks, other sorts).
    """
    p_phrase = add_param(f"%{phrase}%")
    p_exact_term = add_param(f"% | {phrase} | %")
    p_exact = add_param(phrase)
    word_params = [add_param(f"%{w}%") for w in words]
    n = max(1, len(words))

    def frac(col: str) -> str:
        if not word_params:
            return "0"
        hits = " + ".join(f"(CASE WHEN {alias}.{col} LIKE {p} THEN 1 ELSE 0 END)" for p in word_params)
        return f"(({hits})::float / {n})"

    def field(col: str, exact_sql: str) -> str:
        f = frac(col)
        return (
            f"(CASE WHEN {exact_sql} THEN 4.0 "
            f"WHEN {alias}.{col} LIKE {p_phrase} THEN 3.0 "
            f"WHEN {f} >= 1 THEN 2.0 ELSE {f} END)"
        )

    title = field("t", f"{alias}.t = {p_exact}")
    perf = field("ps", f"{alias}.ps LIKE {p_exact_term}")
    studio = field("st", f"{alias}.st LIKE {p_exact_term}")
    cat = field("ca", f"{alias}.ca LIKE {p_exact_term}")
    fields = [title, perf, studio, cat]
    best = f"GREATEST({', '.join(fields)})"
    rank_sql = f"({best} + 0.5 * (({' + '.join(fields)}) - {best}))"

    rank_params = ", ".join(f"{p}::text" for p in [p_phrase, p_exact_term, p_exact, *word_params])
    return rank_sql, f"num_nulls({rank_params}) = 0"
