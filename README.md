# 老张的每日书签（daily-rss）

**终端情报局（Tech Dispatch）** 风格的零成本、全自动 RSS 聚合日报与周刊系统：
**GitHub Actions → Cloudflare Pages（`https://news.lzhang.tech`）→ 固定 IP HTTPS 反代 → 微信公众号 + 失败告警**。

- 🕒 **每日 08:00 CST** 自动抓取并按日期/期数归档到 `data/YYYY-MM-DD.json`（保留 30 天）
- 🗓 **每周日 09:00 CST** 自动生成《每周精选周刊》（`data/weekly/YYYY-Www.json` + `/weekly/` 页面）
- 🧹 内置全局 / 分类 / 单源关键词过滤（`include_keywords` / `exclude_keywords`）
- 🤖 可选 AI 增强（**Gemini / DeepSeek / 任意 OpenAI 兼容 API**）：自动英文翻译、3 条今日核心信号（TL;DR）、3 篇必读高亮、周刊趋势总结（未配置则自动优雅降级）
- 🎨 每日动态生成 **900×383 终端情报局封面图**（含期数、日期、篇数统计）
- 🚨 **失败自动告警**：流水线异常时自动通过 Server酱 / PushPlus / WxPusher 通知你
- 📌 **主理人特别推荐**：手机上新建带 `pick` 标签的 GitHub Issue（内置模板），下次抓取自动置顶发布并关闭 Issue
- 🔥 **GitHub Trending + 跨源热点聚类**：自动抓取每日开源热榜，多源同题自动合并标记为 `🔥 多源热议`
- 🔎 **跨 30 天全局搜索 + 反向 RSS 输出**：网页支持一键切换「搜30天」，并提供标准 RSS 2.0 订阅源 `https://news.lzhang.tech/rss.xml`

---

## 环境变量配置（GitHub → Settings → Secrets and variables → Actions）

### Repository secrets（敏感凭证）

| Secret 名称 | 是否必填 | 说明 |
| --- | --- | --- |
| `CLOUDFLARE_API_TOKEN` | 必填 | 具有 `Cloudflare Pages: Edit` 权限的 API Token |
| `CLOUDFLARE_ACCOUNT_ID` | 必填 | Cloudflare Account ID |
| `WECHAT_MP_APPID` | 公众号必填 | 微信公众号 AppID |
| `WECHAT_MP_APPSECRET` | 公众号必填 | 微信公众号 AppSecret |
| `WECHAT_MP_PROXY` | 代理二选一 | HTTP/HTTPS 固定出口代理（如 `http://user:pass@ip:port`） |
| `AI_API_KEY` | AI 可选 | 通用 OpenAI 兼容 API Key（搭配 `AI_BASE_URL` / `AI_MODEL`） |
| `DEEPSEEK_API_KEY` | AI 可选 | DeepSeek API Key（填这一项即可直用 `deepseek-chat`） |
| `GEMINI_API_KEY` | AI 可选 | Google Gemini API Key（填这一项即可直用 `gemini-2.5-flash`） |
| `SERVERCHAN_SENDKEY` | 告警/提醒可选 | 失败告警或个人提醒（强烈推荐配置，平时零打扰） |
| `PUSHPLUS_TOKEN` | 告警/提醒可选 | PushPlus Token |
| `WXPUSHER_APP_TOKEN` / `WXPUSHER_UIDS` | 告警/提醒可选 | WxPusher 凭证 |

### Repository variables（非敏感配置）

| Variable 名称 | 默认值 | 说明 |
| --- | --- | --- |
| `CLOUDFLARE_PROJECT_NAME` | `daily-rss` | Cloudflare Pages 项目名 |
| `SITE_URL` | `https://daily-rss.pages.dev` | 最终对外域名（如 `https://news.lzhang.tech`） |
| `WECHAT_MP_API_BASE` | `https://api.weixin.qq.com` | 反代域名（如 `https://wx-api.lzhang.tech:8443`） |
| `WECHAT_MP_MODE` | `draft` | `draft`（存草稿）/ `publish`（静默发布）/ `sendall`（正式群发） |
| `WECHAT_MP_DYNAMIC_COVER` | `true` | 是否每天动态生成带期数/日期的新封面图 |
| `WECHAT_MP_THUMB_MEDIA_ID` | 空 | 仅当 `WECHAT_MP_DYNAMIC_COVER=false` 时复用此封面 |
| `WECHAT_MP_AUTHOR` | `老张` | 公众号作者名（≤ 8 字） |
| `WECHAT_MP_TAG_ID` | 空 | 仅 `sendall` 模式生效，按标签群发 |
| `AI_BASE_URL` / `AI_MODEL` | DeepSeek 默认 | 使用通用 OpenAI 兼容 API 时可自定义 |
| `DEEPSEEK_MODEL` / `GEMINI_MODEL` | 各自默认 | 可覆盖默认模型名 |

---

## 本地运行与测试

```bash
source .venv/bin/activate
pip install -r requirements.txt

# 抓取 + AI 增强 + 周刊汇总 + 构建静态站
python -m scripts.fetch --lookback-hours 72
python -m scripts.ai
python -m scripts.weekly --days 7
python -m scripts.build

# 预览封面图与公众号排版元数据
python -m scripts.cover --out static/wechat-cover.png
python -m scripts.wechat_mp --kind daily --dry-run --force --site-url https://news.lzhang.tech
python -m scripts.wechat_mp --kind weekly --dry-run --force --site-url https://news.lzhang.tech

# 运行单元测试
python -m unittest discover -s tests -v
```
