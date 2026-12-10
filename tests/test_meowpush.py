from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import httpx

from gbpush import meowpush
from gbpush.config import MeowPushSettings
from gbpush.meowpush import (
    DEFAULT_UNPARSEABLE_RETRY_SECONDS,
    MAX_BODY_BYTES,
    MAX_CONTENT_JSON_BYTES,
    MAX_INLINE_RETRY_SECONDS,
    MAX_TITLE_BYTES,
    MeowPushChannelClient,
    build_channel_content,
    json_escaped_utf8_len,
    parse_retry_after,
    sanitize_https_url,
    truncate_json_utf8,
)
from gbpush.models import DigestEntry, TopicConfig, TopicDigest


def test_truncate_json_utf8_respects_multibyte_and_escapes():
    long_zh = "少女乐队情报速报\n" * 200
    trimmed = truncate_json_utf8(long_zh, MAX_BODY_BYTES)
    assert json_escaped_utf8_len(trimmed) <= MAX_BODY_BYTES
    assert trimmed.endswith("…")
    assert json_escaped_utf8_len(truncate_json_utf8("1234567\nnext line", 10)) <= 10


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


def test_parse_retry_after_handles_seconds_http_date_and_invalid():
    ref = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
    assert parse_retry_after(" 30 ", now=ref) == 30
    assert parse_retry_after("2", now=ref) == 5
    assert parse_retry_after("", now=ref) == MAX_INLINE_RETRY_SECONDS
    assert parse_retry_after("Thu, 10 Dec 2026 12:02:00 GMT", now=ref) == 120
    assert parse_retry_after("not-a-date", now=ref) == DEFAULT_UNPARSEABLE_RETRY_SECONDS


def test_publish_digest_inline_retry_and_retry_after_reset(monkeypatch):
    now = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    entry = DigestEntry(
        item_hash="abc",
        topic_slug="game",
        franchise="BanG Dream!",
        source_name="官网",
        title="测试活动",
        summary="测试摘要",
        url="https://example.com/1",
        published_at=now,
    )
    digest = TopicDigest(
        digest_date="2026-12-10",
        topic=TopicConfig(slug="game", name="游戏", env_var="X", topic_id="tid-game"),
        title="标题",
        body="正文",
        url="https://example.com/daily/2026-12-10/#game",
        entries=[entry],
    )
    settings = MeowPushSettings(channel_key="mpch0123456789abcdefghjkmnpqrs", ttl_seconds=3600)

    # 1) 429 (Retry-After: 20) followed by permanent 400 must clear retry_after and mark retryable=False
    responses_1 = iter(
        [
            httpx.Response(429, headers={"Retry-After": " 20 "}),
            httpx.Response(400, text="bad payload"),
        ]
    )
    sleeps_1: list[float] = []
    with httpx.Client(transport=httpx.MockTransport(lambda _: next(responses_1))) as http_client:
        client = MeowPushChannelClient(settings, http_client=http_client, sleep_fn=sleeps_1.append)
        res = client.publish_digest(digest)
    assert sleeps_1 == [20]
    assert res.status == "error"
    assert res.retry_after is None
    assert res.retryable is False

    # 2) 503 (Retry-After: 10) followed by 202 succeeds inline
    responses_2 = iter(
        [
            httpx.Response(503, headers={"Retry-After": "10"}),
            httpx.Response(202, json={"notification_id": "ok-1", "accounts": 5}),
        ]
    )
    sleeps_2: list[float] = []
    with httpx.Client(transport=httpx.MockTransport(lambda _: next(responses_2))) as http_client:
        client = MeowPushChannelClient(settings, http_client=http_client, sleep_fn=sleeps_2.append)
        res2 = client.publish_digest(digest)
    assert sleeps_2 == [10]
    assert res2.status == "accepted"
    assert res2.notification_id == "ok-1"

    def fail_after_rate_limit(request):
        if not sleeps_3:
            return httpx.Response(429, headers={"Retry-After": "5"})
        raise httpx.ReadTimeout("timeout after submission", request=request)

    sleeps_3 = []
    with httpx.Client(transport=httpx.MockTransport(fail_after_rate_limit)) as http_client:
        client = MeowPushChannelClient(settings, http_client=http_client, sleep_fn=sleeps_3.append)
        ambiguous = client.publish_digest(digest, max_retries=1)
    assert ambiguous.status == "error"
    assert not ambiguous.definitely_rejected

    current = now

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.astimezone(tz) if tz else current.replace(tzinfo=None)

    def wait(seconds):
        nonlocal current
        current += timedelta(seconds=seconds)

    def unexpected_post(request):
        raise AssertionError("deadline passed during channel spacing")

    monkeypatch.setattr(meowpush, "datetime", Clock)
    with httpx.Client(transport=httpx.MockTransport(unexpected_post)) as http_client:
        client = MeowPushChannelClient(
            settings, http_client=http_client, sleep_fn=wait, last_accepted_at=now
        )
        expired = client.publish_digest(digest, send_before=now + timedelta(seconds=30))
    assert expired.status == "expired"
    assert expired.definitely_rejected
