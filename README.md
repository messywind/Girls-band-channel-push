# Girls-band-channel-push

少女乐队国内外情报聚合与 **MeowPush 自建频道** 分话题每日推送服务。

- **覆盖企划**：`BanG Dream!` 全系列（含老邦、MyGO!!!!!、Ave Mujica、Our Notes 等） · `GIRLS BAND CRY` · `孤独摇滚！`
- **推送模式**：**MeowPush 分话题精炼摘要 + GitHub Pages 纯静态日报详情页**（完美规避 MeowPush 2,048 字节正文与单跳转链接限制，且前端零密钥暴露）
- **部署架构**：香港 VPS 跑 Docker Compose（自建 `RSSHub` + `Redis` + `gbpush` Worker），本地 SQLite 去重与截止时间追踪

---

## 1. 话题分类（8 个固定话题）

> ⚠️ MeowPush 新增话题不会自动加入存量订阅者列表，建议在上线前于 MeowPush 频道中心一次性建好以下 8 个话题，并把对应的 Topic UUID 填入 `.env`。

| 话题名称 | 环境变量 | 覆盖内容 |
| :--- | :--- | :--- |
| **官方 Live 与票务** | `MEOWPUSH_TOPIC_OFFICIAL_LIVE` | 官方 Live 决定、海外场、抽选/一般发售与 T-1 截止提醒 |
| **邦 Only 与同人 Live** | `MEOWPUSH_TOPIC_FAN_LIVE` | 国内邦 Only、同人展、民间高质量乐队线下 Live（如沪杭对邦） |
| **音乐与动画** | `MEOWPUSH_TOPIC_MUSIC_ANIME` | 新专辑/单曲配信、动画制作决定与番剧/剧场版更新 |
| **周边与联动** | `MEOWPUSH_TOPIC_MERCH_COLLAB` | 企划联动（Animate Cafe、快闪预约）与 GSC 娃娃等周边新品/再版 |
| **手游情报** | `MEOWPUSH_TOPIC_GAME` | *Our Notes* & 老邦手游（GBP）重要活动、卡池与生放送 |
| **生日日历** | `MEOWPUSH_TOPIC_BIRTHDAY` | 声优生日 + 角色生日（当日有生日才推送） |
| **社媒与二创精选** | `MEOWPUSH_TOPIC_SOCIAL_FANWORK` | 声优/官号/优质民间号重点动态、高热度二创精选 |
| **每日精选总览** | `MEOWPUSH_TOPIC_DAILY_OVERVIEW` | 当日全站 Top 精选汇总（适合只想每天收 1 条综合推送的用户） |

---

## 2. 本地快速体验（Dry-Run 演练）

不需要先填任何密钥，本地直接体验完整采集、分类、生成静态日报页与 MeowPush 推送预览：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

# 运行单元测试
pytest

# 执行一次完整演练（抓取真实官网/Bestdori/OurNotes/生日库 → 生成 site/ → 终端预览推送内容）
gbpush run-daily --dry-run
```

生成的静态日报页位于 `site/daily/<YYYY-MM-DD>/index.html`，可直接用浏览器打开预览。

---

## 3. 香港服务器（Docker Compose）部署指南

### 第一步：准备 `.env`

```bash
cp .env.example .env
# 编辑 .env，填入：
# - SITE_BASE_URL（你的 GitHub Pages HTTPS 地址，例如 https://<user>.github.io/Girls-band-channel-push）
# - MEOWPUSH_CHANNEL_KEY（频道中心「发送密钥」中以 mpch 开头的 30 位密钥）
# - MEOWPUSH_TOPIC_*（8 个话题的 UUID）
# - LLM_API_BASE / LLM_API_KEY / LLM_MODEL（任意 OpenAI 兼容接口，如 DeepSeek / OpenRouter）
# - TWITTER_COOKIE / BILIBILI_COOKIE（可选，用于自建 RSSHub 社媒采集）
```

### 第二步：启动自建 RSSHub + Redis

```bash
docker compose up -d redis rsshub
# 检查本机 RSSHub 是否就绪（仅监听 127.0.0.1:1200，不暴露公网）
curl -I http://127.0.0.1:1200/
```

**香港 VPS 跑 RSSHub 防风控要点**：
1. **X（Twitter）务必用 List 聚合**：用专用小号建 2–3 个 List（官号/声优/周边联动），在 `config/sources.yaml` 中启用 `/twitter/list/<LIST_ID>`，把 50+ 个账号压缩成 2–3 次请求。
2. **B 站务必用小号完整 Cookie + 关注聚合**：避免高频轮询几十个单 UP 主动态导致香港机房 IP 触发 `412 / -352`。

### 第三步：配置宿主机定时任务（Crontab）

建议每天多次采集（避免错过快讯）+ 每天固定时间统一出刊推送：

```cron
# 每 4 小时采集并处理一次
0 */4 * * * cd /path/to/Girls-band-channel-push && docker compose run --rm gbpush collect && docker compose run --rm gbpush process >> logs/collect.log 2>&1

# 每天北京时间 20:00 生成日报页、发布到 gh-pages 并按话题错峰推送（每话题间隔 65 秒）
0 20 * * * cd /path/to/Girls-band-channel-push && docker compose run --rm gbpush run-daily >> logs/daily.log 2>&1
```

### 第四步：开启 GitHub Pages

1. 首次运行后将 `site/` 通过 `scripts/publish_gh_pages.sh` 推送至 `gh-pages` 分支（或开启 `.env` 中 `ENABLE_GH_PAGES_PUBLISH=1`）。
2. 在 GitHub 仓库 `Settings -> Pages` 中选择 `Deploy from a branch`，分支选 `gh-pages` / `/ (root)`，即可获得免费 `https://` 日报详情页。
3. （未来如需切到自己香港服务器的 Nginx 域名，只需修改 `.env` 的 `SITE_BASE_URL` 并让 Nginx 指向 `site/` 目录即可。）

---

## 4. 常用 CLI 命令

```bash
gbpush collect                         # 仅运行采集器
gbpush process                         # 仅运行 LLM 翻译/分类（未配 Key 时自动规则降级）
gbpush build-site                      # 仅重新生成静态日报页
gbpush push --dry-run                  # 仅预览 MeowPush 推送内容与字节数
gbpush push --revision 2               # 如需当日重发修订版，递增幂等版本号
gbpush run-daily --dry-run             # 全流程演练
gbpush health                          # 查看各采集器最近抓取数与连续失败次数
```
