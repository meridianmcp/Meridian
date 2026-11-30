"""Cross-machine project event bus (meridian/event_bus.py).

Each machine publishes project events to Redis and delivers other machines' events
to its own WebSocket queues. These tests pin: the envelope and origin tag, the
echo skip, rejection of malformed messages, fail-open delivery when Redis raises,
one warning per publish outage, the no-Redis no-op, and the subscriber's backoff
when a connection keeps dropping.
"""

import asyncio
import json
import logging

import pytest

from meridian import db as db_module
from meridian import event_bus
from meridian import redis_bridge


class _FakePubSub:
    def __init__(self, messages=(), fail_get=None):
        self._messages = list(messages)
        self._fail_get = fail_get
        self.subscribed = None
        self.closed = False
        self.pings = 0

    async def psubscribe(self, pattern):
        self.subscribed = pattern

    async def get_message(self, ignore_subscribe_messages=False, timeout=None):
        if self._fail_get is not None:
            raise self._fail_get
        if self._messages:
            return self._messages.pop(0)
        await asyncio.sleep(0.005)  # a quiet socket yields, as a real one would
        return None

    async def ping(self, message=None):
        self.pings += 1

    async def aclose(self):
        self.closed = True


class _FakeRedis:
    def __init__(self, pubsub_messages=(), publish_error=None, fail_get=None):
        self.published = []
        self._pubsub_messages = list(pubsub_messages)
        self._publish_error = publish_error
        self._fail_get = fail_get
        self.pubsub_objs = []

    async def publish(self, channel, message):
        if self._publish_error is not None:
            raise self._publish_error
        self.published.append((channel, message))

    def pubsub(self):
        obj = _FakePubSub(self._pubsub_messages, fail_get=self._fail_get)
        self.pubsub_objs.append(obj)
        return obj


@pytest.fixture(autouse=True)
def _reset_bus_state(monkeypatch):
    monkeypatch.setenv("MERIDIAN_REDIS_URL", "redis://test.invalid:6379/0")
    event_bus._publish_failing = False
    event_bus._inflight_publishes.clear()
    yield
    event_bus._publish_failing = False


def _use_client(monkeypatch, client):
    async def _get():
        return client

    monkeypatch.setattr(redis_bridge, "get_redis_client", _get)


def _register_listener(project_id):
    q = asyncio.Queue()
    db_module._TASK_LISTENERS.setdefault(project_id, set()).add(q)
    return q


def _unregister(project_id, q):
    listeners = db_module._TASK_LISTENERS.get(project_id)
    if listeners is not None:
        listeners.discard(q)
        if not listeners:
            db_module._TASK_LISTENERS.pop(project_id, None)


def test_publish_sends_envelope_tagged_with_this_machine(monkeypatch):
    client = _FakeRedis()
    _use_client(monkeypatch, client)
    project = "p-envelope"

    async def _run():
        event = {"type": "sprint_item_updated", "project_id": project, "item": "x"}
        event_bus.publish_remote(project, event)
        await asyncio.gather(*list(event_bus._inflight_publishes))

    asyncio.run(_run())
    assert len(client.published) == 1
    channel, message = client.published[0]
    assert channel == event_bus.channel_for(project)
    envelope = json.loads(message)
    assert envelope["origin"] == event_bus.MACHINE_ID
    assert envelope["project_id"] == project
    assert envelope["event"]["type"] == "sprint_item_updated"


def test_subscriber_delivers_remote_events_and_skips_its_own(monkeypatch):
    project = "p-remote"
    own = json.dumps({"origin": event_bus.MACHINE_ID, "project_id": project,
                      "event": {"type": "own"}})
    remote = json.dumps({"origin": "other-machine", "project_id": project,
                         "event": {"type": "remote", "n": 1}})
    client = _FakeRedis(pubsub_messages=[
        {"type": "pmessage", "data": own},
        {"type": "pmessage", "data": "not json at all"},
        {"type": "pmessage", "data": remote},
    ])
    _use_client(monkeypatch, client)
    delivered = []

    async def _run():
        task = asyncio.create_task(event_bus.run_subscriber(
            lambda pid, ev: delivered.append((pid, ev))))
        for _ in range(400):
            if delivered:
                break
            await asyncio.sleep(0.005)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(_run())
    pubsub = client.pubsub_objs[0]
    assert pubsub.subscribed == event_bus.CHANNEL_PREFIX + "*"
    assert pubsub.closed is True
    assert delivered == [(project, {"type": "remote", "n": 1})]


def test_remote_event_reaches_local_websocket_queue(monkeypatch):
    project = "p-socket"
    remote = json.dumps({"origin": "other-machine", "project_id": project,
                         "event": {"type": "hitl_filed", "project_id": project}})
    client = _FakeRedis(pubsub_messages=[{"type": "pmessage", "data": remote}])
    _use_client(monkeypatch, client)
    q = _register_listener(project)

    async def _run():
        task = asyncio.create_task(event_bus.run_subscriber(db_module._deliver_event_local))
        event = await asyncio.wait_for(q.get(), timeout=2)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return event

    try:
        event = asyncio.run(_run())
    finally:
        _unregister(project, q)
    assert event == {"type": "hitl_filed", "project_id": project}


def test_publish_failure_still_delivers_locally_and_warns_once(monkeypatch, caplog):
    project = "p-failopen"
    client = _FakeRedis(publish_error=RuntimeError("redis down"))
    _use_client(monkeypatch, client)
    q = _register_listener(project)

    async def _run():
        db_module._publish_project_event(project, "goal_updated", {"goal": "g"})
        db_module._publish_project_event(project, "goal_updated", {"goal": "h"})
        await asyncio.gather(*list(event_bus._inflight_publishes), return_exceptions=True)
        return q.get_nowait(), q.get_nowait()

    caplog.set_level(logging.DEBUG, logger="meridian.event_bus")
    try:
        first, second = asyncio.run(_run())
    finally:
        _unregister(project, q)
    assert first == {"type": "goal_updated", "project_id": project, "goal": "g"}
    assert second == {"type": "goal_updated", "project_id": project, "goal": "h"}
    warnings = [r for r in caplog.records
                if r.name == "meridian.event_bus" and r.levelno == logging.WARNING]
    assert len(warnings) == 1, "one warning per outage, not one per event"


def test_no_redis_configured_creates_no_publish_tasks(monkeypatch):
    monkeypatch.delenv("MERIDIAN_REDIS_URL", raising=False)
    project = "p-noredis"
    q = _register_listener(project)

    async def _run():
        db_module._publish_task("task_updated", {"project_id": project, "id": "t1"})
        return len(event_bus._inflight_publishes), q.get_nowait()

    try:
        pending, event = asyncio.run(_run())
    finally:
        _unregister(project, q)
    assert pending == 0
    assert event == {"type": "task_updated", "task": {"project_id": project, "id": "t1"}}


def test_backoff_grows_when_connection_keeps_failing(monkeypatch):
    """A connection that accepts the subscribe and then drops must keep backing off,
    not reset to one second on every reconnect."""
    sleeps = []
    real_sleep = asyncio.sleep

    async def _recording_sleep(delay, *args, **kwargs):
        sleeps.append(delay)
        await real_sleep(0)
        if len(sleeps) >= 4:
            raise asyncio.CancelledError()

    client = _FakeRedis(fail_get=ConnectionError("connection dropped"))
    _use_client(monkeypatch, client)
    monkeypatch.setattr(event_bus.asyncio, "sleep", _recording_sleep)

    async def _run():
        task = asyncio.create_task(event_bus.run_subscriber(lambda p, e: None))
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(_run())
    assert sleeps == [1.0, 2.0, 4.0, 8.0]


def test_publish_failure_logging_is_limited_to_first_failure(monkeypatch):
    """The first failure warns; repeated failures stay silent until a publish succeeds."""
    event_bus._note_publish_failure("first")
    event_bus._note_publish_failure("second")
    assert event_bus._publish_failing is True
    event_bus._note_publish_ok()
    assert event_bus._publish_failing is False


def test_decode_rejects_malformed_envelopes():
    assert event_bus.decode("not json") is None
    assert event_bus.decode(json.dumps(["a", "list"])) is None
    assert event_bus.decode(json.dumps({"origin": "m", "project_id": "p", "event": "str"})) is None
    assert event_bus.decode(json.dumps({"origin": 1, "project_id": "p", "event": {}})) is None
    good = event_bus.decode(json.dumps({"origin": "m", "project_id": "p", "event": {"type": "t"}}))
    assert good == {"origin": "m", "project_id": "p", "event": {"type": "t"}}
    assert event_bus.decode(b'{"origin": "m", "project_id": "p", "event": {}}') is not None
