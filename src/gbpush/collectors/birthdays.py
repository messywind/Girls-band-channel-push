from __future__ import annotations

from datetime import datetime
from pathlib import Path
from urllib.parse import quote

import yaml

from gbpush.collectors.base import BaseCollector
from gbpush.models import RawItem


class BirthdayCollector(BaseCollector):
    collector_id = "birthdays"

    def __init__(self, data_file: Path) -> None:
        self.data_file = data_file

    def collect(self, now: datetime) -> list[RawItem]:
        if not self.data_file.exists():
            return []
        payload = yaml.safe_load(self.data_file.read_text(encoding="utf-8")) or {}
        today_mmdd = now.strftime("%m-%d")
        today_iso = now.strftime("%Y-%m-%d")
        items: list[RawItem] = []

        for entry in payload.get("entries", []):
            if str(entry.get("date", "")).strip() != today_mmdd:
                continue
            kind = str(entry.get("kind", "character")).strip()
            name = str(entry.get("name", "")).strip()
            franchise = str(entry.get("franchise", "综合")).strip()
            band = str(entry.get("band", "")).strip()
            role = str(entry.get("role", "")).strip()
            base_url = str(entry.get("url", "https://bang-dream.com/")).strip()
            kind_label = "声优生日" if kind == "seiyuu" else "角色生日"

            band_tag = f"（{band}{' · ' + role if role else ''}）" if band else ""
            title = f"🎂 今天是 {name}{band_tag} 的生日！"
            summary = f"[{kind_label}] {franchise} - {name}{band_tag}，祝生日快乐！"
            # Append date+name fragment so each year's birthday generates a unique dedup hash
            frag = quote(f"bday-{today_iso}-{kind}-{name}", safe="-")
            url = f"{base_url.split('#')[0]}#{frag}"

            items.append(
                RawItem(
                    source_id=self.collector_id,
                    source_name="少女乐队生日日历",
                    franchise=franchise,
                    title=title,
                    url=url,
                    published_at=now,
                    summary=summary,
                    category_hint=kind_label,
                    default_topic="birthday",
                    importance_hint=4,
                    extra={"kind": kind, "band": band},
                )
            )
        return items
