from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

import httpx
from bs4 import BeautifulSoup

from gbpush.collectors.base import BaseCollector, build_http_client
from gbpush.models import RawItem

logger = logging.getLogger(__name__)
JST = ZoneInfo("Asia/Tokyo")
DATE_RE = re.compile(r"(20\d{2})[./-](\d{1,2})[./-](\d{1,2})")


def _parse_jp_date(text: str, fallback: datetime) -> datetime:
    m = DATE_RE.search(text or "")
    if not m:
        return fallback
    year, month, day = int(m.group(1)), int(m.group(2)), int(m.group(3))
    try:
        return datetime(year, month, day, 12, 0, tzinfo=JST).astimezone(timezone.utc)
    except ValueError:
        return fallback


def parse_gbc_news(html_text: str, base_url: str, *, now: datetime, lookback_days: int) -> list[RawItem]:
    soup = BeautifulSoup(html_text, "html.parser")
    cutoff = now.astimezone(timezone.utc) - timedelta(days=lookback_days)
    items: list[RawItem] = []
    seen: set[str] = set()

    for a in soup.select('a[href*="/news/post-"]'):
        href = urljoin(base_url, str(a.get("href") or "").strip())
        if not href or href in seen:
            continue
        seen.add(href)
        full_text = " ".join(a.get_text(" ", strip=True).split())
        if not full_text:
            continue
        pub_dt = _parse_jp_date(full_text, now.astimezone(timezone.utc))
        if pub_dt < cutoff:
            continue
        title = DATE_RE.sub("", full_text).strip(" -|・")
        img = a.find("img")
        img_url = urljoin(base_url, str(img.get("src"))) if img and img.get("src") else None
        items.append(
            RawItem(
                source_id="girls_band_cry_news",
                source_name="GIRLS BAND CRY 官网",
                franchise="GIRLS BAND CRY",
                title=title or full_text,
                url=href,
                published_at=pub_dt,
                image_url=img_url,
                category_hint="官方新闻",
            )
        )
    return items


def parse_bocchi_news(html_text: str, base_url: str, *, now: datetime, lookback_days: int) -> list[RawItem]:
    soup = BeautifulSoup(html_text, "html.parser")
    cutoff = now.astimezone(timezone.utc) - timedelta(days=lookback_days)
    items: list[RawItem] = []
    seen: set[str] = set()

    for a in soup.select('a[href*="article_id="]'):
        href = urljoin(base_url, str(a.get("href") or "").strip())
        if not href or href in seen:
            continue
        seen.add(href)
        full_text = " ".join(a.get_text(" ", strip=True).split())
        if not full_text:
            continue
        pub_dt = _parse_jp_date(full_text, now.astimezone(timezone.utc))
        if pub_dt < cutoff:
            continue
        title = DATE_RE.sub("", full_text).strip(" -|・")
        items.append(
            RawItem(
                source_id="bocchi_rocks_news",
                source_name="孤独摇滚！官网",
                franchise="孤独摇滚！",
                title=title or full_text,
                url=href,
                published_at=pub_dt,
                category_hint="官方新闻",
            )
        )
    return items


def parse_bang_dream_news(
    html_text: str, base_url: str, *, now: datetime, lookback_days: int
) -> list[RawItem]:
    soup = BeautifulSoup(html_text, "html.parser")
    cutoff = now.astimezone(timezone.utc) - timedelta(days=lookback_days)
    items: list[RawItem] = []
    seen: set[str] = set()

    for article in soup.select("article.p-news-list__item"):
        link_el = article.select_one("a.p-news-list__item-link")
        if not link_el:
            continue
        href = urljoin(base_url, str(link_el.get("href") or "").strip())
        if not href or href in seen:
            continue
        seen.add(href)

        date_el = article.select_one(".p-news-list__item-date")
        cat_el = article.select_one(".p-news-list__item-category")
        title_el = article.select_one(".p-news-list__item-title")
        img_el = article.select_one("img")

        title = title_el.get_text(" ", strip=True) if title_el else link_el.get_text(" ", strip=True)
        if not title:
            continue
        pub_dt = _parse_jp_date(
            date_el.get_text(" ", strip=True) if date_el else "",
            now.astimezone(timezone.utc),
        )
        if pub_dt < cutoff:
            continue

        category = cat_el.get_text(" ", strip=True) if cat_el else "官方新闻"
        img_url = (
            urljoin(base_url, str(img_el.get("src")))
            if img_el and img_el.get("src")
            else None
        )
        items.append(
            RawItem(
                source_id="bang_dream_news",
                source_name="BanG Dream! 官网",
                franchise="BanG Dream!",
                title=title,
                url=href,
                published_at=pub_dt,
                category_hint=category,
                image_url=img_url,
            )
        )
    return items


PARSERS = {
    "gbc_news": parse_gbc_news,
    "bocchi_news": parse_bocchi_news,
    "bang_dream_news": parse_bang_dream_news,
}


class OfficialSitesCollector(BaseCollector):
    collector_id = "official_sites"

    def __init__(
        self,
        sites: list[dict[str, Any]],
        *,
        lookback_days: int = 7,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.sites = sites
        self.lookback_days = lookback_days
        self._client = http_client

    def collect(self, now: datetime) -> list[RawItem]:
        own = self._client is None
        client = self._client or build_http_client(timeout=20.0)
        all_items: list[RawItem] = []
        errors: list[str] = []
        try:
            for site in self.sites:
                parser_name = str(site.get("parser") or "")
                parser = PARSERS.get(parser_name)
                url = str(site.get("url") or "").strip()
                if not parser or not url:
                    continue
                try:
                    resp = client.get(url)
                    resp.raise_for_status()
                    parsed = parser(resp.text, url, now=now, lookback_days=self.lookback_days)
                    all_items.extend(parsed)
                except Exception as exc:
                    logger.warning("抓取官网 %s 失败: %s", site.get("id", url), exc)
                    errors.append(f"{site.get('id', url)}: {exc}")
        finally:
            if own:
                client.close()

        if errors and not all_items:
            raise RuntimeError("; ".join(errors))
        return all_items
