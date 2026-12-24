"""
百度直链提取站 联动插件 v1.0.0
在聊天里生成 Web 站（baidu-directlink-web）的一次性提取验证码并发回会话。
站点端持有百度凭证，本插件只调用网站 Bot API，不接触 Cookie。
指令：/bdl [数量] [备注]、/bdl查询，或消息包含「生成验证码」触发。
"""
from __future__ import annotations

import asyncio
import re
import time

import aiohttp

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star
from astrbot.core.platform.astr_message_event import AstrMessageEvent

# 「生成验证码」触发词
_RE_TRIGGER = re.compile(r"生成验证码")


class WebdlPlugin(Star):
    _TIMEOUT_SECONDS = 10
    _MAX_CODES = 10
    _MAX_LIST = 10

    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        cfg = dict(config or {})
        self.web_base_url: str = str(cfg.get("web_base_url", "")).strip().rstrip("/")
        self.api_key: str = str(cfg.get("api_key", "")).strip()
        self.site_url: str = str(cfg.get("site_url", "")).strip().rstrip("/") or self.web_base_url
        # 留空 = 所有会话可用（本插件只生成验证码、不接触百度凭证，默认放开）
        self.allow_sessions: list = cfg.get("allow_sessions", []) or []

    async def terminate(self):
        pass

    # ---------------- 会话与配置检查 ----------------

    def _allowed(self, event: AstrMessageEvent) -> bool:
        """白名单为空 → 放行所有会话；非空 → 仅白名单内 session_id 可用。"""
        return not self.allow_sessions or event.session_id in self.allow_sessions

    def _configured(self) -> bool:
        return bool(self.web_base_url and self.api_key)

    # ---------------- 指令入口 ----------------

    @filter.command("bdl")
    async def cmd_bdl(self, event: AstrMessageEvent):
        """生成网站一次性验证码：/bdl [数量] [备注]；/bdl 查询 等价 /bdl查询。"""
        if self._strip_cmd(event.message_str).strip() == "查询":
            async for msg in self._handle_list(event):
                yield msg
            return
        async for msg in self._handle_generate(event, event.message_str):
            yield msg

    @filter.command("bdl查询")
    async def cmd_bdl_list(self, event: AstrMessageEvent):
        """查询最近验证码：/bdl查询。"""
        async for msg in self._handle_list(event):
            yield msg

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_message(self, event: AstrMessageEvent):
        """消息包含「生成验证码」时触发（/bdl 指令已由 command 过滤器处理，跳过避免重复响应）。"""
        text = event.message_str.strip()
        if not _RE_TRIGGER.search(text):
            return
        first = text.split(None, 1)[0].lower() if text else ""
        # 消息以 /bdl 开头 → 指令分支已处理，这里跳过
        if first.lstrip("/") in ("bdl", "bdl查询"):
            return
        async for msg in self._handle_generate(event, text):
            yield msg

    # ---------------- 业务流程 ----------------

    async def _handle_generate(self, event: AstrMessageEvent, text: str):
        """生成验证码公共流程：检查 → 解析参数 → 请求 → 回复。"""
        if not self._allowed(event):
            return
        if not self._configured():
            yield event.plain_result(
                "⚠️ 插件未配置完成：请在设置中填写 web_base_url 和 api_key"
            )
            return
        count, note = self._parse_args(text)
        params: dict = {"count": count}
        if note:
            params["note"] = note
        body, error = await self._api_call(
            "POST", self.web_base_url + "/api/bot/otp", params
        )
        if error:
            yield event.plain_result(error)
            return

        codes = [str(c) for c in body.get("codes", [])]
        ttl = self._to_int(body.get("ttl_minutes"), 60)
        tip = str(body.get("tip", "")).strip()
        if not codes:
            yield event.plain_result("❌ 网站返回数据异常（codes 为空）")
            return
        site = self.site_url.rstrip("/")
        lines = ["━━━━━━━━━━━━━━━━", "🎫 一次性提取验证码", "━━━━━━━━━━━━━━━━"]
        for i, code in enumerate(codes, 1):
            lines.append(f"  {i}. {code}")
        lines.append(f"⏱ 有效期 {ttl} 分钟 · 每码限用 1 次")
        lines.append("")
        lines.append("📖 使用步骤：")
        lines.append(f"  1️⃣ 打开 {site}")
        lines.append("  2️⃣ 选「验证码登录」")
        lines.append("  3️⃣ 粘贴上面的验证码")
        lines.append("  4️⃣ 粘贴网盘分享链接 → 选文件 → 提取")
        lines.append("")
        lines.append("🚀 提取完成后可在页面一键推送到 Motrix/aria2 满速下载，或用 API 下载（≤100MB）")
        if tip:
            lines.append(f"💬 {tip}")
        yield event.plain_result("\n".join(lines))

    async def _handle_list(self, event: AstrMessageEvent):
        """查询最近验证码（码、状态、过期时间），最多显示 10 条。"""
        if not self._allowed(event):
            return
        if not self._configured():
            yield event.plain_result(
                "⚠️ 插件未配置完成：请在设置中填写 web_base_url 和 api_key"
            )
            return
        body, error = await self._api_call(
            "GET", self.web_base_url + "/api/bot/otp/list"
        )
        if error:
            yield event.plain_result(error)
            return

        otps = body.get("otps", [])
        if not otps:
            yield event.plain_result("📭 暂无验证码记录")
            return
        now = int(time.time())
        shown = otps[: self._MAX_LIST]
        lines = [f"📋 最近 {len(shown)} 个验证码："]
        for o in shown:
            code = str(o.get("code", ""))
            status = self._otp_status(o, now)
            expires_at = self._to_int(o.get("expires_at"))
            expires = time.strftime("%m-%d %H:%M", time.localtime(expires_at)) if expires_at else "未知"
            note = str(o.get("note", "")).strip()
            suffix = f"（{note}）" if note else ""
            lines.append(f"{code} | {status} | 过期 {expires}{suffix}")
        yield event.plain_result("\n".join(lines))

    # ---------------- 参数解析 ----------------

    @staticmethod
    def _strip_cmd(text: str) -> str:
        """去掉开头的 bdl / bdl查询 指令词（command 过滤器可能剥离也可能保留，双保险）。"""
        parts = text.split(None, 1)
        if parts and parts[0].lower().lstrip("/") in ("bdl", "bdl查询"):
            return parts[1] if len(parts) > 1 else ""
        return text

    def _parse_args(self, text: str) -> tuple[int, str]:
        """解析数量与备注，返回 (count, note)。

        第一个 token 是纯数字 → 数量（1-10），其余拼为备注；否则全部当备注。
        "/bdl" → (1, "")；"/bdl 3" → (3, "")；"/bdl 3 张三用" → (3, "张三用")；
        "/bdl 张三用" → (1, "张三用")；"生成验证码 3 张三用" → (3, "张三用")。
        """
        rest = self._strip_cmd(text).replace("生成验证码", " ", 1)
        parts = rest.split()
        count = 1
        note_parts: list[str] = []
        if parts and parts[0].isdigit():
            count = int(parts[0])
            note_parts = parts[1:]
        else:
            note_parts = parts
        count = max(1, min(self._MAX_CODES, count))
        note = " ".join(note_parts)[:100]
        return count, note

    # ---------------- Web API 请求 ----------------

    def _headers(self) -> dict:
        return {"X-API-Key": self.api_key}

    async def _api_call(
        self, method: str, url: str, params: dict | None = None
    ) -> tuple[dict, str | None]:
        """请求网站 API，返回 (body, error)。

        成功：body 为响应 JSON dict，error 为 None。
        失败：body 为空 dict，error 为需要发给用户的错误消息。
        """
        try:
            timeout = aiohttp.ClientTimeout(total=self._TIMEOUT_SECONDS)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.request(
                    method, url, headers=self._headers(), params=params
                ) as resp:
                    if resp.status == 401:
                        return {}, "❌ API Key 不匹配：请核对网站 config.json 的 bot_api_key 与插件配置"
                    body = await resp.json(content_type=None)
                    if resp.status != 200:
                        return {}, f"❌ 网站 API 异常（HTTP {resp.status}）：{body}"
                    return (body if isinstance(body, dict) else {}), None
        except (asyncio.TimeoutError, aiohttp.ClientError) as e:
            logger.warning(f"webdl 请求失败 {url}: {e!r}")
            return {}, f"❌ 无法连接网站 {url}，请确认网站在运行"
        except Exception:
            logger.exception("webdl 请求出现未知异常")
            return {}, "❌ 请求网站时发生未知错误，详见 AstrBot 日志"

    # ---------------- 工具 ----------------

    @staticmethod
    def _to_int(value, default: int = 0) -> int:
        """时间戳等字段的安全整数转换。"""
        try:
            return int(value)
        except (TypeError, ValueError):
            return default

    @staticmethod
    def _otp_status(o: dict, now: int) -> str:
        used_at = WebdlPlugin._to_int(o.get("used_at"))
        if used_at:
            return "已用"
        if WebdlPlugin._to_int(o.get("expires_at")) <= now:
            return "已过期"
        return "未用"
