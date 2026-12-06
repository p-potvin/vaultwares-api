"""Search-click logging payload: the (query, video, rank, mode) signal for search tuning."""

import re

import pytest
from pydantic import ValidationError

from app.routers.promking._models import SearchClickRequest
from app.routers.promking.analytics import _CLICKS_SCHEMA


def test_click_payload_defaults_and_limits():
    c = SearchClickRequest(site="sexyprn", query="redhead pool", video_slug="a-b", rank=3)
    assert c.mode == "keyword"
    for bad in (
        {"rank": 0},
        {"rank": 1001},
        {"query": ""},
        {"query": "x" * 201},
        {"mode": "rerank"},
        {"site": "nope"},
    ):
        with pytest.raises(ValidationError):
            SearchClickRequest(**{"site": "fxv", "query": "q", "video_slug": "s", "rank": 1, **bad})


def test_click_schema_has_no_viewer_identifiers():
    lowered = _CLICKS_SCHEMA.lower()
    assert "create table if not exists search_clicks" in lowered
    for col in ("anon_id", "user_id", "ip", "user_agent"):
        assert not re.search(rf"\b{col}\b", lowered)
