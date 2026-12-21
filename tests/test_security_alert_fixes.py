"""Regression tests for the code-scanning fixes (path containment, API key hashing, URL checks)."""
import asyncio
import hashlib
import hmac

import pytest

from app.security.safe_paths import UnsafePathError, safe_join


def test_safe_join_keeps_paths_inside_base(tmp_path):
    assert safe_join(tmp_path, "a.webp") == (tmp_path / "a.webp").resolve()
    for bad in ("../escape", "/etc/passwd", ".", "sub/../../x"):
        with pytest.raises(UnsafePathError):
            safe_join(tmp_path, bad)


def test_safe_join_rejects_symlink_escape(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    base = tmp_path / "base"
    base.mkdir()
    (base / "link").symlink_to(outside)
    with pytest.raises(UnsafePathError):
        safe_join(base, "link", "file")


def test_api_key_hash_is_hmac_and_accepts_legacy(monkeypatch):
    import api.auth as auth

    monkeypatch.setattr(auth, "API_KEY_PEPPER", "pepper")
    raw = "vwk_1_secret"
    current = auth._hash_api_key(raw)
    assert current == hmac.new(b"pepper", raw.encode(), hashlib.sha256).hexdigest()
    assert auth._verify_api_key(raw, current)

    legacy = hashlib.sha256(("pepper" + raw).encode()).hexdigest()
    assert auth._verify_api_key(raw, legacy)
    assert not auth._verify_api_key("vwk_1_other", legacy)


def test_contact_email_regex_is_linear_and_strict():
    from app.routers.promking.contact import _EMAIL_RE

    assert _EMAIL_RE.match("a.b@c.d.e")
    assert not _EMAIL_RE.match("a@b")
    assert not _EMAIL_RE.match("a@b..c")
    import time

    started = time.perf_counter()
    _EMAIL_RE.match("!@!." + "!." * 50_000 + "@")
    assert time.perf_counter() - started < 1.0


def test_link_aliases_match_hostnames_only():
    from app.routers.promking.fetcher import _expand_link_aliases

    assert _expand_link_aliases(["https://evil.example/pornxp.com"]) == ["https://evil.example/pornxp.com"]
    assert "https://pxp.cool/v/1" in _expand_link_aliases(["https://pornxp.com/v/1"])


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1/x", "http://localhost/x", "http://10.0.0.1/x", "http://169.254.169.254/latest", "ftp://example.com/x"],
)
def test_face_image_url_rejects_private_targets(url):
    from app.routers.promking.ai.faces import _is_safe_public_url

    assert asyncio.run(_is_safe_public_url(url)) is False
