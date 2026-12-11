from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

import httpx

from gbpush.config import AppConfig
from gbpush.models import StoredItem
from gbpush.storage import Storage

logger = logging.getLogger(__name__)

VALID_VERTICAL_TOPICS = {
    "official_live",
    "fan_live",
    "music_anime",
    "merch_collab",
    "game",
    "birthday",
    "social_fanwork",
}


def rule_based_classify(item: StoredItem) -> dict[str, Any]:
    """Deterministic fallback classifier used when LLM_API_KEY is unset or unavailable."""
    if item.source_id == "birthdays":
        return {
            "relevant": True,
            "topic_slug": "birthday",
            "title_zh": item.title_raw,
            "summary_zh": item.summary_raw or item.title_raw,
            "importance": item.importance,
            "deadline_at": None,
            "deadline_label": None,
        }

    text = f"{item.title_raw} {item.summary_raw} {item.category_hint}".lower()
    cat = item.category_hint.lower()

    topic = item.topic_slug if item.topic_slug in VALID_VERTICAL_TOPICS else None
    if not topic:
        if any(k in text for k in ("邦only", "同人only", "同人 live", "对邦", "同人展", "allcpp")):
            topic = "fan_live"
        elif any(k in cat for k in ("リリース", "cd", "音楽", "アニメ")) or any(
            k in text
            for k in (
                "リリース",
                "album",
                "single",
                "アルバム",
                "シングル",
                "lp盤",
                "配信",
                "mv",
                "映画",
                "劇場版",
                "アニメ",
                "ムビチケ",
                "新番",
                "专辑",
                "单曲",
            )
        ):
            topic = "music_anime"
        elif "tv live" in text or "生放送" in text:
            topic = "social_fanwork"
        elif any(
            k in text
            for k in (
                "グッズ",
                "コラボ",
                "カフェ",
                "animate cafe",
                "快闪",
                "ポップアップ",
                "pop up",
                "フィギュア",
                "ねんどろいど",
                "gsc",
                "good smile",
                "ぬい",
                "再販",
                "再版",
                "スカジャン",
                "周边",
                "联动",
                "キャンペーン",
            )
        ):
            topic = "merch_collab"
        elif any(
            k in text
            for k in (
                "live",
                "ライブ",
                "tour",
                "ツアー",
                "公演",
                "チケット",
                "先行",
                "抽選",
                "抽选",
                "抢票",
                "开票",
                "フェスティバル",
                "festival",
            )
        ):
            topic = "official_live"
        elif any(
            k in text
            for k in (
                "our notes",
                "アワーノーツ",
                "ガルパ",
                "bestdori",
                "老邦",
                "卡池",
                "ガチャ",
                "手游",
                "だんらんtv",
            )
        ):
            topic = "game"
        else:
            topic = "social_fanwork"

    summary = item.summary_raw.strip() or f"来源：{item.source_name}"
    return {
        "relevant": True,
        "topic_slug": topic,
        "title_zh": item.title_raw[:64],
        "summary_zh": summary[:140],
        "importance": item.importance,
        "deadline_at": None,
        "deadline_label": None,
    }


def _extract_json_block(text: str) -> Any:
    cleaned = text.strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", cleaned, re.S)
    if fence:
        cleaned = fence.group(1).strip()
    return json.loads(cleaned)


def _parse_optional_iso(val: Any) -> datetime | None:
    if not val or not isinstance(val, str):
        return None
    try:
        dt = datetime.fromisoformat(val.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


class ItemProcessor:
    def __init__(self, config: AppConfig, *, http_client: httpx.Client | None = None) -> None:
        self.config = config
        self._client = http_client

    def process_pending(self, storage: Storage, *, batch_size: int = 10) -> int:
        pending = storage.get_unprocessed_items(limit=120)
        if not pending:
            return 0

        # Birthdays & structured Bestdori events don't need LLM cost
        direct_items: list[StoredItem] = []
        llm_candidates: list[StoredItem] = []
        for item in pending:
            if item.source_id == "birthdays" or item.source_id.startswith("bestdori_"):
                direct_items.append(item)
            else:
                llm_candidates.append(item)

        processed = 0
        for item in direct_items:
            res = rule_based_classify(item)
            storage.update_processed_item(
                item.item_hash,
                relevant=bool(res["relevant"]),
                topic_slug=res["topic_slug"],
                title_zh=str(res["title_zh"]),
                summary_zh=str(res["summary_zh"]),
                importance=int(res["importance"]),
            )
            processed += 1

        if not llm_candidates:
            return processed

        if not self.config.llm.enabled:
            logger.info("未配置 LLM_API_KEY，使用规则模式处理 %d 条资讯", len(llm_candidates))
            for item in llm_candidates:
                res = rule_based_classify(item)
                storage.update_processed_item(
                    item.item_hash,
                    relevant=bool(res["relevant"]),
                    topic_slug=res["topic_slug"],
                    title_zh=str(res["title_zh"]),
                    summary_zh=str(res["summary_zh"]),
                    importance=int(res["importance"]),
                )
                processed += 1
            return processed

        for start in range(0, len(llm_candidates), batch_size):
            chunk = llm_candidates[start : start + batch_size]
            try:
                results = self._call_llm_batch(chunk)
            except Exception as exc:
                logger.warning("LLM 批处理失败，降级规则分类: %s", exc)
                results = {item.item_hash: rule_based_classify(item) for item in chunk}

            for item in chunk:
                res = results.get(item.item_hash) or rule_based_classify(item)
                slug = res.get("topic_slug")
                if slug not in VALID_VERTICAL_TOPICS:
                    slug = rule_based_classify(item)["topic_slug"]
                storage.update_processed_item(
                    item.item_hash,
                    relevant=bool(res.get("relevant", True)),
                    topic_slug=slug,
                    title_zh=str(res.get("title_zh") or item.title_raw)[:80],
                    summary_zh=str(res.get("summary_zh") or item.summary_raw or item.title_raw)[:200],
                    importance=int(res.get("importance") or item.importance),
                    deadline_at=_parse_optional_iso(res.get("deadline_at")),
                    deadline_label=(
                        str(res.get("deadline_label")).strip()[:60]
                        if res.get("deadline_label")
                        else None
                    ),
                )
                processed += 1

        return processed

    def _call_llm_batch(self, items: list[StoredItem]) -> dict[str, dict[str, Any]]:
        system_prompt = (
            "你是资深少女乐队情报编辑，负责筛选并翻译关于 BanG Dream!（含 MyGO!!!!!、Ave Mujica、"
            "Our Notes 等全系列）、GIRLS BAND CRY、孤独摇滚！的资讯。\n"
            "请严格返回 JSON 数组，每个元素对应输入的一条资讯，包含字段：\n"
            "- id: 输入的 item_hash\n"
            "- relevant: boolean（与上述三大少女乐队企划无关、无实质内容的纯水贴为 false）\n"
            "- topic_slug: 只能是 official_live / fan_live / music_anime / merch_collab / game / birthday / social_fanwork 之一\n"
            "按帖子的实际内容选话题。声优账号与企划的关联只能用于理解来源，"
            "个人日常、声优的其他作品与个人营业若与上述企划无关，设 relevant=false。\n"
            "有关企划的声优动态和有实质内容的幕后分享归 social_fanwork，"
            "企划官方演出、活动与票务归 official_live，音乐发行与动画消息归 music_anime，"
            "企划周边和商业联动归 merch_collab。只有明确的邦 Only、同人展、同人演出或民间对邦归 fan_live。\n"
            "- title_zh: 精炼中文标题（不超过 36 字，保留关键乐队/角色名和日期）\n"
            "- summary_zh: 简明中文摘要（不超过 80 字，涉及时间务必注明 JST 或北京时间，禁止编造价格/日期）\n"
            "- importance: 1-5 整数（5=重磅新企划/大型Live/动画定档，4=抽选开票/重要周边联动/新专辑，3=常规官方资讯，2=次要动态）\n"
            "- deadline_at: 如包含明确的抽选/预约/发售截止时间，输出 ISO-8601 带时区字符串（如 2026-12-14T23:59:00+09:00），否则 null\n"
            "- deadline_label: 如存在 deadline_at，写简短说明（如「先行抽选截止」），否则 null\n"
            "仅输出合法 JSON 数组，不要额外解释。"
        )
        user_payload = [
            {
                "id": it.item_hash,
                "source": it.source_name,
                "franchise": it.franchise,
                "category_hint": it.category_hint,
                "published_at": it.published_at.isoformat(),
                "title": it.title_raw,
                "summary": it.summary_raw[:240],
                "url": it.url,
            }
            for it in items
        ]

        own = self._client is None
        client = self._client or httpx.Client(timeout=self.config.llm.timeout_seconds)
        try:
            resp = client.post(
                f"{self.config.llm.api_base}/chat/completions",
                headers={
                    "Authorization": f"Bearer {self.config.llm.api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": self.config.llm.model,
                    "temperature": 0.2,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
                    ],
                },
            )
            resp.raise_for_status()
            data = resp.json()
        finally:
            if own:
                client.close()

        content = data["choices"][0]["message"]["content"]
        parsed = _extract_json_block(content)
        if not isinstance(parsed, list):
            raise ValueError("LLM response is not a JSON list")
        return {str(row["id"]): row for row in parsed if isinstance(row, dict) and "id" in row}
