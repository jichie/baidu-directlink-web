# Baidu / Quark / UC / 139 / 189 DirectLink Web（直链提取站）

![version](https://img.shields.io/badge/version-v1.5.1-blue) ![license](https://img.shields.io/badge/license-MIT-green)

一个面向**自用与熟人分享**的**百度 / 夸克 / UC / 移动云盘（139）/ 天翼云盘（189）**多用户直链提取 Web 站点，支持管理员登录自动检测 GitHub 更新与在线更新。

> 更新记录见 [CHANGELOG.md](CHANGELOG.md)。

> **项目初衷**：方便自己在不同设备上快速提取网盘直链满速下载，也方便把自己的会员账号能力安全、可控地分享给信任的朋友使用——朋友无需登录你的网盘账号，也不用把 Cookie 发给对方手动折腾。

> [!WARNING]
> **安全提醒（必读）**
> 本项目使用**站长自己的网盘账号**统一转存并提取直链。使用「推送到下载器 / 油猴直连 / 复制 cURL / 复制直链 / 复制 IDM」时，直链或请求头中会携带 `access_token` 或 `Cookie` 等账号凭证。
> - **切勿将带有自己 Cookie / Token 的直链、cURL 命令或下载参数分享给陌生人！**
> - **仅建议用于自用及信任的朋友**，并强烈建议使用**专用小号**、配合一次性验证码与后台禁用/吊销机制。
> - 如需凭证完全不出服务器，可仅使用「API 下载」（服务端票据中转，限 100MB 以内）。

---

## 界面预览

| 登录页（账号 / 一次性验证码） | 步骤一：粘贴链接 / 夸克口令 |
| :---: | :---: |
| ![登录页](docs/screenshots/01-login.png) | ![粘贴链接与夸克口令](docs/screenshots/02-step1-parse.png) |

| 步骤二：目录浏览与多选 | 步骤三：结果页与多下载器推送 |
| :---: | :---: |
| ![目录浏览与多选](docs/screenshots/03-step2-select.png) | ![结果页与拆分按钮下拉菜单](docs/screenshots/04-step3-result.png) |

| 下载器配置（Motrix / Aria2 / Gopeed） | 后台管理 |
| :---: | :---: |
| ![下载器配置](docs/screenshots/06-downloader-config.png) | ![后台管理](docs/screenshots/05-admin.png) |

---

## 核心功能

- **五网盘支持**
  - **百度网盘**：使用 `baidu_cookies` 转存，配合 OpenList 获取 `access_token` 并三端点回退取直链、整理目录。
  - **夸克网盘**：仅需 `quark_cookies`（不依赖 OpenList），支持**免转存直链**（失败自动回退转存）、**`__puus` 自动续期保活**、三入口直链质量打分与 `save_as_top_fids` 精准定位。
  - **UC 网盘**：与夸克同构接入 `pc-api.uc.cn`（无需 OpenList），同样支持免转存直链（失败回退转存）、`__puus` 自动续期保活与三入口质量打分。
  - **中国移动云盘（139 / `yun.139.com`）**：内置零依赖纯 Python AES-128-CBC 加密，优先免转存直链（失败自动回退转存），OBS 预签名直链下载不携带 Cookie。
  - **中国电信天翼云盘（`cloud.189.cn`）**：临时子目录转存取签名直链（下载不携带 Cookie），支持 `Set-Cookie` 自动轮换落盘，非会员 >4 GB 文件自动回退 `/v2/getFileDownloadUrl.action`。
  - **APP 口令与地址栏编码兼容**：支持夸克 / UC 纯口令还原（仅 `step=parse`，不传 Cookie），以及 Chrome 地址栏复制产生的 `%`-编码提取码自动解码识别。
- **GitHub 自动检测与在线更新**
  - 管理员登录前/后台自动检测最新 Release 或 Tag，支持在 `/admin` 一键在线更新并自动重启容器。
  - 自动保留 `data/` 配置数据库与油猴脚本自定义 `@match` / `@updateURL` / `@downloadURL`，更新前执行安全校验、语法预检与备份。
- **多用户与一次性验证码**
  - 支持长期账号密码登录（PBKDF2-SHA256 哈希 + JWT 会话，禁用/删码即时吊销）。
  - 支持**一次性验证码登录**：单码限完整提取一次（数据库原子占位，防并发重放），提取完成后该码不可再用于 `/api/extract/*`，但已提取的页面仍可完成下载。
- **目录浏览、多选与复用**
  - 面包屑导航逐级进入文件夹，支持全选本层、全选全部、当前目录筛选、右侧已选清单。
  - 保留期内自动缓存转存记录（`transfer_cache`），下次点「复用直链」无需重新转存。
- **四种下载方式**
  1. **推送到下载器（推荐）**：支持 **Motrix / Aria2（JSON-RPC）** 与 **Gopeed（REST API）**，可配置多个下载器并设默认；「推送」/「全部推送」采用拆分按钮设计，仅悬停或点击右侧箭头时展开其他下载器菜单；「全部推送」实时显示 `推送中 X/N` 与逐行进度状态。
  2. **油猴脚本直连（可选）**：配套 `app/static/webdl-direct-helper.user.js`，通过 `GM_xmlhttpRequest` 绕过浏览器请求头限制，6 线程 `Range` 分块直连网盘 CDN（>32MB 走 OPFS 落盘）。
  3. **API 下载（≤100MB）**：通过 30 分钟 JWT 签名票据（仅存 `fs_id`/`fid`，不存直链防短时效和 SSRF），服务端实时换链并携带 UA/Cookie 流式代理（支持 `Range` 续传）。
  4. **复制 cURL / 直链 / IDM**：一键生成单条或全部下载命令，自动带上所需 `User-Agent` / `Cookie`。
- **后台管理 & 自动清理**
  - `/admin` 提供提取记录、用户管理、一次性验证码、站点设置与百度/夸克 Cookie 在线更新。
  - 后台线程每小时按 `file_retention_hours` 自动清理百度和夸克 `/来自Bot` 下的过期文件。

---

## 与 AstrBot 联动插件

> 联动插件已合并至 **[jichie/astrbot_plugin_baidu_curl](https://github.com/jichie/astrbot_plugin_baidu_curl)** 🎉  
> 后续插件维护、功能更新与安装说明请直接前往该仓库查看。本仓库中的 `astrbot_plugin_webdl/` 目录仅作为接口协议参考保留。

### 联动功能亮点

在部署好本站与 **[astrbot_plugin_baidu_curl](https://github.com/jichie/astrbot_plugin_baidu_curl)** 后，即可直接在聊天软件里给朋友发放一次性提取验证码：

- **凭证完全隔离**：联动插件**不接触**站长的百度/夸克 Cookie，只携带 `X-API-Key`（等于本站 `data/config.json` 中的 `bot_api_key`）调用本站 Bot API 生成与查询验证码。
- **内外网地址分离**：支持分别配置 `web_base_url`（插件走内网调 API）和 `site_url`（发给朋友的公网/域名访问入口）。
- **会话白名单**：支持通过 `allow_sessions` 限制允许触发验证码指令的群聊或用户。
- **常用指令**：
  - `/bdl`：生成 1 个一次性验证码
  - `/bdl 3`：一次生成 3 个验证码（支持 1~10）
  - `/bdl 3 备注`：生成并附带备注，方便在后台追溯
  - `/bdl 张三用`：生成 1 个并附带备注
  - `/bdl查询`：查看最近 10 个验证码的状态（未用 / 已用 / 已过期）与过期时间
  - 消息包含「生成验证码」也可直接触发（如 `生成验证码 2 李四用`）

### 联动流程

```text
朋友/站长（聊天）               AstrBot 插件                      本站（baidu-directlink-web）
      │  /bdl 1 朋友试用   │                                          │
      ├──────────────────► │  POST /api/bot/otp?count=1&note=朋友试用  │
      │                    │  Header: X-API-Key: <bot_api_key>        │
      │                    ├────────────────────────────────────────► │
      │                    │  {"codes": [...], "ttl_minutes": 60}     │
      │                    │◄─────────────────────────────────────────┤
      │  返回一次性验证码   │                                          │
      │◄──────────────────┤                                          │
      │                                                               │
      │  打开网站 → 验证码登录 → 粘贴验证码 → 完成一次提取（用后即焚）  │
      ├──────────────────────────────────────────────────────────────►│
```

对应接口（详见 [app/bot_api.py](app/bot_api.py)）：
- `POST /api/bot/otp`：生成验证码（query：`count`、`note`）
- `GET /api/bot/otp/list`：查询最近验证码列表
- 鉴权：Header `X-API-Key` 需与 `config.json` 中的 `bot_api_key` 一致

---

## 工作原理

1. **为什么需要转存？**  
   百度与夸克均不允许直接对他人分享链接签发高速 CDN 直链，只有自己网盘内的文件才能获取下载直链。因此站点会先用站长账号将用户勾选的文件转存到站长网盘（默认 `/来自Bot`），取到直链后再按保留时长自动清理。
2. **百度链路**：`share/verify` → 解析分享页 `<script id="locals-data">` JSON（旧版 `yunData`/`locals.mset` 兜底）→ 转存 → 延时扫描定位本次 `fs_id` → 通过 OpenList 获取 `access_token` 并三端点回退取直链 → OpenList 整理目录。
3. **夸克 / UC 链路**：纯口令先还原分享 ID → `sharepage/token` + `sharepage/detail` → 默认优先免转存调用 `file/download`（携带 `fids_token`/`pwd_id`/`stoken`，三入口按质量与剩余有效期打分）；失败或关闭开关时自动回退 `sharepage/save` 转存并轮询 `save_as_top_fids`。具备长效 `__pus` 时会定时及在 `401/412` 下自动续期 `__puus` 并落盘。

---

## 快速部署（Docker Compose）

```bash
git clone https://github.com/jichie/baidu-directlink-web.git
cd baidu-directlink-web

# 首次构建并启动（会自动在 ./data 下生成默认 config.json 与 hub.db）
docker compose up -d --build

# 查看日志（可获取首次随机生成的管理员初始密码与 bot_api_key）
docker compose logs
```

编辑 `./data/config.json` 填入网盘 Cookie 与 OpenList 配置后重启：

```bash
docker compose restart
```

服务默认监听 `http://127.0.0.1:9600`，健康检查接口为 `/healthz`。  
如需公网访问，建议配合反向代理开启 **HTTPS**，且不要将后台端口直接暴露给无关人员。

### 配置项说明（`data/config.json`）

| 配置项 | 默认值 | 说明 |
|---|---|---|
| `site_name` | `"直链提取"` | 左上角品牌名称与站点显示名称（后台可自定义） |
| `site_icon` | `""` | 左上角自定义图标（图片 URL / 上传路径 / Emoji，留空用默认图标） |
| `enabled_drives` | 全部 5 个网盘 | 开启直链提取的网盘列表（`baidu`/`quark`/`uc`/`c139`/`tianyi`，后台可按需开关） |
| `host` / `port` | `"0.0.0.0"` / `9600` | 监听地址与端口 |
| `secret_key` | 自动生成 | JWT 签名密钥，修改会使所有登录态失效 |
| `admin_user` / `admin_pass` | `"admin"` / 随机强密码 | 首次启动自动建号，登录后请尽快修改密码 |
| `baidu_cookies` | `""` | 百度网盘完整 Cookie（自动提取 BDUSS / STOKEN） |
| `save_dir` | `"/来自Bot"` | 百度转存目录 |
| `quark_cookies` | `""` | 夸克网盘完整 Cookie（含 `__pus` 可自动续期 `__puus`，无需 OpenList） |
| `quark_save_dir` | `"/来自Bot"` | 夸克兜底转存目录 |
| `quark_transfer_free` | `true` | 夸克 / UC 是否优先使用免转存直链（失败自动回退转存） |
| `uc_cookies` | `""` | UC 网盘完整 Cookie（含 `__pus` 可自动续期 `__puus`，无需 OpenList） |
| `uc_save_dir` | `"/来自Bot"` | UC 兜底转存目录 |
| `c139_cookies` | `""` | 中国移动云盘 Cookie（含 `authorization` 或 `auth_token`） |
| `c139_save_dir` | `"/来自Bot"` | 移动云盘兜底转存目录 |
| `c139_transfer_free` | `true` | 移动云盘是否优先免转存直链（失败自动回退转存） |
| `tianyi_cookies` | `""` | 中国电信天翼云盘 Cookie（含 `COOKIE_LOGIN_USER`，需与服务器同出口 IP） |
| `tianyi_save_dir` | `"/来自Bot"` | 天翼云盘转存目录 |
| `github_repo` | `"jichie/baidu-directlink-web"` | 在线更新检测的 GitHub 仓库 |
| `update_auto_check` | `true` | 管理员登录时是否自动检测 GitHub 更新 |
| `github_token` | `""` | 可选：遇 GitHub API 限流（403）时填入只读 Token |
| `quark_kouling_enabled` | `true` | 是否启用夸克 APP 纯口令还原 |
| `quark_kouling_api_url` | 星海接口 | 口令解析服务地址（仅 `step=parse`，不传 Cookie） |
| `quark_kouling_api_key` | 公开共享 Key | 来源于 [Cloudn](https://github.com/mengangs/Cloudn) / [YunX](https://github.com/CYQawa/YunX)，轮换时可在此替换 |
| `openlist_url` / `openlist_user` / `openlist_pass` | `""` | OpenList 服务地址与账号（百度取链与目录整理用） |
| `openlist_pan_path` | `"/百度"` | OpenList 中百度网盘挂载路径 |
| `file_retention_hours` | `24` | 过期文件自动清理与历史复用窗口（小时），`0` = 禁用清理 |
| `max_files_per_extract` | `50` | 单次提取最大文件数 |
| `extract_cooldown_seconds` | `30` | 长期账号两次提取间隔秒数（一次性验证码不限冷却） |
| `otp_ttl_minutes` | `60` | 一次性验证码有效期（分钟） |
| `bot_api_key` | 自动生成 | AstrBot 联动插件调用 `/api/bot/otp` 的密钥 |

### 配套油猴脚本配置

仓库内 [app/static/webdl-direct-helper.user.js](app/static/webdl-direct-helper.user.js) 默认只匹配 `http://127.0.0.1:9600/*` 与 `http://localhost:9600/*`。部署到自己的域名后，请将其中的 `@match`、`@updateURL`、`@downloadURL` 改为你的站点地址（或安装时在油猴中自行修改匹配规则）。

### 第三方夸克口令服务说明

当用户粘贴的是纯夸克 APP 口令（不含 `pan.quark.cn/s/` 链接）时，后端仅会把口令文字发送至配置的 `quark_kouling_api_url`（默认第三方「星海」服务 `starsea-api.qwq.pics`，`step=parse`），**绝不发送你的夸克 Cookie 或账号信息**。如果你介意第三方请求，在 `data/config.json` 中设置 `"quark_kouling_enabled": false` 即可彻底关闭。

---

## 目录结构

```text
app/
  main.py                  # FastAPI 入口、静态资源与定时清理线程
  config.py                # 配置加载与默认值
  db.py                    # SQLite 数据层（用户 / 验证码 / 记录 / 缓存）
  auth.py                  # PBKDF2 密码哈希与 JWT 鉴权
  baidu_client.py          # 百度网盘核心客户端
  extractor.py             # 百度提取编排
  quark_client.py          # 夸克 / UC 网盘核心客户端（含口令还原与 __puus 续期）
  quark_extractor.py       # 夸克 / UC 提取编排
  c139_client.py           # 中国移动云盘（139）客户端与提取编排
  tianyi_client.py         # 中国电信天翼云盘（189）客户端与提取编排
  version.py               # 单一版本号与仓库元信息
  updater.py               # GitHub 自动检测与安全在线更新
  bot_api.py               # AstrBot 联动 API（/api/bot/otp）
  routers/                 # auth / extract / download / admin 路由
  static/                  # index.html / admin.html / 油猴脚本
astrbot_plugin_webdl/      # AstrBot 联动插件接口参考（正式插件已合并至 astrbot_plugin_baidu_curl）
docs/screenshots/          # 界面预览图（全部使用模拟演示数据）
Dockerfile / docker-compose.yml / requirements.txt / run.py
```

---

## 致谢与参考

- [油小猴 · 网盘直链下载助手](https://www.youxiaohou.com/zh-cn/)：本项目灵感与直链推送下载器交互参考自油小猴大佬的网盘直链下载助手
- [jichie/astrbot_plugin_baidu_curl](https://github.com/jichie/astrbot_plugin_baidu_curl)：本项目核心提取逻辑来源及已合并的 AstrBot 联动插件
- [mengangs/Cloudn](https://github.com/mengangs/Cloudn) & [CYQawa/YunX](https://github.com/CYQawa/YunX)：夸克口令「星海」解析接口协议参考

## 免责声明

本项目仅供个人学习、自用及与信任的朋友间方便使用。请遵守对应网盘平台的服务条款与当地法律法规，妥善保管自己的账号凭证（Cookie / Token），因凭证外泄或滥用造成的风险由使用者自行承担。

## 许可证

[MIT License](LICENSE)
