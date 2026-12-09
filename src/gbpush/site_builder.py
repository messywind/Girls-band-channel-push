from __future__ import annotations

from datetime import datetime
from pathlib import Path

from jinja2 import Environment, select_autoescape

from gbpush.config import AppConfig
from gbpush.models import TopicDigest

DAILY_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>少女乐队每日情报 · {{ digest_date }}</title>
  <style>
    :root {
      color-scheme: light dark;
      --bg: #f8f9fb;
      --card: #ffffff;
      --text: #181a1f;
      --muted: #5c6370;
      --border: #e5e7eb;
      --accent: #e11d74;
      --badge-bg: #fce7f3;
      --badge-fg: #9d174d;
      --warn-bg: #fef3c7;
      --warn-fg: #92400e;
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #0f1117;
        --card: #171a23;
        --text: #f3f4f6;
        --muted: #9ca3af;
        --border: #262b38;
        --accent: #f472b6;
        --badge-bg: #3b172a;
        --badge-fg: #fbcfe8;
        --warn-bg: #3a290c;
        --warn-fg: #fde68a;
      }
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.6;
    }
    .wrap { max-width: 860px; margin: 0 auto; padding: 20px 16px 64px; }
    header { margin-bottom: 24px; border-bottom: 1px solid var(--border); padding-bottom: 16px; }
    header h1 { margin: 0 0 6px; font-size: 1.55rem; }
    .meta { color: var(--muted); font-size: 0.9rem; }
    nav.pills { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 14px; }
    nav.pills a {
      text-decoration: none; font-size: 0.85rem; padding: 5px 11px;
      border-radius: 999px; border: 1px solid var(--border);
      background: var(--card); color: var(--text);
    }
    nav.pills a:hover { border-color: var(--accent); color: var(--accent); }
    section.topic { margin-top: 28px; scroll-margin-top: 16px; }
    section.topic h2 { font-size: 1.2rem; margin: 0 0 12px; display: flex; align-items: center; gap: 8px; }
    .count { font-size: 0.8rem; color: var(--muted); font-weight: 400; }
    .card {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 12px; padding: 14px 16px; margin-bottom: 12px;
    }
    .card-head { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 6px; font-size: 0.78rem; }
    .badge {
      padding: 2px 8px; border-radius: 6px;
      background: var(--badge-bg); color: var(--badge-fg); font-weight: 600;
    }
    .badge.warn { background: var(--warn-bg); color: var(--warn-fg); }
    .badge.source { background: transparent; border: 1px solid var(--border); color: var(--muted); font-weight: 400; }
    .card h3 { margin: 4px 0 6px; font-size: 1rem; }
    .card h3 a { color: var(--text); text-decoration: none; }
    .card h3 a:hover { color: var(--accent); text-decoration: underline; }
    .summary { margin: 0 0 8px; color: var(--muted); font-size: 0.92rem; }
    .origin { font-size: 0.84rem; color: var(--accent); text-decoration: none; }
    .origin:hover { text-decoration: underline; }
    footer { margin-top: 48px; padding-top: 16px; border-top: 1px solid var(--border); color: var(--muted); font-size: 0.82rem; }
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <h1>🎸 少女乐队每日情报 · {{ digest_date }}</h1>
      <div class="meta">
        覆盖企划：BanG Dream! 全系列 / GIRLS BAND CRY / 孤独摇滚！ · 生成时间：{{ generated_at }}
        · <a class="origin" href="../../">返回历史归档</a>
      </div>
      <nav class="pills">
        {% for d in vertical_digests %}
          {% if d.entries %}
          <a href="#{{ d.topic.slug }}">{{ d.topic.name }} ({{ d.entries|length }})</a>
          {% endif %}
        {% endfor %}
      </nav>
    </header>

    {% for d in vertical_digests %}
      {% if d.entries %}
      <section class="topic" id="{{ d.topic.slug }}">
        <h2>{{ d.topic.name }} <span class="count">{{ d.entries|length }} 条</span></h2>
        {% for item in d.entries %}
        <article class="card">
          <div class="card-head">
            <span class="badge">{{ item.franchise }}</span>
            {% if item.is_deadline_reminder %}
            <span class="badge warn">🔥 即将截止</span>
            {% endif %}
            <span class="badge source">{{ item.source_name }}</span>
          </div>
          <h3><a href="{{ item.url }}" target="_blank" rel="noopener noreferrer">{{ item.title }}</a></h3>
          {% if item.summary %}
          <p class="summary">{{ item.summary }}</p>
          {% endif %}
          <a class="origin" href="{{ item.url }}" target="_blank" rel="noopener noreferrer">查看原文 →</a>
        </article>
        {% endfor %}
      </section>
      {% endif %}
    {% endfor %}

    {% if total_entries == 0 %}
    <div class="card">
      <p class="summary">今日暂无收录到新的少女乐队动态。</p>
    </div>
    {% endif %}

    <footer>
      信息采集自各官方站点及公开平台，重要演出时间、抽选截止日期与票价请务必点击原文核对。
      由 Girls-band-channel-push 自动生成并通过 MeowPush 频道推送。
    </footer>
  </div>
</body>
</html>
"""

INDEX_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>少女乐队情报推送站 · 历史归档</title>
  <style>
    :root {
      color-scheme: light dark;
      --bg: #f8f9fb; --card: #ffffff; --text: #181a1f;
      --muted: #5c6370; --border: #e5e7eb; --accent: #e11d74;
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #0f1117; --card: #171a23; --text: #f3f4f6;
        --muted: #9ca3af; --border: #262b38; --accent: #f472b6;
      }
    }
    body {
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", sans-serif;
      background: var(--bg); color: var(--text); line-height: 1.6;
    }
    .wrap { max-width: 720px; margin: 0 auto; padding: 28px 16px 64px; }
    h1 { margin: 0 0 8px; font-size: 1.6rem; }
    .sub { color: var(--muted); margin-bottom: 24px; }
    ul { list-style: none; padding: 0; margin: 0; }
    li {
      background: var(--card); border: 1px solid var(--border);
      border-radius: 10px; margin-bottom: 10px;
    }
    li a {
      display: flex; justify-content: space-between; align-items: center;
      padding: 14px 16px; color: var(--text); text-decoration: none; font-weight: 600;
    }
    li a:hover { color: var(--accent); }
    .arrow { color: var(--accent); }
  </style>
</head>
<body>
  <div class="wrap">
    <h1>🎸 少女乐队情报推送站</h1>
    <p class="sub">BanG Dream! 全系列 · GIRLS BAND CRY · 孤独摇滚！每日精选归档（配套 MeowPush 分话题订阅推送）</p>
    <ul>
      {% for date_str in dates %}
      <li>
        <a href="./daily/{{ date_str }}/">
          <span>{{ date_str }} 少女乐队每日情报</span>
          <span class="arrow">阅读 →</span>
        </a>
      </li>
      {% endfor %}
    </ul>
  </div>
</body>
</html>
"""


def build_static_site(
    config: AppConfig,
    digests: list[TopicDigest],
    *,
    digest_date: str,
    now: datetime,
) -> Path:
    env = Environment(autoescape=select_autoescape(["html", "xml"]))
    daily_tpl = env.from_string(DAILY_TEMPLATE)
    index_tpl = env.from_string(INDEX_TEMPLATE)

    vertical_digests = [d for d in digests if not d.topic.is_overview]
    total_entries = sum(len(d.entries) for d in vertical_digests)

    daily_dir = config.site_dir / "daily" / digest_date
    daily_dir.mkdir(parents=True, exist_ok=True)
    daily_html = daily_tpl.render(
        digest_date=digest_date,
        generated_at=now.astimezone(config.tz).strftime("%Y-%m-%d %H:%M %Z"),
        vertical_digests=vertical_digests,
        total_entries=total_entries,
    )
    daily_file = daily_dir / "index.html"
    daily_file.write_text(daily_html, encoding="utf-8")

    # Rebuild archive index from existing daily directories
    daily_root = config.site_dir / "daily"
    dates = sorted(
        [p.name for p in daily_root.iterdir() if p.is_dir() and (p / "index.html").exists()],
        reverse=True,
    )
    index_html = index_tpl.render(dates=dates[:60])
    (config.site_dir / "index.html").write_text(index_html, encoding="utf-8")
    (config.site_dir / ".nojekyll").write_text("", encoding="utf-8")
    return daily_file
