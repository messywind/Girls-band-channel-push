from __future__ import annotations

import argparse
import fcntl
import hashlib
import logging
import subprocess
import sys
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gbpush.collectors import (
    BestdoriCollector,
    BirthdayCollector,
    OfficialSitesCollector,
    OurNotesCollector,
    RSSFeedCollector,
)
from gbpush.collectors.base import BaseCollector
from gbpush.config import AppConfig, load_config
from gbpush.digest import build_daily_digests, build_realtime_digests, format_topic_message
from gbpush.llm import ItemProcessor
from gbpush.meowpush import MeowPushChannelClient, build_channel_content, daily_idempotency_key
from gbpush.models import PublishResult, RealtimeBatch, TopicDigest
from gbpush.site_builder import build_static_site
from gbpush.storage import DEFAULT_LOOKBACK_HOURS, Storage

logger = logging.getLogger("gbpush")

PUBLISH_SITE_TIMEOUT_SECONDS = 120
MAX_REALTIME_BATCH_ATTEMPTS = 6
# MeowPush enforces 20 publications / rolling 24h per channel and 5 / rolling 24h per topic.
# Reserve 3 channel slots for scheduled daily pushes, and 1 topic slot when a topic has upcoming deadlines.
REALTIME_CHANNEL_24H_SOFT_CAP = 17
REALTIME_TOPIC_24H_SOFT_CAP_WITH_DEADLINE = 4
SCHEDULED_BATCH_PREFIX = "scheduled:"


@contextmanager
def _publication_lock(db_path: Path, *, blocking: bool = True) -> Iterator[bool]:
    db_path = db_path.resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with db_path.with_name(f"{db_path.name}-publish.lock").open("a") as lock:
        flags = fcntl.LOCK_EX if blocking else (fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            fcntl.flock(lock, flags)
        except BlockingIOError:
            yield False
            return
        yield True


def _parse_now(date_arg: str | None, config: AppConfig) -> datetime:
    now = datetime.now(config.tz)
    if not date_arg:
        return now
    parsed = datetime.strptime(date_arg, "%Y-%m-%d")
    return parsed.replace(hour=now.hour, minute=now.minute, second=now.second, tzinfo=config.tz)


def _build_collectors(config: AppConfig) -> list[BaseCollector]:
    cfg = config.sources.get("collectors") or {}
    collectors: list[BaseCollector] = []

    bday_cfg = cfg.get("birthdays") or {}
    if bday_cfg.get("enabled", True):
        bday_file = Path(bday_cfg.get("file", "data/birthdays.yaml"))
        if not bday_file.is_absolute():
            bday_file = config.root_dir / bday_file
        collectors.append(BirthdayCollector(bday_file))

    bestdori_cfg = cfg.get("bestdori") or {}
    if bestdori_cfg.get("enabled", True):
        collectors.append(
            BestdoriCollector(
                servers=bestdori_cfg.get("servers", [0, 3]),
                lookback_days=int(bestdori_cfg.get("lookback_days", 2)),
                lookahead_days=int(bestdori_cfg.get("lookahead_days", 3)),
            )
        )

    ournotes_cfg = cfg.get("ournotes") or {}
    if ournotes_cfg.get("enabled", True):
        collectors.append(
            OurNotesCollector(
                wp_api_url=str(
                    ournotes_cfg.get(
                        "wp_api_url", "https://bang-dream-on.bushimo.jp/wp-json/wp/v2/posts"
                    )
                ),
                per_page=int(ournotes_cfg.get("per_page", 12)),
                lookback_days=int(ournotes_cfg.get("lookback_days", 7)),
            )
        )

    sites_cfg = cfg.get("official_sites") or {}
    if sites_cfg.get("enabled", True):
        collectors.append(
            OfficialSitesCollector(
                sites=sites_cfg.get("sites") or [],
                lookback_days=int(sites_cfg.get("lookback_days", 7)),
            )
        )

    rss_cfg = cfg.get("rss_feeds") or {}
    if rss_cfg.get("enabled", True):
        collectors.append(
            RSSFeedCollector(
                feeds=rss_cfg.get("feeds") or [],
                lookback_hours=int(rss_cfg.get("lookback_hours", 36)),
            )
        )

    return collectors


def cmd_collect(
    config: AppConfig, storage: Storage, now: datetime, *, send_alerts: bool = True
) -> int:
    collectors = _build_collectors(config)
    total_inserted = 0
    failed_alerts: list[str] = []

    for collector in collectors:
        try:
            items = collector.collect(now)
            inserted, skipped = storage.upsert_raw_items(items)
            storage.record_collector_run(collector.collector_id, item_count=len(items))
            total_inserted += inserted
            logger.info(
                "[%s] 抓取 %d 条（新增 %d，去重跳过 %d）",
                collector.collector_id,
                len(items),
                inserted,
                skipped,
            )
        except Exception as exc:
            failures = storage.record_collector_run(
                collector.collector_id, item_count=0, error=str(exc)
            )
            logger.error("[%s] 采集失败（连续第 %d 次）: %s", collector.collector_id, failures, exc)
            if failures >= 3:
                failed_alerts.append(f"• {collector.collector_id}: 连续失败 {failures} 次 ({exc})")

    if send_alerts and failed_alerts and config.meowpush.alert_key:
        with MeowPushChannelClient(config.meowpush) as client:
            client.send_owner_alert(
                "Girls-band-push 采集器告警",
                "\n".join(failed_alerts),
            )
    return total_inserted


def cmd_process(config: AppConfig, storage: Storage) -> int:
    processor = ItemProcessor(config)
    count = processor.process_pending(storage)
    logger.info("完成处理 %d 条待分类/翻译资讯", count)
    return count


def cmd_build_site(
    config: AppConfig,
    storage: Storage,
    now: datetime,
    lookback_hours: int,
    *,
    hybrid: bool = False,
    include_item_hashes: Iterable[str] | None = None,
) -> list[TopicDigest]:
    digest_date = now.astimezone(config.tz).strftime("%Y-%m-%d")
    item_hashes = set(include_item_hashes or ())
    for batch in storage.get_realtime_batches().values():
        if batch.digest.digest_date == digest_date:
            item_hashes.update(entry.item_hash for entry in batch.digest.entries)
    digests = build_daily_digests(
        config, storage, now=now, lookback_hours=lookback_hours, hybrid=hybrid
    )
    site_digests = digests
    if item_hashes:
        site_digests = build_daily_digests(
            config, storage, now=now, lookback_hours=lookback_hours,
            hybrid=hybrid, include_item_hashes=item_hashes,
        )
    daily_file = build_static_site(config, site_digests, digest_date=digest_date, now=now)
    logger.info("已生成静态日报页：%s", daily_file)
    return digests


def cmd_publish_site(config: AppConfig) -> None:
    script = config.root_dir / "scripts" / "publish_gh_pages.sh"
    if not script.exists():
        logger.warning("未找到发布脚本：%s", script)
        return
    subprocess.run(
        ["bash", str(script), str(config.site_dir)],
        check=True,
        cwd=config.root_dir,
        timeout=PUBLISH_SITE_TIMEOUT_SECONDS,
    )


def cmd_push(
    config: AppConfig,
    storage: Storage,
    digests: list[TopicDigest],
    *,
    dry_run: bool,
    revision: int,
    persist_scheduled_retries: bool = False,
) -> bool:
    success = True
    queued = (
        {
            batch.idempotency_key: (key, batch)
            for key, batch in storage.get_realtime_batches().items()
            if key.startswith(SCHEDULED_BATCH_PREFIX)
        }
        if persist_scheduled_retries
        else {}
    )
    alerts: list[str] = []
    with MeowPushChannelClient(
        config.meowpush, last_accepted_at=storage.last_accepted_publication()
    ) as client:
        for digest in digests:
            idem_key = daily_idempotency_key(digest, revision)
            if not dry_run and storage.publication_accepted(idem_key):
                continue
            pending = queued.get(idem_key)
            if (
                pending is None
                and persist_scheduled_retries
                and (digest.entries or digest.topic.push_when_empty)
            ):
                publication = client.prepare_publication(digest)
                if publication is not None:
                    pending = (
                        f"{SCHEDULED_BATCH_PREFIX}{idem_key}",
                        RealtimeBatch(
                            digest=digest,
                            idempotency_key=idem_key,
                            publication=publication,
                            can_refresh=True,
                        ),
                    )
            if pending is None:
                res = client.publish_digest(digest, revision=revision, dry_run=dry_run)
                _record_result(storage, digest, res)
                success = success and res.status != "error"
            else:
                status, alert = _publish_queued_batch(config, storage, client, *pending)
                success = success and status != "error"
                if alert:
                    alerts.append(alert)
        if alerts and config.meowpush.alert_key:
            client.send_owner_alert("Girls-band-push 定时推送告警", "\n".join(alerts))
    return success


def _record_result(
    storage: Storage,
    digest: TopicDigest,
    res: PublishResult,
    *,
    realtime: bool | str = False,
) -> None:
    logger.info(
        "[%s] status=%s entries=%d id=%s err=%s",
        digest.topic.slug,
        res.status,
        len(digest.entries),
        res.notification_id or "-",
        res.error or "-",
    )
    if res.status == "dry_run" and digest.entries:
        print(f"\n{'=' * 56}\n{digest.title}\n{'-' * 56}\n{digest.body}\nURL: {digest.url}")
    if res.status in ("accepted", "error") and res.idempotency_key:
        storage.record_publication(
            digest_date=digest.digest_date,
            topic_slug=digest.topic.slug,
            idempotency_key=res.idempotency_key,
            status=res.status,
            notification_id=res.notification_id,
            accounts=res.accounts,
            error=res.error,
            item_hashes=(
                e.item_hash
                for e in digest.entries
                if not e.is_deadline_reminder and not digest.topic.is_overview
            ),
            complete_realtime_batch=realtime,
        )


def _scheduled_digests(
    config: AppConfig, digests: list[TopicDigest], scheduled: str
) -> list[TopicDigest]:
    if scheduled == "birthday":
        return [d for d in digests if d.topic.slug == "birthday"]

    selected: list[TopicDigest] = []
    for digest in digests:
        if digest.topic.is_overview:
            selected.append(digest)
            continue
        reminders = [entry for entry in digest.entries if entry.is_deadline_reminder]
        if reminders:
            selected.append(
                format_topic_message(digest.digest_date, digest.topic, reminders, digest.url, config.tz)
            )
    return selected


def _refresh_scheduled_batch(
    config: AppConfig, batch: RealtimeBatch, now: datetime
) -> bool:
    digest = batch.digest
    entries = [
        entry for entry in digest.entries
        if not entry.is_deadline_reminder or entry.deadline_at is None or entry.deadline_at > now
    ]
    if len(entries) == len(digest.entries):
        return True
    if not entries or not batch.can_refresh:
        return False

    batch.digest = format_topic_message(digest.digest_date, digest.topic, entries, digest.url, config.tz)
    batch.publication.content = build_channel_content(
        title=batch.digest.title, body=batch.digest.body,
        url=batch.digest.url, image=batch.digest.image_url,
    )
    return True


def _publish_queued_batch(
    config: AppConfig,
    storage: Storage,
    client: MeowPushChannelClient,
    batch_key: str,
    batch: RealtimeBatch,
) -> tuple[str | None, str | None]:
    now = datetime.now(timezone.utc)
    scheduled = batch_key.startswith(SCHEDULED_BATCH_PREFIX)
    send_before = None
    can_refresh = batch.can_refresh
    if scheduled:
        if storage.publication_accepted(batch.idempotency_key):
            storage.delete_realtime_batch(batch_key)
            return None, None
        if not _refresh_scheduled_batch(config, batch, now):
            storage.delete_realtime_batch(batch_key)
            logger.info("[%s] 截止提醒已过期，移除原定时批次", batch.digest.topic.slug)
            return None, None
        send_before = min(
            (e.deadline_at for e in batch.digest.entries if e.is_deadline_reminder and e.deadline_at),
            default=None,
        )

    if batch.retry_at and now < batch.retry_at:
        return None, None

    if scheduled:
        # A crash after submission leaves the exact request on disk with an unknown outcome.
        batch.can_refresh = False
        storage.save_realtime_batch(batch, batch_key=batch_key)
    res = client.publish_digest(
        batch.digest, idempotency_key=batch.idempotency_key,
        publication=batch.publication, send_before=send_before,
    )
    _record_result(storage, batch.digest, res, realtime=batch_key)
    if res.status not in {"error", "expired"}:
        return res.status, None

    batch.can_refresh = can_refresh and res.definitely_rejected
    slug = batch.digest.topic.slug
    if res.status == "expired":
        if _refresh_scheduled_batch(config, batch, datetime.now(timezone.utc)):
            storage.save_realtime_batch(batch, batch_key=batch_key)
        else:
            storage.delete_realtime_batch(batch_key)
        return None, None
    if res.retry_after is not None:
        batch.retry_at = datetime.now(timezone.utc) + timedelta(seconds=res.retry_after)
        storage.save_realtime_batch(batch, batch_key=batch_key)
        return "error", None

    first_failure = batch.first_failed_at is None
    batch.first_failed_at = batch.first_failed_at or now
    batch.retry_at = None
    if res.auth_error:
        logger.error("[%s] 凭据缺失或鉴权失败，保留原批次: %s", slug, res.error)
        storage.save_realtime_batch(batch, batch_key=batch_key)
        return "error", f"• {slug}: {res.error}" if first_failure else None
    batch.attempts += 1
    if res.retryable and batch.attempts < MAX_REALTIME_BATCH_ATTEMPTS:
        storage.save_realtime_batch(batch, batch_key=batch_key)
        return "error", None

    logger.error("[%s] 无法继续重试，移除待发批次: %s", slug, res.error)
    if scheduled:
        storage.delete_realtime_batch(batch_key)
    else:
        storage.drop_realtime_batch(batch, batch_key=batch_key)
    return "error", f"• {slug}: {res.error}"


def cmd_run_realtime(
    config: AppConfig,
    storage: Storage,
    *,
    dry_run: bool,
    no_publish_site: bool,
) -> bool:
    now = datetime.now(config.tz)
    started_at = storage.get_realtime_started_at()
    cmd_collect(config, storage, now, send_alerts=not dry_run)
    if not dry_run and started_at is None:
        # Record start timestamp AFTER first collection so historical items fetched during
        # the initial run do not bypass the 36-hour lookback window via `created_at > started_at`.
        storage.start_realtime(datetime.now(timezone.utc))
    cmd_process(config, storage)
    digests = build_realtime_digests(config, storage, now=now, started_at=started_at)
    if dry_run:
        if digests:
            extra_hashes = [e.item_hash for d in digests for e in d.entries]
            cmd_build_site(
                config,
                storage,
                now,
                DEFAULT_LOOKBACK_HOURS,
                hybrid=True,
                include_item_hashes=extra_hashes,
            )
        return cmd_push(config, storage, digests, dry_run=True, revision=1)

    batches = storage.get_realtime_batches()
    fresh_digests = [d for d in digests if d.topic.slug not in batches]
    if not fresh_digests and not batches:
        logger.info("没有待推送的新资讯")
        return True

    success = True
    with MeowPushChannelClient(
        config.meowpush, last_accepted_at=storage.last_accepted_publication()
    ) as client:
        new_batches: list[RealtimeBatch] = []
        for digest in fresh_digests:
            publication = client.prepare_publication(digest)
            if publication is None:
                logger.warning("[%s] 未配置环境变量 %s", digest.topic.slug, digest.topic.env_var)
                continue
            item_hashes = ",".join(sorted(entry.item_hash for entry in digest.entries))
            batch_hash = hashlib.sha256(item_hashes.encode("utf-8")).hexdigest()[:32]
            new_batches.append(
                RealtimeBatch(
                    digest=digest,
                    idempotency_key=f"rt-{digest.topic.slug}-{batch_hash}",
                    publication=publication,
                )
            )

        if new_batches:
            extra_hashes = [e.item_hash for b in new_batches for e in b.digest.entries]
            cmd_build_site(
                config,
                storage,
                now,
                DEFAULT_LOOKBACK_HOURS,
                hybrid=True,
                include_item_hashes=extra_hashes,
            )
            site_published = True
            if config.enable_gh_pages_publish and not no_publish_site:
                try:
                    cmd_publish_site(config)
                except subprocess.SubprocessError as exc:
                    logger.error("发布静态详情页失败，本轮暂不入队新批次（保留历史重试批次）: %s", exc)
                    success = False
                    site_published = False
            if site_published:
                # Commit the request before sending so a restart can retry the exact same payload.
                for batch in new_batches:
                    storage.save_realtime_batch(batch)
                    batches[batch.digest.topic.slug] = batch

        alerts: list[str] = []
        now_utc_start = datetime.now(timezone.utc)
        recent_24h_count = storage.count_accepted_publications_since(
            now_utc_start - timedelta(hours=24)
        )
        upcoming_deadline_topics = {
            item.topic_slug
            for item in storage.get_upcoming_deadlines(
                now_utc_start, now_utc_start + timedelta(hours=30)
            )
            if item.topic_slug
        }
        topic_24h_counts: dict[str, int] = {}

        for batch_key, batch in list(batches.items()):
            now_utc = datetime.now(timezone.utc)
            is_scheduled = batch_key.startswith(SCHEDULED_BATCH_PREFIX)
            slug = batch.digest.topic.slug
            if not is_scheduled:
                if batch.retry_at and now_utc < batch.retry_at:
                    continue
                if recent_24h_count >= REALTIME_CHANNEL_24H_SOFT_CAP:
                    logger.warning(
                        "[%s] 近 24 小时已推送 %d 次（达实时软上限 %d），保留队列为定时日报预留配额",
                        slug,
                        recent_24h_count,
                        REALTIME_CHANNEL_24H_SOFT_CAP,
                    )
                    continue
                if slug in upcoming_deadline_topics:
                    if slug not in topic_24h_counts:
                        topic_24h_counts[slug] = storage.count_accepted_publications_since(
                            now_utc - timedelta(hours=24), topic_slug=slug
                        )
                    if topic_24h_counts[slug] >= REALTIME_TOPIC_24H_SOFT_CAP_WITH_DEADLINE:
                        logger.warning(
                            "[%s] 近 24 小时本话题已推送 %d 次且存在即将截止提醒，保留队列预留 1 次配额",
                            slug,
                            topic_24h_counts[slug],
                        )
                        continue
            status, alert = _publish_queued_batch(config, storage, client, batch_key, batch)
            if status == "accepted":
                recent_24h_count += 1
                if slug in topic_24h_counts:
                    topic_24h_counts[slug] += 1
            elif status == "error":
                success = False
            if alert:
                alerts.append(alert)

        if alerts and config.meowpush.alert_key:
            client.send_owner_alert(
                "Girls-band-push 准实时推送告警",
                "\n".join(alerts),
            )
    return success


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gbpush",
        description="少女乐队资讯聚合与 MeowPush 分话题推送 CLI",
    )
    parser.add_argument("--root", default=None, help="项目根目录（默认当前工作目录）")
    parser.add_argument("--log-level", default="INFO", help="日志级别（INFO/DEBUG/WARNING）")

    sub = parser.add_subparsers(dest="command", required=True)

    p_collect = sub.add_parser("collect", help="运行已启用的采集器")
    p_collect.add_argument("--date", default=None, help="指定日期 YYYY-MM-DD（默认今日）")

    sub.add_parser("process", help="对未处理条目执行 LLM 翻译/分类/摘要（或规则降级）")

    p_site = sub.add_parser("build-site", help="生成每日静态日报 HTML 站点")
    p_site.add_argument("--date", default=None, help="指定日期 YYYY-MM-DD")
    p_site.add_argument("--lookback-hours", type=int, default=DEFAULT_LOOKBACK_HOURS, help="纳入日报的回溯小时数")

    p_push = sub.add_parser("push", help="推送当日各话题摘要至 MeowPush 频道")
    p_push.add_argument("--date", default=None, help="指定日期 YYYY-MM-DD")
    p_push.add_argument("--lookback-hours", type=int, default=DEFAULT_LOOKBACK_HOURS, help="纳入日报的回溯小时数")
    p_push.add_argument("--revision", type=int, default=1, help="幂等版本号（重发修订版时递增）")
    p_push.add_argument("--dry-run", action="store_true", help="仅预览推送内容，不真实调用 API")

    p_daily = sub.add_parser("run-daily", help="执行完整每日流水线（采集→处理→建站→发布→推送）")
    p_daily.add_argument("--date", default=None, help="指定日期 YYYY-MM-DD")
    p_daily.add_argument("--lookback-hours", type=int, default=DEFAULT_LOOKBACK_HOURS, help="纳入日报的回溯小时数")
    p_daily.add_argument("--revision", type=int, default=1, help="幂等版本号")
    p_daily.add_argument("--dry-run", action="store_true", help="演练模式：建站并打印推送预览，不真实推送")
    p_daily.add_argument("--no-publish-site", action="store_true", help="跳过 gh-pages 发布脚本")
    p_daily.add_argument(
        "--scheduled",
        choices=("birthday", "evening"),
        help="配合准实时运行时，只发送生日提醒或晚间总览与截止提醒",
    )

    p_realtime = sub.add_parser("run-realtime", help="采集、处理并按话题合批推送新资讯")
    p_realtime.add_argument("--dry-run", action="store_true", help="预览推送，不调用 MeowPush")
    p_realtime.add_argument("--no-publish-site", action="store_true", help="跳过 gh-pages 发布脚本")

    sub.add_parser("health", help="查看各采集器最近运行健康状态")

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    config = load_config(args.root)
    lock = (
        _publication_lock(config.db_path, blocking=args.command != "run-realtime")
        if args.command in {"collect", "process", "build-site", "push", "run-daily", "run-realtime"}
        else nullcontext(True)
    )
    with lock as acquired:
        if not acquired:
            logger.warning("已有另一推送任务正在运行，跳过本轮 %s", args.command)
            return 0
        with Storage(config.db_path) as storage:
            if args.command == "collect":
                now = _parse_now(args.date, config)
                cmd_collect(config, storage, now)
            elif args.command == "process":
                cmd_process(config, storage)
            elif args.command == "build-site":
                now = _parse_now(args.date, config)
                cmd_build_site(config, storage, now, args.lookback_hours)
            elif args.command == "push":
                now = _parse_now(args.date, config)
                digests = build_daily_digests(
                    config, storage, now=now, lookback_hours=args.lookback_hours
                )
                success = cmd_push(config, storage, digests, dry_run=args.dry_run, revision=args.revision)
                return int(not success)
            elif args.command == "run-daily":
                now = _parse_now(args.date, config)
                cmd_collect(config, storage, now, send_alerts=not args.dry_run)
                cmd_process(config, storage)
                digests = cmd_build_site(
                    config, storage, now, args.lookback_hours, hybrid=bool(args.scheduled)
                )
                if config.enable_gh_pages_publish and not args.dry_run and not args.no_publish_site:
                    cmd_publish_site(config)
                if args.scheduled:
                    digests = _scheduled_digests(config, digests, args.scheduled)
                success = cmd_push(
                    config,
                    storage,
                    digests,
                    dry_run=args.dry_run,
                    revision=args.revision,
                    persist_scheduled_retries=bool(args.scheduled and not args.dry_run),
                )
                return int(not success)
            elif args.command == "run-realtime":
                success = cmd_run_realtime(
                    config,
                    storage,
                    dry_run=args.dry_run,
                    no_publish_site=args.no_publish_site,
                )
                return int(not success)
            elif args.command == "health":
                rows = storage.get_collector_health()
                if not rows:
                    print("暂无采集器运行记录。")
                for r in rows:
                    print(
                        f"{r['collector_id']:16s} | count={r['last_item_count']:3d} "
                        f"| failures={r['consecutive_failures']} | last_run={r['last_run_at']} "
                        f"| err={r['last_error'] or '-'}"
                    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
