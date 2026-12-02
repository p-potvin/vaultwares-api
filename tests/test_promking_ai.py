"""Tests for tailnet-only Prom-King AI router: tailnet guard, circuit breaker, RRF, taste decay & diversity."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers.promking.ai import raggae_client, router as ai_router
from app.routers.promking.ai.semantic import compute_rrf
from app.routers.promking.ai.tailnet import is_tailnet_ip, resolve_client_ip
from app.routers.promking.ai.taste import apply_diversity_cap, decay_weight


def _req(peer: str, headers: dict[str, str] | None = None):
    norm = {k.lower(): v for k, v in (headers or {}).items()}
    return SimpleNamespace(client=SimpleNamespace(host=peer), headers=norm)


def test_tailnet_ip_detection_and_spoof_protection():
    assert is_tailnet_ip("100.71.101.21") is True
    assert is_tailnet_ip("100.127.255.254") is True
    assert is_tailnet_ip("fd7a:115c:a1e0::42") is True
    assert is_tailnet_ip("127.0.0.1") is True
    assert is_tailnet_ip("8.8.8.8") is False
    assert is_tailnet_ip("192.168.1.10") is False
    assert is_tailnet_ip("100.63.0.1") is False

    # Trusted proxy (greencloud) forwards real client IP
    assert resolve_client_ip(_req("100.73.93.84", {"X-Real-IP": "100.71.101.21"})) == "100.71.101.21"
    assert resolve_client_ip(_req("100.73.93.84", {"X-Real-IP": "203.0.113.55"})) == "203.0.113.55"

    # Untrusted peer cannot spoof X-Real-IP to look like tailnet
    assert resolve_client_ip(_req("203.0.113.55", {"X-Real-IP": "100.71.101.21"})) == "203.0.113.55"


def test_ai_routes_return_404_for_public_ips_even_with_gateway_header(monkeypatch):
    app = FastAPI()
    app.include_router(ai_router, prefix="/api/promking")

    # Simulate greencloud nginx ("100.73.93.84") forwarding client IPs
    with TestClient(app, client=("100.73.93.84", 12345)) as client:
        r_pub = client.get(
            "/api/promking/ai/status",
            headers={"X-Real-IP": "203.0.113.99", "x-vw-gateway-secret": "anything"},
        )
        assert r_pub.status_code == 404

        raggae_client.reset_circuit()

        async def _fake_get(*_a, **_kw):
            return 200, {"indexed_count": 42}

        monkeypatch.setattr(raggae_client, "get_json", _fake_get)
        # Loopback peer ("127.0.0.1" or trusted proxy forwarding tailnet IP) succeeds
        r_ok = client.get("/api/promking/ai/status", headers={"X-Real-IP": "100.71.101.21"})
        assert r_ok.status_code == 200
        assert r_ok.json()["indexed_videos"] == 42


def test_compute_rrf_merges_and_prefers_overlap():
    merged = compute_rrf(
        lexical_ids=[10, 20, 30],
        semantic_hits=[
            {"video_id": 20, "similarity": 0.91},
            {"video_id": 40, "similarity": 0.89},
            {"video_id": 10, "similarity": 0.72},
        ],
    )
    # 20 and 10 appear in both -> top 2
    assert {m[0] for m in merged[:2]} == {10, 20}
    by_id = {m[0]: m for m in merged}
    assert by_id[20][3] == "hybrid"
    assert by_id[30][3] == "keyword"
    assert by_id[40][3] == "semantic"


def test_taste_decay_and_diversity_cap():
    assert decay_weight(3.0, 0.0) == pytest.approx(3.0)
    assert decay_weight(3.0, 30.0) == pytest.approx(1.5)
    assert decay_weight(3.0, 365.0, floor=0.45) == pytest.approx(0.45)

    items = [
        {"id": 1, "studios": [{"slug": "st-a"}], "pornstars": []},
        {"id": 2, "studios": [{"slug": "st-a"}], "pornstars": []},
        {"id": 3, "studios": [{"slug": "st-a"}], "pornstars": []},
        {"id": 4, "studios": [{"slug": "st-b"}], "pornstars": []},
    ]
    capped = apply_diversity_cap(items, max_per_entity=2, window=10)
    assert [i["id"] for i in capped] == [1, 2, 4, 3]
