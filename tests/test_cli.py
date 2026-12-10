from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest

from gbpush import cli
from gbpush.config import load_config
from gbpush.models import RawItem
from gbpush.storage import Storage

DIGEST_DATE = "2026-12-09"
BIRTHDAY_NAME = "回归测试角色"


@pytest.fixture
def birthday_file(app_root):
    (app_root / "config" / "sources.yaml").write_text(
        """collectors:
  birthdays: {enabled: true}
  bestdori: {enabled: false}
  ournotes: {enabled: false}
  official_sites: {enabled: false}
  rss_feeds: {enabled: false}
""",
        encoding="utf-8",
    )
    path = app_root / "data" / "birthdays.yaml"
    path.parent.mkdir()
    path.write_text(
        f'entries: [{{date: "12-09", name: "{BIRTHDAY_NAME}"}}]\n',
        encoding="utf-8",
    )
    return path


def test_daily_cli_preview_builds_archive_and_deduplicates(app_root, birthday_file, monkeypatch, capsys):
    monkeypatch.setenv("ENABLE_GH_PAGES_PUBLISH", "1")
    monkeypatch.setenv("MEOWPUSH_CHANNEL_KEY", "mpch-test")
    monkeypatch.setenv("MEOWPUSH_TOPIC_BIRTHDAY", "birthday-test-id")

    def unexpected_publish(_config):
        pytest.fail("预览模式触发了 GitHub Pages 发布")

    monkeypatch.setattr(cli, "cmd_publish_site", unexpected_publish)
    cli_args = ["--root", str(app_root)]
    config = load_config(app_root)
    daily_args = [*cli_args, "run-daily", "--date", DIGEST_DATE, "--dry-run"]

    for _ in range(2):
        assert cli.main(daily_args) == 0
        assert BIRTHDAY_NAME in capsys.readouterr().out

    daily_page = config.site_dir / "daily" / DIGEST_DATE / "index.html"
    assert BIRTHDAY_NAME in daily_page.read_text(encoding="utf-8")
    archive = (config.site_dir / "index.html").read_text(encoding="utf-8")
    assert f'href="./daily/{DIGEST_DATE}/"' in archive
    assert (config.site_dir / ".nojekyll").is_file()

    assert cli.main([*cli_args, "health"]) == 0
    health = capsys.readouterr().out
    assert "birthdays" in health and "count=  1" in health and "failures=0" in health
    now = cli._parse_now(DIGEST_DATE, config)
    with Storage(config.db_path) as storage:
        items = storage.get_items_for_digest(DIGEST_DATE, now=now)
        assert len(items) == 1
        assert not storage.get_unprocessed_items()
        assert storage.last_accepted_publication() is None


def test_daily_cli_empty_data_generates_page_without_preview(app_root, birthday_file, capsys):
    date_without_birthdays = "2026-12-08"
    cli_args = ["--root", str(app_root)]
    assert cli.main([*cli_args, "health"]) == 0
    assert "暂无采集器运行记录" in capsys.readouterr().out

    assert cli.main([*cli_args, "run-daily", "--date", date_without_birthdays, "--dry-run"]) == 0
    assert capsys.readouterr().out == ""
    config = load_config(app_root)
    page = config.site_dir / "daily" / date_without_birthdays / "index.html"
    assert date_without_birthdays in page.read_text(encoding="utf-8")
    with Storage(config.db_path) as storage:
        [health] = storage.get_collector_health()
        assert health["last_item_count"] == 0
        assert health["consecutive_failures"] == 0


def test_cli_collector_failure_alert_and_recovery(app_root, birthday_file, monkeypatch):
    original_content = birthday_file.read_text(encoding="utf-8")
    birthday_file.write_text("entries: [", encoding="utf-8")
    monkeypatch.setenv("MEOWPUSH_ALERT_KEY", "alert-test-key")
    alerts = []

    def handle_request(_transport, request):
        assert request.method == "POST" and request.url.path == "/"
        alerts.append(json.loads(request.content))
        return httpx.Response(200)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle_request)
    cli_args = ["--root", str(app_root)]
    collect_args = [*cli_args, "collect", "--date", DIGEST_DATE]
    for _ in range(2):
        assert cli.main(collect_args) == 0
    assert cli.main([*cli_args, "run-daily", "--date", DIGEST_DATE, "--dry-run"]) == 0
    assert alerts == []

    assert cli.main(collect_args) == 0
    [alert] = alerts
    assert "birthdays" in alert["body"] and "连续失败 4 次" in alert["body"]

    birthday_file.write_text(original_content, encoding="utf-8")
    assert cli.main(collect_args) == 0
    assert len(alerts) == 1
    with Storage(load_config(app_root).db_path) as storage:
        [health] = storage.get_collector_health()
        assert health["consecutive_failures"] == 0
        assert health["last_error"] is None
        assert health["last_item_count"] == 1


@pytest.mark.parametrize("scenario", ["success", "unavailable", "invalid-json"])
def test_process_cli_with_llm(app_root, monkeypatch, scenario):
    monkeypatch.setenv("LLM_API_BASE", "https://llm.example.test/v1")
    monkeypatch.setenv("LLM_API_KEY", "llm-test-key")
    config = load_config(app_root)
    now = datetime.now(timezone.utc)
    item = RawItem(
        source_id="test_news",
        source_name="测试来源",
        title="回归活动公告",
        url="https://example.test/news/one",
        default_topic="game",
        published_at=now,
    )
    with Storage(config.db_path) as storage:
        storage.upsert_raw_items([item])

    requests = []

    def handle_request(_transport, request):
        assert str(request.url) == "https://llm.example.test/v1/chat/completions"
        requests.append(request)
        if scenario == "unavailable":
            return httpx.Response(503)
        content = "无效的 JSON"
        if scenario == "success":
            payload = json.loads(request.content)
            [entry] = json.loads(payload["messages"][-1]["content"])
            content = json.dumps([{
                "id": entry["id"],
                "title_zh": "模型处理后的标题",
                "summary_zh": "模型处理后的摘要",
                "topic_slug": "music_anime",
            }])
        return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", handle_request)
    assert cli.main(["--root", str(app_root), "process"]) == 0
    assert len(requests) == 1

    with Storage(config.db_path) as storage:
        [processed] = storage.get_items_for_digest(now.astimezone(config.tz).date().isoformat(), now=now)
        assert not storage.get_unprocessed_items()
    if scenario == "success":
        assert processed.title_zh == "模型处理后的标题"
        assert processed.topic_slug == "music_anime"
    else:
        assert processed.title_zh == item.title
        assert processed.topic_slug == "game"
