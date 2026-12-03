import asyncio
from datetime import datetime
from unittest.mock import MagicMock

from fastapi import BackgroundTasks


class _FakeProjectAlias:
    def __init__(
        self,
        canonical,
        repoId=None,
        owner=None,
        isPrivate=False,
        aliases=None,
        previousRemote=None,
        newRemote=None,
        isDeleted=False,
        isFork=False,
        deletedAt=None,
        renamedAt=None,
    ):
        self.canonical = canonical
        self.repoId = repoId
        self.owner = owner
        self.isPrivate = isPrivate
        self.aliases = aliases if aliases is not None else []
        self.previousRemote = previousRemote
        self.newRemote = newRemote
        self.isDeleted = isDeleted
        self.isFork = isFork
        self.deletedAt = deletedAt
        self.renamedAt = renamedAt
        self.saved_count = 0

    async def save(self):
        self.saved_count += 1


class _FakeResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


def _make_repo(node_id, full_name, private=True, archived=False, fork=False):
    owner, name = full_name.split("/", 1)
    return {
        "node_id": node_id,
        "full_name": full_name,
        "name": name,
        "owner": {"login": owner},
        "private": private,
        "archived": archived,
        "fork": fork,
    }


def _patch_project_alias(monkeypatch, store):
    from api import routes_projects

    class _Manager:
        @staticmethod
        async def all():
            return list(store)

        @staticmethod
        async def get_or_none(canonical):
            for item in store:
                if item.canonical == canonical:
                    return item
            return None

        @staticmethod
        async def create(**kwargs):
            obj = _FakeProjectAlias(**kwargs)
            store.append(obj)
            return obj

    monkeypatch.setattr(routes_projects, "ProjectAlias", _Manager)
    monkeypatch.setattr(routes_projects, "sync_commits_task", MagicMock())
    return routes_projects


def test_sync_github_uses_authenticated_user_repos_and_restores_private_repo(monkeypatch):
    monkeypatch.setenv("GITHUB_PAT", "test-token")
    raggae = _FakeProjectAlias(
        canonical="p-potvin/vault-raggae",
        repoId="R_raggae",
        owner="p-potvin",
        isPrivate=False,
        newRemote="p-potvin/vault-raggae",
        isDeleted=True,
        deletedAt=datetime(2026, 11, 1),
    )
    unlinked_kfc = _FakeProjectAlias(
        canonical="ColONEL-KFC",
        repoId=None,
    )
    store = [raggae, unlinked_kfc]
    routes_projects = _patch_project_alias(monkeypatch, store)

    requested_urls = []

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, headers=None):
            requested_urls.append(url)
            if not url.endswith("&page=1"):
                return _FakeResponse(200, [])
            if "/user/repos?affiliation=owner&visibility=all" in url:
                return _FakeResponse(
                    200,
                    [
                        _make_repo("R_raggae", "p-potvin/vault-raggae", private=True, archived=False),
                        _make_repo("R_kfc", "p-potvin/ColONEL-KFC", private=True, archived=False),
                    ],
                )
            if "/orgs/Prom-King/repos?type=all" in url:
                return _FakeResponse(
                    200,
                    [_make_repo("R_shared", "Prom-King/shared-tube", private=True, archived=False)],
                )
            if "/orgs/VaultWares/repos?type=all" in url:
                return _FakeResponse(200, [])
            return _FakeResponse(404, {})

    monkeypatch.setattr(routes_projects.httpx, "AsyncClient", lambda **kwargs: _FakeClient())

    bg = BackgroundTasks()
    res = asyncio.run(routes_projects.sync_github_projects(bg))

    assert any("/user/repos?affiliation=owner&visibility=all&per_page=100" in u for u in requested_urls)
    assert any("/orgs/Prom-King/repos?type=all&per_page=100" in u for u in requested_urls)
    assert any("/orgs/VaultWares/repos?type=all&per_page=100" in u for u in requested_urls)

    assert res["status"] == "success"
    assert res["total_fetched"] == 3
    assert raggae.isDeleted is False
    assert raggae.isPrivate is True
    assert raggae.deletedAt is None
    assert unlinked_kfc.repoId == "R_kfc"
    assert unlinked_kfc.newRemote == "p-potvin/ColONEL-KFC"
    assert unlinked_kfc.isPrivate is True
    assert any(p.canonical == "shared-tube" and p.repoId == "R_shared" for p in store)


def test_sync_github_skips_deleted_sweep_when_target_fails(monkeypatch):
    monkeypatch.setenv("GITHUB_PAT", "test-token")
    active_repo = _FakeProjectAlias(
        canonical="vault-explorer",
        repoId="R_exp",
        owner="p-potvin",
        isPrivate=False,
        newRemote="p-potvin/vault-explorer",
        isDeleted=False,
    )
    store = [active_repo]
    routes_projects = _patch_project_alias(monkeypatch, store)

    class _FailingClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def get(self, url, headers=None):
            if "/user/repos" in url:
                return _FakeResponse(500, {"message": "upstream error"})
            return _FakeResponse(200, [])

    monkeypatch.setattr(routes_projects.httpx, "AsyncClient", lambda **kwargs: _FailingClient())

    bg = BackgroundTasks()
    res = asyncio.run(routes_projects.sync_github_projects(bg))

    assert res["status"] == "success"
    assert active_repo.isDeleted is False
    assert active_repo.saved_count == 0
