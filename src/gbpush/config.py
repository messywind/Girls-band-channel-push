from __future__ import annotations

import os
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field

from gbpush.models import TopicConfig


class LLMSettings(BaseModel):
    api_base: str = "https://api.deepseek.com/v1"
    api_key: str = ""
    model: str = "deepseek-chat"
    timeout_seconds: float = 45.0

    @property
    def enabled(self) -> bool:
        return bool(self.api_key.strip())


class MeowPushSettings(BaseModel):
    channel_key: str = ""
    alert_key: str = ""
    ttl_seconds: int = 43200
    min_interval_seconds: int = 65
    api_base: str = "https://send.meowpush.com"


class AppConfig(BaseModel):
    root_dir: Path
    timezone_name: str = "Asia/Shanghai"
    db_path: Path
    site_dir: Path
    site_base_url: str = "https://example.github.io/Girls-band-channel-push"
    enable_gh_pages_publish: bool = False
    rsshub_base_url: str = "http://127.0.0.1:1200"
    llm: LLMSettings = Field(default_factory=LLMSettings)
    meowpush: MeowPushSettings = Field(default_factory=MeowPushSettings)
    topics: list[TopicConfig] = Field(default_factory=list)
    sources: dict[str, Any] = Field(default_factory=dict)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone_name)

    def topic_by_slug(self, slug: str) -> TopicConfig | None:
        for topic in self.topics:
            if topic.slug == slug:
                return topic
        return None

    def valid_topic_slugs(self, include_overview: bool = False) -> list[str]:
        return [t.slug for t in self.topics if include_overview or not t.is_overview]


def _expand_placeholders(obj: Any, replacements: dict[str, str]) -> Any:
    if isinstance(obj, str):
        out = obj
        for k, v in replacements.items():
            out = out.replace(f"${{{k}}}", v)
        return out
    if isinstance(obj, list):
        return [_expand_placeholders(item, replacements) for item in obj]
    if isinstance(obj, dict):
        return {k: _expand_placeholders(v, replacements) for k, v in obj.items()}
    return obj


def load_config(root_dir: str | Path | None = None) -> AppConfig:
    base = Path(root_dir).resolve() if root_dir else Path.cwd().resolve()
    load_dotenv(base / ".env", override=False)

    tz_name = os.getenv("GBP_TIMEZONE", "Asia/Shanghai").strip() or "Asia/Shanghai"
    db_rel = os.getenv("GBP_DB_PATH", "data/state.db").strip() or "data/state.db"
    site_rel = os.getenv("GBP_SITE_DIR", "site").strip() or "site"
    site_base_url = (
        os.getenv("SITE_BASE_URL", "https://example.github.io/Girls-band-channel-push")
        .strip()
        .rstrip("/")
    )
    rsshub_base = os.getenv("RSSHUB_BASE_URL", "http://127.0.0.1:1200").strip().rstrip("/")

    topics_raw = yaml.safe_load((base / "config" / "topics.yaml").read_text(encoding="utf-8")) or {}
    topics: list[TopicConfig] = []
    for entry in topics_raw.get("topics", []):
        topic = TopicConfig(**entry)
        env_val = os.getenv(topic.env_var, "").strip()
        topic.topic_id = env_val or None
        topics.append(topic)

    sources_raw = (
        yaml.safe_load((base / "config" / "sources.yaml").read_text(encoding="utf-8")) or {}
    )
    sources = _expand_placeholders(sources_raw, {"RSSHUB_BASE_URL": rsshub_base})

    ttl = max(60, min(86400, int(os.getenv("MEOWPUSH_TTL_SECONDS", "43200"))))
    min_interval = max(60, int(os.getenv("MEOWPUSH_MIN_INTERVAL_SECONDS", "65")))

    return AppConfig(
        root_dir=base,
        timezone_name=tz_name,
        db_path=(base / db_rel) if not Path(db_rel).is_absolute() else Path(db_rel),
        site_dir=(base / site_rel) if not Path(site_rel).is_absolute() else Path(site_rel),
        site_base_url=site_base_url,
        enable_gh_pages_publish=os.getenv("ENABLE_GH_PAGES_PUBLISH", "0").strip() == "1",
        rsshub_base_url=rsshub_base,
        llm=LLMSettings(
            api_base=os.getenv("LLM_API_BASE", "https://api.deepseek.com/v1").strip().rstrip("/"),
            api_key=os.getenv("LLM_API_KEY", "").strip(),
            model=os.getenv("LLM_MODEL", "deepseek-chat").strip() or "deepseek-chat",
        ),
        meowpush=MeowPushSettings(
            channel_key=os.getenv("MEOWPUSH_CHANNEL_KEY", "").strip(),
            alert_key=os.getenv("MEOWPUSH_ALERT_KEY", "").strip(),
            ttl_seconds=ttl,
            min_interval_seconds=min_interval,
        ),
        topics=topics,
        sources=sources,
    )
