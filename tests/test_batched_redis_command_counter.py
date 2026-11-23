"""Batched per-tenant Redis command counter (write-behind).

Each Redis command used to cost one UPDATE on the tenant row plus a commit.
redis_bridge now buffers increments in process and flushes them in one UPDATE
per tenant. These tests pin the contract the budget gate depends on:

  * nothing reaches tenants.redis_commands_used until a flush;
  * budget reads include the unflushed local delta, so the gate stays exact;
  * a failed flush keeps the counts buffered (no loss);
  * increments that arrive while a flush is awaiting are kept, not dropped.
"""

import asyncio

from meridian import db as db_module
from meridian import redis_bridge


def _reset():
    redis_bridge.reset_redis_client_cache()


def _persisted(row):
    return int(row["redis_commands_used"] if isinstance(row, dict) else row[0] or 0)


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
        return _persisted(await cur.fetchone())


def test_increments_are_buffered_until_flush():
    _reset()

    async def _run():
        db = await db_module.init_db(":memory:")
        try:
            await _seed(db, "t-buf", 10)
            for _ in range(5):
                await redis_bridge._increment_redis_commands(db, "t-buf")
            # Nothing written yet: the row still holds the seeded value.
            assert await _row_value(db, "t-buf") == 10
            flushed = await redis_bridge.flush_pending_redis_command_counts(db)
            assert flushed == 5
            assert await _row_value(db, "t-buf") == 15
            # A second flush with nothing buffered is a no-op.
            assert await redis_bridge.flush_pending_redis_command_counts(db) == 0
            assert await _row_value(db, "t-buf") == 15
        finally:
            await db.close()

    asyncio.run(_run())
    _reset()


def test_budget_read_includes_unflushed_delta():
    _reset()

    async def _run():
        db = await db_module.init_db(":memory:")
        try:
            await _seed(db, "t-gate", 100)
            # First read caches the persisted value (100); pending adds on top.
            assert await redis_bridge._get_redis_commands_used(db, "t-gate") == 100
            for _ in range(3):
                await redis_bridge._increment_redis_commands(db, "t-gate")
            assert await redis_bridge._get_redis_commands_used(db, "t-gate") == 103
            # After a flush the next read is fresh: persisted value now includes them.
            await redis_bridge.flush_pending_redis_command_counts(db)
            assert await redis_bridge._get_redis_commands_used(db, "t-gate") == 103
            await redis_bridge._increment_redis_commands(db, "t-gate")
            assert await redis_bridge._get_redis_commands_used(db, "t-gate") == 104
        finally:
            await db.close()

    asyncio.run(_run())
    _reset()


def test_failed_flush_keeps_counts_buffered():
    _reset()

    class _FailingDb:
        async def execute(self, sql, params=None):
            raise RuntimeError("database unavailable")

        async def commit(self):
            return None

    async def _run():
        await redis_bridge._increment_redis_commands(None, "t-fail")
        await redis_bridge._increment_redis_commands(None, "t-fail")
        await redis_bridge._increment_redis_commands(None, "t-fail")
        assert await redis_bridge.flush_pending_redis_command_counts(_FailingDb()) == 0
        # Nothing was lost: the three commands are still buffered for the next flush.
        assert redis_bridge._pending_command_counts.get("t-fail") == 3

    asyncio.run(_run())
    _reset()


def test_increment_during_flush_is_kept():
    _reset()

    class _RacingDb:
        """Simulates a publish that counts a command while the flush awaits."""

        def __init__(self):
            self.written = []

        async def execute(self, sql, params=None):
            self.written.append(params)
            # A concurrent publish counts one more command mid-flush.
            await redis_bridge._increment_redis_commands(None, "t-race")
            return None

        async def commit(self):
            return None

    async def _run():
        await redis_bridge._increment_redis_commands(None, "t-race")
        await redis_bridge._increment_redis_commands(None, "t-race")
        db = _RacingDb()
        flushed = await redis_bridge.flush_pending_redis_command_counts(db)
        assert flushed == 2
        assert db.written == [(2, "t-race")]
        # The increment that raced the flush is still buffered, not dropped.
        assert redis_bridge._pending_command_counts.get("t-race") == 1

    asyncio.run(_run())
    _reset()
