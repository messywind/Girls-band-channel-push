from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

import httpx

from gbpush.models import RawItem

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


def build_http_client(timeout: float = 20.0) -> httpx.Client:
    return httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        headers={
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept-Language": "zh-CN,zh;q=0.9,ja;q=0.8,en;q=0.7",
        },
    )


class BaseCollector(ABC):
    collector_id: str

    @abstractmethod
    def collect(self, now: datetime) -> list[RawItem]:
        """Collect items relative to timezone-aware `now`."""
