"""v2.0 hosted-tier tests: tenant tables, token, webhook sig, landing, MCP auth, docker-compose."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import time
from pathlib import Path

import aiosqlite
import pytest


def _run(coro):
    """Run a coroutine in a fresh event loop (pytest-safe)."""
    return asyncio.run(coro)


def _make_test_db():
    """Coroutine that returns an in-memory DB with full schema applied."""
    from meridian.db import CREATE_TABLES

    async def _inner():
        db = await aiosqlite.connect(":memory:")
        db.row_factory = aiosqlite.Row
        await db.executescript(CREATE_TABLES)
        await db.commit()
        return db

    return _inner


def _make_hosted_client(monkeypatch, tmp_path):
    """Hosted-mode TestClient backed by an in-memory auth DB."""
    monkeypatch.setenv("MERIDIAN_HOSTED", "true")
    monkeypatch.setenv("MERIDIAN_DB", ":memory:")
    monkeypatch.setenv("MERIDIAN_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("MERIDIAN_DB_URL", "")
    monkeypatch.setenv("MERIDIAN_DEMO_DB_URL", "")
    monkeypatch.setenv("MERIDIAN_SKIP_DEMO", "1")
    monkeypatch.setenv("MERIDIAN_GOAL_MD", str(tmp_path / "GOAL.md"))

    import importlib
    from fastapi.testclient import TestClient
    import meridian.server as server_module

    server_module = importlib.reload(server_module)
    return TestClient(server_module.app)


# ---------------------------------------------------------------------------
# Tenant tables
# ---------------------------------------------------------------------------

def test_tenant_tables_exist_in_schema():
    """CREATE_TABLES must define tenants, user_sessions, token tables."""
    from meridian.db import CREATE_TABLES

    for table in ("tenants", "user_sessions", "api_tokens", "oauth_tokens"):
        assert table in CREATE_TABLES, f"CREATE_TABLES missing {table!r}"


def test_upsert_tenant_creates_row():
    """upsert_tenant creates a tenant row and assigns an id."""
    from meridian import db as db_module

    async def _run_inner():
        db = await _make_test_db()()
        t = await db_module.upsert_tenant(db, "alice@example.com")
        await db.close()
        return t

    t = _run(_run_inner())
    assert t["email"] == "alice@example.com"
    assert t["id"] is not None
    assert t["plan"] == "free"
    # c3e91df4 — trial clock starts at first project creation, not signup
    assert t["trial_started_at"] is None
    assert t["inactivity_expires_at"] is None


def test_upsert_tenant_idempotent():
    """Calling upsert_tenant twice with same email returns same id."""
    from meridian import db as db_module

    async def _run_inner():
        db = await _make_test_db()()
        t1 = await db_module.upsert_tenant(db, "alice@example.com")
        t2 = await db_module.upsert_tenant(db, "alice@example.com")
        await db.close()
        return t1, t2

    t1, t2 = _run(_run_inner())
    assert t1["id"] == t2["id"]


def test_upsert_tenant_updates_google_sub():
    """upsert_tenant patches google_sub when provided on second call."""
    from meridian import db as db_module

    async def _run_inner():
        db = await _make_test_db()()
        await db_module.upsert_tenant(db, "bob@example.com")
        t = await db_module.upsert_tenant(db, "bob@example.com", google_sub="sub_xyz")
        await db.close()
        return t

    t = _run(_run_inner())
    assert t["google_sub"] == "sub_xyz"


# ---------------------------------------------------------------------------
# API token round-trip
# ---------------------------------------------------------------------------

def test_api_token_create_and_lookup():
    """create_api_token stores hash; get_tenant_from_token_hash finds tenant."""
    from meridian import db as db_module

    async def _run_inner():
        db = await _make_test_db()()
        tenant = await db_module.upsert_tenant(db, "carol@example.com")
        raw_token, _row = await db_module.create_api_token(db, tenant["id"], label="test")
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        found = await db_module.get_tenant_from_token_hash(db, token_hash)
        bad = await db_module.get_tenant_from_token_hash(db, "badhash000")
        await db.close()
        return raw_token, found, bad

    raw_token, found, bad = _run(_run_inner())
    assert raw_token.startswith("sk_meridian_")
    assert found is not None
    assert found["email"] == "carol@example.com"
    assert bad is None


def test_bearer_auth_endpoint_returns_401_without_token(client):
    """POST /auth/tokens returns 401 when no auth provided."""
    r = client.post("/auth/tokens", json={})
    assert r.status_code == 401


def test_bearer_auth_me_returns_401_without_token(client):
    """GET /auth/me returns 401 when unauthenticated."""
    r = client.get("/auth/me")
    assert r.status_code == 401


def test_bearer_auth_tokens_list_and_revoke_with_valid_token(monkeypatch, tmp_path):
    """GET/DELETE /auth/tokens lists masked keys and revokes only the target key."""
    from meridian import db as db_module

    async def _setup(db):
        tenant = await db_module.upsert_tenant(db, "tokens-list@example.com")
        raw_a, row_a = await db_module.create_api_token(db, tenant["id"], label="first")
        raw_b, row_b = await db_module.create_api_token(db, tenant["id"], label="second")
        return raw_a, raw_b, row_a, row_b

    with _make_hosted_client(monkeypatch, tmp_path) as client:
        _raw_a, raw_token, row_a, row_b = _run(_setup(client.app.state.db))

        listed = client.get(
            "/auth/tokens",
            headers={"Authorization": f"Bearer {raw_token}"},
        )
        assert listed.status_code == 200
        body = listed.json()
        assert {item["id"] for item in body} == {row_a["id"], row_b["id"]}
        assert {item["label"] for item in body} == {"first", "second"}
        assert all(item["masked_token"].startswith("sk_meridian_") for item in body)
        assert all("token_hash" not in item for item in body)

        deleted = client.delete(
            f"/auth/tokens/{row_a['id']}",
            headers={"Authorization": f"Bearer {raw_token}"},
        )
        assert deleted.status_code == 204

        listed_again = client.get(
            "/auth/tokens",
            headers={"Authorization": f"Bearer {raw_token}"},
        )
        assert listed_again.status_code == 200
        remaining_ids = [item["id"] for item in listed_again.json()]
        assert remaining_ids == [row_b["id"]]

        missing = client.delete(
            f"/auth/tokens/{row_a['id']}",
            headers={"Authorization": f"Bearer {raw_token}"},
        )
        assert missing.status_code == 404


def test_me_returns_tenant_id_for_authenticated_user(monkeypatch, tmp_path):
    """GET /me exposes tenant_id so `meridian --tunnel` can build its URLs."""
    from meridian import db as db_module

    async def _setup(db):
        tenant = await db_module.upsert_tenant(db, "tunnel-me@example.com")
        raw, _row = await db_module.create_api_token(db, tenant["id"], label="t")
        return tenant["id"], raw

    with _make_hosted_client(monkeypatch, tmp_path) as client:
        tenant_id, raw_token = _run(_setup(client.app.state.db))
        r = client.get("/me", headers={"Authorization": f"Bearer {raw_token}"})
        assert r.status_code == 200
        assert r.json()["tenant_id"] == tenant_id


def test_tunnel_plugins_get_returns_resolved_defaults(monkeypatch, tmp_path):
    """GET /tunnel/plugins returns the three resolved slots for a fresh tenant."""
    from meridian import db as db_module

    async def _setup(db):
        tenant = await db_module.upsert_tenant(db, "tp-get@example.com")
        raw, _row = await db_module.create_api_token(db, tenant["id"], label="t")
        return raw

    from meridian import tunnel_plugins as tp

    with _make_hosted_client(monkeypatch, tmp_path) as client:
        raw_token = _run(_setup(client.app.state.db))
        r = client.get("/tunnel/plugins", headers={"Authorization": f"Bearer {raw_token}"})
        assert r.status_code == 200
        body = r.json()
        # Invariant: the endpoint surfaces exactly the registry's built-in plugins,
        # in registry order — derived from tunnel_plugins.builtin_names() so a new
        # slot (docx swap, zotero add, …) never needs this literal re-patched. This
        # is the end-to-end half (full FastAPI stack + JSON round-trip) of the pure
        # registry-order test in tests/test_tunnel_plugins.py.
        assert [p["name"] for p in body["plugins"]] == list(tp.builtin_names())
        assert body["config"] == {}
        # Invariant: `active` has one key per built-in slot (tp.SLOTS) plus the 4
        # pre-allocated custom slots (tp.CUSTOM_SLOT_PORTS, 8fb69d54), all False for
        # a fresh tenant with no live tunnel. Keys derive from the registry, not a
        # frozen literal; the all-False value is the real assertion.
        expected_active_slots = set(tp.SLOTS) | set(tp.CUSTOM_SLOT_PORTS)
        assert set(body["active"]) == expected_active_slots
        assert all(v is False for v in body["active"].values())


def test_tunnel_plugins_put_persists_command_override(monkeypatch, tmp_path):
    """PUT /tunnel/plugins stores a code-intel command override; GET reflects it."""
    from meridian import db as db_module

    async def _setup(db):
        tenant = await db_module.upsert_tenant(db, "tp-put@example.com")
        raw, _row = await db_module.create_api_token(db, tenant["id"], label="t")
        return raw

    with _make_hosted_client(monkeypatch, tmp_path) as client:
        raw_token = _run(_setup(client.app.state.db))
        hdr = {"Authorization": f"Bearer {raw_token}"}
        put = client.put(
            "/tunnel/plugins",
            headers=hdr,
            json={"config": [{"name": "code-intel", "command": "codegraph --stdio"}]},
        )
        assert put.status_code == 200
        code = next(p for p in put.json()["plugins"] if p["name"] == "code-intel")
        assert code["command"] == ["codegraph", "--stdio"]
        # Persisted — a fresh GET still shows the override.
        got = client.get("/tunnel/plugins", headers=hdr).json()
        code2 = next(p for p in got["plugins"] if p["name"] == "code-intel")
        assert code2["command"] == ["codegraph", "--stdio"]


def test_tunnel_plugins_put_empty_clears_overrides(monkeypatch, tmp_path):
    """PUT with an empty config clears overrides back to built-in defaults."""
    from meridian import db as db_module

    async def _setup(db):
        tenant = await db_module.upsert_tenant(db, "tp-clear@example.com")
        raw, _row = await db_module.create_api_token(db, tenant["id"], label="t")
        return raw

    with _make_hosted_client(monkeypatch, tmp_path) as client:
        raw_token = _run(_setup(client.app.state.db))
        hdr = {"Authorization": f"Bearer {raw_token}"}
        client.put("/tunnel/plugins", headers=hdr,
                   json={"config": [{"name": "code-intel", "enabled": False}]})
        client.put("/tunnel/plugins", headers=hdr, json={"config": []})
        got = client.get("/tunnel/plugins", headers=hdr).json()
        assert got["config"] == {}
        # Defaults restored: code/fs slots on, Office slots off.
        enabled = {p["name"] for p in got["plugins"] if p["enabled"]}
        assert enabled == {"filesystem", "code-intel", "code-extractor"}


def test_tunnel_plugins_requires_auth(monkeypatch, tmp_path):
    """PUT /tunnel/plugins without a valid tenant returns 401."""
    with _make_hosted_client(monkeypatch, tmp_path) as client:
        r = client.put("/tunnel/plugins", json={"config": []})
        assert r.status_code == 401


# ---------------------------------------------------------------------------
# 9811d04c — custom-plugin add/remove (the persist half of the plugin system)
# ---------------------------------------------------------------------------

def _tp_token(client):
    """Create a tenant + API token and return the Bearer header."""
    from meridian import db as db_module

    async def _setup(db):
        import uuid
        tenant = await db_module.upsert_tenant(db, f"custom-{uuid.uuid4().hex[:8]}@example.com")
        raw, _row = await db_module.create_api_token(db, tenant["id"], label="t")
        return raw

    raw_token = _run(_setup(client.app.state.db))
    return {"Authorization": f"Bearer {raw_token}"}


def test_add_custom_plugin_persists_and_resolves(monkeypatch, tmp_path):
    """POST /tunnel/plugins/custom stores a custom plugin; GET reflects it in
    `custom` and it survives a fresh read (would resolve at tunnel spawn)."""
    from meridian import tunnel_plugins as tp

    with _make_hosted_client(monkeypatch, tmp_path) as client:
        hdr = _tp_token(client)
        r = client.post("/tunnel/plugins/custom", headers=hdr,
                        json={"name": "fetch", "command": "uvx mcp-server-fetch", "port": 8901})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True
        assert body["added"]["name"] == "fetch" and body["added"]["port"] == 8901
        assert [c["name"] for c in body["custom"]] == ["fetch"]
        # Persisted — a fresh GET still shows it, and built-in slots are untouched:
        # the built-in list must still equal the registry's builtin_names() exactly
        # (adding a custom plugin adds only to `custom`, never to the built-in set).
        got = client.get("/tunnel/plugins", headers=hdr).json()
        assert [c["name"] for c in got["custom"]] == ["fetch"]
        assert got["custom"][0]["command"] == ["uvx", "mcp-server-fetch"]
        assert [p["name"] for p in got["plugins"]] == list(tp.builtin_names())


def test_add_custom_plugin_auto_assigns_port(monkeypatch, tmp_path):
    """A missing port is auto-assigned (>= 8820, outside the built-in range)."""
    with _make_hosted_client(monkeypatch, tmp_path) as client:
        hdr = _tp_token(client)
        r = client.post("/tunnel/plugins/custom", headers=hdr,
                        json={"name": "git", "command": "uvx mcp-server-git"})
        assert r.status_code == 200, r.text
        assert r.json()["added"]["port"] >= 8820


def test_add_custom_plugin_rejects_builtin_slot_name(monkeypatch, tmp_path):
    """A name colliding with a built-in slot/plugin is rejected (400) and NOT stored."""
    with _make_hosted_client(monkeypatch, tmp_path) as client:
        hdr = _tp_token(client)
        for bad in ("code", "filesystem", "code-extractor"):
            r = client.post("/tunnel/plugins/custom", headers=hdr,
                            json={"name": bad, "command": "uvx x", "port": 8901})
            assert r.status_code == 400, (bad, r.text)
            assert "collides" in r.json()["error"]
        # Nothing persisted.
        got = client.get("/tunnel/plugins", headers=hdr).json()
        assert got["custom"] == []


def test_add_custom_plugin_rejects_empty_command_and_bad_port(monkeypatch, tmp_path):
    with _make_hosted_client(monkeypatch, tmp_path) as client:
        hdr = _tp_token(client)
        r1 = client.post("/tunnel/plugins/custom", headers=hdr,
                         json={"name": "ok", "command": "  ", "port": 8901})
        assert r1.status_code == 400 and "command" in r1.json()["error"]
        r2 = client.post("/tunnel/plugins/custom", headers=hdr,
                         json={"name": "ok", "command": "uvx x", "port": 8808})
        assert r2.status_code == 400  # built-in slot port


def test_add_custom_plugin_duplicate_name_conflicts(monkeypatch, tmp_path):
    with _make_hosted_client(monkeypatch, tmp_path) as client:
        hdr = _tp_token(client)
        client.post("/tunnel/plugins/custom", headers=hdr,
                    json={"name": "fetch", "command": "uvx x", "port": 8901})
        r = client.post("/tunnel/plugins/custom", headers=hdr,
                        json={"name": "fetch", "command": "uvx y", "port": 8902})
        assert r.status_code == 409 and "already exists" in r.json()["error"]


def test_remove_custom_plugin(monkeypatch, tmp_path):
    """DELETE /tunnel/plugins/custom removes a stored custom plugin by name."""
    with _make_hosted_client(monkeypatch, tmp_path) as client:
        hdr = _tp_token(client)
        client.post("/tunnel/plugins/custom", headers=hdr,
                    json={"name": "fetch", "command": "uvx x", "port": 8901})
        client.post("/tunnel/plugins/custom", headers=hdr,
                    json={"name": "git", "command": "uvx y", "port": 8902})
        r = client.request("DELETE", "/tunnel/plugins/custom?name=fetch", headers=hdr)
        assert r.status_code == 200, r.text
        assert [c["name"] for c in r.json()["custom"]] == ["git"]
        # Persisted removal.
        got = client.get("/tunnel/plugins", headers=hdr).json()
        assert [c["name"] for c in got["custom"]] == ["git"]


def test_remove_custom_plugin_unknown_is_404(monkeypatch, tmp_path):
    with _make_hosted_client(monkeypatch, tmp_path) as client:
        hdr = _tp_token(client)
        r = client.request("DELETE", "/tunnel/plugins/custom?name=nope", headers=hdr)
        assert r.status_code == 404


def test_remove_custom_plugin_preserves_builtin_override(monkeypatch, tmp_path):
    """Removing a custom plugin must leave built-in slot overrides intact, and a
    built-in slot name cannot be removed via the custom route."""
    with _make_hosted_client(monkeypatch, tmp_path) as client:
        hdr = _tp_token(client)
        # A built-in override + a custom plugin coexist in the config.
        client.put("/tunnel/plugins", headers=hdr,
                   json={"config": [{"name": "code-intel", "command": "codegraph --stdio"}]})
        client.post("/tunnel/plugins/custom", headers=hdr,
                    json={"name": "fetch", "command": "uvx x", "port": 8901})
        # Removing the custom plugin keeps the code-intel override.
        client.request("DELETE", "/tunnel/plugins/custom?name=fetch", headers=hdr)
        got = client.get("/tunnel/plugins", headers=hdr).json()
        assert got["custom"] == []
        code = next(p for p in got["plugins"] if p["name"] == "code-intel")
        assert code["command"] == ["codegraph", "--stdio"]
        # A built-in slot name can't be removed via the custom route.
        r = client.request("DELETE", "/tunnel/plugins/custom?name=code", headers=hdr)
        assert r.status_code == 400


def test_add_custom_plugin_requires_auth(monkeypatch, tmp_path):
    with _make_hosted_client(monkeypatch, tmp_path) as client:
        r = client.post("/tunnel/plugins/custom",
                        json={"name": "fetch", "command": "uvx x", "port": 8901})
        assert r.status_code == 401


def test_absent_custom_plugins_unchanged_resolution(monkeypatch, tmp_path):
    """A fresh tenant with no custom plugins resolves to exactly the built-in
    defaults (no custom entries) — today's behaviour is preserved."""
    with _make_hosted_client(monkeypatch, tmp_path) as client:
        hdr = _tp_token(client)
        got = client.get("/tunnel/plugins", headers=hdr).json()
        assert got["custom"] == []
        enabled = {p["name"] for p in got["plugins"] if p["enabled"]}
        assert enabled == {"filesystem", "code-intel", "code-extractor"}


def test_delete_orphaned_oauth_keys_endpoint(monkeypatch, tmp_path):
    """DELETE /api/keys/orphaned purges only 'oauth' tokens older than 24h."""
    from meridian import db as db_module

    from datetime import datetime, timezone, timedelta

    async def _setup(db):
        tenant = await db_module.upsert_tenant(db, "orphan@example.com")
        tid = tenant["id"]
        # Auth token for the request (recent, label 'session' — must survive).
        raw_session, _ = await db_module.create_api_token(db, tid, label="session")
        old_ts = (
            datetime.now(timezone.utc) - timedelta(hours=48)
        ).strftime("%Y-%m-%d %H:%M:%S")
        # Stale orphaned oauth token (48h old) — must be purged.
        await db.execute(
            "INSERT INTO api_tokens (id, tenant_id, token_hash, label, token_type, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            ("orph-old", tid, "h-old", "oauth", "readwrite", old_ts),
        )
        # Fresh oauth token (just minted) — must survive (may be in use).
        await db.execute(
            "INSERT INTO api_tokens (id, tenant_id, token_hash, label, token_type)"
            " VALUES (?, ?, ?, ?, ?)",
            ("orph-new", tid, "h-new", "oauth", "readwrite"),
        )
        # Old token with a different label — must survive (not an oauth orphan).
        await db.execute(
            "INSERT INTO api_tokens (id, tenant_id, token_hash, label, token_type, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            ("keep-old", tid, "h-keep", "install", "readwrite", old_ts),
        )
        await db.commit()
        return raw_session

    with _make_hosted_client(monkeypatch, tmp_path) as client:
        raw_session = _run(_setup(client.app.state.db))

        r = client.delete(
            "/api/keys/orphaned",
            headers={"Authorization": f"Bearer {raw_session}"},
        )
        assert r.status_code == 200
        assert r.json()["deleted"] == 1

        async def _remaining(db):
            async with db.execute("SELECT id FROM api_tokens ORDER BY id") as cur:
                return [row[0] for row in await cur.fetchall()]

        ids = _run(_remaining(client.app.state.db))
        assert "orph-old" not in ids
        assert "orph-new" in ids   # fresh oauth token kept
        assert "keep-old" in ids   # non-oauth label kept


def test_delete_orphaned_oauth_keys_requires_auth(client):
    """DELETE /api/keys/orphaned without a token returns 401."""
    r = client.delete("/api/keys/orphaned")
    assert r.status_code == 401


# ---------------------------------------------------------------------------
# Stripe webhook signature verification
# ---------------------------------------------------------------------------

def _make_stripe_sig(payload: bytes, secret: str, ts: int | None = None) -> str:
    ts_val = ts if ts is not None else int(time.time())
    msg = f"{ts_val}.{payload.decode()}"
    sig = hmac.new(secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
    return f"t={ts_val},v1={sig}"


def test_stripe_sig_rejects_bad_sig(client):
    """POST /webhooks/stripe returns 400 for wrong signature."""
    os.environ["STRIPE_WEBHOOK_SECRET"] = "testsecret123"
    try:
        r = client.post(
            "/webhooks/stripe",
            content=b'{"type":"checkout.session.completed","data":{"object":{}}}',
            headers={
                "Content-Type": "application/json",
                "Stripe-Signature": "t=12345,v1=badsig",
            },
        )
        assert r.status_code == 400
    finally:
        os.environ.pop("STRIPE_WEBHOOK_SECRET", None)


def test_stripe_sig_accepts_valid_sig(client):
    """POST /webhooks/stripe accepts a correctly signed request (sig != 400)."""
    secret = "wh_test_valid"
    os.environ["STRIPE_WEBHOOK_SECRET"] = secret
    try:
        payload = json.dumps({
            "type": "checkout.session.completed",
            "data": {"object": {
                "customer_email": "dave@example.com",
                "customer": "cus_456",
            }},
        }).encode()
        sig_header = _make_stripe_sig(payload, secret)
        r = client.post(
            "/webhooks/stripe",
            content=payload,
            headers={
                "Content-Type": "application/json",
                "Stripe-Signature": sig_header,
            },
        )
        # 400 means signature check failed (wrong). Anything else means sig was ok.
        assert r.status_code != 400, f"signature check rejected valid sig: {r.text}"
    finally:
        os.environ.pop("STRIPE_WEBHOOK_SECRET", None)


def test_stripe_webhook_ignores_unknown_events(client):
    """POST /webhooks/stripe returns ignored for unhandled event types."""
    os.environ.pop("STRIPE_WEBHOOK_SECRET", None)
    r = client.post(
        "/webhooks/stripe",
        json={"type": "customer.created", "data": {"object": {}}},
    )
    assert r.status_code == 200
    assert r.json().get("status") == "ignored"


def test_stripe_webhook_stale_timestamp_rejected(client):
    """POST /webhooks/stripe rejects a request with a timestamp > 5 min old."""
    secret = "staletstest"
    os.environ["STRIPE_WEBHOOK_SECRET"] = secret
    try:
        payload = b'{"type":"checkout.session.completed","data":{"object":{}}}'
        old_ts = int(time.time()) - 400  # 6+ minutes ago
        sig_header = _make_stripe_sig(payload, secret, ts=old_ts)
        r = client.post(
            "/webhooks/stripe",
            content=payload,
            headers={
                "Content-Type": "application/json",
                "Stripe-Signature": sig_header,
            },
        )
        assert r.status_code == 400
    finally:
        os.environ.pop("STRIPE_WEBHOOK_SECRET", None)


def _make_github_sig(payload: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def test_github_marketplace_webhook_signature(client):
    """POST /webhooks/github-marketplace: 200 on valid X-Hub-Signature-256, 401 on bad."""
    secret = "gh_mp_secret"
    os.environ["GITHUB_MARKETPLACE_WEBHOOK_SECRET"] = secret
    try:
        payload = json.dumps({
            "action": "purchased",
            "marketplace_purchase": {"account": {"login": "octocat"}},
        }).encode()
        good = client.post(
            "/webhooks/github-marketplace",
            content=payload,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": _make_github_sig(payload, secret),
                "X-GitHub-Delivery": "delivery-1",
            },
        )
        assert good.status_code == 200
        assert good.json()["action"] == "purchased"

        bad = client.post(
            "/webhooks/github-marketplace",
            content=payload,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": "sha256=" + "0" * 64,
            },
        )
        assert bad.status_code == 401
    finally:
        os.environ.pop("GITHUB_MARKETPLACE_WEBHOOK_SECRET", None)


# ---------------------------------------------------------------------------
# Landing page
# ---------------------------------------------------------------------------

def test_landing_page_returns_200(client):
    """GET / returns 200 HTML."""
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers.get("content-type", "")


def test_landing_page_has_headline_and_ctas(client):
    """Landing page contains Meridian branding, CTA links, and waitlist form."""
    r = client.get("/")
    html = r.text
    assert "Meridian" in html
    assert "/auth/login" in html
    assert "github.com" in html
    assert "waitlist" in html.lower()


def test_landing_page_has_pricing_section(client):
    """Landing page has a pricing section with Standard and Pro plans (v2.2+)."""
    r = client.get("/")
    html = r.text
    # Pricing cards for both tiers
    assert "Standard" in html
    assert "$20" in html
    assert "Pro" in html
    assert "$49" in html
    # Pro plan should show waitlist CTA
    assert "Join waitlist" in html or "waitlist" in html.lower()


def test_waitlist_join_from_landing(client):
    """POST /waitlist accepts a new email."""
    r = client.post("/waitlist", json={"email": "landing_test_v2@example.com"})
    assert r.status_code in (201, 409)  # 201 new, 409 duplicate


# ---------------------------------------------------------------------------
# Remote MCP endpoint auth
# ---------------------------------------------------------------------------

def test_remote_mcp_requires_bearer_auth(client):
    """POST /mcp without bearer token returns 401."""
    r = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
    assert r.status_code == 401


def test_remote_mcp_invalid_token_returns_401(client):
    """POST /mcp with wrong bearer token returns 401."""
    r = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"Authorization": "Bearer sk_meridian_totallyinvalid"},
    )
    assert r.status_code == 401


def test_remote_mcp_unauth_warning_logs_ip_and_headers(client, caplog):
    """1b4dc353 + 7ef88e30 — the '[mcp_auth] unrecognised token' warning must
    still fingerprint a recurring unidentified caller (no Authorization header
    at all -> auth=(none)), but it lands in the process-global server_logs
    buffer every tenant can read, so it may only carry ANONYMIZED network info
    (/24) and header NAMES plus a small value allowlist (UA etc.) — never full
    IPs, cookie/IP-carrier header values, or arbitrary header values."""
    import logging

    with caplog.at_level(logging.WARNING, logger="meridian.mcp_auth"):
        r = client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={
                "User-Agent": "python-httpx/0.28.1",
                "X-Diagnostic-Marker": "probe-1b4dc353",
                "Cookie": "session=should-not-appear",
                "X-Forwarded-For": "198.51.100.23, 10.1.2.3",
            },
        )
    assert r.status_code == 401
    msgs = [
        rec.getMessage() for rec in caplog.records
        if rec.name == "meridian.mcp_auth" and "unrecognised token" in rec.getMessage()
    ]
    assert len(msgs) == 1, msgs
    text = msgs[0]
    assert "[mcp_auth] unrecognised token" in text
    assert "auth=(none)" in text
    assert "ip=" in text
    # Forwarded client network is logged, anonymized to /24 — never the full IP.
    assert "fwd=198.51.100.0/24" in text
    assert "198.51.100.23" not in text
    assert "10.1.2.3" not in text
    # UA value is kept; the extra header is listed by NAME only.
    assert "python-httpx/0.28.1" in text
    assert "x-diagnostic-marker" in text
    assert "probe-1b4dc353" not in text
    # Cookie is dropped entirely (name and value).
    assert "should-not-appear" not in text
    assert "cookie" not in text.lower()
    assert "x-forwarded-for" not in text.lower()


def test_hooks_invalid_bearer_returns_401_in_hosted_mode(monkeypatch, tmp_path):
    """Hook endpoints must reject invalid Bearer tokens instead of falling back."""
    from meridian import db as db_module

    with _make_hosted_client(monkeypatch, tmp_path) as client:
        _run(db_module.create_project(client.app.state.db, "hosted-hooks-invalid"))
        r = client.post(
            "/hooks/session-start",
            json={"project_id": "does-not-matter"},
            headers={"Authorization": "Bearer sk_meridian_totallyinvalid"},
        )
        assert r.status_code == 401
        assert "invalid API token" in r.text

        r = client.post(
            "/hooks/stop",
            json={"project_id": "does-not-matter"},
            headers={"Authorization": "Bearer sk_meridian_totallyinvalid"},
        )
        assert r.status_code == 401
        assert "invalid API token" in r.text


def test_hooks_accept_valid_bearer_for_admin_tenant(monkeypatch, tmp_path):
    """Valid Bearer auth resolves the tenant DB through the REAL routing path.

    Exercises the production ``_open_tenant_db_by_id`` resolver rather than
    monkeypatching it away. An admin-plan tenant with no dedicated neon_db_url
    legitimately falls back to the auth DB (see _deps.py), so the project we
    create there is visible to the hook. A non-admin tenant on this same path
    would 503 — that isolation guarantee is covered by
    test_non_admin_tenant_with_null_db_gets_503 in test_hosted.py.
    """
    from meridian import db as db_module
    import meridian._deps as deps_module

    async def _setup(db):
        tenant = await db_module.upsert_tenant(db, "hooks-hosted@example.com")
        # admin plan → _open_tenant_db_by_id falls back to the auth DB when no
        # dedicated neon_db_url is provisioned (the real resolver path).
        await db_module.update_tenant(db, tenant["id"], plan="admin")
        raw_token, _ = await db_module.create_api_token(db, tenant["id"], label="hooks-test")
        project = await db_module.create_project(db, "hosted-hooks-valid")
        return raw_token, project

    # With no MERIDIAN_AUTH_DB secret set, the admin-plan tenant resolves to the
    # shared auth DB (the documented fallback) instead of dialing a Neon URL.
    # Empty (not unset) so the server reload's load_dotenv doesn't repopulate it.
    monkeypatch.setenv("MERIDIAN_AUTH_DB", "")

    with _make_hosted_client(monkeypatch, tmp_path) as client:
        # Clear the module-level tenant DB cache so this test resolves fresh.
        deps_module._tenant_db_cache.clear()
        raw_token, project = _run(_setup(client.app.state.db))
        start_resp = client.post(
            "/hooks/session-start",
            json={"project_id": project["id"], "session_name": "hook-test"},
            headers={"Authorization": f"Bearer {raw_token}"},
        )
        assert start_resp.status_code == 200
        body = start_resp.json()
        assert "hookSpecificOutput" in body
        assert project["name"] in body["hookSpecificOutput"]["additionalContext"]

        stop_resp = client.post(
            "/hooks/stop",
            json={"project_id": project["id"]},
            headers={"Authorization": f"Bearer {raw_token}"},
        )
        assert stop_resp.status_code == 200
        assert stop_resp.json()["ok"] is True


def test_remote_mcp_initialize_with_valid_token(client):
    """POST /mcp initialize returns protocolVersion with valid bearer token."""
    from meridian import db as db_module

    async def _setup():
        db = client.app.state.db
        tenant = await db_module.upsert_tenant(db, "mcp_init@example.com")
        raw, _ = await db_module.create_api_token(db, tenant["id"], label="mcp-init")
        return raw

    raw_token = _run(_setup())

    r = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {},
            },
        },
        headers={"Authorization": f"Bearer {raw_token}"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["result"]["protocolVersion"] == "2025-03-26"


def test_remote_mcp_initialize_with_valid_oauth_token_from_db(client):
    """POST /mcp accepts OAuth bearer tokens reloaded from the auth DB."""
    from meridian.routes import oauth as oauth_module

    async def _setup():
        db = client.app.state.db
        raw_token = "oauth-db-token"
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        await db.execute(
            "INSERT INTO oauth_tokens (token_hash, tenant_id, client_id, exp) VALUES (?, ?, ?, ?)",
            (token_hash, None, "claude-ai", int(time.time()) + 3600),
        )
        await db.commit()
        oauth_module._oa_tokens.clear()
        return raw_token, token_hash

    raw_token, token_hash = _run(_setup())

    r = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {},
            },
        },
        headers={"Authorization": f"Bearer {raw_token}"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["result"]["protocolVersion"] == "2025-03-26"
    assert token_hash in oauth_module._oa_tokens


def test_remote_mcp_tenant_db_open_failure_fails_loud_not_auth_db(client, monkeypatch):
    """f6aedc56/591242bf — when a hosted /mcp request's tenant project DB can't be
    opened, the handler must FAIL LOUD (surface the 503), never silently fall back
    to the shared auth DB (which would serve the request against the wrong DB —
    the "HITL bug source" the code's own comment named)."""
    from fastapi import HTTPException
    from meridian import db as db_module
    from meridian import _deps as deps_module
    from meridian import server as server_module
    from meridian.routes import oauth as oauth_module

    # The hosted DB-routing branch (and thus this fail-loud path) only runs in
    # hosted mode; the default client fixture is self-hosted.
    monkeypatch.setattr(server_module, "_hosted_mode", lambda: True)

    async def _setup():
        db = client.app.state.db
        tenant = await db_module.upsert_tenant(db, "dbfail@example.com")
        raw_token = "oauth-dbfail-token"
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        # A REAL tenant_id on the token so the hosted DB-routing branch fires.
        await db.execute(
            "INSERT INTO oauth_tokens (token_hash, tenant_id, client_id, exp) VALUES (?, ?, ?, ?)",
            (token_hash, tenant["id"], "claude-ai", int(time.time()) + 3600),
        )
        await db.commit()
        oauth_module._oa_tokens.clear()
        return raw_token, tenant["id"]

    raw_token, tenant_id = _run(_setup())

    # Simulate the tenant's project DB failing to open (e.g. provisioning race).
    async def _raising_open(_request, _tenant_id):
        raise HTTPException(status_code=503, detail="tenant database is provisioning")

    monkeypatch.setattr(deps_module, "_open_tenant_db_by_id", _raising_open)
    try:
        r = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0", "id": 7, "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {}},
            },
            headers={"Authorization": f"Bearer {raw_token}"},
        )
        # FAIL LOUD: the DB-open 503 is surfaced, NOT a silent 200 against auth DB.
        assert r.status_code == 503, r.text
        assert "unavailable" in r.text.lower()
        # It is a well-formed JSON-RPC error carrying the original request id.
        body = r.json()
        assert body.get("error") is not None
        assert body.get("id") == 7
    finally:
        oauth_module._oa_tokens.clear()
        deps_module._tenant_db_cache.pop(tenant_id, None)


def test_remote_mcp_tools_list_returns_full_tool_surface(client):
    """POST /mcp tools/list returns the full base MCP tool surface.

    A tenant with no GitHub connection gets exactly _MCP_TOOLS_LIST (no GitHub
    tools appended), so the count is pinned to the source list rather than a
    stale magic number — adding a tool keeps this assertion correct.
    """
    from meridian import db as db_module
    from meridian.mcp_tools import _MCP_TOOLS_LIST

    async def _setup():
        db = client.app.state.db
        tenant = await db_module.upsert_tenant(db, "mcp_tools2@example.com")
        raw, _ = await db_module.create_api_token(db, tenant["id"])
        return raw

    raw_token = _run(_setup())

    r = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        headers={"Authorization": f"Bearer {raw_token}"},
    )
    assert r.status_code == 200
    tools = r.json()["result"]["tools"]
    names = {t["name"] for t in tools}
    # No GitHub connected for this tenant → exactly the base tool list.
    assert len(tools) == len(_MCP_TOOLS_LIST)
    for expected in (
        "meridian_project_create", "create_project", "register_session",
        "log_task", "generate_handoff", "meridian_project_list",
        "list_projects", "get_project_by_name",
    ):
        assert expected in names


def test_remote_mcp_tools_call_create_project(client):
    """POST /mcp supports canonical project names and deprecated aliases."""
    from meridian import db as db_module

    async def _setup():
        db = client.app.state.db
        tenant = await db_module.upsert_tenant(db, "mcp_call2@example.com")
        raw, _ = await db_module.create_api_token(db, tenant["id"])
        return raw

    raw_token = _run(_setup())

    for request_id, tool_name, project_name in (
        (3, "meridian_project_create", "mcp-remote-proj-canonical"),
        (4, "create_project", "mcp-remote-proj-legacy"),
    ):
        r = client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                "params": {
                    "name": tool_name,
                    "arguments": {"name": project_name},
                },
            },
            headers={"Authorization": f"Bearer {raw_token}"},
        )
        assert r.status_code == 200
        result = r.json()["result"]
        content = json.loads(result["content"][0]["text"])
        assert content["name"] == project_name


def test_remote_mcp_project_discovery_tools_return_sprint(client):
    """list_projects and get_project_by_name expose project discovery fields."""
    from meridian import db as db_module

    async def _setup():
        db = client.app.state.db
        tenant = await db_module.upsert_tenant(db, "mcp_discovery@example.com")
        raw, _ = await db_module.create_api_token(db, tenant["id"], label="mcp-discovery")
        project = await db_module.create_project(db, "meridian-build")
        await db_module.set_goal(db, project["id"], "browser hardening", sprint="v1.0.4")
        return raw, project

    raw_token, project = _run(_setup())

    list_resp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0", "id": 10, "method": "tools/call",
            "params": {"name": "meridian_project_list", "arguments": {}},
        },
        headers={"Authorization": f"Bearer {raw_token}"},
    )
    assert list_resp.status_code == 200
    list_payload = json.loads(list_resp.json()["result"]["content"][0]["text"])
    assert any(
        item["id"] == project["id"]
        and item["name"] == "meridian-build"
        and item["sprint"] == "v1.0.4"
        for item in list_payload
    )

    legacy_list_resp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0", "id": 12, "method": "tools/call",
            "params": {"name": "list_projects", "arguments": {}},
        },
        headers={"Authorization": f"Bearer {raw_token}"},
    )
    assert legacy_list_resp.status_code == 200
    legacy_list_payload = json.loads(legacy_list_resp.json()["result"]["content"][0]["text"])
    assert any(item["id"] == project["id"] for item in legacy_list_payload)

    by_name_resp = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0", "id": 11, "method": "tools/call",
            "params": {"name": "get_project_by_name", "arguments": {"name": "meridian-build"}},
        },
        headers={"Authorization": f"Bearer {raw_token}"},
    )
    assert by_name_resp.status_code == 200
    by_name_payload = json.loads(by_name_resp.json()["result"]["content"][0]["text"])
    assert by_name_payload == {
        "id": project["id"],
        "name": "meridian-build",
        "sprint": "v1.0.4",
        # Top-level project: the lookup now exposes the parent id (None here).
        "parent_project_id": None,
    }


# ---------------------------------------------------------------------------
# docker-compose.yml
# ---------------------------------------------------------------------------

def test_docker_compose_exists():
    """docker-compose.yml exists at repo root."""
    p = Path(__file__).parent.parent / "docker-compose.yml"
    assert p.exists(), "docker-compose.yml not found at repo root"


def test_docker_compose_port_mapping():
    """docker-compose.yml maps port 7878 on host to 8000 in container."""
    content = (Path(__file__).parent.parent / "docker-compose.yml").read_text()
    assert "7878" in content
    assert "8000" in content


def test_docker_compose_volume_mount():
    """docker-compose.yml mounts ./data:/app/data."""
    content = (Path(__file__).parent.parent / "docker-compose.yml").read_text()
    assert "./data:/app/data" in content


def test_pyproject_toml_has_hosted_deps():
    """pyproject.toml lists authlib, itsdangerous, resend, bcrypt, slowapi."""
    content = (Path(__file__).parent.parent / "pyproject.toml").read_text()
    for dep in ("authlib", "itsdangerous", "resend", "bcrypt", "slowapi"):
        assert dep in content, f"pyproject.toml missing {dep}"


# ---------------------------------------------------------------------------
# Free-tier project limit (the 2nd-project-403 guarantee from QA item 95ed26d2)
# ---------------------------------------------------------------------------

def test_free_tier_second_project_returns_403(monkeypatch, tmp_path):
    """A free-plan tenant may create one project; the second returns 403.

    Exercises the real POST /projects route end-to-end for an authenticated
    free tenant. The tenant's project DB is the in-memory auth DB, injected
    via the production _tenant_db_cache seam so no Neon project is needed.
    """
    from meridian import db as db_module
    from meridian import _deps
    from meridian import hosted as hosted_module

    client = _make_hosted_client(monkeypatch, tmp_path)

    with client:
        db = client.app.state.db

        async def _setup():
            tenant = await db_module.upsert_tenant(db, "qa-free@meridian-test.invalid")
            session = await db_module.create_user_session(
                db, tenant["id"], "2099-01-01T00:00:00+00:00"
            )
            return tenant, session

        tenant, session = _run(_setup())
        assert tenant["plan"] == "free"

        # Route the tenant's project DB to the in-memory auth DB.
        _deps._tenant_db_cache[tenant["id"]] = db
        try:
            client.cookies.set(
                hosted_module._SESSION_COOKIE,
                hosted_module._make_session_cookie(session["id"]),
            )

            r1 = client.post("/projects", json={"name": "first-project"})
            assert r1.status_code == 201, r1.text

            r2 = client.post("/projects", json={"name": "second-project"})
            assert r2.status_code == 403, r2.text
            assert "Free tier" in r2.json()["detail"]
        finally:
            _deps._tenant_db_cache.pop(tenant["id"], None)


def test_trial_starts_on_first_project_not_at_signup(monkeypatch, tmp_path):
    """c3e91df4 — trial_started_at must be NULL after signup and set only when
    the tenant creates their first own project. Invited members who never create
    a project must never consume a trial slot."""
    from meridian import db as db_module
    from meridian import _deps
    from meridian import hosted as hosted_module

    client = _make_hosted_client(monkeypatch, tmp_path)

    with client:
        db = client.app.state.db

        async def _setup():
            return await db_module.upsert_tenant(db, "trial-test@meridian-test.invalid")

        tenant = _run(_setup())
        # c3e91df4: trial clock must NOT start at signup
        assert tenant["trial_started_at"] is None
        assert tenant["inactivity_expires_at"] is None

        _deps._tenant_db_cache[tenant["id"]] = db
        try:
            session = _run(
                db_module.create_user_session(db, tenant["id"], "2099-01-01T00:00:00+00:00")
            )
            client.cookies.set(
                hosted_module._SESSION_COOKIE,
                hosted_module._make_session_cookie(session["id"]),
            )

            r = client.post("/projects", json={"name": "first-project"})
            assert r.status_code == 201, r.text

            # Trial must now be started on the tenant row
            refreshed = _run(db_module.get_tenant_by_id(db, tenant["id"]))
            assert refreshed["trial_started_at"] is not None
            assert refreshed["inactivity_expires_at"] is not None
        finally:
            _deps._tenant_db_cache.pop(tenant["id"], None)


# ---------------------------------------------------------------------------
# Feedback (sidebar "Send feedback" form)
# ---------------------------------------------------------------------------

def test_feedback_requires_auth(monkeypatch, tmp_path):
    """POST /feedback without a session returns 401."""
    client = _make_hosted_client(monkeypatch, tmp_path)
    with client:
        r = client.post("/feedback", json={"type": "bug", "message": "hi"})
        assert r.status_code == 401, r.text


def test_feedback_submit_persists_and_validates(monkeypatch, tmp_path):
    """Authenticated POST /feedback stores a row; empty message is rejected."""
    from meridian import db as db_module
    from meridian import _deps
    from meridian import hosted as hosted_module

    client = _make_hosted_client(monkeypatch, tmp_path)
    with client:
        db = client.app.state.db

        async def _setup():
            tenant = await db_module.upsert_tenant(db, "fb@meridian-test.invalid")
            session = await db_module.create_user_session(
                db, tenant["id"], "2099-01-01T00:00:00+00:00"
            )
            return tenant, session

        tenant, session = _run(_setup())
        # Route the tenant's project DB to the in-memory auth DB (production seam).
        _deps._tenant_db_cache[tenant["id"]] = db
        try:
            client.cookies.set(
                hosted_module._SESSION_COOKIE,
                hosted_module._make_session_cookie(session["id"]),
            )

            # Empty message → 400
            r_bad = client.post("/feedback", json={"type": "bug", "message": "  "})
            assert r_bad.status_code == 400, r_bad.text

            # Valid submission → 201 with an id
            r_ok = client.post(
                "/feedback",
                json={"type": "feature", "message": "Please add dark mode", "email": "fb@x.io"},
            )
            assert r_ok.status_code == 201, r_ok.text
            # The returned id is the freshly-inserted feedback row's uuid.
            assert r_ok.json().get("id")
            assert r_ok.json()["id"] != "demo"
        finally:
            _deps._tenant_db_cache.pop(tenant["id"], None)


def test_dashboard_js_has_feedback_button():
    """dashboard-demo.js wires the sidebar Send-feedback button + modal."""
    import pathlib
    js = pathlib.Path("meridian/static/dashboard-demo.ts").read_text(encoding="utf-8")
    assert "ensureFeedbackButton" in js
    assert "showFeedbackModal" in js
    assert "/feedback" in js


def test_mcp_rate_limit_429_after_limit_exceeded(client, monkeypatch):
    """POST /mcp is metered by the single consolidated tenant-tier limiter
    (d8f92669): over the plan budget → 429 with Retry-After. Previously /mcp had
    a redundant SECOND per-token limiter (_mcp_rate_check); this now exercises the
    _tenant_rate_limit_middleware path (plan-based, _tenant_rl_hits)."""
    from meridian import db as db_module
    from meridian import server as server_module
    from meridian import _deps as deps_module

    # The tenant-tier limiter only meters in hosted mode; force it, give the free
    # plan a budget of 1/min, and start from a clean counter so request #2 trips.
    monkeypatch.setattr(server_module, "_hosted_mode", lambda: True)
    monkeypatch.setitem(deps_module._TENANT_RL_PER_MINUTE, "free", 1)
    deps_module._reset_tenant_rate_limit()

    async def _setup():
        db = client.app.state.db
        tenant = await db_module.upsert_tenant(db, "ratelimit@example.com")
        raw, _ = await db_module.create_api_token(db, tenant["id"], label="rl-test")
        return raw

    raw_token = _run(_setup())

    payload = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {}}}
    headers = {"Authorization": f"Bearer {raw_token}"}

    r1 = client.post("/mcp", json=payload, headers=headers)
    assert r1.status_code == 200, r1.text

    r2 = client.post("/mcp", json=payload, headers=headers)
    assert r2.status_code == 429, r2.text
    assert r2.headers.get("Retry-After")
    deps_module._reset_tenant_rate_limit()


# ---------------------------------------------------------------------------
# 832d67af — ingest_document hosted-mode honesty + no phantom reindex_document
# ---------------------------------------------------------------------------

_INGEST_DOCX_XML = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    '<w:document '
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml">'
    '<w:body>'
    '<w:p w14:paraId="00000001">'
    '<w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
    '<w:r><w:t>Introduction</w:t></w:r>'
    '</w:p>'
    '<w:p w14:paraId="00000002">'
    '<w:r><w:t>Meridian coordinates AI sessions.</w:t></w:r>'
    '</w:p>'
    '</w:body>'
    '</w:document>'
)


def _write_synthetic_docx(path: Path) -> None:
    """Write a minimal valid .docx (a ZIP with word/document.xml) to *path*."""
    import zipfile
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", _INGEST_DOCX_XML)


def test_ingest_document_hosted_path_only_errors_honestly(tmp_path, monkeypatch):
    """832d67af — on hosted Meridian, ingest_document with a bare local file_path
    (no inline content) must fail HONESTLY: the server can't open a path on the
    caller's machine, so it returns hosted=True + actionable guidance INSTEAD of a
    misleading '[Errno 2] No such file or directory' filesystem error."""
    from meridian import server as mh
    from meridian import db as db_module

    monkeypatch.setattr("meridian.mcp.handler._hosted_mode", lambda: True)
    docx_path = tmp_path / "chapter.docx"
    _write_synthetic_docx(docx_path)  # physically present on THIS box; must still refuse
    db = _run(db_module.init_db(":memory:"))
    try:
        proj = _run(db_module.create_project(db, "hosted-ingest-proj"))
        pid = proj["id"] if isinstance(proj, dict) else proj
        res = _run(mh._dispatch_mcp_tool(
            "ingest_document",
            {"project_id": pid, "file_path": str(docx_path)},
            db, str(tmp_path)))
        # Honest guard: hosted flag + actionable guidance, NOT a raw errno.
        assert res.get("hosted") is True
        assert res.get("file_path") == str(docx_path)
        assert "error" in res
        low = res["error"].lower()
        # Actionable, honest guidance (all three remediations are named).
        assert "self-host" in low
        assert "tunnel" in low
        assert "content" in low
        assert "ingest_document" in res["error"]
        # The whole point: this is the honest GUARD, not the doomed read's bare
        # filesystem error. The old misleading result was JUST "[Errno 2] No such
        # file or directory: '<path>'" — no hosted flag, no guidance. The guard may
        # quote that phrase to EXPLAIN it, but the message is the explanatory guard,
        # not the raw error (which never carried hosted/guidance).
        assert not low.strip().startswith("[errno 2]")
        assert not low.strip().startswith("[errno")
    finally:
        _run(db.close())


def test_ingest_document_hosted_with_content_still_works(tmp_path, monkeypatch):
    """832d67af — the guard is path-only: inline `content` needs no filesystem, so
    a hosted content ingest must still succeed (the server never touches a path)."""
    from meridian import server as mh
    from meridian import db as db_module

    monkeypatch.setattr("meridian.mcp.handler._hosted_mode", lambda: True)
    db = _run(db_module.init_db(":memory:"))
    try:
        proj = _run(db_module.create_project(db, "hosted-content-proj"))
        pid = proj["id"] if isinstance(proj, dict) else proj
        res = _run(mh._dispatch_mcp_tool(
            "ingest_document",
            {"project_id": pid, "content": "pre-extracted body text",
             "title": "Q3 report", "source": "https://example.com/q3.pdf"},
            db, str(tmp_path)))
        assert not res.get("hosted")
        assert "error" not in res or not res["error"]
    finally:
        _run(db.close())


def test_ingest_document_self_hosted_path_unchanged(tmp_path, monkeypatch):
    """832d67af — self-hosted behavior is byte-for-byte unchanged: the guard never
    fires, so a real server-side .docx path extracts + ingests as before."""
    from meridian import server as mh
    from meridian import db as db_module

    monkeypatch.setattr("meridian.mcp.handler._hosted_mode", lambda: False)
    docx_path = tmp_path / "chapter.docx"
    _write_synthetic_docx(docx_path)
    db = _run(db_module.init_db(":memory:"))
    try:
        proj = _run(db_module.create_project(db, "selfhosted-ingest-proj"))
        pid = proj["id"] if isinstance(proj, dict) else proj
        res = _run(mh._dispatch_mcp_tool(
            "ingest_document",
            {"project_id": pid, "file_path": str(docx_path)},
            db, str(tmp_path)))
        # No hosted guard: real extraction happened, no hosted flag.
        assert not res.get("hosted")
        assert "error" not in res or not res["error"]
    finally:
        _run(db.close())


def test_no_registered_tool_references_phantom_reindex_document():
    """832d67af — 'reindex_document' is NOT a registered MCP tool anywhere, so no
    tool schema (name/description/param docs) may point callers at it as a tool.
    The only place the name may appear is an explicit 'there is no reindex_document
    tool' disclaimer in a runtime error string (checked separately)."""
    from meridian import mcp_tools

    registered = {t["name"] for t in mcp_tools._MCP_TOOLS_LIST}
    assert "reindex_document" not in registered
    assert "put_document" not in registered  # internal store method, not a tool
    assert "ingest_document" in registered  # the real doc-store populating tool

    import json as _json
    blob = _json.dumps(mcp_tools._MCP_TOOLS_LIST)
    assert "reindex_document" not in blob, (
        "a tool schema still names the phantom reindex_document tool"
    )
    # The remediation the schemas point at must be a REAL registered tool.
    assert "ingest_document" in blob


def test_index_equation_missing_doc_error_names_only_real_tool(tmp_path):
    """832d67af — index_equation's 'no stored document' error used to tell callers
    to 'reindex_document it first' — a phantom tool. It must now name only the real
    remediation (ingest_document) and explicitly disclaim the phantom."""
    from meridian import server as mh
    from meridian import db as db_module

    db = _run(db_module.init_db(":memory:"))
    try:
        proj = _run(db_module.create_project(db, "eq-missing-doc-proj"))
        pid = proj["id"] if isinstance(proj, dict) else proj
        res = _run(mh._dispatch_mcp_tool(
            "index_equation",
            {"project_id": pid, "doc": "/nope/ghost.docx", "omml_or_latex": "E=mc^2"},
            db, str(tmp_path)))
        assert "error" in res
        err = res["error"]
        assert "ingest_document" in err
        # It must not tell the caller to REACH FOR reindex_document as a real tool;
        # the only allowed mention is the negative disclaimer we added.
        assert "no separate reindex_document tool" in err
    finally:
        _run(db.close())
