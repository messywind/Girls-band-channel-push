from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from gbpush.config import load_config
from gbpush.digest import build_daily_digests
from gbpush.llm import ItemProcessor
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
