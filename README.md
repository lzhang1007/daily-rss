# daily-rss

用 **GitHub Actions + Cloudflare Pages + 微信推送** 搭建零成本、全自动的个人每日 RSS 聚合日报。

- 🕒 每天北京时间 **08:00** 自动抓取（也支持手动触发）
- 🗂 按日期归档最近 **30 天**轻量 JSON 到 `data/`，支持跨天去重
- 📱 生成零外部 CDN 依赖的移动端阅读页，适配微信内置浏览器（分类筛选、历史归档切换、关键词搜索、摘要展开、本机已读标记、深浅色自适应）
- 💬 部署完成后支持自动发布到**已认证微信公众号**（草稿箱 / 静默发布 / 群发，支持 HTTP 代理与反代域名）
- 🔔 同时保留个人微信提醒通道（**Server酱 / PushPlus / WxPusher**，配哪个用哪个）

---

## 工作流程

```text
GitHub Actions（每天 08:00 CST / 手动触发）
  ├─ 1. python -m scripts.fetch      抓取 feeds.yaml，去重并写入 data/YYYY-MM-DD.json（保留 30 天）
  ├─ 2. git commit & push            仅提交 data/ 变更（不提交构建产物）
  ├─ 3. python -m scripts.build      用 Jinja2 生成纯静态站点到 dist/
  ├─ 4. wrangler pages deploy        直接上传 dist/ 到 Cloudflare Pages（Production: main）
  ├─ 5. python -m scripts.wechat_mp  写入微信公众号草稿箱 / 发布 / 群发（可选）
  └─ 6. python -m scripts.notify     推送个人微信精简导读提醒（可选，无新增则跳过）
```

---

## 快速配置指南

### 1. 创建 Cloudflare Pages（Direct Upload 模式）

1. 登录 Cloudflare Dashboard → **Workers & Pages** → **Create** → 选择 **Pages** → **Direct Upload**（直接上传）。
2. 填写项目名称，例如 `daily-rss`（记住这个名字，下面要填到 GitHub Variable）。
3. 创建 API Token：进入 **My Profile → API Tokens → Create Token → Create Custom Token**，权限选择：
   - **Account** → **Cloudflare Pages** → **Edit**
4. 在 Cloudflare 控制台右侧栏复制你的 **Account ID**。

> **重要提示（国内微信打开速度）**：
> Cloudflare 默认分配的 `*.pages.dev` 域名在中国大陆（尤其是微信内置浏览器内）可能打开缓慢或无法访问。建议在 Cloudflare Pages 项目的 **Custom domains** 中绑定一个你自己的域名（例如 `rss.yourdomain.com`），并把完整地址填入下方 GitHub Variables 的 `SITE_URL`。

### 2. 配置微信公众号自动发布（推荐：已认证企业/个体户公众号）

> 注意：微信官方已回收个人主体/未认证订阅号的草稿箱与发布 API 权限（会返回 `48001`），该功能仅适用于**已认证的企业/个体户公众号**，且需要将固定出口 IP 加入公众号后台 **开发 → 基本配置 → IP 白名单**。

支持两种代理方式（**二选一或同时配置**）：

- **方式 A：标准 HTTP/HTTPS 代理（`WECHAT_MP_PROXY` Secret）**
  - 在拥有固定公网 IP 的服务器上运行 `Squid` / `tinyproxy` / `gost` 等 HTTP 代理，格式：`http://username:password@你的固定IP:端口`
- **方式 B：反向代理域名（`WECHAT_MP_API_BASE` Variable）**
  - 使用 Nginx 将自定义域名反向代理到 `https://api.weixin.qq.com`，例如：
    ```nginx
    location / {
        proxy_pass https://api.weixin.qq.com;
        proxy_set_header Host api.weixin.qq.com;
        proxy_ssl_server_name on;
    }
    ```
  - 填入 `https://wx-proxy.yourdomain.com`（末尾不要加 `/`）。

默认模式为 **`draft`（写入草稿箱）**，文章附带「阅读原文」指向 `SITE_URL/archive/YYYY-MM-DD.html`；首次运行会自动上传内置封面图 `static/wechat-cover.png` 并在日志中打印 `thumb_media_id`，你可将其存入 Variable `WECHAT_MP_THUMB_MEDIA_ID` 以长期复用。

### 3. （可选）配置个人微信推送提醒（三选一，配哪个就启用哪个）

- **Server酱·Turbo（最省事，免实名、零额外 App）**：[sct.ftqq.com](https://sct.ftqq.com/) 扫码获取 `SCT...`，填入 Secret `SERVERCHAN_SENDKEY`。
- **WxPusher**：管理后台新建应用获取 `AT_...` 和 `UID_...`（注意：目前推荐配合 WxPusher App 接收），填入 `WXPUSHER_APP_TOKEN`、`WXPUSHER_UIDS`（或 `WXPUSHER_TOPIC_IDS`）。
- **PushPlus**：[pushplus.plus](https://www.pushplus.plus/) 完成实名后获取 Token，填入 `PUSHPLUS_TOKEN`（可选 `PUSHPLUS_TOPIC`）。

### 4. 在 GitHub 仓库配置 Secrets 与 Variables

打开仓库 **Settings → Secrets and variables → Actions**：

**Repository secrets（敏感凭证）**

| Secret 名称 | 是否必填 | 说明 |
| --- | --- | --- |
| `CLOUDFLARE_API_TOKEN` | 必填 | 具有 `Cloudflare Pages: Edit` 权限的 API Token |
| `CLOUDFLARE_ACCOUNT_ID` | 必填 | Cloudflare Account ID |
| `WECHAT_MP_APPID` | 公众号必填 | 微信公众号 AppID |
| `WECHAT_MP_APPSECRET` | 公众号必填 | 微信公众号 AppSecret |
| `WECHAT_MP_PROXY` | 二选一 | HTTP/HTTPS 固定出口代理（如 `http://user:pass@ip:port`） |
| `SERVERCHAN_SENDKEY` | 个人提醒可选 | Server酱 Turbo 或 SC3 SendKey |
| `WXPUSHER_APP_TOKEN` | 个人提醒可选 | WxPusher 应用 `appToken` |
| `WXPUSHER_UIDS` | WxPusher | 接收者 `UID`，多个用逗号分隔（或改填 `WXPUSHER_TOPIC_IDS`） |
| `WXPUSHER_TOPIC_IDS` | WxPusher 可选 | WxPusher 主题 ID，多个用逗号分隔 |
| `PUSHPLUS_TOKEN` | 个人提醒可选 | PushPlus 用户 Token |
| `PUSHPLUS_TOPIC` | PushPlus 可选 | PushPlus 群组编码 |

**Repository variables（非敏感配置）**

| Variable 名称 | 默认值 | 说明 |
| --- | --- | --- |
| `CLOUDFLARE_PROJECT_NAME` | `daily-rss` | 你在 Cloudflare Pages 创建的项目名称 |
| `SITE_URL` | `https://<项目名>.pages.dev` | 最终对外访问域名（不含末尾 `/`），绑定自定义域名时务必设置 |
| `WECHAT_MP_MODE` | `draft` | `draft`（仅存草稿）/ `publish`（静默发布）/ `sendall`（正式群发） |
| `WECHAT_MP_API_BASE` | `https://api.weixin.qq.com` | 反向代理域名（使用方式 B 时填写，不含末尾 `/`） |
| `WECHAT_MP_THUMB_MEDIA_ID` | 空（自动上传） | 缓存封面图永久素材 `media_id`（首次运行日志会打印） |
| `WECHAT_MP_AUTHOR` | `每日RSS` | 公众号文章作者名（最多 8 字） |
| `WECHAT_MP_TAG_ID` | 空（发全体粉丝） | 仅 `sendall` 模式生效，按用户标签 ID 群发 |

> 注意：`CLOUDFLARE_PROJECT_NAME`、`SITE_URL` 及 `WECHAT_MP_MODE` 等必须放在 **Variables** 标签页下，不要放错到 Secrets。

### 5. 自定义你的 RSS 订阅源

直接编辑仓库根目录的 [feeds.yaml](feeds.yaml)，按分类增删订阅源即可（在 GitHub 网页端也能直接修改）：

```yaml
categories:
  - name: 科技与开发
    feeds:
      - name: 阮一峰的网络日志
        url: https://www.ruanyifeng.com/blog/atom.xml
        max_items: 5
```

### 6. 首次手动触发测试

1. 打开仓库 **Actions** → 选择 **Daily RSS Digest** → 点击 **Run workflow**。
2. 首次测试可勾选 `force_notify`，`lookback_hours` 填 `72`，`wechat_mode` 可临时覆盖为 `draft` / `publish` / `sendall`。
3. 运行完成后，检查：
   - Cloudflare Pages 站点已上线；
   - `data/` 目录新增了当天的 `YYYY-MM-DD.json`；
   - 微信公众号后台草稿箱出现排版好的日报图文（点击「阅读原文」跳到你的网页版）。

---

## 本地运行与测试

```bash
# 安装依赖
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 抓取 RSS（可临时放宽时间窗口查看效果）
python -m scripts.fetch --lookback-hours 72

# 生成静态站点到 dist/
python -m scripts.build

# 预览微信公众号文章元数据（不调用微信接口）
python -m scripts.wechat_mp --dry-run --force --site-url https://news.lzhang.tech

# 预览个人微信推送内容（不实际调用接口）
python -m scripts.notify --dry-run --site-url https://news.lzhang.tech

# 运行离线单元测试
python -m unittest discover -s tests -v
```
