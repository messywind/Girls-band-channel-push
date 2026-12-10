from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class TopicConfig(BaseModel):
    slug: str
    name: str
    env_var: str
    description: str = ""
    max_items_per_push: int = 6
    push_when_empty: bool = False
    is_overview: bool = False
    topic_id: str | None = None


class RawItem(BaseModel):
    """Normalized item emitted by any collector before deduplication/LLM enrichment."""

    source_id: str
    source_name: str
    franchise: str = "综合"
    title: str
    url: str
    published_at: datetime
    summary: str = ""
    category_hint: str = ""
    default_topic: str | None = None
    image_url: str | None = None
    deadline_at: datetime | None = None
    importance_hint: int = Field(default=3, ge=1, le=5)
    extra: dict[str, str] = Field(default_factory=dict)


class StoredItem(BaseModel):
    """Persisted item in SQLite (both raw & processed fields)."""

    item_hash: str
    source_id: str
    source_name: str
    franchise: str
    title_raw: str
    url: str
    published_at: datetime
    summary_raw: str = ""
    category_hint: str = ""
    image_url: str | None = None

    # Enriched fields
    relevant: bool = True
    topic_slug: str | None = None
    title_zh: str | None = None
    summary_zh: str | None = None
    importance: int = Field(default=3, ge=1, le=5)
    deadline_at: datetime | None = None
    deadline_label: str | None = None
    processed_at: datetime | None = None
    published_date: str | None = None


class DigestEntry(BaseModel):
    """A single bullet item rendered into a topic push and static web page."""

    item_hash: str
    topic_slug: str
    franchise: str
    source_name: str
    title: str
    summary: str
    url: str
    published_at: datetime
    image_url: str | None = None
    importance: int = 3
    deadline_at: datetime | None = None
    deadline_label: str | None = None
    is_deadline_reminder: bool = False


class TopicDigest(BaseModel):
    """Rendered daily digest payload for a single MeowPush topic."""

    digest_date: str
    topic: TopicConfig
    title: str
    body: str
    url: str
    image_url: str | None = None
    entries: list[DigestEntry] = Field(default_factory=list)


class ChannelPublication(BaseModel):
    topic_id: str
    content: dict[str, str]
    ttl_seconds: int


class RealtimeBatch(BaseModel):
    digest: TopicDigest
    idempotency_key: str
    publication: ChannelPublication
    retry_at: datetime | None = None
    attempts: int = 0
    first_failed_at: datetime | None = None
    can_refresh: bool = False


class PublishResult(BaseModel):
    topic_slug: str
    status: Literal["dry_run", "skipped", "accepted", "error", "expired"]
    notification_id: str | None = None
    idempotency_key: str | None = None
    accounts: int | None = None
    error: str | None = None
    retry_after: int | None = None
    retryable: bool = True
    auth_error: bool = False
    definitely_rejected: bool = False
