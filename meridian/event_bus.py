"""Cross-machine project event bus over Redis pub/sub (decision b, 2026-11-23).

Production runs on several Fly machines with sticky sessions. A project event
written on one machine fans out only to the WebSocket queues in that process, so
a dashboard pinned to another machine never hears it. This module closes that gap:

  * publish_remote() sends each project event to a Redis channel, tagged with
    this machine's id.
  * run_subscriber() pattern-subscribes to every project channel and hands each
    remote event to the local delivery function. Events tagged with this
    machine's own id are skipped, because this process already delivered them.

Fail open: with no Redis configured, or Redis down, nothing here raises, and
events still reach local sockets exactly as before. Account-stream announcements
are not bridged, because they are keyed by a database object that another
machine cannot reference.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from typing import Any, Callable

logger = logging.getLogger("meridian.event_bus")

# Fly sets FLY_MACHINE_ID per machine. Elsewhere a random id keeps two local
# processes from skipping each other's events.
MACHINE_ID: str = os.environ.get("FLY_MACHINE_ID") or uuid.uuid4().hex[:12]

CHANNEL_PREFIX = "meridian:events:"
_SUBSCRIBE_PATTERN = CHANNEL_PREFIX + "*"
_RECONNECT_MAX_S = 60.0
_NO_CLIENT_RETRY_S = 60.0
# A quiet subscription is pinged once per interval. A dead connection shows up as
# a failed ping, which starts the reconnect path.
_HEALTH_INTERVAL_S = 60.0
# A stalled Redis must never hold a publish task for long.
PUBLISH_TIMEOUT_S = 2.0
# A stalled Redis must not grow memory without bound: past this many pending
# publishes the newest events are dropped, with one warning.
MAX_INFLIGHT_PUBLISHES = 1000

_inflight_publishes: set[asyncio.Task] = set()
# True while publishes are failing. Used to log one warning per outage instead of
# one per event, because the server's database log handler persists warnings.
_publish_failing = False


def channel_for(project_id: str) -> str:
    return f"{CHANNEL_PREFIX}{project_id}"


def encode(project_id: str, event: dict[str, Any]) -> str:
    """Wire format: the origin machine, the project, and the event exactly as the
    local queues receive it."""
    return json.dumps(
        {"origin": MACHINE_ID, "project_id": project_id, "event": event},
        default=str,
    )


def decode(raw: Any) -> dict[str, Any] | None:
    """Parse one message. Returns None for anything that is not a well-formed
    bus envelope, so a bad message can never break the subscriber loop."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    if not isinstance(raw, str):
        return None
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    origin, project_id, event = data.get("origin"), data.get("project_id"), data.get("event")
    if not isinstance(origin, str) or not isinstance(project_id, str) or not isinstance(event, dict):
        return None
    return {"origin": origin, "project_id": project_id, "event": event}


def _bus_configured() -> bool:
    return bool(os.environ.get("MERIDIAN_REDIS_URL"))


def publish_remote(project_id: str, event: dict[str, Any]) -> None:
    """Schedule a PUBLISH of one project event. Safe to call from sync code on the
    event loop. Never raises. Does nothing when Redis is not configured, and does
    nothing when there is no running loop, because then Redis cannot be reached."""
    if not _bus_configured():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    if len(_inflight_publishes) >= MAX_INFLIGHT_PUBLISHES:
        _note_publish_failure(f"{MAX_INFLIGHT_PUBLISHES} publishes already pending")
        return
    task = loop.create_task(_publish(project_id, event))
    _inflight_publishes.add(task)
    task.add_done_callback(_inflight_publishes.discard)


def _note_publish_failure(reason: str) -> None:
    global _publish_failing
    if not _publish_failing:
        _publish_failing = True
        logger.warning(
            "event_bus: cross-machine publish failing (%s); local delivery continues. "
            "Further failures are suppressed until a publish succeeds.",
            reason,
        )


def _note_publish_ok() -> None:
    global _publish_failing
    if _publish_failing:
        _publish_failing = False
        logger.info("event_bus: cross-machine publish recovered")


async def _publish(project_id: str, event: dict[str, Any]) -> None:
    try:
        from . import redis_bridge as _redis_bridge  # noqa: PLC0415

        client = await _redis_bridge.get_redis_client()
        if client is None:
            return
        await asyncio.wait_for(
            client.publish(channel_for(project_id), encode(project_id, event)),
            timeout=PUBLISH_TIMEOUT_S,
        )
        _note_publish_ok()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — a bus failure must never reach the caller
        _note_publish_failure(type(exc).__name__)


def cancel_inflight() -> None:
    """Shutdown helper: cancel every pending publish so none outlives the loop."""
    for task in list(_inflight_publishes):
        task.cancel()


async def run_subscriber(deliver: Callable[[str, dict[str, Any]], None]) -> None:
    """Long-lived task. Delivers every remote project event to ``deliver``, which
    must put the event into the local queues without publishing it again.
    Reconnects with exponential backoff. Cancel it to stop."""
    backoff = 1.0
    while True:
        pubsub = None
        try:
            from . import redis_bridge as _redis_bridge  # noqa: PLC0415

            client = await _redis_bridge.get_redis_client()
            if client is None:
                await asyncio.sleep(_NO_CLIENT_RETRY_S)
                continue
            pubsub = client.pubsub()
            await pubsub.psubscribe(_SUBSCRIBE_PATTERN)
            # The backoff is reset only after the connection proves healthy, by
            # delivering a message or answering a ping. A connection that accepts
            # the subscribe and then drops must keep backing off.
            while True:
                message = await pubsub.get_message(
                    ignore_subscribe_messages=True, timeout=_HEALTH_INTERVAL_S
                )
                if message is None:
                    await pubsub.ping()  # raises when the connection is dead
                    backoff = 1.0
                    continue
                if message.get("type") != "pmessage":
                    continue
                backoff = 1.0
                envelope = decode(message.get("data"))
                if envelope is None or envelope["origin"] == MACHINE_ID:
                    continue
                try:
                    deliver(envelope["project_id"], envelope["event"])
                except Exception:  # noqa: BLE001 — one bad event never stops the stream
                    logger.warning("event_bus: local delivery failed for one event", exc_info=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — Redis dropped or misconfigured; retry
            logger.warning(
                "event_bus: subscriber lost its connection (%s); retrying in %.0fs",
                type(exc).__name__, backoff,
            )
        finally:
            if pubsub is not None:
                try:
                    await pubsub.aclose()
                except Exception:  # noqa: BLE001
                    pass
        await asyncio.sleep(backoff)
        backoff = min(backoff * 2, _RECONNECT_MAX_S)
