"""``/ai/export-docs?updated_since=``: the value must reach asyncpg as a datetime."""

from datetime import datetime, timezone

import pytest
from fastapi import HTTPException

from app.routers.promking.ai.semantic import parse_since


def test_z_suffix_is_utc():
    assert parse_since("2026-12-12T20:00:00Z") == datetime(2026, 12, 12, 20, tzinfo=timezone.utc)


def test_offset_is_kept_and_naive_is_utc():
    assert parse_since("2026-12-12T15:00:00-05:00") == datetime(2026, 12, 12, 20, tzinfo=timezone.utc)
    assert parse_since("2026-12-12") == datetime(2026, 12, 12, tzinfo=timezone.utc)


def test_garbage_is_a_422():
    with pytest.raises(HTTPException) as e:
        parse_since("last tuesday")
    assert e.value.status_code == 422
