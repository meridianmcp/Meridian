"""Live check of the cross-machine event bus against a real Redis server.

Skipped unless MERIDIAN_TEST_REDIS_URL is set, so the normal suite needs no Redis.
Point it at a throwaway local Redis, never at production:

    MERIDIAN_TEST_REDIS_URL=redis://localhost:6379/15 pixi run pytest tests/test_event_bus_live.py -q

The test plays two machines in one process. A raw client stands in for another
machine: it publishes an envelope whose origin is not this machine. The bus must
deliver that event. An event this process publishes itself must not come back.
"""

import asyncio
import json
import os

import pytest

from meridian import db as db_module
from meridian import event_bus
from meridian import redis_bridge

LIVE_URL = os.environ.get("MERIDIAN_TEST_REDIS_URL")

pytestmark = pytest.mark.skipif(not LIVE_URL, reason="needs MERIDIAN_TEST_REDIS_URL (a throwaway Redis)")


def test_remote_event_arrives_and_own_event_does_not_echo(monkeypatch):
    import redis.asyncio as redis_async  # noqa: PLC0415

    monkeypatch.setenv("MERIDIAN_REDIS_URL", LIVE_URL)
    redis_bridge.reset_redis_client_cache()
    project = "live-test-project"
    delivered: list[dict] = []

    def _deliver(pid, event):
        if pid == project:
            delivered.append(event)

    async def _run():
        subscriber = asyncio.create_task(event_bus.run_subscriber(_deliver))
        raw = redis_async.from_url(LIVE_URL, decode_responses=True)
        try:
            await asyncio.sleep(1.0)  # let the subscription establish
            remote = {"origin": "another-machine", "project_id": project,
                      "event": {"type": "remote_probe", "project_id": project}}
            await raw.publish(event_bus.channel_for(project), json.dumps(remote))

            # This process publishes its own event. It must not come back.
            own_event = {"type": "own_probe", "project_id": project}
            event_bus.publish_remote(project, own_event)

            for _ in range(100):
                if any(e.get("type") == "remote_probe" for e in delivered):
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(0.5)  # give an own-echo time to arrive if it were going to
        finally:
            subscriber.cancel()
            try:
                await subscriber
            except asyncio.CancelledError:
                pass
            await asyncio.gather(*list(event_bus._inflight_publishes), return_exceptions=True)
            await raw.aclose()
            redis_bridge.reset_redis_client_cache()

    asyncio.run(_run())
    types = [e.get("type") for e in delivered]
    assert "remote_probe" in types, f"remote event never arrived; got {types}"
    assert "own_probe" not in types, "this machine's own event echoed back"
