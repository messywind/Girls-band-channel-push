from __future__ import annotations

import os
from pathlib import Path
from shutil import copytree

import httpx
import pytest


@pytest.fixture(autouse=True)
def block_real_http(monkeypatch):
    def unexpected_request(_transport, request):
        pytest.fail(f"测试发起了未模拟的 HTTP 请求：{request.method} {request.url.host}")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", unexpected_request)


@pytest.fixture
def app_root(tmp_path, monkeypatch):
    for key in tuple(os.environ):
        if key.startswith(("GBP_", "LLM_", "MEOWPUSH_")) or key in {
            "ENABLE_GH_PAGES_PUBLISH", "RSSHUB_BASE_URL", "SITE_BASE_URL",
        }:
            monkeypatch.delenv(key)

    repo_root = Path(__file__).resolve().parents[1]
    copytree(repo_root / "config", tmp_path / "config")
    return tmp_path
