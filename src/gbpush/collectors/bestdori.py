from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from gbpush.collectors.base import BaseCollector, build_http_client
from gbpush.models import RawItem

BESTDORI_EVENTS_URL = "https://bestdori.com/api/events/all.5.json"

SERVER_LABELS = {
    0: "日服",
    1: "国际服",
    2: "台服",
    3: "国服",
    4: "韩服",
}


def parse_bestdori_events(
    data: dict[str, Any],
    *,
    now: datetime,
    servers: list[int],
    lookback_days: int = 2,
    lookahead_days: int = 3,
) -> list[RawItem]:
    now_utc = now.astimezone(timezone.utc)
    start_win = now_utc - timedelta(days=lookback_days)
    end_win = now_utc + timedelta(days=lookahead_days)
    items: list[RawItem] = []

    for event_id, info in data.items():
        if not isinstance(info, dict):
            continue
        names = info.get("eventName") or []
        starts = info.get("startAt") or []
        ends = info.get("endAt") or []
        event_type = str(info.get("eventType") or "")

        for srv in servers:
            if srv >= len(starts) or srv >= len(ends):
                continue
            start_ms = starts[srv]
            end_ms = ends[srv]
            if not start_ms or not end_ms:
                continue
            try:
                start_dt = datetime.fromtimestamp(int(start_ms) / 1000, tz=timezone.utc)
                end_dt = datetime.fromtimestamp(int(end_ms) / 1000, tz=timezone.utc)
            except (TypeError, ValueError):
                continue

            starting_soon = start_win <= start_dt <= end_win
            ending_soon = now_utc <= end_dt <= (now_utc + timedelta(days=2))
            if not (starting_soon or ending_soon):
                continue

            name = (names[srv] if srv < len(names) and names[srv] else None) or (
                names[0] if names and names[0] else f"Event #{event_id}"
            )
            srv_label = SERVER_LABELS.get(srv, f"服{srv}")
            phase = "即将结活" if (ending_soon and not starting_soon) else "新活动"

            local_tz = now.tzinfo or timezone.utc
            start_str = start_dt.astimezone(local_tz).strftime("%m/%d %H:%M")
            end_str = end_dt.astimezone(local_tz).strftime("%m/%d %H:%M")

            title = f"[老邦 GBP {srv_label}·{phase}] {name}"
            summary = f"类型：{event_type or '活动'}｜时间：{start_str} ~ {end_str}（北京时间）"
            url = f"https://bestdori.com/info/events/{event_id}"

            items.append(
                RawItem(
                    source_id=f"bestdori_s{srv}",
                    source_name=f"Bestdori ({srv_label})",
                    franchise="BanG Dream!",
                    title=title,
                    url=f"{url}#s{srv}-{phase}",
                    published_at=start_dt if starting_soon else now_utc,
                    summary=summary,
                    category_hint="手游活动",
                    default_topic="game",
                    deadline_at=end_dt,
                    importance_hint=4 if srv == 0 else 3,
                )
            )

    items.sort(key=lambda x: x.published_at, reverse=True)
    return items


class BestdoriCollector(BaseCollector):
    collector_id = "bestdori"

    def __init__(
        self,
        *,
        servers: list[int] | None = None,
        lookback_days: int = 2,
        lookahead_days: int = 3,
        http_client: httpx.Client | None = None,
    ) -> None:
        self.servers = servers if servers is not None else [0, 3]
        self.lookback_days = lookback_days
        self.lookahead_days = lookahead_days
        self._client = http_client

    def collect(self, now: datetime) -> list[RawItem]:
        own = self._client is None
        client = self._client or build_http_client(timeout=25.0)
        try:
            resp = client.get(BESTDORI_EVENTS_URL)
            resp.raise_for_status()
            data = resp.json()
        finally:
            if own:
                client.close()

        return parse_bestdori_events(
            data,
            now=now,
            servers=self.servers,
            lookback_days=self.lookback_days,
            lookahead_days=self.lookahead_days,
        )
