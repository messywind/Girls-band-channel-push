from __future__ import annotations

import hashlib
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from gbpush.models import RawItem, StoredItem


def compute_item_hash(source_id: str, url: str) -> str:
    canonical = f"{source_id.strip()}|{url.strip()}".encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()[:32]


def _to_iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def _from_iso(val: str | None) -> datetime | None:
    if not val:
        return None
    dt = datetime.fromisoformat(val)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class Storage:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path))
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Storage:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS items (
                item_hash TEXT PRIMARY KEY,
                source_id TEXT NOT NULL,
                source_name TEXT NOT NULL,
                franchise TEXT NOT NULL,
                title_raw TEXT NOT NULL,
                url TEXT NOT NULL,
                published_at TEXT NOT NULL,
                summary_raw TEXT NOT NULL DEFAULT '',
                category_hint TEXT NOT NULL DEFAULT '',
                image_url TEXT,
                relevant INTEGER NOT NULL DEFAULT 1,
                topic_slug TEXT,
                title_zh TEXT,
                summary_zh TEXT,
                importance INTEGER NOT NULL DEFAULT 3,
                deadline_at TEXT,
                deadline_label TEXT,
                processed_at TEXT,
                published_date TEXT,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_items_published_at ON items(published_at);
            CREATE INDEX IF NOT EXISTS idx_items_processed ON items(processed_at, published_date);
            CREATE INDEX IF NOT EXISTS idx_items_deadline ON items(deadline_at);

            CREATE TABLE IF NOT EXISTS publications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                digest_date TEXT NOT NULL,
                topic_slug TEXT NOT NULL,
                idempotency_key TEXT NOT NULL UNIQUE,
                notification_id TEXT,
                status TEXT NOT NULL,
                accounts INTEGER,
                error TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS collector_runs (
                collector_id TEXT PRIMARY KEY,
                last_run_at TEXT NOT NULL,
                last_success_at TEXT,
                last_item_count INTEGER NOT NULL DEFAULT 0,
                consecutive_failures INTEGER NOT NULL DEFAULT 0,
                last_error TEXT
            );
            """
        )
        self._conn.commit()

    def upsert_raw_items(self, raw_items: Iterable[RawItem]) -> tuple[int, int]:
        """Insert newly discovered items. Returns (inserted_count, skipped_count)."""
        now_iso = _to_iso(datetime.now(timezone.utc))
        inserted = 0
        skipped = 0
        for item in raw_items:
            item_hash = compute_item_hash(item.source_id, item.url)
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO items (
                    item_hash, source_id, source_name, franchise, title_raw, url,
                    published_at, summary_raw, category_hint, image_url,
                    topic_slug, importance, deadline_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_hash,
                    item.source_id,
                    item.source_name,
                    item.franchise,
                    item.title.strip(),
                    item.url.strip(),
                    _to_iso(item.published_at),
                    item.summary.strip(),
                    item.category_hint.strip(),
                    item.image_url,
                    item.default_topic,
                    item.importance_hint,
                    _to_iso(item.deadline_at),
                    now_iso,
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
            else:
                skipped += 1
        self._conn.commit()
        return inserted, skipped

    def _row_to_item(self, row: sqlite3.Row) -> StoredItem:
        return StoredItem(
            item_hash=row["item_hash"],
            source_id=row["source_id"],
            source_name=row["source_name"],
            franchise=row["franchise"],
            title_raw=row["title_raw"],
            url=row["url"],
            published_at=_from_iso(row["published_at"]) or datetime.now(timezone.utc),
            summary_raw=row["summary_raw"] or "",
            category_hint=row["category_hint"] or "",
            image_url=row["image_url"],
            relevant=bool(row["relevant"]),
            topic_slug=row["topic_slug"],
            title_zh=row["title_zh"],
            summary_zh=row["summary_zh"],
            importance=int(row["importance"] or 3),
            deadline_at=_from_iso(row["deadline_at"]),
            deadline_label=row["deadline_label"],
            processed_at=_from_iso(row["processed_at"]),
            published_date=row["published_date"],
        )

    def get_unprocessed_items(self, limit: int = 120) -> list[StoredItem]:
        rows = self._conn.execute(
            """
            SELECT * FROM items
            WHERE processed_at IS NULL
            ORDER BY published_at DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def update_processed_item(
        self,
        item_hash: str,
        *,
        relevant: bool,
        topic_slug: str | None,
        title_zh: str,
        summary_zh: str,
        importance: int,
        deadline_at: datetime | None = None,
        deadline_label: str | None = None,
    ) -> None:
        now_iso = _to_iso(datetime.now(timezone.utc))
        self._conn.execute(
            """
            UPDATE items
            SET relevant = ?,
                topic_slug = ?,
                title_zh = ?,
                summary_zh = ?,
                importance = ?,
                deadline_at = COALESCE(?, deadline_at),
                deadline_label = COALESCE(?, deadline_label),
                processed_at = ?
            WHERE item_hash = ?
            """,
            (
                1 if relevant else 0,
                topic_slug,
                title_zh.strip(),
                summary_zh.strip(),
                max(1, min(5, importance)),
                _to_iso(deadline_at),
                deadline_label,
                now_iso,
                item_hash,
            ),
        )
        self._conn.commit()

    def get_items_for_digest(self, digest_date: str, lookback_hours: int = 36) -> list[StoredItem]:
        """Fetch relevant processed items not yet published on a previous day."""
        cutoff = _to_iso(datetime.now(timezone.utc) - timedelta(hours=lookback_hours))
        rows = self._conn.execute(
            """
            SELECT * FROM items
            WHERE relevant = 1
              AND processed_at IS NOT NULL
              AND topic_slug IS NOT NULL
              AND (published_date IS NULL OR published_date = ?)
              AND (published_at >= ? OR source_id = 'birthdays')
            ORDER BY importance DESC, published_at DESC
            """,
            (digest_date, cutoff),
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def get_upcoming_deadlines(
        self, start_utc: datetime, end_utc: datetime
    ) -> list[StoredItem]:
        """Fetch items whose deadline falls within [start_utc, end_utc] for T-1 reminders."""
        rows = self._conn.execute(
            """
            SELECT * FROM items
            WHERE relevant = 1
              AND deadline_at IS NOT NULL
              AND deadline_at >= ?
              AND deadline_at <= ?
            ORDER BY deadline_at ASC
            """,
            (_to_iso(start_utc), _to_iso(end_utc)),
        ).fetchall()
        return [self._row_to_item(r) for r in rows]

    def mark_items_published(self, item_hashes: Iterable[str], digest_date: str) -> None:
        hashes = list(item_hashes)
        if not hashes:
            return
        self._conn.executemany(
            "UPDATE items SET published_date = ? WHERE item_hash = ?",
            [(digest_date, h) for h in hashes],
        )
        self._conn.commit()

    def record_publication(
        self,
        *,
        digest_date: str,
        topic_slug: str,
        idempotency_key: str,
        status: str,
        notification_id: str | None = None,
        accounts: int | None = None,
        error: str | None = None,
    ) -> None:
        now_iso = _to_iso(datetime.now(timezone.utc))
        self._conn.execute(
            """
            INSERT INTO publications (
                digest_date, topic_slug, idempotency_key, notification_id,
                status, accounts, error, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(idempotency_key) DO UPDATE SET
                notification_id = COALESCE(excluded.notification_id, publications.notification_id),
                status = excluded.status,
                accounts = COALESCE(excluded.accounts, publications.accounts),
                error = excluded.error
            """,
            (
                digest_date,
                topic_slug,
                idempotency_key,
                notification_id,
                status,
                accounts,
                error,
                now_iso,
            ),
        )
        self._conn.commit()

    def record_collector_run(
        self, collector_id: str, *, item_count: int, error: str | None = None
    ) -> int:
        """Record collector outcome and return updated consecutive_failures count."""
        now_iso = _to_iso(datetime.now(timezone.utc))
        existing = self._conn.execute(
            "SELECT consecutive_failures, last_success_at FROM collector_runs WHERE collector_id = ?",
            (collector_id,),
        ).fetchone()
        if error:
            failures = (int(existing["consecutive_failures"]) if existing else 0) + 1
            last_success = existing["last_success_at"] if existing else None
        else:
            failures = 0
            last_success = now_iso

        self._conn.execute(
            """
            INSERT INTO collector_runs (
                collector_id, last_run_at, last_success_at,
                last_item_count, consecutive_failures, last_error
            ) VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(collector_id) DO UPDATE SET
                last_run_at = excluded.last_run_at,
                last_success_at = excluded.last_success_at,
                last_item_count = excluded.last_item_count,
                consecutive_failures = excluded.consecutive_failures,
                last_error = excluded.last_error
            """,
            (collector_id, now_iso, last_success, item_count, failures, error),
        )
        self._conn.commit()
        return failures

    def get_collector_health(self) -> list[dict[str, object]]:
        rows = self._conn.execute(
            "SELECT * FROM collector_runs ORDER BY collector_id ASC"
        ).fetchall()
        return [dict(r) for r in rows]
