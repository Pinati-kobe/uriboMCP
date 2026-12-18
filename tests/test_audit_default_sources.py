"""Tests for audit item N2: default enabled_sources match docs and first_run."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from uribo_mcp import first_run
from uribo_mcp.config import SyncSettings, load_settings
from uribo_mcp.server import build_server
from uribo_mcp.sync import start_refresh


class _FakeProcess:
    pid = 4242


def test_default_enabled_sources_match_first_run_without_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("URIBO_MCP_CONFIG", raising=False)

    settings = load_settings(root=tmp_path)

    assert settings.config_path is None
    assert settings.sync.enabled_sources == (
        "beef",
        "uribo",
        "pdf_calendar",
        "newsnet",
        "moodle",
    )
    assert set(settings.sync.enabled_sources) == set(first_run.DEFAULT_SOURCES)
    assert settings.sync.enabled_sources == first_run.DEFAULT_SOURCES
    assert SyncSettings().enabled_sources == first_run.DEFAULT_SOURCES
    for opt_in in ("csi", "venture", "mail"):
        assert opt_in not in settings.sync.enabled_sources


def test_default_refresh_scope_accepts_moodle_and_rejects_opt_in_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("URIBO_MCP_CONFIG", raising=False)
    monkeypatch.setattr(
        "uribo_mcp.sync.subprocess.Popen", lambda *args, **kwargs: _FakeProcess()
    )

    settings = load_settings(root=tmp_path)

    for opt_in in ("csi", "venture", "mail"):
        with pytest.raises(ValueError, match="Unknown refresh scope"):
            start_refresh(settings, scope=opt_in)

    started = start_refresh(settings, scope="moodle")
    assert started["started"] is True
    assert started["job"]["scope"] == "moodle"


def test_get_source_health_lists_default_enabled_sources_without_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("URIBO_MCP_CONFIG", raising=False)

    settings = load_settings(root=tmp_path)
    server = build_server(settings)
    payload = asyncio.run(server.call_tool("get_source_health", {}))[1]

    enabled = {entry["source"] for entry in payload["sources"] if entry["enabled"]}
    assert enabled == set(first_run.DEFAULT_SOURCES)
