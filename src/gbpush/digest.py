from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

from gbpush.config import AppConfig
from gbpush.meowpush import build_channel_content
from gbpush.models import DigestEntry, StoredItem, TopicConfig, TopicDigest
from gbpush.storage import DEFAULT_LOOKBACK_HOURS, Storage

TOPIC_EMOJI = {
    "official_live": "🎸",
    "fan_live": "🎫",
    "music_anime": "💿",
    "merch_collab": "🛍️",
    "game": "🎮",
    "birthday": "🎂",
    "social_fanwork": "✨",
    "daily_overview": "🗞️",
}


def _to_digest_entry(item: StoredItem, *, is_deadline_reminder: bool = False) -> DigestEntry:
    return DigestEntry(
        item_hash=item.item_hash,
        topic_slug=item.topic_slug or "social_fanwork",
        franchise=item.franchise,
        source_name=item.source_name,
        title=item.title_zh or item.title_raw,
        summary=item.summary_zh or item.summary_raw or item.source_name,
        url=item.url,
        published_at=item.published_at,
        image_url=item.image_url,
        importance=item.importance,
        deadline_at=item.deadline_at,
        deadline_label=item.deadline_label,
        is_deadline_reminder=is_deadline_reminder,
    )


def format_topic_message(
    digest_date: str,
    topic: TopicConfig,
    entries: list[DigestEntry],
    site_url: str,
    tz,
) -> TopicDigest:
    date_label = digest_date[5:].replace("-", "/")
    emoji = TOPIC_EMOJI.get(topic.slug, "📌")
    title = f"{emoji}【{topic.name}】{date_label} 速报（{len(entries)}条）"

    reminders = [e for e in entries if e.is_deadline_reminder]
    normals = [e for e in entries if not e.is_deadline_reminder]

    lines: list[str] = []
    if reminders:
        lines.append("🔥 即将截止")
        for e in reminders[:3]:
            dl = e.deadline_at.astimezone(tz).strftime("%m/%d %H:%M") if e.deadline_at else ""
            label = f"（{e.deadline_label or '截止'} {dl}）" if dl else ""
            lines.append(f"• {e.title}{label}")

    if normals:
        if reminders:
            lines.append("")
        shown = normals[: topic.max_items_per_push]
        for e in shown:
            prefix = f"[{e.franchise}] " if topic.is_overview and e.franchise != "综合" else ""
            lines.append(f"• {prefix}{e.title}")
        hidden = len(normals) - len(shown)
        if hidden > 0:
            lines.append(f"… 另有 {hidden} 条动态见完整日报")

    if not lines:
        lines.append("今日暂无新增高价值动态。")

    lines.append("")
    lines.append("👉 点击查看完整详情与全部原文链接")

    body = "\n".join(lines)
    # Pick first valid https image if available
    hero_image = next(
        (e.image_url for e in entries if e.image_url and e.image_url.startswith("https://")),
        None,
    )

    # Validate & enforce strict MeowPush UTF-8 byte bounds up front
    checked = build_channel_content(title=title, body=body, url=site_url, image=hero_image)

    return TopicDigest(
        digest_date=digest_date,
        topic=topic,
        title=checked.get("title", title),
        body=checked["body"],
        url=checked.get("url", site_url),
        image_url=checked.get("image"),
        entries=entries,
    )


def build_realtime_digests(
    config: AppConfig,
    storage: Storage,
    *,
    now: datetime,
    started_at: datetime | None,
) -> list[TopicDigest]:
    now = now.astimezone(config.tz)
    digest_date = now.date().isoformat()
    items = storage.get_items_for_digest(
        digest_date,
        now=now,
        realtime_started_at=started_at,
        realtime_only=True,
    )
    grouped: dict[str, list[DigestEntry]] = defaultdict(list)
    for item in items:
        if item.topic_slug and item.source_id != "birthdays":
            grouped[item.topic_slug].append(_to_digest_entry(item))
    return [
        format_topic_message(
            digest_date,
            topic,
            grouped[topic.slug],
            f"{config.site_base_url}/daily/{digest_date}/#{topic.slug}",
            config.tz,
        )
        for topic in config.topics
        if not topic.is_overview and topic.slug != "birthday" and grouped.get(topic.slug)
    ]


def build_daily_digests(
    config: AppConfig,
    storage: Storage,
    *,
    now: datetime,
    lookback_hours: int = DEFAULT_LOOKBACK_HOURS,
    hybrid: bool = False,
    include_item_hashes: Iterable[str] | None = None,
) -> list[TopicDigest]:
    local_now = now.astimezone(config.tz)
    digest_date = local_now.strftime("%Y-%m-%d")

    day_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    previous_overview = day_start.replace(hour=20) - timedelta(days=1)
    items = storage.get_items_for_digest(
        digest_date,
        lookback_hours,
        now=local_now,
        include_published_since=previous_overview if hybrid else None,
        realtime_started_at=storage.get_realtime_started_at() if hybrid else None,
        include_item_hashes=include_item_hashes,
    )

    # Inject T-1 deadline reminders (deadlines within next 30 hours)
    now_utc = local_now.astimezone(timezone.utc)
    upcoming = storage.get_upcoming_deadlines(now_utc, now_utc + timedelta(hours=30))

    grouped: dict[str, list[DigestEntry]] = defaultdict(list)
    seen_per_topic: dict[str, set[str]] = defaultdict(set)

    for dl_item in upcoming:
        slug = dl_item.topic_slug or "official_live"
        if dl_item.item_hash in seen_per_topic[slug]:
            continue
        seen_per_topic[slug].add(dl_item.item_hash)
        grouped[slug].append(_to_digest_entry(dl_item, is_deadline_reminder=True))

    for item in items:
        slug = item.topic_slug or "social_fanwork"
        if item.item_hash in seen_per_topic[slug]:
            continue
        seen_per_topic[slug].add(item.item_hash)
        grouped[slug].append(_to_digest_entry(item, is_deadline_reminder=False))

    digests: list[TopicDigest] = []
    overview_pool: list[DigestEntry] = []

    for topic in config.topics:
        if topic.is_overview:
            continue
        entries = grouped.get(topic.slug, [])
        # Keep reminders first, then sort by importance & recency
        entries.sort(
            key=lambda e: (1 if e.is_deadline_reminder else 0, e.importance, e.published_at),
            reverse=True,
        )
        topic_url = f"{config.site_base_url}/daily/{digest_date}/#{topic.slug}"
        digest = format_topic_message(digest_date, topic, entries, topic_url, config.tz)
        digests.append(digest)
        # Contribute top 2 items per vertical topic into overview pool
        overview_pool.extend(entries[:2])

    # Build optional 8th topic: daily_overview
    for topic in config.topics:
        if not topic.is_overview:
            continue
        dedup_overview: list[DigestEntry] = []
        seen_hashes: set[str] = set()
        overview_pool.sort(
            key=lambda e: (1 if e.is_deadline_reminder else 0, e.importance, e.published_at),
            reverse=True,
        )
        for entry in overview_pool:
            if entry.item_hash in seen_hashes:
                continue
            seen_hashes.add(entry.item_hash)
            dedup_overview.append(entry)
        overview_url = f"{config.site_base_url}/daily/{digest_date}/"
        digests.append(
            format_topic_message(
                digest_date,
                topic,
                dedup_overview[: topic.max_items_per_push],
                overview_url,
                config.tz,
            )
        )

    return digests
