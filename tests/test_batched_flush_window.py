"""Windowed flush for the Redis command counter.

The keepalive tick runs every 60 s. maybe_flush_pending_redis_command_counts must
write to the database only when a window has elapsed or enough commands are
buffered, so an idle process never wakes the database for this counter.
"""

import asyncio

from meridian import db as db_module
from meridian import redis_bridge


class _ExplodingDb:
    """Any database call from the flush path fails the test."""

    async def execute(self, sql, params=None):
        raise AssertionError("maybe_flush touched the database with nothing due")

    async def commit(self):
        raise AssertionError("maybe_flush committed with nothing due")


def _reset():
    redis_bridge.reset_redis_client_cache()


async def _seed(db, tenant_id, used):
    await db.execute(
        "INSERT INTO tenants (id, email, plan, redis_commands_used, notification_prefs) "
        "VALUES (?, ?, ?, ?, ?)",
        (tenant_id, f"{tenant_id}@test.com", "standard", used, "{}"),
    )
    await db.commit()


async def _row_value(db, tenant_id):
    async with db.execute(
        "SELECT redis_commands_used FROM tenants WHERE id = ?", (tenant_id,)
    ) as cur:
        row = await cur.fetchone()
    return int(row["redis_commands_used"] if isinstance(row, dict) else row[0] or 0)


def test_nothing_buffered_means_no_database_work():
    _reset()

    async def _run():
        assert await redis_bridge.maybe_flush_pending_redis_command_counts(_ExplodingDb()) == 0

    asyncio.run(_run())
    _reset()


def test_below_threshold_inside_window_does_not_write(monkeypatch):
    _reset()
    monkeypatch.setattr(redis_bridge, "REDIS_COUNT_FLUSH_WINDOW_S", 10**9)
    monkeypatch.setattr(redis_bridge, "REDIS_COUNT_FLUSH_THRESHOLD", 3)

    async def _run():
        db = await db_module.init_db(":memory:")
        try:
            await _seed(db, "t-quiet", 10)
            await redis_bridge._increment_redis_commands(db, "t-quiet")
            await redis_bridge._increment_redis_commands(db, "t-quiet")
            assert await redis_bridge.maybe_flush_pending_redis_command_counts(db) == 0
            assert await _row_value(db, "t-quiet") == 10
            assert redis_bridge._pending_command_counts.get("t-quiet") == 2
        finally:
            await db.close()

    asyncio.run(_run())
    _reset()


def test_threshold_flushes_inside_window(monkeypatch):
    _reset()
    monkeypatch.setattr(redis_bridge, "REDIS_COUNT_FLUSH_WINDOW_S", 10**9)
    monkeypatch.setattr(redis_bridge, "REDIS_COUNT_FLUSH_THRESHOLD", 3)

    async def _run():
        db = await db_module.init_db(":memory:")
        try:
            await _seed(db, "t-hot", 10)
            for _ in range(3):
                await redis_bridge._increment_redis_commands(db, "t-hot")
            assert await redis_bridge.maybe_flush_pending_redis_command_counts(db) == 3
            assert await _row_value(db, "t-hot") == 13
        finally:
            await db.close()

    asyncio.run(_run())
    _reset()


def test_elapsed_window_flushes_below_threshold(monkeypatch):
    _reset()
    monkeypatch.setattr(redis_bridge, "REDIS_COUNT_FLUSH_WINDOW_S", 0)
    monkeypatch.setattr(redis_bridge, "REDIS_COUNT_FLUSH_THRESHOLD", 10**9)

    async def _run():
        db = await db_module.init_db(":memory:")
        try:
            await _seed(db, "t-window", 0)
            await redis_bridge._increment_redis_commands(db, "t-window")
            assert await redis_bridge.maybe_flush_pending_redis_command_counts(db) == 1
            assert await _row_value(db, "t-window") == 1
        finally:
            await db.close()

    asyncio.run(_run())
    _reset()
