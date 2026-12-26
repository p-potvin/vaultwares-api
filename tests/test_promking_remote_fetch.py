"""PROMKING_FETCH_HOST: the fetch command runs on another machine over SSH."""
import asyncio
import json
import shlex
import shutil
import subprocess

import pytest

from app.routers.promking import fetcher
from app.routers.promking.fetcher import RunState, _remote_fetch_command, _run_subprocess_for_page


class _Stream:
    def __init__(self, lines):
        self._lines = [line.encode() + b"\n" for line in lines]

    async def readline(self):
        return self._lines.pop(0) if self._lines else b""


class _Proc:
    returncode = 0

    def __init__(self, lines):
        self.stdout, self.stderr = _Stream(lines), _Stream([])

    async def wait(self):
        return 0


def _record(monkeypatch, lines=()):
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append((args, kwargs))
        return _Proc(list(lines))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    return calls


@pytest.mark.anyio
async def test_the_far_side_gets_the_arguments_whole(monkeypatch, tmp_path):
    monkeypatch.setenv("PROMKING_FETCH_HOST", "fetch@far.internal")
    monkeypatch.setenv("PROMKING_SHARED_TUBE_PATH", str(tmp_path))  # no checkout needed here
    calls = _record(monkeypatch, [json.dumps({"event": "videos", "videos": [{"title": "One"}]})])
    state = RunState(
        run_id="r", site="fxv", source="alpha", pages=1,
        term_type="studio", term_name="It's a \"Name\"; $(touch x)", term_slug="its-a-name",
    )
    videos, _ = await _run_subprocess_for_page(state, 3)

    assert videos == [{"title": "One"}]
    command = calls[0][0]
    assert command[0] == "ssh" and command[-2] == "fetch@far.internal"
    assert shlex.split(command[-1]) == [
        "--site=fxv", "--source=alpha", "--pages=1", "--startPage=3", "--cacheMedia=true",
        "--termType=studio", "--termName=It's a \"Name\"; $(touch x)", "--termSlug=its-a-name",
    ]


@pytest.mark.anyio
async def test_without_a_host_the_checkout_here_is_used(monkeypatch, tmp_path):
    monkeypatch.delenv("PROMKING_FETCH_HOST", raising=False)
    monkeypatch.setenv("PROMKING_SHARED_TUBE_PATH", str(tmp_path))
    monkeypatch.setattr(fetcher.platform, "system", lambda: "Linux")
    calls = _record(monkeypatch)
    state = RunState(run_id="r", site="fxv", source="alpha", pages=1)
    with pytest.raises(FileNotFoundError):
        await _run_subprocess_for_page(state, 1)

    cli = tmp_path / "shared" / "src" / "fetcher" / "cli.ts"
    cli.parent.mkdir(parents=True)
    cli.touch()
    await _run_subprocess_for_page(state, 1)
    command, kwargs = calls[0]
    assert command[1:6] == ("--filter", "@promking/shared-tube", "fetcher:run", "--", "--site=fxv")
    assert kwargs["cwd"] == str(tmp_path)


@pytest.mark.skipif(not shutil.which("ssh"), reason="needs ssh")
def test_the_real_ssh_accepts_the_command():
    command = _remote_fetch_command("fetch@far.internal", ["--site=fxv", "--source=alpha"])
    # -G only prints the settings it would use: no connection.
    done = subprocess.run([command[0], "-G", *command[1:]], capture_output=True, text=True, timeout=20)
    assert done.returncode == 0, done.stderr
    assert "hostname far.internal" in done.stdout


def test_an_option_is_not_a_host():
    with pytest.raises(ValueError):
        _remote_fetch_command("-oProxyCommand=x", [])
