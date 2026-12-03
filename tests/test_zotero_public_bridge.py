"""The tray installs the pinned public bridge when a build has no bridge source. Fake bytes only; no network."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from meridian import zotero_plugin_install as zpi

FAKE_XPI = b"FAKE-XPI-BYTES-NOT-A-REAL-PLUGIN"
REPO_ROOT = Path(__file__).resolve().parents[1]


def test_the_pinned_url_names_the_pinned_version_and_the_release_address():
    assert zpi.PUBLIC_BRIDGE_VERSION in zpi.PUBLIC_BRIDGE_URL
    assert zpi.PUBLIC_BRIDGE_URL.startswith(zpi.PUBLIC_BRIDGE_PREFIX)
    assert len(zpi.PUBLIC_BRIDGE_SHA256) == 64


def test_a_stored_copy_with_the_pinned_hash_is_used_without_a_download(tmp_path, monkeypatch):
    monkeypatch.setattr(zpi, "PUBLIC_BRIDGE_SHA256", hashlib.sha256(FAKE_XPI).hexdigest())
    (tmp_path / zpi.PUBLIC_XPI_FILENAME).write_bytes(FAKE_XPI)
    calls = []

    path = zpi.ensure_public_bridge(tmp_path, download=lambda url: calls.append(url) or b"")

    assert path == tmp_path / zpi.PUBLIC_XPI_FILENAME
    assert calls == []


def test_a_download_that_does_not_match_the_pinned_hash_is_refused_and_nothing_is_stored(tmp_path, monkeypatch):
    monkeypatch.setattr(zpi, "PUBLIC_BRIDGE_SHA256", hashlib.sha256(b"the real signed file").hexdigest())

    with pytest.raises(zpi.PublicBridgeError, match="does not match"):
        zpi.ensure_public_bridge(tmp_path, download=lambda url: FAKE_XPI)

    assert not (tmp_path / zpi.PUBLIC_XPI_FILENAME).exists()


def test_an_oversized_download_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(zpi, "PUBLIC_BRIDGE_SHA256", hashlib.sha256(FAKE_XPI).hexdigest())
    monkeypatch.setattr(zpi, "PUBLIC_BRIDGE_MAX_BYTES", 10)

    with pytest.raises(zpi.PublicBridgeError):
        zpi.ensure_public_bridge(tmp_path, download=lambda url: FAKE_XPI)


def test_a_matching_download_is_stored_in_a_new_state_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(zpi, "PUBLIC_BRIDGE_SHA256", hashlib.sha256(FAKE_XPI).hexdigest())

    path = zpi.ensure_public_bridge(tmp_path / "state", download=lambda url: FAKE_XPI)

    assert path.read_bytes() == FAKE_XPI


def test_a_download_outside_the_release_address_is_refused_before_any_request():
    with pytest.raises(zpi.PublicBridgeError, match="pinned release address"):
        zpi._download_public_bridge("https://example.invalid/other.xpi")


def test_a_build_without_bridge_source_installs_the_pinned_file(tmp_path, monkeypatch):
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "prefs.js").write_text("", encoding="utf-8")
    state = tmp_path / "state"
    monkeypatch.setattr(zpi, "_bundled_source_present", lambda: False)
    monkeypatch.setattr(zpi, "PUBLIC_BRIDGE_SHA256", hashlib.sha256(FAKE_XPI).hexdigest())
    monkeypatch.setattr(zpi, "zotero_data_dir", lambda *args, **kwargs: tmp_path)
    monkeypatch.setattr(zpi, "find_default_profile_dir", lambda root: profile)
    monkeypatch.setattr(zpi, "signing_state_dir", lambda: state)
    monkeypatch.setattr(zpi, "_download_public_bridge", lambda url: FAKE_XPI)

    result = zpi._prepare_default_install()

    assert result == (profile, state / zpi.PUBLIC_XPI_FILENAME, zpi.PUBLIC_BRIDGE_SHA256)


def test_the_real_bridge_build_ships_its_mit_licence_file():
    import io
    import zipfile

    names = zipfile.ZipFile(io.BytesIO(zpi.build_xpi_bytes())).namelist()

    assert "LICENSE" in names
    assert (REPO_ROOT / "extensions" / "zotero-bridge" / "LICENSE").read_text(encoding="utf-8").startswith("MIT License")


def test_the_tray_spec_no_longer_bundles_the_bridge_source():
    spec = (REPO_ROOT / "meridian-tray.spec").read_text(encoding="utf-8")

    assert "_zotero_bridge_datas" not in spec
    assert "_ZOTERO_BRIDGE_ROOT" not in spec
