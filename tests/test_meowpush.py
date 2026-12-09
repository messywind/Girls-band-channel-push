from __future__ import annotations

import json
import httpx
import pytest

from gbpush.config import MeowPushSettings
from gbpush.meowpush import (
    MAX_BODY_BYTES,
    MAX_CONTENT_JSON_BYTES,
    MAX_TITLE_BYTES,
    MeowPushChannelClient,
    build_channel_content,
    json_escaped_utf8_len,
    sanitize_https_url,
    truncate_json_utf8,
)
from gbpush.models import DigestEntry, TopicConfig, TopicDigest
from datetime import datetime, timezone


def test_truncate_json_utf8_respects_multibyte_and_escapes():
    long_zh = "少女乐队情报速报\n" * 200
    trimmed = truncate_json_utf8(long_zh, MAX_BODY_BYTES)
    assert json_escaped_utf8_len(trimmed) <= MAX_BODY_BYTES
    assert trimmed.endswith("…")


def test_build_channel_content_enforces_all_limits():
    content = build_channel_content(
        title="🎸" + "超长标题测试" * 40,
        body="• 内容条目\n" * 400,
        url="https://example.github.io/Girls-band-channel-push/daily/2026-12-09/#official_live",
        image="http://insecure.example.com/img.png",  # must be dropped
    )
    assert json_escaped_utf8_len(content["title"]) <= MAX_TITLE_BYTES
    assert json_escaped_utf8_len(content["body"]) <= MAX_BODY_BYTES
    assert "image" not in content
    full = {
        "title": content.get("title"),
        "body": content["body"],
        "image": content.get("image"),
        "url": content.get("url"),
    }
    assert len(json.dumps(full, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) <= MAX_CONTENT_JSON_BYTES


def test_sanitize_https_url_rejects_userinfo_and_http():
    assert sanitize_https_url("https://example.com/path") == "https://example.com/path"
    assert sanitize_https_url("http://example.com/path") is None
    assert sanitize_https_url("https://user:pass@example.com/path") is None


def test_channel_publish_spacing_and_idempotency():
    calls: list[dict] = []
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("Authorization"),
                "idem": request.headers.get("Idempotency-Key"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(
            202,
            json={"notification_id": f"notif-{len(calls)}", "status": "queued", "accounts": 12},
        )

    transport = httpx.MockTransport(handler)
    settings = MeowPushSettings(
        channel_key="mpch0123456789abcdefghjkmnpqrs",
        ttl_seconds=43200,
        min_interval_seconds=65,
    )
    now = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
    entry = DigestEntry(
        item_hash="abc",
        topic_slug="official_live",
        franchise="BanG Dream!",
        source_name="官网",
        title="测试公演公布",
        summary="测试摘要",
        url="https://bang-dream.com/news/1",
        published_at=now,
    )

    with httpx.Client(transport=transport) as http_client:
        client = MeowPushChannelClient(
            settings, http_client=http_client, sleep_fn=lambda s: sleeps.append(s)
        )
        for slug, tid in [
            ("official_live", "019f1000-0000-7000-8000-000000000001"),
            ("birthday", "019f1000-0000-7000-8000-000000000002"),
        ]:
            digest = TopicDigest(
                digest_date="2026-12-09",
                topic=TopicConfig(slug=slug, name=slug, env_var="X", topic_id=tid),
                title=f"标题 {slug}",
                body="正文测试",
                url=f"https://example.github.io/daily/2026-12-09/#{slug}",
                entries=[entry],
            )
            res = client.publish_digest(digest, revision=1, dry_run=False)
            assert res.status == "accepted"
            assert res.accounts == 12

    assert len(calls) == 2
    assert calls[0]["idem"] == "daily-2026-12-09-official_live-v1"
    assert calls[1]["idem"] == "daily-2026-12-09-birthday-v1"
    assert len(sleeps) == 1
    assert sleeps[0] > 60
