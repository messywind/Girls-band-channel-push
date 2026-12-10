# Girls-band-channel-push

少女乐队国内外情报聚合与 **MeowPush 自建频道** 分话题推送服务。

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

# 每次改完代码后运行离线回归测试
./scripts/test.sh

# 执行一次完整演练（抓取真实官网/Bestdori/OurNotes/生日库 → 生成 site/ → 终端预览推送内容）
gbpush run-daily --dry-run
```

生成的静态日报页位于 `site/daily/<YYYY-MM-DD>/index.html`，可直接用浏览器打开预览。

回归脚本覆盖采集与去重、LLM 降级、日报和归档生成、推送预览、定时推送、准实时重试、幂等、限流与故障恢复。测试使用临时配置、数据库和站点目录，HTTP 请求使用模拟响应。脚本会优先使用项目的 `.venv`，失败时返回非零退出码。

```bash
./scripts/test.sh -k realtime  # 只跑准实时相关用例
./scripts/test.sh -x           # 遇到首个失败即停止
```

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

### 第二步：连接 RSSHub

宿主机已有 RSSHub 时，默认复用 `127.0.0.1:1200`。如果需要启动仓库配套的 RSSHub 与 Redis，把 `.env` 中的 `RSSHUB_BASE_URL` 改为 `http://127.0.0.1:1201`，然后执行：

```bash
docker compose --profile bundled-rsshub up -d
curl -I http://127.0.0.1:1201/
```

**香港 VPS 跑 RSSHub 防风控要点**：
1. **X（Twitter）务必用 List 聚合**：用专用小号建 2–3 个 List（官号/声优/周边联动），在 `config/sources.yaml` 中启用 `/twitter/list/<LIST_ID>`，把 50+ 个账号压缩成 2–3 次请求。
2. **B 站务必用小号完整 Cookie + 关注聚合**：避免高频轮询几十个单 UP 主动态导致香港机房 IP 触发 `412 / -352`。

### 第三步：配置宿主机定时任务（Crontab）

部署更新后，先在宿主机执行 `docker compose build gbpush` 和 `mkdir -p logs`。用以下三条替换旧的每 4 小时采集及全话题日报任务。示例使用北京时间（宿主机 cron 时区为 `Asia/Shanghai`）。

```cron
# 全天每 30 分钟采集，按话题合批推送新资讯，无新资讯时静默
*/30 * * * * cd /path/to/Girls-band-channel-push && docker compose run --rm gbpush run-realtime >> logs/realtime.log 2>&1

# 每天 09:00 推送当天生日
0 9 * * * cd /path/to/Girls-band-channel-push && docker compose run --rm gbpush run-daily --scheduled birthday >> logs/daily.log 2>&1

# 每天 20:00 推送精选总览及即将截止的票务提醒
0 20 * * * cd /path/to/Girls-band-channel-push && docker compose run --rm gbpush run-daily --scheduled evening >> logs/daily.log 2>&1
```

如果宿主机 cron 使用 UTC，保留每 30 分钟的表达式，把两条固定时刻分别改为 `0 1 * * *` 和 `0 12 * * *`。

首次准实时运行默认回溯 36 小时，已通过日报推送的资讯会跳过。后续运行按话题合并尚未发送的资讯。RSSHub 缓存及频道限流可能延长实际推送时间。MeowPush 要求同一频道两次发布至少间隔 60 秒，并限制每个话题滚动 24 小时内 5 次、每个频道 20 次。限流期间的快讯批次保留在 SQLite 中，下一次符合重试时间的轮询会重新提交。晚间总览也会收录当天已推送的快讯。

### 第四步：开启 GitHub Pages

1. 首次运行后将 `site/` 通过 `scripts/publish_gh_pages.sh` 推送至 `gh-pages` 分支。若开启 `.env` 中的 `ENABLE_GH_PAGES_PUBLISH=1`，流水线会在发送前发布详情页。使用 Docker 时，需为容器配置可写入该分支的 Git 凭据。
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
gbpush run-realtime --dry-run          # 预览尚未推送的快讯
gbpush run-realtime                    # 立即执行一轮准实时采集和推送
gbpush health                          # 查看各采集器最近抓取数与连续失败次数
```
