from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from gbpush.collectors.bestdori import parse_bestdori_events
from gbpush.collectors.birthdays import BirthdayCollector
from gbpush.collectors.official_sites import (
    parse_bang_dream_news,
    parse_bocchi_news,
    parse_gbc_news,
)
from gbpush.collectors.ournotes import parse_ournotes_posts
from gbpush.collectors.rss_feed import parse_rss_entries

SH = ZoneInfo("Asia/Shanghai")


def test_birthday_collector_matches_dec_09():
    data_file = Path(__file__).resolve().parents[1] / "data" / "birthdays.yaml"
    now = datetime(2026, 12, 9, 10, 0, tzinfo=SH)
    items = BirthdayCollector(data_file).collect(now)
    assert any("河原木桃香" in it.title for it in items)
    assert all(it.default_topic == "birthday" for it in items)


def test_parse_gbc_and_bocchi_and_bangdream():
    now = datetime(2026, 12, 9, 12, 0, tzinfo=SH)

    gbc_html = """
    <a href="https://girls-band-cry.com/news/post-507.html">
      12/9はトゲナシトゲアリ Gt.河原木桃香の誕生日！ 2026.12.09
    </a>
    """
    gbc_items = parse_gbc_news(gbc_html, "https://girls-band-cry.com/news/", now=now, lookback_days=7)
    assert len(gbc_items) == 1
    assert "河原木桃香" in gbc_items[0].title

    bocchi_html = """
    <a href="./?article_id=71720">
      2026.12.08 結束バンド ASIA TOUR 2027 開催決定！ 2026.12.08
    </a>
    """
    bocchi_items = parse_bocchi_news(bocchi_html, "https://bocchi.rocks/news/", now=now, lookback_days=7)
    assert len(bocchi_items) == 1
    assert bocchi_items[0].url == "https://bocchi.rocks/news/?article_id=71720"

    bd_html = """
    <article class="p-news-list__item">
      <a class="p-news-list__item-link" href="https://bang-dream.com/news/2480/">
        <img src="https://bang-dream.com/img/a.png" />
        <div class="p-news-list__item-date">2026.12.09</div>
        <div class="p-news-list__item-category"><span>リリース</span></div>
        <h3 class="p-news-list__item-title">ミニAlbum「MERRY GO SMILE!」事前予約</h3>
      </a>
    </article>
    """
    bd_items = parse_bang_dream_news(bd_html, "https://bang-dream.com/news", now=now, lookback_days=7)
    assert len(bd_items) == 1
    assert bd_items[0].category_hint == "リリース"
    assert bd_items[0].image_url == "https://bang-dream.com/img/a.png"


def test_parse_bestdori_and_ournotes_and_rss():
    now = datetime(2026, 12, 9, 12, 0, tzinfo=SH)
    start_ms = int(datetime(2026, 12, 10, 6, 0, tzinfo=timezone.utc).timestamp() * 1000)
    end_ms = int(datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc).timestamp() * 1000)
    bestdori_data = {
        "351": {
            "eventType": "live_try",
            "eventName": ["新活动JP", None, None, "新活动CN"],
            "startAt": [str(start_ms), None, None, None],
            "endAt": [str(end_ms), None, None, None],
        }
    }
    bd_events = parse_bestdori_events(bestdori_data, now=now, servers=[0, 3])
    assert len(bd_events) == 1
    assert bd_events[0].default_topic == "game"
    assert bd_events[0].deadline_at is not None

    wp_posts = [
        {
            "id": 430,
            "date_gmt": "2026-12-08T10:00:00",
            "link": "https://bang-dream-on.bushimo.jp/news/post-15",
            "title": {"rendered": "Our Notes 新活动开启公告"},
            "excerpt": {"rendered": "<p>活动详情说明</p>"},
        }
    ]
    on_items = parse_ournotes_posts(wp_posts, now=now, lookback_days=7)
    assert len(on_items) == 1
    assert on_items[0].default_topic == "game"

    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Test</title>
      <item>
        <title>沪杭对邦 同人 Live 开票公告</title>
        <link>https://t.bilibili.com/123456</link>
        <description>12月20日上海开演</description>
        <pubDate>Wed, 09 Dec 2026 08:00:00 GMT</pubDate>
      </item>
    </channel></rss>
    """
    rss_items = parse_rss_entries(
        rss_xml,
        feed_cfg={"id": "bili_test", "name": "B站测试", "default_topic": "fan_live"},
        now=now,
        lookback_hours=36,
    )
    assert len(rss_items) == 1
    assert rss_items[0].default_topic == "fan_live"
