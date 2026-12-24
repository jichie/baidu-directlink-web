# astrbot_plugin_webdl

AstrBot 插件：在聊天里生成 [baidu-directlink-web](../)（百度/夸克网盘直链提取站）的一次性提取验证码，并发回会话。

> ℹ️ **提示**：本联动插件已合并至 [jichie/astrbot_plugin_baidu_curl](https://github.com/jichie/astrbot_plugin_baidu_curl)，后续维护与更新请优先前往该仓库。本目录保留用于说明接口协议与快速参考。

百度凭证（BDUSS Cookie 等）完全由网站端持有，本插件**只调用网站的 Bot API 生成验证码，不接触任何百度凭证**，因此默认对所有会话开放（也可用白名单收紧）。

## 安装

1. 把 `astrbot_plugin_webdl` 整个目录放到 AstrBot 的插件目录：
   ```
   AstrBot/data/plugins/astrbot_plugin_webdl/
   ├── main.py
   ├── metadata.yaml
   ├── _conf_schema.json
   └── README.md
   ```
2. 重启 AstrBot（或在 WebUI 插件页重载插件）。
3. 在 WebUI → 插件管理 → astrbot_plugin_webdl → 配置中填入 `web_base_url` 和 `api_key`。

## 配置项

| 配置项 | 类型 | 必填 | 默认 | 说明 |
|---|---|---|---|---|
| `web_base_url` | string | 是 | 空 | 网站地址，如 `http://127.0.0.1:9600`。插件调用 `{web_base_url}/api/bot/otp` |
| `api_key` | string | 是 | 空 | 网站的 `bot_api_key`（config.json），不一致会返回 401 |
| `site_url` | string | 否 | 空 | 回复给用户的登录入口，留空用 `web_base_url`。适合插件走内网调 API、用户用外网地址访问的场景 |
| `allow_sessions` | list | 否 | `[]` | 会话白名单（群号/用户ID）。留空 = 所有会话可用；填写后仅白名单内会话可用 |

## 指令

| 指令 | 作用 |
|---|---|
| `/bdl` | 生成 1 个验证码 |
| `/bdl 3` | 生成 3 个（1-10） |
| `/bdl 3 张三用` | 生成 3 个，备注「张三用」 |
| `/bdl 张三用` | 生成 1 个，备注「张三用」 |
| `/bdl查询` | 查看最近 10 个验证码（码 / 未用·已用·已过期 / 过期时间） |
| 消息包含「生成验证码」 | 同 `/bdl`，可带数量与备注，如「生成验证码 2 李四用」 |

生成成功时回复示例：

```
✅ 已生成 1 个一次性验证码（60 分钟内有效）：
🔑 A1B2C3

📥 打开 https://your-domain.example.com → 选「验证码登录」→ 粘贴验证码
⚠️ 每个验证码只能完整提取一次
💡 打开网站 → 一次性验证码登录 → 粘贴验证码即可提取一次
```

错误提示：

- API Key 不匹配（网站返回 401）：`❌ API Key 不匹配：请核对网站 config.json 的 bot_api_key 与插件配置`
- 网站不可达/超时（10 秒）：`❌ 无法连接网站 {url}，请确认网站在运行`

## 与 Web 站的联动示意

```
用户(聊天)                     AstrBot                      Web 站(baidu-directlink-web)
   │  /bdl 3 张三用               │                                │
   ├──────────────────────────►   │  POST /api/bot/otp             │
   │                              │  Header: X-API-Key: <key>      │
   │                              │  ?count=3&note=张三用           │
   │                              ├──────────────────────────────► │
   │                              │  {"codes":[...], "ttl":60}     │
   │                              │◄──────────────────────────────┤
   │  ✅ 已生成 3 个一次性验证码…   │                                │
   │◄──────────────────────────┤   │                                │
   │                                                              │
   │  打开网站 → 验证码登录 → 粘贴其中一个码                          │
   ├──────────────────────────────────────────────────────────────► │
   │  （网站端验证并完成一次提取，该码立即失效）                        │
```

对应网站端 API：

- `POST /api/bot/otp`：生成验证码，query 参数 `note`（≤100 字符）、`count`（1-10，默认 1）
- `GET /api/bot/otp/list`：最近验证码列表（`/bdl查询` 使用）
- 鉴权：两者都要求 Header `X-API-Key` 等于网站 `config.json` 的 `bot_api_key`
