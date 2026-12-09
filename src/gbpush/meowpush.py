from __future__ import annotations

import json
import logging
import time
from urllib.parse import urlparse

import httpx

from gbpush.config import MeowPushSettings
from gbpush.models import PublishResult, TopicDigest

logger = logging.getLogger(__name__)

# Official MeowPush Channel API hard limits (verified from docs.meowpush.com/zh/api/)
MAX_TITLE_BYTES = 128
MAX_BODY_BYTES = 2048
MAX_URL_BYTES = 256
MAX_IMAGE_BYTES = 256
MAX_CONTENT_JSON_BYTES = 3072


def json_escaped_utf8_len(text: str) -> int:
    """Measure UTF-8 byte length after compact JSON escaping (excluding outer quotes)."""
    dumped = json.dumps(text, ensure_ascii=False)
    return len(dumped[1:-1].encode("utf-8"))


def truncate_json_utf8(text: str, max_bytes: int, suffix: str = "…") -> str:
    """Safely truncate text so its JSON-escaped UTF-8 length is <= max_bytes."""
    cleaned = text.replace("\x00", "").strip()
    if json_escaped_utf8_len(cleaned) <= max_bytes:
        return cleaned

    suffix_len = json_escaped_utf8_len(suffix)
    budget = max(0, max_bytes - suffix_len)

    # Prefer cutting cleanly at line boundaries when truncating multi-line bodies
    lines = cleaned.splitlines()
    if len(lines) > 1:
        kept: list[str] = []
        for line in lines:
            candidate = "\n".join([*kept, line])
            if json_escaped_utf8_len(candidate) <= budget:
                kept.append(line)
            else:
                break
        if kept:
            return "\n".join(kept).rstrip() + "\n" + suffix

    # Fallback: binary search character cutoff
    lo, hi = 0, len(cleaned)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if json_escaped_utf8_len(cleaned[:mid]) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return cleaned[:lo].rstrip() + suffix


def sanitize_https_url(url: str | None, max_bytes: int = MAX_URL_BYTES) -> str | None:
    if not url:
        return None
    u = url.replace("\x00", "").strip()
    parsed = urlparse(u)
    if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password:
        return None
    if json_escaped_utf8_len(u) > max_bytes:
        return None
    return u


def build_channel_content(
    *,
    title: str | None,
    body: str,
    url: str | None = None,
    image: str | None = None,
) -> dict[str, str]:
    """Build a MeowPush channel `content` object strictly complying with all byte limits."""
    safe_title = truncate_json_utf8(title, MAX_TITLE_BYTES) if title and title.strip() else None
    safe_url = sanitize_https_url(url, MAX_URL_BYTES)
    safe_image = sanitize_https_url(image, MAX_IMAGE_BYTES)
    safe_body = truncate_json_utf8(body, MAX_BODY_BYTES)
    if not safe_body:
        raise ValueError("MeowPush channel body cannot be empty")

    def _pack(b: str) -> dict[str, str]:
        obj: dict[str, str] = {"body": b}
        if safe_title:
            obj["title"] = safe_title
        if safe_url:
            obj["url"] = safe_url
        if safe_image:
            obj["image"] = safe_image
        return obj

    def _effective_json_bytes(obj: dict[str, str]) -> int:
        # API spec counts omitted optional fields as `null` in the 3,072-byte ceiling
        full = {
            "title": obj.get("title"),
            "body": obj["body"],
            "image": obj.get("image"),
            "url": obj.get("url"),
        }
        return len(json.dumps(full, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    content = _pack(safe_body)
    if _effective_json_bytes(content) > MAX_CONTENT_JSON_BYTES:
        overhead = _effective_json_bytes(content) - json_escaped_utf8_len(safe_body)
        allowed_body = max(64, MAX_CONTENT_JSON_BYTES - overhead - 16)
        safe_body = truncate_json_utf8(safe_body, allowed_body)
        content = _pack(safe_body)

    return content


class MeowPushChannelClient:
    def __init__(
        self,
        settings: MeowPushSettings,
        *,
        http_client: httpx.Client | None = None,
        sleep_fn=time.sleep,
    ) -> None:
        self.settings = settings
        self._own_client = http_client is None
        self._client = http_client or httpx.Client(timeout=20.0)
        self._sleep = sleep_fn
        self._last_publish_ts: float | None = None

    def close(self) -> None:
        if self._own_client:
            self._client.close()

    def __enter__(self) -> MeowPushChannelClient:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _respect_interval(self) -> None:
        if self._last_publish_ts is None:
            return
        elapsed = time.monotonic() - self._last_publish_ts
        wait_sec = self.settings.min_interval_seconds - elapsed
        if wait_sec > 0:
            logger.info("MeowPush 频道限流保护：等待 %.1f 秒后发送下一话题...", wait_sec)
            self._sleep(wait_sec)

    def publish_digest(
        self,
        digest: TopicDigest,
        *,
        revision: int = 1,
        dry_run: bool = False,
        max_retries: int = 2,
    ) -> PublishResult:
        topic = digest.topic
        idempotency_key = f"daily-{digest.digest_date}-{topic.slug}-v{revision}"

        if not digest.entries and not topic.push_when_empty:
            return PublishResult(
                topic_slug=topic.slug,
                status="skipped",
                idempotency_key=idempotency_key,
            )

        content = build_channel_content(
            title=digest.title,
            body=digest.body,
            url=digest.url,
            image=digest.image_url,
        )

        if dry_run:
            logger.info("[DRY-RUN] topic=%s title=%s bytes=%d", topic.slug, content.get("title"), len(content["body"].encode("utf-8")))
            return PublishResult(
                topic_slug=topic.slug,
                status="dry_run",
                idempotency_key=idempotency_key,
            )

        if not self.settings.channel_key or not self.settings.channel_key.startswith("mpch"):
            return PublishResult(
                topic_slug=topic.slug,
                status="error",
                idempotency_key=idempotency_key,
                error="MEOWPUSH_CHANNEL_KEY 未配置或格式不是 mpch 开头",
            )

        if not topic.topic_id:
            return PublishResult(
                topic_slug=topic.slug,
                status="skipped",
                idempotency_key=idempotency_key,
                error=f"未配置环境变量 {topic.env_var}",
            )

        payload = {
            "topic_id": topic.topic_id,
            "content": content,
            "ttl_seconds": self.settings.ttl_seconds,
        }
        headers = {
            "Authorization": f"Bearer {self.settings.channel_key}",
            "Content-Type": "application/json",
            "Idempotency-Key": idempotency_key,
        }
        endpoint = f"{self.settings.api_base.rstrip('/')}/v1/channel-publications"

        self._respect_interval()

        last_err = ""
        for attempt in range(max_retries + 1):
            try:
                resp = self._client.post(endpoint, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                last_err = f"network_error: {exc}"
                if attempt < max_retries:
                    self._sleep(5 * (attempt + 1))
                    continue
                break

            if resp.status_code == 202:
                self._last_publish_ts = time.monotonic()
                data = resp.json()
                return PublishResult(
                    topic_slug=topic.slug,
                    status="accepted",
                    notification_id=data.get("notification_id"),
                    idempotency_key=idempotency_key,
                    accounts=data.get("accounts"),
                )

            if resp.status_code in (429, 503) and attempt < max_retries:
                retry_after = int(resp.headers.get("Retry-After", "65"))
                logger.warning(
                    "MeowPush 返回 %d，沿用 Idempotency-Key=%s 退避 %ds 重试",
                    resp.status_code,
                    idempotency_key,
                    retry_after,
                )
                self._sleep(max(5, retry_after))
                continue

            last_err = f"HTTP {resp.status_code}: {resp.text[:300]}"
            break

        return PublishResult(
            topic_slug=topic.slug,
            status="error",
            idempotency_key=idempotency_key,
            error=last_err,
        )

    def send_owner_alert(self, title: str, body: str) -> bool:
        """Send an operational alert to the owner's personal device key if configured."""
        if not self.settings.alert_key:
            return False
        endpoint = f"{self.settings.api_base.rstrip('/')}/"
        try:
            resp = self._client.post(
                endpoint,
                json={
                    "key": self.settings.alert_key,
                    "title": truncate_json_utf8(title, MAX_TITLE_BYTES),
                    "body": truncate_json_utf8(body, 1024),
                },
            )
            return 200 <= resp.status_code < 300
        except httpx.HTTPError as exc:
            logger.warning("发送运维告警失败: %s", exc)
            return False
