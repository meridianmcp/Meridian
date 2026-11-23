"""Redis read-through cache for tenant workspace settings.

Settings are read on most tool calls and written rarely. A tenant read is served
from Redis for up to _WORKSPACE_SETTINGS_CACHE_TTL_S seconds. update_workspace_settings
and set_manual_issue_screening_enabled drop the key right after their write, so a
writer's own read-back is never stale. These tests pin that contract.
"""

import asyncio

from meridian import db as db_module
from meridian import redis_bridge
from meridian.db import workspace


class _FakeRedis:
    """In-memory stand-in for the subset of the redis client the cache uses."""

    def __init__(self):
        self.store = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        self.store[key] = value

    async def delete(self, key):
        self.store.pop(key, None)


def _count_authority(monkeypatch):
    calls = {"n": 0}
    real = workspace._get_workspace_settings_uncached

    async def _counting(db, tenant_id=None):
        calls["n"] += 1
        return await real(db, tenant_id)

    monkeypatch.setattr(workspace, "_get_workspace_settings_uncached", _counting)
    return calls


def _use_fake_redis(monkeypatch, fake):
    async def _client():
        return fake

    monkeypatch.setattr(redis_bridge, "get_redis_client", _client)


def test_second_tenant_read_is_served_from_cache(monkeypatch):
    redis_bridge.reset_redis_client_cache()
    fake = _FakeRedis()
    _use_fake_redis(monkeypatch, fake)
    calls = _count_authority(monkeypatch)

    async def _run():
        db = await db_module.init_db(":memory:")
        try:
            first = await workspace.get_workspace_settings(db, tenant_id="t-cache")
            second = await workspace.get_workspace_settings(db, tenant_id="t-cache")
            assert calls["n"] == 1, "the second read should not reach the database"
            assert second["display_name"] == first["display_name"]
        finally:
            await db.close()

    asyncio.run(_run())
    redis_bridge.reset_redis_client_cache()


def test_update_invalidates_cached_settings(monkeypatch):
    redis_bridge.reset_redis_client_cache()
    fake = _FakeRedis()
    _use_fake_redis(monkeypatch, fake)
    calls = _count_authority(monkeypatch)

    async def _run():
        db = await db_module.init_db(":memory:")
        try:
            await workspace.get_workspace_settings(db, tenant_id="t-inv")
            assert calls["n"] == 1
            updated = await workspace.update_workspace_settings(
                db, display_name="Renamed Workspace", tenant_id="t-inv"
            )
            # The write's own read-back sees the new value (not the cached copy).
            assert updated["display_name"] == "Renamed Workspace"
            # And the next read is fresh too.
            again = await workspace.get_workspace_settings(db, tenant_id="t-inv")
            assert again["display_name"] == "Renamed Workspace"
        finally:
            await db.close()

    asyncio.run(_run())
    redis_bridge.reset_redis_client_cache()


def test_redis_unavailable_reads_database_every_time(monkeypatch):
    redis_bridge.reset_redis_client_cache()

    async def _no_client():
        return None

    monkeypatch.setattr(redis_bridge, "get_redis_client", _no_client)
    calls = _count_authority(monkeypatch)

    async def _run():
        db = await db_module.init_db(":memory:")
        try:
            await workspace.get_workspace_settings(db, tenant_id="t-down")
            await workspace.get_workspace_settings(db, tenant_id="t-down")
            assert calls["n"] == 2, "with Redis down every read must reach the database"
        finally:
            await db.close()

    asyncio.run(_run())
    redis_bridge.reset_redis_client_cache()


def test_read_without_tenant_is_never_cached(monkeypatch):
    redis_bridge.reset_redis_client_cache()
    fake = _FakeRedis()
    _use_fake_redis(monkeypatch, fake)
    calls = _count_authority(monkeypatch)

    async def _run():
        db = await db_module.init_db(":memory:")
        try:
            await workspace.get_workspace_settings(db, tenant_id=None)
            await workspace.get_workspace_settings(db, tenant_id=None)
            assert calls["n"] == 2
            assert fake.store == {}, "a read with no tenant must not touch Redis"
        finally:
            await db.close()

    asyncio.run(_run())
    redis_bridge.reset_redis_client_cache()
