from __future__ import annotations

import argparse
import logging
import subprocess
import sys
from datetime import datetime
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
from gbpush.digest import build_daily_digests
from gbpush.llm import ItemProcessor
from gbpush.meowpush import MeowPushChannelClient
from gbpush.site_builder import build_static_site
from gbpush.storage import Storage

logger = logging.getLogger("gbpush")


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


def cmd_collect(config: AppConfig, storage: Storage, now: datetime) -> int:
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

    if failed_alerts and config.meowpush.alert_key:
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


def cmd_build_site(config: AppConfig, storage: Storage, now: datetime, lookback_hours: int) -> list:
    digest_date = now.astimezone(config.tz).strftime("%Y-%m-%d")
    digests = build_daily_digests(config, storage, now=now, lookback_hours=lookback_hours)
    daily_file = build_static_site(config, digests, digest_date=digest_date, now=now)
    logger.info("已生成静态日报页：%s", daily_file)
    return digests


def cmd_publish_site(config: AppConfig) -> None:
    script = config.root_dir / "scripts" / "publish_gh_pages.sh"
    if not script.exists():
        logger.warning("未找到发布脚本：%s", script)
        return
    subprocess.run(["bash", str(script), str(config.site_dir)], check=True, cwd=config.root_dir)


def cmd_push(
    config: AppConfig,
    storage: Storage,
    digests: list,
    *,
    dry_run: bool,
    revision: int,
) -> None:
    with MeowPushChannelClient(config.meowpush) as client:
        for digest in digests:
            res = client.publish_digest(digest, revision=revision, dry_run=dry_run)
            logger.info(
                "[%s] status=%s entries=%d id=%s err=%s",
                digest.topic.slug,
                res.status,
                len(digest.entries),
                res.notification_id or "-",
                res.error or "-",
            )
            if dry_run and digest.entries:
                print(f"\n{'=' * 56}\n{digest.title}\n{'-' * 56}\n{digest.body}\nURL: {digest.url}")
            if not dry_run and res.status in ("accepted", "error"):
                storage.record_publication(
                    digest_date=digest.digest_date,
                    topic_slug=digest.topic.slug,
                    idempotency_key=res.idempotency_key or "",
                    status=res.status,
                    notification_id=res.notification_id,
                    accounts=res.accounts,
                    error=res.error,
                )
            if not dry_run and res.status == "accepted" and not digest.topic.is_overview:
                storage.mark_items_published(
                    [e.item_hash for e in digest.entries if not e.is_deadline_reminder],
                    digest.digest_date,
                )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="gbpush",
        description="少女乐队资讯聚合与 MeowPush 分话题每日推送 CLI",
    )
    parser.add_argument("--root", default=None, help="项目根目录（默认当前工作目录）")
    parser.add_argument("--log-level", default="INFO", help="日志级别（INFO/DEBUG/WARNING）")

    sub = parser.add_subparsers(dest="command", required=True)

    p_collect = sub.add_parser("collect", help="运行已启用的采集器")
    p_collect.add_argument("--date", default=None, help="指定日期 YYYY-MM-DD（默认今日）")

    sub.add_parser("process", help="对未处理条目执行 LLM 翻译/分类/摘要（或规则降级）")

    p_site = sub.add_parser("build-site", help="生成每日静态日报 HTML 站点")
    p_site.add_argument("--date", default=None, help="指定日期 YYYY-MM-DD")
    p_site.add_argument("--lookback-hours", type=int, default=36, help="纳入日报的回溯小时数")

    p_push = sub.add_parser("push", help="推送当日各话题摘要至 MeowPush 频道")
    p_push.add_argument("--date", default=None, help="指定日期 YYYY-MM-DD")
    p_push.add_argument("--lookback-hours", type=int, default=36, help="纳入日报的回溯小时数")
    p_push.add_argument("--revision", type=int, default=1, help="幂等版本号（重发修订版时递增）")
    p_push.add_argument("--dry-run", action="store_true", help="仅预览推送内容，不真实调用 API")

    p_daily = sub.add_parser("run-daily", help="执行完整每日流水线（采集→处理→建站→发布→推送）")
    p_daily.add_argument("--date", default=None, help="指定日期 YYYY-MM-DD")
    p_daily.add_argument("--lookback-hours", type=int, default=36, help="纳入日报的回溯小时数")
    p_daily.add_argument("--revision", type=int, default=1, help="幂等版本号")
    p_daily.add_argument("--dry-run", action="store_true", help="演练模式：建站并打印推送预览，不真实推送")
    p_daily.add_argument("--no-publish-site", action="store_true", help="跳过 gh-pages 发布脚本")

    sub.add_parser("health", help="查看各采集器最近运行健康状态")

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    config = load_config(args.root)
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
            cmd_push(config, storage, digests, dry_run=args.dry_run, revision=args.revision)
        elif args.command == "run-daily":
            now = _parse_now(args.date, config)
            cmd_collect(config, storage, now)
            cmd_process(config, storage)
            digests = cmd_build_site(config, storage, now, args.lookback_hours)
            if config.enable_gh_pages_publish and not args.dry_run and not args.no_publish_site:
                cmd_publish_site(config)
            cmd_push(config, storage, digests, dry_run=args.dry_run, revision=args.revision)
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
