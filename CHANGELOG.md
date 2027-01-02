# 更新日志（Changelog）

本项目版本号从 `v1.4.0` 起统一维护，记录已发布至 `main` 分支的主要变更。

## [v1.5.0] - 2027-01-02

### 新增
- **中国移动云盘（139 / `yun.139.com`）支持**：
  - 零依赖纯 Python AES-128-CBC-PKCS7 实现（有 `cryptography` 时自动优先调用）及 `mcloud-sign` 签名。
  - 默认优先免转存直链（`dlFromOutLinkV3`），失败自动回退批量转存再取链；OBS 预签名直链下载端不携带 Cookie / Authorization。
  - 支持后台独立配置 `c139_cookies`、`c139_save_dir`、`c139_transfer_free`、在线校验登录态与定时清理过期文件。
- **中国电信天翼云盘（`cloud.189.cn`）支持**：
  - 支持分享解析、临时子目录 `SHARE_SAVE` 转存取链、签名直链 HTTPS 升级（下载端不携带 Cookie）、`Set-Cookie` 关键会话键自动轮换落盘及过期文件定时清理。
  - 后台支持独立配置 `tianyi_cookies`、`tianyi_save_dir` 与在线校验登录态。
- **GitHub 自动检测与安全在线更新**：
  - 新增 `app/version.py`（单一版本来源）与 `app/updater.py`（零第三方依赖），优先检测 GitHub Releases 并自动回退 Tags（10 分钟内存缓存）。
  - 管理员登录前/后台自动检测更新；前台「后台」链接旁显示提醒点，后台全页签支持横幅提示，设置页顶部提供「版本与在线更新」卡片与一键更新进度轮询。
  - 更新采用白名单覆盖（永不触碰 `data/`），自动保留油猴脚本自定义 `@match` / `@updateURL` / `@downloadURL`，支持 tar 包安全校验、`py_compile` 预检、依赖变动自动安装、备份与优雅重启。
- **顶栏版本号徽章**：`/` 与 `/admin` 标题右侧动态注入当前版本（如 `v1.5.0`），避免硬编码过期。

### 修复与改进
- **天翼免密分享解析修复**：`getShareInfoByCodeV2` 对部分公开分享（如 `shareMode=3`）仍会返回 `needAccessCode=1`；改为仅在传入提取码或缺少 `shareId` 时调用 `checkAccessCode`，且不再把 `success=false` 时的 `"成功"` 当成错误消息显示。
- **天翼非会员 >4 GB 文件下载修复**：`open/file/getFileDownloadUrl` 返回 `FileTooLarge` 时，自动回退 `/v2/getFileDownloadUrl.action` 获取可用签名直链（同时补齐 HTTP ≥ 400 且无 `res_code` 时的错误处理）。
- **地址栏 URL 编码提取码兼容**：天翼 / 移动云盘及前端实时识别均支持对 Chrome 地址栏复制的 `%`-编码中文（如 `%EF%BC%88%E8%AE%BF%E9%97%AE%E7%A0%81%EF%BC%9Axxxx%EF%BC%89`）自动解码后再匹配提取码。
- **油猴脚本升至 `v1.3.2`**：补充 `@connect 139.com / 189.cn / ctyun.cn / myhuaweicloud.com`，同步更新页面参数 `?v=1.3.2`。
- **前后台 UI 布局优化**：统一响应式容器与顶栏 CSS 变量、优化移动端安全区与紧凑导航栏、步骤二已选清单支持粘性定位（`position: sticky`），改进卡片间距与版本徽章排版。

## [v1.4.0] - 2027-01-01

### 新增
- **UC 网盘支持**：与夸克同构接入 `pc-api.uc.cn`（`pr=UCBrowser`），支持分享解析、目录浏览、免转存/转存兜底提取、API 票据代理、过期文件清理与后台独立 Cookie 管理。
- **夸克 / UC 免转存直链**：默认优先调用 `file/download` 携带 `fids_token` / `pwd_id` / `stoken` 直接获取直链，不占站长网盘空间；支持文件夹递归展开，免转存失败或关闭开关时自动回退转存模式。
- **夸克 / UC `__puus` 自动续期保活**：只要长效 `__pus` 存在，每 90 分钟节流及遇 `401/412` 时自动摘除 `__puus` 请求 `config` 接口续期，并原子落盘回 `data/config.json`；后台提供「续期 `__puus`」手动触发按钮与状态展示。
- **三入口直链质量打分**：取链时按 HTTPS、签名参数与剩余有效期（`<600s` 扣分且不提前收工）在多个官方入口间择优。
- **新增配置项**：`quark_transfer_free`（默认 `true`）、`uc_cookies`、`uc_save_dir`（默认 `/来自Bot`）。

### 修复与改进
- **链接解析加固**：使用 host 正则精确匹配域名（防伪装域名）、截断拼接的第二条 URL、支持 `/s/{id}/{fid}` 与 `#/list/share/{fid}` 子目录定位、提取码负向后顾防 `pwd1234` 误判。
- **免转存历史记录优化**：免转存结果不写入 `transfer_cache`，避免历史页出现无法复用的「复用直链」按钮（仍记入提取记录供「重新提取」）。
- **下载票据与请求头**：免转存 API 下载票据仅保存文件标识与分享凭证（不存直链 URL），下载时实时签发并携带 `User-Agent` / `Cookie` / `Referer`；推送下载器（Motrix / Aria2 / Gopeed）同步透传 `Referer`。
- **油猴脚本升至 `v1.3.1`**：支持 `uc.cn`（3 线程防断连），`header-fetch` 回退模式按 `uc.cn` / `quark.cn` 动态设置 `Origin` / `Referer`，同步更新页面下载链接参数 `?v=1.3.1`。
- **后台设置增强**：新增「夸克 / UC 优先免转存」开关、兜底转存目录与 UC Cookie 卡片。

## [2026-12-30]
- **百度网盘修复**（`ec1e230`）：遇 `curl(61)` 解压错误时自动改用 `Accept-Encoding: identity` 重试；补齐失效分享 HTTP 404 检查；兼容新版 `/s/5xxx`（23 位）短链前缀。

## [2026-12-25]
- **油猴脚本 `v1.3.0`**（`67efd4e`）：彻底修复下载越来越慢、Tampermonkey MV3 下中止不回调导致线程假死、以及 OPFS 写盘瓶颈；新增尾部对冲竞速与百度 CDN 节点 URL 复用。
- **油猴脚本 `v1.2.0`**（`f9e56cc`）：新增分块停滞看门狗、移除每块串行阻塞写盘、改善尾块卡顿与自适应降块。

## [v1.0.0] - 2026-12-24
- 初始开源版本（`ced762e`）：百度与夸克双网盘直链提取站、多用户与一次性验证码登录、目录浏览多选、历史复用、Motrix / Aria2 / Gopeed 多下载器推送、油猴直连、API 票据代理与后台管理。
- 补充下载器配置截图与油小猴致谢说明（`2b0c63b`、`f1c2f82`）。
