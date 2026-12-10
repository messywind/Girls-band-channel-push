from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
from zoneinfo import ZoneInfo

import httpx
import pytest

from gbpush import cli, meowpush
from gbpush.config import load_config
from gbpush.digest import build_daily_digests
from gbpush.llm import ItemProcessor
from gbpush.meowpush import MeowPushChannelClient
from gbpush.models import RawItem
from gbpush.site_builder import build_static_site
from gbpush.storage import Storage

SH = ZoneInfo("Asia/Shanghai")


def test_end_to_end_pipeline_without_llm(tmp_path: Path, monkeypatch):
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("LLM_API_KEY", "")
    monkeypatch.setenv("GBP_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setenv("GBP_SITE_DIR", str(tmp_path / "site"))
    monkeypatch.setenv("SITE_BASE_URL", "https://example.github.io/Girls-band-channel-push")

    config = load_config(repo_root)
    now = datetime(2026, 12, 9, 20, 0, tzinfo=SH)

    raw_items = [
        RawItem(
            source_id="birthdays",
            source_name="少女乐队生日日历",
            franchise="GIRLS BAND CRY",
            title="🎂 今天是 河原木桃香（TOGENASHI TOGEARI · Gt.） 的生日！",
            url="https://girls-band-cry.com/#bday-2026-12-09",
            published_at=now,
            summary="[角色生日] 河原木桃香生日快乐！",
            default_topic="birthday",
            importance_hint=4,
        ),
        RawItem(
            source_id="bang_dream_news",
            source_name="BanG Dream! 官网",
            franchise="BanG Dream!",
            title="MyGO!!!!! 単独ライブ チケット先行抽選受付開始",
            url="https://bang-dream.com/news/9999/",
            published_at=now,
            deadline_at=(now + timedelta(hours=18)).astimezone(timezone.utc),
            importance_hint=5,
        ),
        RawItem(
            source_id="bili_fan",
            source_name="B站同人主办",
            franchise="BanG Dream!",
            title="厦门·BanG Dream 同人Only 2.1 开票公告",
            url="https://t.bilibili.com/9999",
            published_at=now,
            importance_hint=4,
        ),
    ]

    with Storage(config.db_path) as storage:
        inserted, skipped = storage.upsert_raw_items(raw_items)
        assert inserted == 3
        assert skipped == 0

        # Duplicate insert must be ignored
        inserted2, skipped2 = storage.upsert_raw_items(raw_items)
        assert inserted2 == 0
        assert skipped2 == 3

        processed = ItemProcessor(config).process_pending(storage)
        assert processed == 3

        digests = build_daily_digests(config, storage, now=now)
        by_slug = {d.topic.slug: d for d in digests}
        assert len(by_slug["birthday"].entries) == 1
        assert len(by_slug["official_live"].entries) >= 1
        assert any(e.is_deadline_reminder for e in by_slug["official_live"].entries)
        assert len(by_slug["fan_live"].entries) == 1
        assert len(by_slug["daily_overview"].entries) >= 3

        daily_file = build_static_site(config, digests, digest_date="2026-12-09", now=now)
        assert daily_file.exists()
        html = daily_file.read_text(encoding="utf-8")
        assert "河原木桃香" in html
        assert "同人Only" in html
        assert (config.site_dir / "index.html").exists()
        assert (config.site_dir / ".nojekyll").exists()


def _news(name, now, *, topic="game", source="bestdori_test", deadline=None):
    return RawItem(
        source_id=source,
        source_name="测试来源",
        title=name,
        url=f"https://example.com/{name}",
        published_at=now,
        default_topic=topic,
        deadline_at=deadline,
    )


def test_realtime_batches_survive_rate_limit_and_restart(tmp_path, monkeypatch, capsys):
    now = datetime.now(SH)
    items = [
        _news("old-news", now),
        _news("new-one", now),
        _news("new-two", now),
        _news("birthday", now, topic="birthday", source="birthdays"),
    ]
    requests = []
    waits = []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "3600"})
        return httpx.Response(202, json={"notification_id": "accepted"})

    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("LLM_API_KEY", "")
    monkeypatch.setenv("MEOWPUSH_CHANNEL_KEY", "mpch-test")
    monkeypatch.setenv("MEOWPUSH_TOPIC_GAME", "game-test-id")
    monkeypatch.setenv("GBP_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setenv("GBP_SITE_DIR", str(tmp_path / "site"))
    config = load_config(repo_root)
    monkeypatch.setattr(cli, "load_config", lambda _: config)

    def collect(config, storage, now, *, send_alerts):
        storage.upsert_raw_items(items)

    monkeypatch.setattr(cli, "cmd_collect", collect)
    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        monkeypatch.setattr(
            cli,
            "MeowPushChannelClient",
            lambda settings, **kwargs: MeowPushChannelClient(
                settings, http_client=http_client, sleep_fn=waits.append, **kwargs
            ),
        )
        with Storage(config.db_path) as storage:
            storage.upsert_raw_items(items[:1])
            cli.cmd_process(config, storage)
            existing = storage.get_items_for_digest(now.date().isoformat(), now=now)
            storage.mark_items_published([existing[0].item_hash], now.date().isoformat())

        args = ["run-realtime", "--no-publish-site"]
        assert cli.main([*args, "--dry-run"]) == 0
        preview = capsys.readouterr().out
        assert "new-one" in preview and "new-two" in preview
        assert "old-news" not in preview and "birthday" not in preview
        assert requests == []
        with Storage(config.db_path) as storage:
            assert storage.get_realtime_batches() == {}
            assert storage.get_realtime_started_at() is None

        assert cli.main(args) == 1
        assert len(requests) == 1 and waits == []
        assert requests[0].headers["Idempotency-Key"].startswith("rt-game-")
        items.append(_news("new-three", now - timedelta(days=4)))
        config.meowpush.ttl_seconds += 60
        assert cli.main(args) == 0
        assert len(requests) == 1

        with Storage(config.db_path) as storage:
            batch = storage.get_realtime_batches()["game"]
            batch.retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            storage.save_realtime_batch(batch)

        assert cli.main(args) == 0
        assert len(requests) == 2
        assert requests[0].headers["Idempotency-Key"] == requests[1].headers["Idempotency-Key"]
        assert requests[0].content == requests[1].content

        assert cli.main(args) == 0
        assert len(requests) == 3
        assert len(waits) == 1 and waits[0] > 60
        assert b"new-three" in requests[2].content
        assert requests[2].headers["Idempotency-Key"] != requests[0].headers["Idempotency-Key"]
        html = config.site_dir / "daily" / now.date().isoformat() / "index.html"
        before = html.stat().st_mtime_ns
        assert all(item.title in html.read_text(encoding="utf-8") for item in items)

        assert cli.main(args) == 0
        assert len(requests) == 3
        assert html.stat().st_mtime_ns == before
        with Storage(config.db_path) as storage:
            assert storage.get_realtime_batches() == {}


def test_scheduled_digests_keep_today_birthdays_and_evening_overview(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "")
    monkeypatch.setenv("GBP_DB_PATH", str(tmp_path / "state.db"))
    config = load_config(Path(__file__).resolve().parents[1])
    now = datetime(2026, 12, 10, 20, tzinfo=SH)
    night_news = now - timedelta(hours=22)
    with Storage(config.db_path) as storage:
        storage.upsert_raw_items(
            [
                _news("night-news", night_news),
                _news("today-birthday", now, topic="birthday", source="birthdays"),
                _news("yesterday-birthday", night_news, topic="birthday", source="birthdays"),
                _news("ticket", now, topic="official_live", deadline=now + timedelta(hours=2)),
            ]
        )
        cli.cmd_process(config, storage)
        previous = storage.get_items_for_digest(night_news.date().isoformat(), now=night_news)
        storage.mark_items_published(
            [item.item_hash for item in previous if item.title_raw == "night-news"],
            night_news.date().isoformat(),
        )

        daily = build_daily_digests(config, storage, now=now, hybrid=True)
        (birthday,) = cli._scheduled_digests(config, daily, "birthday")
        assert [entry.title for entry in birthday.entries] == ["today-birthday"]

        reminders, overview = cli._scheduled_digests(config, daily, "evening")
        assert reminders.topic.slug == "official_live"
        assert len(reminders.entries) == 1 and reminders.entries[0].is_deadline_reminder
        assert overview.topic.is_overview
        assert "night-news" in [entry.title for entry in overview.entries]


def _setup_realtime_env(tmp_path: Path, monkeypatch, *, extra_topics: dict[str, str] | None = None):
    repo_root = Path(__file__).resolve().parents[1]
    monkeypatch.setenv("LLM_API_KEY", "")
    monkeypatch.setenv("MEOWPUSH_CHANNEL_KEY", "mpch-test")
    monkeypatch.setenv("MEOWPUSH_TOPIC_GAME", "game-test-id")
    for k, v in (extra_topics or {}).items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("GBP_DB_PATH", str(tmp_path / "state.db"))
    monkeypatch.setenv("GBP_SITE_DIR", str(tmp_path / "site"))
    config = load_config(repo_root)
    monkeypatch.setattr(cli, "load_config", lambda _: config)
    return config


def test_realtime_permanent_4xx_drops_dead_letter_and_unblocks_next_news(tmp_path, monkeypatch):
    config = _setup_realtime_env(tmp_path, monkeypatch, extra_topics={"MEOWPUSH_ALERT_KEY": "alert-k"})
    now = datetime.now(SH)
    items = [_news("bad-payload-news", now)]
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if str(request.url).endswith("/v1/channel-publications"):
            if len([r for r in requests if str(r.url).endswith("/v1/channel-publications")]) == 1:
                return httpx.Response(400, text="invalid payload")
            return httpx.Response(202, json={"notification_id": "ok-after-drop"})
        return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(cli, "cmd_collect", lambda cfg, storage, n, *, send_alerts: storage.upsert_raw_items(items))
    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        monkeypatch.setattr(
            cli,
            "MeowPushChannelClient",
            lambda settings, **kwargs: MeowPushChannelClient(
                settings, http_client=http_client, sleep_fn=lambda _: None, **kwargs
            ),
        )
        # First run hits permanent 400 -> dead-letter dropped & owner alerted
        assert cli.main(["run-realtime", "--no-publish-site"]) == 1
        with Storage(config.db_path) as storage:
            assert storage.get_realtime_batches() == {}
        assert any(not str(r.url).endswith("/v1/channel-publications") for r in requests)

        # Second run with new item must NOT be blocked by the dropped batch
        items.append(_news("next-good-news", now))
        assert cli.main(["run-realtime", "--no-publish-site"]) == 0
        pub_reqs = [r for r in requests if str(r.url).endswith("/v1/channel-publications")]
        assert len(pub_reqs) == 2
        assert b"next-good-news" in pub_reqs[1].content
        assert b"bad-payload-news" not in pub_reqs[1].content


def test_realtime_channel_24h_soft_cap_reserves_quota_for_daily(tmp_path, monkeypatch):
    config = _setup_realtime_env(tmp_path, monkeypatch)
    now = datetime.now(SH)
    items = [_news("capped-news", now)]
    requests = []

    with Storage(config.db_path) as storage:
        for i in range(cli.REALTIME_CHANNEL_24H_SOFT_CAP):
            storage.record_publication(
                digest_date=now.date().isoformat(),
                topic_slug="game",
                idempotency_key=f"rt-game-prev-{i}",
                status="accepted",
                notification_id=f"n-{i}",
            )

    monkeypatch.setattr(cli, "cmd_collect", lambda cfg, storage, n, *, send_alerts: storage.upsert_raw_items(items))
    with httpx.Client(transport=httpx.MockTransport(lambda req: (requests.append(req), httpx.Response(202, json={"notification_id": "x"}))[1])) as http_client:
        monkeypatch.setattr(
            cli,
            "MeowPushChannelClient",
            lambda settings, **kwargs: MeowPushChannelClient(
                settings, http_client=http_client, sleep_fn=lambda _: None, **kwargs
            ),
        )
        assert cli.main(["run-realtime", "--no-publish-site"]) == 0
        assert requests == []
        with Storage(config.db_path) as storage:
            assert "game" in storage.get_realtime_batches()


def test_realtime_publish_site_failure_does_not_block_existing_retry_batch(tmp_path, monkeypatch):
    config = _setup_realtime_env(
        tmp_path,
        monkeypatch,
        extra_topics={"MEOWPUSH_TOPIC_OFFICIAL_LIVE": "live-test-id", "ENABLE_GH_PAGES_PUBLISH": "1"},
    )
    now = datetime.now(SH)
    items = [_news("game-first", now, topic="game")]
    requests = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "3600"})
        return httpx.Response(202, json={"notification_id": "retried-ok"})

    monkeypatch.setattr(cli, "cmd_collect", lambda cfg, storage, n, *, send_alerts: storage.upsert_raw_items(items))
    publish_should_fail = False

    def fake_publish_site(_cfg):
        if publish_should_fail:
            raise subprocess.CalledProcessError(1, ["git", "push"])

    monkeypatch.setattr(cli, "cmd_publish_site", fake_publish_site)
    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        monkeypatch.setattr(
            cli,
            "MeowPushChannelClient",
            lambda settings, **kwargs: MeowPushChannelClient(
                settings, http_client=http_client, sleep_fn=lambda _: None, **kwargs
            ),
        )
        # Run 1: game batch hits 429 and is saved
        assert cli.main(["run-realtime"]) == 1
        with Storage(config.db_path) as storage:
            batch = storage.get_realtime_batches()["game"]
            batch.retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            storage.save_realtime_batch(batch)

        # Run 2: new official_live item triggers publish_site failure, but existing game batch still retries & succeeds
        items.append(_news("live-new", now, topic="official_live"))
        publish_should_fail = True
        assert cli.main(["run-realtime"]) == 1
        assert len(requests) == 2
        with Storage(config.db_path) as storage:
            assert storage.get_realtime_batches() == {}


def test_evening_overview_captures_late_collected_item_and_excludes_stale_unconfigured(tmp_path, monkeypatch):
    config = _setup_realtime_env(tmp_path, monkeypatch)
    day1_evening = datetime(2026, 12, 10, 20, 0, tzinfo=SH)
    day2_evening = datetime(2026, 12, 11, 20, 0, tzinfo=SH)

    with Storage(config.db_path) as storage:
        storage.start_realtime(day1_evening - timedelta(days=15))
        storage.upsert_raw_items(
            [
                # Published at 19:50 on Dec 10, but collected at 20:30 on Dec 10 (after Dec 10 overview)
                _news("late-collected-news", day1_evening - timedelta(minutes=10), topic="game"),
                # Old item in an unconfigured topic collected 10 days ago, never published
                _news("stale-unconfigured", day2_evening - timedelta(days=10), topic="merch_collab"),
            ]
        )
        cli.cmd_process(config, storage)
        # Backdate created_at appropriately
        storage._conn.execute(
            "UPDATE items SET created_at = ?, published_date = ? WHERE title_raw = ?",
            ((day1_evening + timedelta(minutes=30)).astimezone(timezone.utc).isoformat(), "2026-12-10", "late-collected-news"),
        )
        storage._conn.execute(
            "UPDATE items SET created_at = ? WHERE title_raw = ?",
            ((day2_evening - timedelta(days=10)).astimezone(timezone.utc).isoformat(), "stale-unconfigured"),
        )
        storage._conn.commit()

        daily = build_daily_digests(config, storage, now=day2_evening, hybrid=True)
        (_, overview) = (None, next(d for d in daily if d.topic.is_overview))
        titles = [e.title for e in overview.entries]
        assert "late-collected-news" in titles
        assert "stale-unconfigured" not in titles


def test_scheduled_daily_cli_idempotency_and_non_blocking_realtime_lock(tmp_path, monkeypatch):
    config = _setup_realtime_env(
        tmp_path,
        monkeypatch,
        extra_topics={
            "MEOWPUSH_TOPIC_OFFICIAL_LIVE": "live-test-id",
            "MEOWPUSH_TOPIC_DAILY_OVERVIEW": "overview-test-id",
        },
    )
    now = datetime.now(SH)
    items = [_news("ticket-soon", now, topic="official_live", deadline=now + timedelta(hours=3))]
    requests = []

    monkeypatch.setattr(cli, "_parse_now", lambda _arg, _cfg: now)
    monkeypatch.setattr(cli, "cmd_collect", lambda cfg, storage, n, *, send_alerts: storage.upsert_raw_items(items))
    with httpx.Client(transport=httpx.MockTransport(lambda req: (requests.append(req), httpx.Response(202, json={"notification_id": f"n-{len(requests)}"}))[1])) as http_client:
        monkeypatch.setattr(
            cli,
            "MeowPushChannelClient",
            lambda settings, **kwargs: MeowPushChannelClient(
                settings, http_client=http_client, sleep_fn=lambda _: None, **kwargs
            ),
        )
        # First scheduled evening run sends deadline reminder + overview
        assert cli.main(["run-daily", "--scheduled", "evening", "--no-publish-site"]) == 0
        assert len(requests) == 2
        # Second run same day is idempotent (0 new requests)
        assert cli.main(["run-daily", "--scheduled", "evening", "--no-publish-site"]) == 0
        assert len(requests) == 2

        # Holding the publication lock causes run-realtime to skip cleanly without blocking
        with cli._publication_lock(config.db_path, blocking=True) as acquired:
            assert acquired is True
            assert cli.main(["run-realtime", "--no-publish-site"]) == 0
            assert len(requests) == 2


def test_p1_auth_error_and_missing_key_retain_batch_and_deliver_on_recovery(tmp_path, monkeypatch):
    config = _setup_realtime_env(tmp_path, monkeypatch)
    now = datetime.now(SH)
    items = [_news("important-flash", now)]
    requests: list[httpx.Request] = []
    mode = "401"

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if mode == "401":
            return httpx.Response(401, text="unauthorized")
        return httpx.Response(202, json={"notification_id": "recovered-ok"})

    monkeypatch.setattr(cli, "cmd_collect", lambda cfg, storage, n, *, send_alerts: storage.upsert_raw_items(items))
    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        monkeypatch.setattr(
            cli,
            "MeowPushChannelClient",
            lambda settings, **kwargs: MeowPushChannelClient(
                settings, http_client=http_client, sleep_fn=lambda _: None, **kwargs
            ),
        )
        # 1) Missing channel key -> retains batch, does not drop/mark failed
        config.meowpush.channel_key = ""
        assert cli.main(["run-realtime", "--no-publish-site"]) == 1
        assert requests == []
        with Storage(config.db_path) as storage:
            assert "game" in storage.get_realtime_batches()

        # 2) Restored key but server returns 401 -> still retains batch
        config.meowpush.channel_key = "mpch-restored"
        assert cli.main(["run-realtime", "--no-publish-site"]) == 1
        assert len(requests) == 1
        with Storage(config.db_path) as storage:
            assert "game" in storage.get_realtime_batches()

        # 3) Credentials fixed -> delivers the retained batch with the exact same payload
        mode = "202"
        assert cli.main(["run-realtime", "--no-publish-site"]) == 0
        assert len(requests) == 2
        assert requests[0].headers["Idempotency-Key"] == requests[1].headers["Idempotency-Key"]
        assert b"important-flash" in requests[1].content
        with Storage(config.db_path) as storage:
            assert storage.get_realtime_batches() == {}


def test_p2_backlogged_realtime_item_appears_in_generated_detail_page(tmp_path, monkeypatch):
    config = _setup_realtime_env(
        tmp_path, monkeypatch, extra_topics={"MEOWPUSH_TOPIC_OFFICIAL_LIVE": "live-test-id"}
    )
    now = datetime.now(SH)
    requests: list[httpx.Request] = []

    with Storage(config.db_path) as storage:
        storage.start_realtime(now - timedelta(days=5))
        storage.upsert_raw_items([_news("three-days-ago-backlog", now - timedelta(days=5))])
        cli.cmd_process(config, storage)
        # Collected 3 days ago (outside yesterday 20:00, inside 7-day realtime window)
        storage._conn.execute(
            "UPDATE items SET created_at = ? WHERE title_raw = ?",
            ((now - timedelta(days=3)).astimezone(timezone.utc).isoformat(), "three-days-ago-backlog"),
        )
        storage._conn.commit()

    items = []
    monkeypatch.setattr(
        cli, "cmd_collect",
        lambda cfg, storage, n, *, send_alerts: storage.upsert_raw_items(items),
    )

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "3600"})
        return httpx.Response(202, json={"notification_id": f"n-{len(requests)}"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        monkeypatch.setattr(
            cli,
            "MeowPushChannelClient",
            lambda settings, **kwargs: MeowPushChannelClient(
                settings, http_client=http_client, sleep_fn=lambda _: None, **kwargs
            ),
        )
        assert cli.main(["run-realtime", "--no-publish-site"]) == 1
        assert len(requests) == 1
        assert b"three-days-ago-backlog" in requests[0].content
        html = config.site_dir / "daily" / now.date().isoformat() / "index.html"
        assert "three-days-ago-backlog" in html.read_text(encoding="utf-8")
        items.append(_news("fresh-live", now, topic="official_live"))
        assert cli.main(["run-realtime", "--no-publish-site"]) == 0
        assert len(requests) == 2 and b"fresh-live" in requests[1].content
        page = html.read_text(encoding="utf-8")
        assert "three-days-ago-backlog" in page and "fresh-live" in page

        with Storage(config.db_path) as storage:
            batch = storage.get_realtime_batches()["game"]
            batch.retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            storage.save_realtime_batch(batch)
        assert cli.main(["run-realtime", "--no-publish-site"]) == 0
        assert requests[-1].content == requests[0].content
        assert "three-days-ago-backlog" in html.read_text(encoding="utf-8")


def test_p2_topic_quota_reservation_and_scheduled_reminder_retry(tmp_path, monkeypatch):
    config = _setup_realtime_env(
        tmp_path,
        monkeypatch,
        extra_topics={
            "MEOWPUSH_TOPIC_OFFICIAL_LIVE": "live-test-id",
            "MEOWPUSH_TOPIC_DAILY_OVERVIEW": "overview-test-id",
        },
    )
    now = datetime.now(SH)
    items = [
        _news("live-regular", now, topic="official_live"),
        _news("live-deadline", now, topic="official_live", deadline=now + timedelta(hours=6)),
    ]
    requests: list[httpx.Request] = []
    status_mode = "429"

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if status_mode == "429":
            return httpx.Response(429, headers={"Retry-After": "3600"})
        return httpx.Response(202, json={"notification_id": f"ok-{len(requests)}"})

    # Pre-populate 4 accepted official_live pushes in the last 24h (5/24h topic limit -> 1 slot left)
    with Storage(config.db_path) as storage:
        for i in range(cli.REALTIME_TOPIC_24H_SOFT_CAP_WITH_DEADLINE):
            storage.record_publication(
                digest_date=now.date().isoformat(),
                topic_slug="official_live",
                idempotency_key=f"rt-live-prev-{i}",
                status="accepted",
                notification_id=f"prev-{i}",
            )

    monkeypatch.setattr(cli, "_parse_now", lambda _arg, _cfg: now)
    monkeypatch.setattr(cli, "cmd_collect", lambda cfg, storage, n, *, send_alerts: storage.upsert_raw_items(items))
    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        monkeypatch.setattr(
            cli,
            "MeowPushChannelClient",
            lambda settings, **kwargs: MeowPushChannelClient(
                settings, http_client=http_client, sleep_fn=lambda _: None, **kwargs
            ),
        )
        # 1) Realtime run defers official_live to reserve the 5th slot for upcoming deadline reminder
        assert cli.main(["run-realtime", "--no-publish-site"]) == 0
        assert requests == []
        with Storage(config.db_path) as storage:
            assert "official_live" in storage.get_realtime_batches()

        # 2) If the reminder still hits 429, its dated publication goes into the queue.
        assert cli.main(["run-daily", "--scheduled", "evening", "--no-publish-site"]) == 1
        with Storage(config.db_path) as storage:
            batches = storage.get_realtime_batches()
            reminder_key = f"scheduled:daily-{now.date()}-official_live-v1"
            assert reminder_key in batches
            for key, batch in batches.items():
                if key.startswith("scheduled:"):
                    batch.retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                    storage.save_realtime_batch(batch, batch_key=key)

        # 3) Next realtime tick retries scheduled reminder even though official_live realtime cap is hit
        status_mode = "202"
        before_count = len(requests)
        assert cli.main(["run-realtime", "--no-publish-site"]) == 0
        assert len(requests) > before_count
        with Storage(config.db_path) as storage:
            remaining = storage.get_realtime_batches()
            assert reminder_key not in remaining
            assert "official_live" in remaining  # normal realtime batch still deferred by topic cap


def test_p2_first_realtime_run_respects_36h_lookback_window(tmp_path, monkeypatch):
    config = _setup_realtime_env(tmp_path, monkeypatch)
    now = datetime.now(SH)
    items = [
        _news("six-days-old", now - timedelta(days=6)),
        _news("two-hours-old", now - timedelta(hours=2)),
    ]
    requests: list[httpx.Request] = []

    monkeypatch.setattr(cli, "cmd_collect", lambda cfg, storage, n, *, send_alerts: storage.upsert_raw_items(items))
    with httpx.Client(
        transport=httpx.MockTransport(
            lambda req: (requests.append(req), httpx.Response(202, json={"notification_id": "ok"}))[1]
        )
    ) as http_client:
        monkeypatch.setattr(
            cli,
            "MeowPushChannelClient",
            lambda settings, **kwargs: MeowPushChannelClient(
                settings, http_client=http_client, sleep_fn=lambda _: None, **kwargs
            ),
        )
        # First run: only 2-hour-old item is pushed; 6-day-old item must NOT bypass 36h window
        assert cli.main(["run-realtime", "--no-publish-site"]) == 0
        assert len(requests) == 1
        assert b"two-hours-old" in requests[0].content
        assert b"six-days-old" not in requests[0].content

        # Second run: 6-day-old item from first run must STILL not be pushed
        assert cli.main(["run-realtime", "--no-publish-site"]) == 0
        assert len(requests) == 1


def test_scheduled_retries_keep_each_day_and_reuse_the_queued_request(tmp_path, monkeypatch):
    config = _setup_realtime_env(
        tmp_path, monkeypatch, extra_topics={"MEOWPUSH_TOPIC_DAILY_OVERVIEW": "overview-test-id"}
    )
    config.topic_by_slug("game").topic_id = None
    today = datetime.now(SH).replace(hour=20, minute=0, second=0, microsecond=0)
    scheduled_at = today - timedelta(days=1)
    monkeypatch.setattr(cli, "_parse_now", lambda _arg, _cfg: scheduled_at)
    monkeypatch.setattr(
        cli, "cmd_collect",
        lambda cfg, storage, now, *, send_alerts: storage.upsert_raw_items([
            _news(f"news-{now.date()}", now)
        ]),
    )
    requests = []
    limited = True

    def respond(request):
        requests.append(request)
        if limited:
            return httpx.Response(429, headers={"Retry-After": "172800"})
        return httpx.Response(202, json={"notification_id": f"ok-{len(requests)}"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        monkeypatch.setattr(
            cli, "MeowPushChannelClient",
            lambda settings, **kwargs: MeowPushChannelClient(
                settings, http_client=http_client, sleep_fn=lambda _: None, **kwargs
            ),
        )
        scheduled = ["run-daily", "--scheduled", "evening", "--no-publish-site"]
        assert cli.main(scheduled) == 1
        assert cli.main(scheduled) == 0
        assert len(requests) == 1
        scheduled_at = today
        assert cli.main(scheduled) == 1
        assert len(requests) == 2
        originals = {r.headers["Idempotency-Key"]: r.content for r in requests}

        with Storage(config.db_path) as storage:
            batches = storage.get_realtime_batches()
            assert set(batches) == {f"scheduled:{key}" for key in originals}
            for key, batch in batches.items():
                batch.retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
                storage.save_realtime_batch(batch, batch_key=key)

        limited = False
        assert cli.main(["run-realtime", "--no-publish-site"]) == 0
        assert len(requests) == 4
        assert {r.headers["Idempotency-Key"]: r.content for r in requests[2:]} == originals
        with Storage(config.db_path) as storage:
            assert storage.get_realtime_batches() == {}


@pytest.mark.parametrize(
    ("response_status", "include_later_deadline", "expect_retry"),
    [(429, False, False), (429, True, True), (503, True, False)],
)
def test_scheduled_retry_drops_expired_reminders(
    tmp_path, monkeypatch, response_status, include_later_deadline, expect_retry
):
    config = _setup_realtime_env(
        tmp_path, monkeypatch,
        extra_topics={"MEOWPUSH_TOPIC_OFFICIAL_LIVE": "live-test-id", "MEOWPUSH_TOPIC_DAILY_OVERVIEW": ""},
    )
    now = datetime.now(SH)
    current = now

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.astimezone(tz) if tz else current.replace(tzinfo=None)

    monkeypatch.setattr(cli, "datetime", Clock)
    monkeypatch.setattr(meowpush, "datetime", Clock)
    monkeypatch.setattr(cli, "cmd_collect", lambda *args, **kwargs: 0)
    items = [_news("short-deadline", now, topic="official_live", deadline=now + timedelta(minutes=5))]
    if include_later_deadline:
        items.append(_news("later-deadline", now, topic="official_live", deadline=now + timedelta(hours=3)))
    with Storage(config.db_path) as storage:
        storage.upsert_raw_items(items)
        cli.cmd_process(config, storage)
        stored = storage.get_items_for_digest(now.date().isoformat(), now=now)
        storage.mark_items_published([item.item_hash for item in stored], now.date().isoformat())

    requests = []

    def respond(request):
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(response_status, headers={"Retry-After": "600"})
        return httpx.Response(202, json={"notification_id": "retry-ok"})

    with httpx.Client(transport=httpx.MockTransport(respond)) as http_client:
        monkeypatch.setattr(
            cli, "MeowPushChannelClient",
            lambda settings, **kwargs: MeowPushChannelClient(
                settings, http_client=http_client, sleep_fn=lambda _: None, **kwargs
            ),
        )
        assert cli.main(["run-daily", "--scheduled", "evening", "--no-publish-site"]) == 1
        assert len(requests) == 1 and b"short-deadline" in requests[0].content
        current += timedelta(minutes=11)
        assert cli.main(["run-realtime", "--no-publish-site"]) == 0
        if expect_retry:
            assert len(requests) == 2
            assert b"later-deadline" in requests[1].content
            assert b"short-deadline" not in requests[1].content
            assert requests[0].headers["Idempotency-Key"] == requests[1].headers["Idempotency-Key"]
        else:
            assert len(requests) == 1
        with Storage(config.db_path) as storage:
            assert not storage.get_realtime_batches()


def test_p2_birthday_url_change_deduplicates_legacy_and_new_entries(tmp_path, monkeypatch):
    from gbpush.collectors.birthdays import BirthdayCollector
    import hashlib

    config = _setup_realtime_env(tmp_path, monkeypatch)
    now = datetime(2026, 12, 9, 9, 0, tzinfo=SH)
    legacy_url = "https://girls-band-cry.com/#bday-2026-12-09-character-%E6%B2%B3%E5%8E%9F%E6%9C%A8%E6%A1%83%E9%A6%99"
    legacy_hash = hashlib.sha256(f"birthdays|{legacy_url}".encode("utf-8")).hexdigest()[:32]

    with Storage(config.db_path) as storage:
        # Simulate pre-upgrade row stored with the old full-URL hash
        storage._conn.execute(
            """
            INSERT INTO items (
                item_hash, source_id, source_name, franchise, title_raw, url,
                published_at, summary_raw, category_hint, topic_slug, importance, created_at
            ) VALUES (?, 'birthdays', '少女乐队生日日历', 'GIRLS BAND CRY',
                      '🎂 今天是 河原木桃香（TOGENASHI TOGEARI · Gt.） 的生日！', ?, ?, '', '角色生日', 'birthday', 4, ?)
            """,
            (
                legacy_hash,
                legacy_url,
                now.astimezone(timezone.utc).isoformat(),
                now.astimezone(timezone.utc).isoformat(),
            ),
        )
        storage._conn.commit()

        # Re-collect with updated birthdays.yaml (new character profile URL)
        bday_items = BirthdayCollector(config.root_dir / "data" / "birthdays.yaml").collect(now)
        inserted, skipped = storage.upsert_raw_items(bday_items)
        assert skipped >= 1
        cli.cmd_process(config, storage)

        daily = build_daily_digests(config, storage, now=now, hybrid=True)
        (birthday,) = cli._scheduled_digests(config, daily, "birthday")
        momoka_entries = [e for e in birthday.entries if "河原木桃香" in e.title]
        assert len(momoka_entries) == 1
        assert "character/momoka" in momoka_entries[0].url
