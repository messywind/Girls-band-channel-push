from __future__ import annotations

import calendar
import html
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import feedparser
import httpx

from gbpush.collectors.base import BaseCollector, build_http_client
from gbpush.models import RawItem

logger = logging.getLogger(__name__)


def _strip_html(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _extract_image(entry: Any) -> str | None:
    for media in entry.get("media_content") or []:
        url = media.get("url")
        if url and str(url).startswith("https://"):
            return str(url)
    for enc in entry.get("enclosures") or []:
        href = enc.get("href")
        if href and str(href).startswith("https://") and "image" in str(enc.get("type", "")):
            return str(href)
    summary_html = str(entry.get("summary") or "")
    m = re.search(r'<img[^>]+src="(https://[^"]+)"', summary_html)
    return m.group(1) if m else None


def parse_rss_entries(
    xml_text: str,
    *,
    feed_cfg: dict[str, Any],
    now: datetime,
    lookback_hours: int = 36,
) -> list[RawItem]:
    parsed = feedparser.parse(xml_text)
    cutoff = now.astimezone(timezone.utc) - timedelta(hours=lookback_hours)
    items: list[RawItem] = []

    source_id = str(feed_cfg.get("id") or "rss")
    source_name = str(feed_cfg.get("name") or source_id)
    franchise = str(feed_cfg.get("franchise") or "综合")
    default_topic = feed_cfg.get("default_topic")

    for entry in parsed.entries:
        title = _strip_html(str(entry.get("title") or ""))
        link = str(entry.get("link") or "").strip()
        if not title or not link:
            continue

        ts = entry.get("published_parsed") or entry.get("updated_parsed")
        if ts:
            pub_dt = datetime.fromtimestamp(calendar.timegm(ts), tz=timezone.utc)
        else:
            pub_dt = now.astimezone(timezone.utc)

        if pub_dt < cutoff:
            continue

        summary = _strip_html(str(entry.get("summary") or entry.get("description") or ""))[:320]
        items.append(
            RawItem(
                source_id=source_id,
                source_name=source_name,
                franchise=franchise,
                title=title,
                url=link,
                published_at=pub_dt,
                summary=summary,
                default_topic=str(default_topic) if default_topic else None,
                image_url=_extract_image(entry),
            )
        )
    return items


class RSSFeedCollector(BaseCollector):
    collector_id = "rss_feeds"

    def __init__(
        self,
        feeds: list[dict[str, Any]],
        *,
        lookback_hours: int = 36,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.feeds = [f for f in feeds if f.get("enabled", True)]
        self.lookback_hours = lookback_hours
        self._client = http_client

    def collect(self, now: datetime) -> list[RawItem]:
        if not self.feeds:
            return []
        own = self._client is None
        client = self._client or build_http_client(timeout=25.0)
        all_items: list[RawItem] = []
        errors: list[str] = []
        try:
            for feed_cfg in self.feeds:
                url = str(feed_cfg.get("url") or "").strip()
                if not url or "REPLACE_WITH_" in url:
                    continue
                try:
                    resp = client.get(url)
                    resp.raise_for_status()
                    all_items.extend(
                        parse_rss_entries(
                            resp.text,
                            feed_cfg=feed_cfg,
                            now=now,
                            lookback_hours=self.lookback_hours,
                        )
                    )
                except Exception as exc:
                    logger.warning("抓取 RSS %s 失败: %s", feed_cfg.get("id", url), exc)
                    errors.append(f"{feed_cfg.get('id', url)}: {exc}")
        finally:
            if own:
                client.close()

        if errors and not all_items:
            raise RuntimeError("; ".join(errors))
        return all_items
