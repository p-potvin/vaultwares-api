from datetime import date

from app.routers.promking.search_rank import build_keyword_sql, keyword_parts, parse_query_dates
from app.routers.promking.videos import build_video_filters_ranked

TODAY = date(2026, 12, 16)


def test_year_and_resolution_guard():
    p = parse_query_dates("beach 2021", TODAY)
    assert p.text == "beach" and p.date_from == date(2021, 1, 1) and p.date_to == date(2021, 12, 31)
    assert parse_query_dates("teen 1080p", TODAY).date_from is None
    assert parse_query_dates("4k 2160p", TODAY).date_from is None
    assert parse_query_dates("room 1408", TODAY).date_from is None


def test_month_year_and_full_dates():
    p = parse_query_dates("march 2024 blonde", TODAY)
    assert (p.date_from, p.date_to, p.text) == (date(2024, 3, 1), date(2024, 3, 31), "blonde")
    assert parse_query_dates("anal 03/2024", TODAY).date_to == date(2024, 3, 31)
    assert parse_query_dates("x 15.03.2024", TODAY).date_from == date(2024, 3, 15)
    assert parse_query_dates("x 2024-03-15", TODAY).date_from == date(2024, 3, 15)
    r = parse_query_dates("milf 2018-2020", TODAY)
    assert (r.date_from, r.date_to) == (date(2018, 1, 1), date(2020, 12, 31))


def test_relative_dates():
    p = parse_query_dates("pov last month", TODAY)
    assert (p.date_from, p.date_to, p.text) == (date(2026, 11, 1), date(2026, 11, 30), "pov")
    assert parse_query_dates("this week", TODAY).date_from == date(2026, 12, 14)


def test_keyword_parts_drops_stop_words():
    phrase, words = keyword_parts("The Lazy, Blondes!")
    assert phrase == "the lazy blondes" and words == ["lazy", "blonde"]
    assert keyword_parts("kisses glass")[1] == ["kiss", "glass"]


def test_rank_sql_requires_all_words():
    params: list = []

    def add(v):
        params.append(v)
        return f"${len(params)}"

    keyword = build_keyword_sql("lazy blondes", ["lazy", "blondes"], add)
    assert keyword.coverage.count(" AND ") == 2  # both words, and one of them in a name that may add videos
    assert "GREATEST(" in keyword.rank and "%lazy blondes%" in params
    # From the matching names to their videos, never the names of each video (that took seconds).
    assert "LATERAL" not in keyword.joins and keyword.joins.count("GROUP BY kl.video_id") == 3


def test_public_q_adds_rank_and_coverage_any_fallback():
    where, joins, params, rank = build_video_filters_ranked(site="sexyprn", q="lazy blondes")
    assert rank is not None and "kw_ca" in joins and "kw_ca.w1" in where
    where_any, _, _, rank_any = build_video_filters_ranked(site="sexyprn", q="lazy blondes", keyword_match="any")
    assert rank_any is not None and "kw_ca.w1" not in where_any and "to_tsvector(" in where_any


def test_admin_q_has_no_rank():
    _, joins, _, rank = build_video_filters_ranked(site="sexyprn", q="lazy", admin=True)
    assert rank is None and "kw_ca" not in joins


def test_date_only_query():
    where, joins, params, rank = build_video_filters_ranked(site="sexyprn", q="2021")
    assert rank is None and date(2021, 1, 1) in params
