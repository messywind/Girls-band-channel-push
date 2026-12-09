from __future__ import annotations

import html
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from gbpush.collectors.base import BaseCollector, build_http_client
from gbpush.models import RawItem


def _strip_html(raw: str) -> str:
    text = re.sub(r"<[^>]+>", " ", raw or "")
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def parse_ournotes_posts(
    posts: list[dict[str, Any]], *, now: datetime, lookback_days: int = 7
) -> list[RawItem]:
    cutoff = now.astimezone(timezone.utc) - timedelta(days=lookback_days)
    items: list[RawItem] = []

    for post in posts:
        if not isinstance(post, dict):
            continue
        date_gmt = str(post.get("date_gmt") or post.get("date") or "").strip()
        try:
            pub_dt = datetime.fromisoformat(date_gmt.replace("Z", "+00:00"))
            if pub_dt.tzinfo is None:
                pub_dt = pub_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pub_dt = now.astimezone(timezone.utc)

        if pub_dt < cutoff:
            continue

        title_raw = _strip_html((post.get("title") or {}).get("rendered", ""))
        excerpt_raw = _strip_html((post.get("excerpt") or {}).get("rendered", ""))
        link = str(post.get("link") or "").strip()
        if not title_raw or not link:
            continue

        items.append(
            RawItem(
                source_id="ournotes_wp",
                source_name="BanG Dream! Our Notes 官网",
                franchise="BanG Dream!",
                title=title_raw,
                url=link,
                published_at=pub_dt,
                summary=excerpt_raw[:240],
                category_hint="Our Notes 手游公告",
                default_topic="game",
                importance_hint=4,
            )
        )
    return items


class OurNotesCollector(BaseCollector):
    collector_id = "ournotes"

    def __init__(
        self,
        *,
        wp_api_url: str = "https://bang-dream-on.bushimo.jp/wp-json/wp/v2/posts",
        per_page: int = 12,
        lookback_days: int = 7,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.wp_api_url = wp_api_url
        self.per_page = per_page
        self.lookback_days = lookback_days
        self._client = http_client

    def collect(self, now: datetime) -> list[RawItem]:
        own = self._client is None
        client = self._client or build_http_client(timeout=20.0)
        try:
            resp = client.get(self.wp_api_url, params={"per_page": self.per_page})
            resp.raise_for_status()
            posts = resp.json()
        finally:
            if own:
                client.close()
        return parse_ournotes_posts(posts, now=now, lookback_days=self.lookback_days)
