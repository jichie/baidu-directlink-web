"""夸克 / UC 网盘核心客户端。

关键协议特性：
- 夸克与 UC 同构，共用 clouddrive 接口；主要差异在 API 主机、pr/ve 参数与客户端 UA：
  - 夸克：drive-pc.quark.cn，pr=ucpro
  - UC：pc-api.uc.cn（注意不是 drive.uc.cn，后者只返回前端 SPA HTML），pr=UCBrowser
- 支持分享免转存直链：POST /1/clouddrive/file/download 携带 fids_token/pwd_id/stoken
- 支持 __puus 自动续期：只要长效 __pus 存在，摘掉 __puus 请求 /1/clouddrive/config
  即可从 Set-Cookie 获取新鲜 __puus（90 分钟定时续期 + 401/412 自动重试一次）
- 支持三入口直链质量打分（HTTPS / 签名参数 / 剩余有效期）择优
"""
from __future__ import annotations

import asyncio
import random
import re
import threading
import time
import urllib.parse

from curl_cffi import requests as cffi_requests


DRIVE_PROFILES = {
    "quark": {
        "drive": "quark",
        "label": "夸克",
        "api_base": "https://drive-pc.quark.cn",
        "app_base": "https://drive-m.quark.cn",
        "config_url": "https://drive-pc.quark.cn/1/clouddrive/config?pr=ucpro&fr=pc",
        "account_url": "https://pan.quark.cn/account/info",
        "referer": "https://pan.quark.cn/",
        "origin": "https://pan.quark.cn",
        "pr": "ucpro",
        "ve": "3.20.0",
        "ua": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) quark-cloud-drive/3.20.0 Chrome/112.0.5615.165 "
            "Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch"
        ),
        "web_ua": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "extra_headers": {},
        "share_host_re": re.compile(r"^(?:[\w-]+\.)*quark\.cn$", re.IGNORECASE),
        "share_url_fmt": "https://pan.quark.cn/s/{pwd_id}",
        "has_social_token": True,
    },
    "uc": {
        "drive": "uc",
        "label": "UC",
        "api_base": "https://pc-api.uc.cn",
        "app_base": "https://pc-api.uc.cn",
        "config_url": "https://pc-api.uc.cn/1/clouddrive/config?pr=UCBrowser&fr=pc",
        "account_url": "https://drive.uc.cn/account/info",
        "referer": "https://drive.uc.cn/",
        "origin": "https://drive.uc.cn",
        "pr": "UCBrowser",
        "ve": "1.8.8",
        "ua": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) uc-cloud-drive/2.5.20 Chrome/100.0.4896.160 "
            "Electron/18.3.5.4-b478491100 Safari/537.36 Channel/ucpan_other_ch"
        ),
        "web_ua": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
        ),
        "extra_headers": {
            "Sec-Ch-Ua": '"Not=A?Brand";v="99", "Chromium";v="100", "Google Chrome";v="100"',
        },
        "share_host_re": re.compile(r"^(?:[\w-]+\.)*uc\.cn$", re.IGNORECASE),
        "share_url_fmt": "https://drive.uc.cn/s/{pwd_id}",
        "has_social_token": False,
    },
}

_EXPIRY_KEYS = ("Expires=", "expire=", "x-oss-expires=")
_MIN_EXPIRES_UNIX = 946684800
_MAX_EXPIRES_UNIX = 7258118400
_SHORT_LIFETIME_SECONDS = 600
_FAST_PATH_SCORE = 130


def extract_url_expiry(url: str) -> int | None:
    """解析直链 query 中的过期时间戳（Unix 秒），兼容毫秒与十六进制。"""
    if not url:
        return None
    low = url.lower()
    for key in _EXPIRY_KEYS:
        idx = low.find(key.lower())
        if idx < 0:
            continue
        start = idx + len(key)
        end = start
        while end < len(url) and url[end] not in ("&", "#"):
            end += 1
        raw = url[start:end].strip()
        if len(raw) < 6:
            continue
        val = None
        if raw.isdigit():
            val = int(raw)
            if val > 100_000_000_000:
                val //= 1000
        else:
            try:
                val = int(raw, 16)
            except ValueError:
                val = None
        if val is not None and _MIN_EXPIRES_UNIX <= val <= _MAX_EXPIRES_UNIX:
            return val
    return None


def remaining_lifetime_seconds(url: str, now_ts: float | None = None) -> int | None:
    exp = extract_url_expiry(url)
    if exp is None:
        return None
    now = time.time() if now_ts is None else now_ts
    return int(exp - now)


def has_adequate_lifetime(url: str, min_seconds: int = _SHORT_LIFETIME_SECONDS) -> bool:
    rem = remaining_lifetime_seconds(url)
    return rem is None or rem >= min_seconds


def score_download_url(url: str) -> int:
    """对直链质量打分（负数代表不可用或已过期）。"""
    if not url or len(url) <= 20:
        return -1
    score = 0
    low = url.lower()
    if low.startswith("https://"):
        score += 100
    if "auth_key=" in low:
        score += 30
    if "expires=" in low:
        score += 15
    if "signature=" in low:
        score += 15
    if ".quark.cn" in low:
        score += 10
    if ".uc.cn" in low:
        score += 6
    if "cdn" in low:
        score += 5

    rem = remaining_lifetime_seconds(url)
    if rem is not None:
        if rem <= 0:
            score -= 300
        elif rem < _SHORT_LIFETIME_SECONDS:
            score -= 60
        elif rem < 3600:
            pass
        elif rem < 21600:
            score += 15
        else:
            score += 25

    if any(k in low for k in ("error", "denied", "forbidden")):
        score -= 200
    if len(url) < 60:
        score -= 20
    return score


def _avg_score(items: list[dict]) -> float:
    if not items:
        return -1.0
    total = 0
    for it in items:
        s = score_download_url(it.get("download_url") or "")
        total += max(0, s)
    return total / len(items)


def _total_score(items: list[dict]) -> int:
    return sum(max(0, score_download_url(it.get("download_url") or "")) for it in items)


def _is_usable_list(items: list[dict]) -> bool:
    return any(len((it.get("download_url") or "")) > 20 for it in (items or []))


def _fresh_enough(items: list[dict]) -> bool:
    if not items:
        return False
    return all(has_adequate_lifetime(it.get("download_url") or "") for it in items)


class QuarkClient:
    """夸克 / UC 网盘统一 API 封装。"""

    # 保留类属性兼容旧引用
    BASE_URL = "https://drive-pc.quark.cn"
    BASE_URL_APP = "https://drive-m.quark.cn"
    USER_AGENT = DRIVE_PROFILES["quark"]["ua"]
    MOBILE_UA = (
        "Mozilla/5.0 (Linux; U; Android 13; zh-CN; M2011K2C Build/TKQ1.220829.002) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/100.0.4896.58 "
        "Quark/7.4.5.680 Mobile Safari/537.36"
    )
    MOBILE_PARAMS = {
        "device_model": "M2011K2C",
        "entry": "default_clouddrive",
        "_t_group": "0%3A_s_vp%3A1",
        "dmn": "Mi%2B11",
        "fr": "android",
        "pf": "3300",
        "bi": "35937",
        "ve": "7.4.5.680",
        "ss": "411x875",
        "mi": "M2011K2C",
        "nt": "5",
        "nw": "0",
        "kt": "4",
        "pr": "ucpro",
        "sv": "release",
        "dt": "phone",
        "data_from": "ucapi",
        "app": "clouddrive",
        "kkkk": "1",
    }

    PUUS_REFRESH_INTERVAL = 90 * 60

    def __init__(self, cookie: str, drive: str = "quark", on_cookie_rotated=None):
        if drive not in DRIVE_PROFILES:
            raise ValueError(f"不支持的网盘类型: {drive}")
        self.drive = drive
        self.profile = DRIVE_PROFILES[drive]
        self.BASE_URL = self.profile["api_base"]
        self.BASE_URL_APP = self.profile["app_base"]
        self.USER_AGENT = self.profile["ua"]
        self.referer = self.profile["referer"]
        self.origin = self.profile["origin"]
        self.pr = self.profile["pr"]
        self.ve = self.profile["ve"]
        self._on_cookie_rotated = on_cookie_rotated

        self.cookie = (cookie or "").strip()
        self.mparam = self._match_mparam(self.cookie) if drive == "quark" else {}
        self._sessions: dict = {}
        self._social_token = ""
        self._social_token_expired = 0.0

        # __puus 自动续期状态（线程安全单飞闸门）
        self._puus_lock = threading.Lock()
        self._last_puus_refresh_at = 0.0
        self._last_puus_refresh_ok: bool | None = None
        self._last_puus_error = ""

    def update_cookie(self, cookie: str):
        self.cookie = (cookie or "").strip()
        self.mparam = self._match_mparam(self.cookie) if self.drive == "quark" else {}
        self._last_puus_refresh_at = 0.0
        self._last_puus_refresh_ok = None
        self._last_puus_error = ""
        self.close()

    def puus_status(self) -> dict:
        ck_map = self._parse_cookie_string(self.cookie)
        return {
            "has_pus": bool(ck_map.get("__pus")),
            "has_puus": bool(ck_map.get("__puus")),
            "last_refresh_at": int(self._last_puus_refresh_at) if self._last_puus_refresh_at else 0,
            "last_refresh_ok": self._last_puus_refresh_ok,
            "last_error": self._last_puus_error,
        }

    # ---------- Cookie 工具 ----------

    @staticmethod
    def _match_mparam(cookie: str) -> dict:
        mparam = {}
        kps = re.search(r"(?<!\w)kps=([a-zA-Z0-9%+/=]+)[;&]?", cookie)
        sign = re.search(r"(?<!\w)sign=([a-zA-Z0-9%+/=]+)[;&]?", cookie)
        vcode = re.search(r"(?<!\w)vcode=([a-zA-Z0-9%+/=]+)[;&]?", cookie)
        if kps and sign and vcode:
            mparam = {
                "kps": kps.group(1).replace("%25", "%"),
                "sign": sign.group(1).replace("%25", "%"),
                "vcode": vcode.group(1).replace("%25", "%"),
            }
        return mparam

    @staticmethod
    def _parse_cookie_string(cookie_str: str) -> dict:
        cookies = {}
        if not cookie_str:
            return cookies
        for item in cookie_str.split(";"):
            item = item.strip()
            if "=" in item:
                k, v = item.split("=", 1)
                cookies[k.strip()] = v.strip()
        return cookies

    @staticmethod
    def _strip_cookie(cookie_str: str, name: str) -> str:
        if not cookie_str or not name:
            return cookie_str or ""
        target = name.lower() + "="
        kept = []
        for raw in cookie_str.split(";"):
            p = raw.strip()
            if not p or p.lower().startswith(target):
                continue
            kept.append(p)
        return "; ".join(kept)

    @staticmethod
    def _upsert_cookie(cookie_str: str, name: str, value: str) -> str:
        if not name:
            return cookie_str or ""
        target = name.lower() + "="
        parts = []
        replaced = False
        for raw in (cookie_str or "").split(";"):
            p = raw.strip()
            if not p:
                continue
            if p.lower().startswith(target):
                parts.append(f"{name}={value}")
                replaced = True
            else:
                parts.append(p)
        if not replaced:
            parts.append(f"{name}={value}")
        return "; ".join(parts)

    def _base_headers(self, method: str = "GET") -> dict:
        h = {
            "referer": self.referer,
            "user-agent": self.USER_AGENT,
        }
        h.update(self.profile.get("extra_headers") or {})
        if method == "POST":
            h["content-type"] = "application/json"
            h["origin"] = self.origin
        return h

    def _get_sync_session(self, with_cookie: bool = True):
        key = "auth" if with_cookie else "bare"
        if self._sessions.get(key) is None:
            s = cffi_requests.Session(impersonate="chrome120", timeout=25)
            if with_cookie:
                for k, v in self._parse_cookie_string(self.cookie).items():
                    if v:
                        s.cookies.set(k, v)
            self._sessions[key] = s
        return self._sessions[key]

    def _jar_cookie_string(self, sess) -> str:
        try:
            merged = dict(self._parse_cookie_string(self.cookie))
            merged.update({k: v for k, v in dict(sess.cookies).items() if v})
            return "; ".join(f"{k}={v}" for k, v in merged.items())
        except Exception:
            return self.cookie

    def _sync_cookie_to_session(self, updates: dict[str, str]):
        sess = self._sessions.get("auth")
        if sess is None:
            return
        for k, v in updates.items():
            try:
                sess.cookies.set(k, v)
            except Exception:
                pass

    def close(self):
        for s in self._sessions.values():
            try:
                s.close()
            except Exception:
                pass
        self._sessions = {}

    # ---------- __puus 自动续期与保活 ----------

    def _refresh_puus_sync(self, force: bool = False) -> bool:
        """去掉 __puus 请求 config 接口，从 Set-Cookie 接收新 __puus。"""
        if not self.cookie:
            self._last_puus_refresh_ok = False
            self._last_puus_error = "Cookie 为空"
            return False

        now = time.time()
        if not force and self._last_puus_refresh_at and (now - self._last_puus_refresh_at) < self.PUUS_REFRESH_INTERVAL:
            return bool(self._last_puus_refresh_ok)

        with self._puus_lock:
            now = time.time()
            if not force and self._last_puus_refresh_at and (now - self._last_puus_refresh_at) < self.PUUS_REFRESH_INTERVAL:
                return bool(self._last_puus_refresh_ok)

            self._last_puus_refresh_at = now
            ck_map = self._parse_cookie_string(self.cookie)
            if not ck_map.get("__pus"):
                self._last_puus_refresh_ok = False
                self._last_puus_error = "缺少 __pus 长效凭证"
                return False

            stripped = self._strip_cookie(self.cookie, "__puus")
            if not stripped:
                self._last_puus_refresh_ok = False
                self._last_puus_error = "摘除 __puus 后 Cookie 为空"
                return False

            headers = self._base_headers("GET")
            headers["Cookie"] = stripped
            old_cookie = self.cookie
            try:
                with cffi_requests.Session(impersonate="chrome120", timeout=20) as sess:
                    resp = sess.get(self.profile["config_url"], headers=headers, timeout=20)
                    new_cookies = dict(resp.cookies)
                    try:
                        jar_cookies = dict(sess.cookies)
                        for k, v in jar_cookies.items():
                            if v and k not in new_cookies:
                                new_cookies[k] = v
                    except Exception:
                        pass
            except Exception as e:
                self._last_puus_refresh_ok = False
                self._last_puus_error = f"请求失败: {e}"
                return False

            fresh_puus = new_cookies.get("__puus") or ""
            if not fresh_puus:
                self._last_puus_refresh_ok = False
                self._last_puus_error = f"未返回新 __puus（HTTP {resp.status_code}）"
                return False

            updates = {"__puus": fresh_puus}
            updated = self._upsert_cookie(old_cookie, "__puus", fresh_puus)
            fresh_pus = new_cookies.get("__pus") or ""
            if fresh_pus and fresh_pus != ck_map.get("__pus"):
                updates["__pus"] = fresh_pus
                updated = self._upsert_cookie(updated, "__pus", fresh_pus)

            self.cookie = updated
            if self.drive == "quark":
                self.mparam = self._match_mparam(self.cookie)
            self._sync_cookie_to_session(updates)
            self._last_puus_refresh_ok = True
            self._last_puus_error = ""

            if callable(self._on_cookie_rotated) and updated != old_cookie:
                try:
                    self._on_cookie_rotated(self.drive, old_cookie, updated)
                except Exception:
                    pass
            return True

    async def refresh_puus(self, force: bool = False) -> bool:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, self._refresh_puus_sync, force)

    def _quick_validate_sync(self) -> bool | None:
        """轻量校验登录态。返回 True=有效 / False=明确失效 / None=网络波动未知。"""
        # 实测：UC 的 drive.uc.cn/account/info 必须用普通浏览器 UA，客户端 UA 会返回 AUTH_ERROR
        ua = self.profile["web_ua"] if self.drive == "uc" else self.USER_AGENT
        headers = {"user-agent": ua, "referer": self.referer}
        try:
            sess = self._get_sync_session(True)
            resp = sess.get(
                self.profile["account_url"],
                params={"fr": "pc", "platform": "pc"},
                headers=headers,
                timeout=12,
            )
            if resp.status_code in (401, 412):
                return False
            ct = (resp.headers.get("content-type") or "").lower()
            if "text/html" in ct:
                return False
            try:
                data = resp.json()
                if isinstance(data, dict) and data.get("success") is False and data.get("code") == "AUTH_ERROR":
                    return False
                if isinstance(data, dict) and data.get("data"):
                    return True
            except Exception:
                return None
        except Exception:
            pass
        return None

    async def keep_alive(self) -> bool:
        """后台保活：仅在有 __pus 时按 90 分钟节流续期 __puus。"""
        if not self.cookie:
            return False
        return await self.refresh_puus(force=False)

    # ---------- 底层请求（含 401/412 自动续期重试一次） ----------

    def _request_sync(self, method, url, params, body, with_cookie=True) -> tuple[dict, int]:
        h = self._base_headers(method)
        sess = self._get_sync_session(with_cookie)
        try:
            if method == "POST":
                r = sess.post(url, params=params, json=body, headers=h, timeout=25)
            else:
                r = sess.get(url, params=params, headers=h, timeout=25)
            status = int(r.status_code)
            ct = (r.headers.get("content-type") or "").lower()
            if "text/html" in ct and status in (200, 401, 403):
                return {
                    "status": 401,
                    "code": 401,
                    "message": f"{self.profile['label']}登录态无效或已过期，请更新 Cookie",
                }, 401
            return r.json(), status
        except Exception as e:
            return {"status": 500, "code": -1, "message": f"网络请求失败: {e}"}, 500

    async def _request(self, method, url, *, params=None, body=None, with_cookie=True) -> dict:
        loop = asyncio.get_running_loop()
        data, status = await loop.run_in_executor(
            None, self._request_sync, method, url, params, body, with_cookie
        )
        if with_cookie and status in (401, 412) and self._parse_cookie_string(self.cookie).get("__pus"):
            await asyncio.sleep(random.uniform(2.0, 4.0))
            if await self.refresh_puus(force=True):
                data, status = await loop.run_in_executor(
                    None, self._request_sync, method, url, params, body, with_cookie
                )
        return data

    # ---------- 分享解析 ----------

    _KOULING_MARKER_RE = re.compile(r"/~[A-Za-z0-9]+~:/?")
    _KOULING_MAX_LEN = 200
    _KOULING_WRAPPERS = [("「", "」"), ("『", "』"), ("【", "】"), ("“", "”"), ('"', '"'), ("《", "》")]
    _PWD_ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
    _URL_EXTRACT_RE = re.compile(r"https?://[^\s\"'<>，。；、）】]+", re.IGNORECASE)
    _BARE_HOST_RE = re.compile(
        r"(?:[\w-]+\.)*(?:quark\.cn|uc\.cn)/[^\s\"'<>，。；、）】]+",
        re.IGNORECASE,
    )
    _PASSCODE_QUERY_RE = re.compile(r"[?&](?:pwd|passcode|password)=([A-Za-z0-9]{1,16})", re.IGNORECASE)
    _PASSCODE_CN_RE = re.compile(
        r"(?<![/A-Za-z0-9])(?:提取码|提取碼|密码|密碼|访问码|訪問碼|口令)\s*[=:：]?\s*([A-Za-z0-9]{4})",
        re.IGNORECASE,
    )

    @classmethod
    def _clean_kouling(cls, text: str) -> str:
        t = (text or "").strip()
        for op, cl in cls._KOULING_WRAPPERS:
            if len(t) >= 2 and t[0] == op and t[-1] == cl:
                inner = t[1:-1]
                if op not in inner and cl not in inner:
                    t = inner.strip()
                break
        return t

    @classmethod
    def is_kouling(cls, text: str) -> bool:
        """判断文本是否为不含 URL 的夸克 APP 分享口令（如 /~31563chbu6~:/）。"""
        t = cls._clean_kouling(text)
        if not t or len(t) > cls._KOULING_MAX_LEN:
            return False
        low = t.lower()
        if "http://" in low or "https://" in low or "pan.quark.cn" in low or "drive.uc.cn" in low or "pan.baidu.com" in low:
            return False
        if cls._KOULING_MARKER_RE.search(t):
            return True
        return "夸克" in t and any(k in t for k in ("分享", "获取", "口令", "打开"))

    def _resolve_kouling_sync(self, text: str, api_url: str, api_key: str) -> dict:
        """同步调用口令解析服务（仅 step=parse 换取 pwdId，绝不发送任何 Cookie）。"""
        cleaned = self._clean_kouling(text)
        if not cleaned or len(cleaned) > self._KOULING_MAX_LEN:
            return {"success": False, "error": "口令为空或过长"}
        headers = {
            "X-API-Key": api_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        payload = {
            "clipboard": cleaned,
            "platform": "auto",
            "step": "parse",
        }
        try:
            with cffi_requests.Session(impersonate="chrome120", timeout=15) as sess:
                resp = sess.post(api_url, json=payload, headers=headers, timeout=15)
                status = resp.status_code
                try:
                    body = resp.json()
                except Exception:
                    body = {}
        except Exception as e:
            return {"success": False, "error": f"口令解析服务连接失败: {e}"}

        if not isinstance(body, dict) or not body.get("success"):
            server_msg = str((body or {}).get("msg") or "").strip() if isinstance(body, dict) else ""
            if server_msg:
                return {"success": False, "error": f"口令解析失败: {server_msg}"}
            if status in (401, 403):
                return {"success": False, "error": "口令解析服务鉴权失败（API Key 可能已轮换）"}
            if status == 404:
                return {"success": False, "error": "口令解析服务暂不可用"}
            if status == 413:
                return {"success": False, "error": "口令文本过长"}
            if status == 429:
                return {"success": False, "error": "口令解析服务繁忙，请稍后再试"}
            if 200 <= status < 300:
                return {"success": False, "error": "无法识别该口令，请改用完整分享链接"}
            return {"success": False, "error": f"口令解析失败（HTTP {status}）"}

        data = body.get("data")
        if not isinstance(data, dict):
            return {"success": False, "error": "口令解析失败：响应缺少 data"}
        platform = str(data.get("platform") or "").strip().lower()
        target_drive = "uc" if platform == "uc" else "quark"
        pwd_id = str(data.get("pwdId") or "").strip()
        if not pwd_id or not self._PWD_ID_RE.match(pwd_id):
            return {"success": False, "error": "口令解析失败：未获取到有效的分享 ID"}
        return {
            "success": True,
            "drive": target_drive,
            "pwd_id": pwd_id,
            "url": DRIVE_PROFILES[target_drive]["share_url_fmt"].format(pwd_id=pwd_id),
            "title": str(data.get("title") or "").strip(),
        }

    async def resolve_kouling(self, text: str, cfg: dict | None = None) -> dict:
        """将夸克 / UC APP 分享口令还原为标准分享链接。"""
        c = cfg or {}
        if not c.get("quark_kouling_enabled", True):
            return {
                "success": False,
                "error": "站点未启用口令解析，请在 APP 打开后复制完整分享链接",
            }
        api_url = str(c.get("quark_kouling_api_url") or "").strip()
        api_key = str(c.get("quark_kouling_api_key") or "").strip()
        if not api_url or not api_key:
            return {
                "success": False,
                "error": "站点未配置口令解析服务（quark_kouling_api_url / quark_kouling_api_key）",
            }
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self._resolve_kouling_sync, text, api_url, api_key
        )

    @classmethod
    def detect_drive_from_text(cls, text: str) -> str | None:
        """按 URL 主机名精确识别 quark / uc（防伪装域名）。"""
        t = (text or "").strip()
        if not t:
            return None
        m = cls._URL_EXTRACT_RE.search(t)
        raw_url = m.group(0).rstrip(".,;)]}") if m else ""
        if not raw_url:
            bm = cls._BARE_HOST_RE.search(t)
            if bm:
                raw_url = "https://" + bm.group(0).rstrip(".,;)]}")
        if raw_url:
            try:
                host = (urllib.parse.urlparse(raw_url).hostname or "").lower()
            except Exception:
                host = ""
            if host:
                for dk, prof in DRIVE_PROFILES.items():
                    if prof["share_host_re"].match(host):
                        return dk
        return None

    @classmethod
    def parse_share_link_for(cls, text: str, drive: str = "quark") -> dict:
        """从文本中解析指定网盘（quark/uc）的分享 pwd_id、passcode 与可选子目录 start_fid。"""
        prof = DRIVE_PROFILES[drive]
        res = {"pwd_id": "", "passcode": "", "start_fid": "0"}
        t = (text or "").strip()
        if not t:
            return res

        # 若粘入多条链接，在第二个 http 处截断，避免吞入下一条 URL
        m = cls._URL_EXTRACT_RE.search(t)
        raw_url = m.group(0).rstrip(".,;)]}") if m else ""
        if not raw_url:
            bm = cls._BARE_HOST_RE.search(t)
            if bm:
                raw_url = "https://" + bm.group(0).rstrip(".,;)]}")
        if not raw_url:
            return res

        second_http = raw_url.lower().find("http", 1)
        if second_http > 0:
            raw_url = raw_url[:second_http]

        try:
            parsed = urllib.parse.urlparse(raw_url)
            host = (parsed.hostname or "").lower()
        except Exception:
            return res

        if not prof["share_host_re"].match(host):
            return res

        sm = re.search(r"/s/([A-Za-z0-9_-]{4,64})", parsed.path)
        if sm:
            res["pwd_id"] = sm.group(1)

        # 可选子目录 fid：/s/{id}/{fid} 或 #/list/share/{fid}
        fm = re.search(r"/s/[A-Za-z0-9_-]{4,64}/([A-Za-z0-9]{16,64})", parsed.path)
        if not fm and parsed.fragment:
            fm = re.search(r"/list/share/([A-Za-z0-9]{16,64})(?:[/?#]|$)", parsed.fragment)
        if fm and fm.group(1) != res["pwd_id"]:
            res["start_fid"] = fm.group(1)

        qm = cls._PASSCODE_QUERY_RE.search("?" + (parsed.query or ""))
        if qm:
            res["passcode"] = qm.group(1)
        else:
            cm = cls._PASSCODE_CN_RE.search(t)
            if cm:
                res["passcode"] = cm.group(1)
        return res

    def parse_share_link(self, text: str) -> dict:
        return self.parse_share_link_for(text, self.drive)

    # ---------- 分享 API ----------

    async def get_stoken(self, pwd_id: str, passcode: str = "") -> dict:
        url = f"{self.BASE_URL}/1/clouddrive/share/sharepage/token"
        return await self._request(
            "POST", url,
            params={"pr": self.pr, "fr": "pc"},
            body={"pwd_id": pwd_id, "passcode": passcode},
        )

    async def get_detail(self, pwd_id: str, stoken: str, pdir_fid: str = "0") -> dict:
        items, page = [], 1
        while True:
            url = f"{self.BASE_URL}/1/clouddrive/share/sharepage/detail"
            params = {
                "pr": self.pr, "fr": "pc", "pwd_id": pwd_id, "stoken": stoken,
                "pdir_fid": str(pdir_fid), "force": "0", "_page": str(page),
                "_size": "50", "_fetch_banner": "0", "_fetch_share": "0",
                "_fetch_total": "1", "_sort": "file_type:asc,updated_at:desc",
                "ver": "2", "fetch_share_full_path": "0",
            }
            r = await self._request("GET", url, params=params)
            if r.get("code") != 0:
                return r
            lst = (r.get("data") or {}).get("list") or []
            if not lst:
                break
            items += lst
            total = int((r.get("metadata") or {}).get("_total") or 0)
            if total and len(items) >= total:
                break
            page += 1
            if page > 40:
                break
        return {"code": 0, "status": 200, "data": {"list": items}}

    # ---------- 网盘操作 ----------

    async def get_fids(self, paths: list) -> list:
        out = []
        while paths:
            batch, paths = paths[:50], paths[50:]
            url = f"{self.BASE_URL}/1/clouddrive/file/info/path_list"
            r = await self._request(
                "POST", url, params={"pr": self.pr, "fr": "pc"},
                body={"file_path": batch, "namespace": "0"},
            )
            if r.get("code") == 0:
                out += r.get("data") or []
            else:
                break
        return out

    async def mkdir(self, dir_path: str) -> dict:
        url = f"{self.BASE_URL}/1/clouddrive/file"
        return await self._request(
            "POST", url, params={"pr": self.pr, "fr": "pc", "uc_param_str": ""},
            body={"pdir_fid": "0", "file_name": "", "dir_path": dir_path,
                  "dir_init_lock": False},
        )

    async def save_file(self, fid_list, fid_token_list, to_pdir_fid,
                        pwd_id: str, stoken: str) -> dict:
        url = f"{self.BASE_URL}/1/clouddrive/share/sharepage/save"
        params = {
            "pr": self.pr, "fr": "pc", "uc_param_str": "", "app": "clouddrive",
            "__dt": str(int(random.uniform(1, 5) * 60 * 1000)),
            "__t": str(time.time()),
        }
        body = {
            "fid_list": fid_list, "fid_token_list": fid_token_list,
            "to_pdir_fid": to_pdir_fid, "pwd_id": pwd_id, "stoken": stoken,
            "pdir_fid": "0", "scene": "link",
        }
        return await self._request("POST", url, params=params, body=body)

    async def query_task(self, task_id: str, max_retry: int = 60) -> dict:
        for retry in range(max_retry):
            url = f"{self.BASE_URL}/1/clouddrive/task"
            params = {
                "pr": self.pr, "fr": "pc", "uc_param_str": "", "task_id": task_id,
                "retry_index": str(retry),
                "__dt": str(int(random.uniform(1, 5) * 60 * 1000)),
                "__t": str(time.time()),
            }
            r = await self._request("GET", url, params=params)
            if r.get("status") != 200:
                return r
            if (r.get("data") or {}).get("status") == 2:
                return r
            await asyncio.sleep(0.5)
        return {"status": 408, "code": -1, "message": "任务执行超时"}

    async def ls_dir(self, pdir_fid: str) -> dict:
        items, page = [], 1
        while True:
            url = f"{self.BASE_URL}/1/clouddrive/file/sort"
            params = {
                "pr": self.pr, "fr": "pc", "uc_param_str": "",
                "pdir_fid": str(pdir_fid), "_page": str(page), "_size": "50",
                "_fetch_total": "1", "_fetch_sub_dirs": "0",
                "_sort": "file_type:asc,updated_at:desc",
                "_fetch_full_path": "0", "fetch_all_file": "1",
                "fetch_risk_file_name": "1",
            }
            r = await self._request("GET", url, params=params)
            if r.get("code") != 0:
                return r
            lst = (r.get("data") or {}).get("list") or []
            if not lst:
                break
            items += lst
            total = int((r.get("metadata") or {}).get("_total") or 0)
            if total and len(items) >= total:
                break
            page += 1
            if page > 40:
                break
        return {"code": 0, "status": 200, "data": {"list": items}}

    # ---------- "暗号"加速令牌（仅夸克） ----------

    async def get_social_token(self) -> str:
        """获取加速令牌（缓存 1 小时，失败返回空串不阻塞）。"""
        if not self.profile.get("has_social_token"):
            return ""
        now_ms = time.time() * 1000
        if self._social_token and self._social_token_expired > now_ms + 60000:
            return self._social_token
        ts = int(time.time())
        url = (
            "https://drive-social-api.quark.cn/1/clouddrive/chat/conv/file/acquire_dl_token"
            "?pr=ucpro&fr=pc&sys=win32&ve=3.20.0&fr=win&la=zh-CN"
            "&ch=pckk%40product_guanwan"
        )
        r = await self._request(
            "POST", url,
            body={"conversation_id": "300000" + str(ts),
                  "conversation_type": 3, "msg_id": str(ts) + "000"},
        )
        data = r.get("data") or {}
        token = data.get("token", "")
        if r.get("code") == 0 and token:
            self._social_token = token
            self._social_token_expired = float(
                data.get("expired_timestamp") or (now_ms + 3600 * 1000)
            )
            return token
        return ""

    # ---------- 删除与清理 ----------

    async def delete(self, fids: list) -> dict:
        """删除文件/目录（进回收站）。"""
        url = f"{self.BASE_URL}/1/clouddrive/file/delete"
        params = {
            "pr": self.pr, "fr": "pc", "uc_param_str": "",
            "__dt": str(int(random.uniform(1, 5) * 60 * 1000)),
            "__t": str(time.time()),
        }
        return await self._request(
            "POST", url, params=params,
            body={"action_type": 2, "filelist": fids, "exclude_fids": []},
        )

    async def cleanup_old_files(self, save_dir: str, retention_hours: int) -> int:
        """清理 save_dir 中超过保留时长的文件（后台线程调用）。"""
        cutoff = time.time() - retention_hours * 3600
        fids = await self.get_fids([save_dir])
        if not fids or not fids[0].get("fid"):
            return 0
        to_pdir_fid = fids[0]["fid"]
        stale = []

        async def _walk(pdir_fid, depth=0):
            if depth > 5:
                return
            r = await self.ls_dir(pdir_fid)
            for item in r.get("data", {}).get("list", []):
                if item.get("dir"):
                    await _walk(item["fid"], depth + 1)
                else:
                    updated = item.get("updated_at") or 0
                    if updated and updated < cutoff:
                        stale.append(item["fid"])

        await _walk(to_pdir_fid)
        if not stale:
            return 0
        deleted = 0
        for i in range(0, len(stale), 50):
            batch = stale[i: i + 50]
            r = await self.delete(batch)
            if r.get("code") == 0:
                task_id = (r.get("data") or {}).get("task_id")
                if task_id:
                    t = await self.query_task(task_id)
                    if (t.get("data") or {}).get("status") == 2:
                        deleted += len(batch)
                else:
                    deleted += len(batch)
        return deleted

    # ---------- 直链（三入口质量打分择优 + 免转存） ----------

    def _download_variants(self, share_mode: bool) -> list[dict]:
        if share_mode:
            return [
                {"entry": "ft"},
                {"uc_param_str": ""},
                {"uc_param_str": "", "fr": "android"},
            ]
        return [
            {"uc_param_str": ""},
            {"uc_param_str": "", "entry": "ft"},
            {"uc_param_str": "", "fr": "android"},
        ]

    def _download_pc_sync(self, fids: list, extra_params: dict | None = None,
                          extra_body: dict | None = None) -> tuple[dict, str, int]:
        url = f"{self.BASE_URL}/1/clouddrive/file/download"
        params = {"pr": self.pr, "fr": "pc", "sys": "win32", "ve": self.ve}
        if extra_params:
            params.update(extra_params)
        body = {"fids": fids}
        if extra_body:
            body.update(extra_body)
        if self._social_token and self.profile.get("has_social_token"):
            body.setdefault("speedup_session", "")
            body.setdefault("token", self._social_token)
        h = self._base_headers("POST")
        try:
            sess = self._get_sync_session(True)
            r = sess.post(url, params=params, json=body, headers=h, timeout=25)
            status = int(r.status_code)
            ct = (r.headers.get("content-type") or "").lower()
            if "text/html" in ct and status in (200, 401, 403):
                return {"status": 401, "code": 401,
                        "message": f"{self.profile['label']}登录态无效或已过期，请更新 Cookie"}, "", 401
            return r.json(), self._jar_cookie_string(sess), status
        except Exception as e:
            return {"status": 500, "code": -1, "message": f"网络请求失败: {e}"}, "", 500

    def _download_mobile_sync(self, fids: list) -> tuple[dict, str, int]:
        params = dict(self.MOBILE_PARAMS)
        params.update(self.mparam)
        url = f"{self.BASE_URL_APP}/1/clouddrive/file/download"
        body = {"fids": fids}
        if self._social_token and self.profile.get("has_social_token"):
            body["speedup_session"] = ""
            body["token"] = self._social_token
        h = {"content-type": "application/json", "user-agent": self.MOBILE_UA}
        try:
            sess = self._get_sync_session(True)
            r = sess.post(url, params=params, json=body, headers=h, timeout=25)
            return r.json(), self._jar_cookie_string(sess), int(r.status_code)
        except Exception as e:
            return {"status": 500, "code": -1, "message": str(e)}, "", 500

    async def _download_best(self, fids: list, *, share_mode: bool = False,
                             extra_body: dict | None = None) -> tuple[dict, str, str]:
        """按三个官方入口取链并打分择优；遇 401/412 自动续期 __puus 重试一次。"""
        loop = asyncio.get_running_loop()
        best = None
        last_data = {"status": 500, "code": -1, "message": "获取直链失败"}
        last_ck = ""
        auth_retried = False

        for idx, extra_params in enumerate(self._download_variants(share_mode)):
            data, ck, status = await loop.run_in_executor(
                None, self._download_pc_sync, fids, extra_params, extra_body
            )
            if (
                not auth_retried
                and status in (401, 412)
                and self._parse_cookie_string(self.cookie).get("__pus")
            ):
                auth_retried = True
                await asyncio.sleep(random.uniform(2.0, 4.0))
                if await self.refresh_puus(force=True):
                    data, ck, status = await loop.run_in_executor(
                        None, self._download_pc_sync, fids, extra_params, extra_body
                    )
            last_data, last_ck = data, ck
            items = data.get("data") if isinstance(data, dict) else None
            if data.get("code") == 0 and isinstance(items, list) and _is_usable_list(items):
                if best is None or _total_score(items) > _total_score(best[0]["data"]):
                    best = (data, ck, self.USER_AGENT)
                if idx == 0 and _avg_score(items) >= _FAST_PATH_SCORE and _fresh_enough(items):
                    return best

        if best is not None:
            return best

        # 仅夸克自有盘在有 mparam 时尝试移动端兜底
        if not share_mode and self.drive == "quark" and self.mparam:
            mdata, mck, _ = await loop.run_in_executor(None, self._download_mobile_sync, fids)
            if mdata.get("code") == 0 and mdata.get("data"):
                return mdata, mck, self.MOBILE_UA
        return last_data, last_ck, self.USER_AGENT

    async def download(self, fids: list):
        return await self._download_best(fids, share_mode=False)

    async def collect_dir_files(self, pdir_fid: str, depth: int = 0, out=None) -> list:
        """递归收集自己网盘目录下所有文件，返回 [{name, fid, size}]"""
        if out is None:
            out = []
        if depth > 5:
            return out
        r = await self.ls_dir(pdir_fid)
        for item in r.get("data", {}).get("list", []):
            if item.get("dir"):
                await self.collect_dir_files(item["fid"], depth + 1, out)
            else:
                out.append({
                    "name": item.get("file_name", "?"),
                    "fid": item["fid"],
                    "size": int(item.get("size") or 0),
                })
        return out

    async def get_dlinks(self, file_entries: list) -> tuple:
        """批量获取自有网盘直链。file_entries: [{name, fid, size}]"""
        await self.get_social_token()
        dlinks = []
        for i in range(0, len(file_entries), 15):
            batch = file_entries[i: i + 15]
            if i:
                await asyncio.sleep(1)
            data, set_cookie, ua = await self._download_best(
                [f["fid"] for f in batch], share_mode=False
            )
            if data.get("code") != 0 or not data.get("data"):
                return None, str(data.get("message") or "获取直链失败")
            cookie = set_cookie or self.cookie
            ent_map = {f["fid"]: f for f in batch}
            for item in data["data"]:
                e = ent_map.get(item.get("fid"), {})
                dlinks.append({
                    "name": e.get("name") or item.get("file_name", "未知文件"),
                    "dlink": item.get("download_url", ""),
                    "fs_id": item.get("fid") or e.get("fid"),
                    "drive": self.drive,
                    "cookie": cookie,
                    "ua": ua,
                    "referer": self.referer,
                    "transfer_free": False,
                    "size": e.get("size", 0) or 0,
                })
        return dlinks, ""

    async def get_share_dlinks(self, file_entries: list, pwd_id: str,
                               stoken: str) -> tuple[list | None, str, int | None]:
        """批量免转存获取分享直链。

        file_entries: [{name, fid, fid_token, size}]
        返回 (dlinks, err, err_code)；err_code 供上层识别 41020/41008 凭证过期自动刷新。
        """
        await self.get_social_token()
        dlinks = []
        for i in range(0, len(file_entries), 15):
            batch = file_entries[i: i + 15]
            if i:
                await asyncio.sleep(1)
            fids = [f["fid"] for f in batch]
            tokens = [f.get("fid_token", "") for f in batch]
            data, set_cookie, ua = await self._download_best(
                fids,
                share_mode=True,
                extra_body={
                    "fids_token": tokens,
                    "pwd_id": pwd_id,
                    "stoken": stoken,
                },
            )
            code = data.get("code") if isinstance(data, dict) else -1
            items = data.get("data") if isinstance(data, dict) else None
            if code != 0 or not isinstance(items, list) or not _is_usable_list(items):
                return None, str((data or {}).get("message") or "免转存取链失败"), code
            cookie = set_cookie or self.cookie
            ent_map = {f["fid"]: f for f in batch}
            for item in items:
                url = item.get("download_url") or ""
                if not url:
                    return None, "免转存接口未返回完整直链", code
                fid = item.get("fid") or ""
                e = ent_map.get(fid, {})
                dlinks.append({
                    "name": e.get("name") or item.get("file_name", "未知文件"),
                    "dlink": url,
                    "fs_id": fid or e.get("fid"),
                    "drive": self.drive,
                    "cookie": cookie,
                    "ua": ua,
                    "referer": self.referer,
                    "transfer_free": True,
                    "pwd_id": pwd_id,
                    "stoken": stoken,
                    "fid_token": e.get("fid_token", ""),
                    "size": e.get("size", 0) or 0,
                })
        return dlinks, "", 0
