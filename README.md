# daily-rss

用 **GitHub Actions + Cloudflare Pages + 微信推送** 搭建零成本、全自动的个人每日 RSS 聚合日报。

- 🕒 每天北京时间 **08:00** 自动抓取（也支持手动触发）
- 🗂 按日期归档最近 **30 天**轻量 JSON 到 `data/`，支持跨天去重
- 📱 生成零外部 CDN 依赖的移动端阅读页，适配微信内置浏览器（分类筛选、历史归档切换、关键词搜索、摘要展开、本机已读标记、深浅色自适应）
- 💬 Cloudflare Pages **部署完成后**再发送精简微信导读，同时支持 **WxPusher / Server酱（Turbo & SC3）/ PushPlus**

---

## 工作流程

```text
GitHub Actions（每天 08:00 CST / 手动触发）
  ├─ 1. python -m scripts.fetch   抓取 feeds.yaml，去重并写入 data/YYYY-MM-DD.json（保留 30 天）
  ├─ 2. git commit & push         仅提交 data/ 变更（不提交构建产物）
  ├─ 3. python -m scripts.build   用 Jinja2 生成纯静态站点到 dist/
  ├─ 4. wrangler pages deploy     直接上传 dist/ 到 Cloudflare Pages（Production: main）
  └─ 5. python -m scripts.notify  部署成功后推送微信精简导读（无新增则跳过）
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

### 2. 配置手机微信推送通道（三选一，配哪个就启用哪个）

#### 方案 A：WxPusher（推荐，稳定且支持模板与跳转链接）
1. 打开 [WxPusher 管理后台](https://wxpusher.zjiecode.com/admin/)，微信扫码登录并创建一个应用，获取 `appToken`（形如 `AT_...`）。
2. 微信扫描应用二维码关注公众号，在用户列表中复制你的 `UID`（形如 `UID_...`）；也可创建主题使用 `topicId`。
3. 在 GitHub Secrets 添加：`WXPUSHER_APP_TOKEN`、`WXPUSHER_UIDS`（多个用英文逗号分隔，或改填 `WXPUSHER_TOPIC_IDS`）。

#### 方案 B：Server酱（最省事，只需 1 个 Key）
- 支持 **Turbo 版**（`SCT...`）和 **Server酱³ SC3**（`sctp...t...`）。
- 在 GitHub Secrets 添加：`SERVERCHAN_SENDKEY`。

#### 方案 C：PushPlus（推送加）
- 登录 [PushPlus](https://www.pushplus.plus/) 获取个人 `token`（注意：官方要求完成实名认证）。
- 在 GitHub Secrets 添加：`PUSHPLUS_TOKEN`（如需群组推送，可另填 `PUSHPLUS_TOPIC`）。

### 3. 在 GitHub 仓库配置 Secrets 与 Variables

打开仓库 **Settings → Secrets and variables → Actions**：

**Repository secrets（敏感凭证）**

| Secret 名称 | 是否必填 | 说明 |
| --- | --- | --- |
| `CLOUDFLARE_API_TOKEN` | 必填 | 具有 `Cloudflare Pages: Edit` 权限的 API Token |
| `CLOUDFLARE_ACCOUNT_ID` | 必填 | Cloudflare Account ID |
| `WXPUSHER_APP_TOKEN` | 三选一 | WxPusher 应用 `appToken` |
| `WXPUSHER_UIDS` | WxPusher | 接收者 `UID`，多个用逗号分隔（或改填 `WXPUSHER_TOPIC_IDS`） |
| `WXPUSHER_TOPIC_IDS` | WxPusher 可选 | WxPusher 主题 ID，多个用逗号分隔 |
| `SERVERCHAN_SENDKEY` | 三选一 | Server酱 Turbo 或 SC3 SendKey |
| `PUSHPLUS_TOKEN` | 三选一 | PushPlus 用户 Token |
| `PUSHPLUS_TOPIC` | PushPlus 可选 | PushPlus 群组编码 |

**Repository variables（非敏感配置）**

| Variable 名称 | 默认值 | 说明 |
| --- | --- | --- |
| `CLOUDFLARE_PROJECT_NAME` | `daily-rss` | 你在 Cloudflare Pages 创建的项目名称 |
| `SITE_URL` | `https://<项目名>.pages.dev` | 最终对外访问域名（不含末尾 `/`），绑定自定义域名时务必设置 |

> 注意：`CLOUDFLARE_PROJECT_NAME` 和 `SITE_URL` 必须放在 **Variables** 标签页下，不要放错到 Secrets。

### 4. 自定义你的 RSS 订阅源

直接编辑仓库根目录的 [feeds.yaml](feeds.yaml)，按分类增删订阅源即可（在 GitHub 网页端也能直接修改）：

```yaml
categories:
  - name: 科技与开发
    feeds:
      - name: 阮一峰的网络日志
        url: https://www.ruanyifeng.com/blog/atom.xml
        max_items: 5
```

### 5. 首次手动触发测试

1. 打开仓库 **Actions** → 选择 **Daily RSS Digest** → 点击 **Run workflow**。
2. 首次测试可勾选 `force_notify`（强制推送微信），或填入 `lookback_hours: 72` 多抓一点文章查看效果。
3. 运行完成后，检查：
   - Cloudflare Pages 站点已上线；
   - `data/` 目录新增了当天的 `YYYY-MM-DD.json`；
   - 手机微信收到带网页直达链接的日报导读。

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

# 预览微信推送内容（不实际调用接口）
python -m scripts.notify --dry-run --site-url https://rss.example.com

# 运行离线单元测试
python -m unittest discover -s tests -v
```
