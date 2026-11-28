"""The Repositories page caches the GitHub "repos shared with the App" listing."""
import pytest

import app.repos as repos


@pytest.fixture
def listing(monkeypatch):
    calls = {"n": 0, "result": ["me/a", "me/b"]}

    async def fake(token):
        calls["n"] += 1
        return calls["result"]

    monkeypatch.setattr(repos, "_list_accessible_repos", fake)
    return calls


@pytest.mark.anyio
async def test_cache_hit_within_ttl(listing):
    assert await repos._cached_accessible_repos(1, "t") == ["me/a", "me/b"]
    assert await repos._cached_accessible_repos(1, "t") == ["me/a", "me/b"]
    assert listing["n"] == 1


@pytest.mark.anyio
async def test_cache_is_per_user(listing):
    await repos._cached_accessible_repos(1, "t")
    await repos._cached_accessible_repos(2, "t")
    assert listing["n"] == 2


@pytest.mark.anyio
async def test_refresh_bypasses_cache(listing):
    await repos._cached_accessible_repos(1, "t")
    listing["result"] = ["me/a", "me/b", "me/c"]
    assert await repos._cached_accessible_repos(1, "t", refresh=True) == ["me/a", "me/b", "me/c"]


@pytest.mark.anyio
async def test_expired_entry_is_refetched(listing, monkeypatch):
    await repos._cached_accessible_repos(1, "t")
    monkeypatch.setattr(repos, "ACCESSIBLE_CACHE_SECONDS", -1)
    repos._accessible_cache.clear()
    await repos._cached_accessible_repos(1, "t")
    await repos._cached_accessible_repos(1, "t")
    assert listing["n"] == 3


@pytest.mark.anyio
async def test_failures_are_not_cached(listing):
    listing["result"] = None
    assert await repos._cached_accessible_repos(1, "t") is None
    listing["result"] = ["me/a"]
    assert await repos._cached_accessible_repos(1, "t") == ["me/a"]
    assert listing["n"] == 2


@pytest.fixture
def anyio_backend():
    return "asyncio"
