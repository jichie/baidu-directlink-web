"""中国移动云盘（139 / 和彩云）核心客户端与提取编排。

协议要点：
- 个人云 API：https://personal-kd-njs.yun.139.com/hcy（明文 JSON + 渠道头 + mcloud-sign）
- 分享 API：https://share-kd-njs.yun.139.com/yun-share/richlifeApp/devapp（AES-128-CBC 信封）
  - 注意：分享通道的 mcloud-sign 签的是「加密后的密文 body」，而不是明文 JSON
- 直链特性：OBS 预签名 URL（约 900 秒有效），下载端禁止携带 Cookie / Authorization
- 加密依赖：优先使用 cryptography，缺失时自动退回内置纯 Python AES-128-CBC（零额外依赖）
"""
from __future__ import annotations

import asyncio
import base64
import datetime
import gzip
import hashlib
import json
import os
import re
import time
import urllib.parse
import uuid

from curl_cffi import requests as cffi_requests


# ---------------- 零依赖 AES-128-CBC-PKCS7（优先 cryptography） ----------------

_SBOX = [
    0x63,0x7c,0x77,0x7b,0xf2,0x6b,0x6f,0xc5,0x30,0x01,0x67,0x2b,0xfe,0xd7,0xab,0x76,
    0xca,0x82,0xc9,0x7d,0xfa,0x59,0x47,0xf0,0xad,0xd4,0xa2,0xaf,0x9c,0xa4,0x72,0xc0,
    0xb7,0xfd,0x93,0x26,0x36,0x3f,0xf7,0xcc,0x34,0xa5,0xe5,0xf1,0x71,0xd8,0x31,0x15,
    0x04,0xc7,0x23,0xc3,0x18,0x96,0x05,0x9a,0x07,0x12,0x80,0xe2,0xeb,0x27,0xb2,0x75,
    0x09,0x83,0x2c,0x1a,0x1b,0x6e,0x5a,0xa0,0x52,0x3b,0xd6,0xb3,0x29,0xe3,0x2f,0x84,
    0x53,0xd1,0x00,0xed,0x20,0xfc,0xb1,0x5b,0x6a,0xcb,0xbe,0x39,0x4a,0x4c,0x58,0xcf,
    0xd0,0xef,0xaa,0xfb,0x43,0x4d,0x33,0x85,0x45,0xf9,0x02,0x7f,0x50,0x3c,0x9f,0xa8,
    0x51,0xa3,0x40,0x8f,0x92,0x9d,0x38,0xf5,0xbc,0xb6,0xda,0x21,0x10,0xff,0xf3,0xd2,
    0xcd,0x0c,0x13,0xec,0x5f,0x97,0x44,0x17,0xc4,0xa7,0x7e,0x3d,0x64,0x5d,0x19,0x73,
    0x60,0x81,0x4f,0xdc,0x22,0x2a,0x90,0x88,0x46,0xee,0xb8,0x14,0xde,0x5e,0x0b,0xdb,
    0xe0,0x32,0x3a,0x0a,0x49,0x06,0x24,0x5c,0xc2,0xd3,0xac,0x62,0x91,0x95,0xe4,0x79,
    0xe7,0xc8,0x37,0x6d,0x8d,0xd5,0x4e,0xa9,0x6c,0x56,0xf4,0xea,0x65,0x7a,0xae,0x08,
    0xba,0x78,0x25,0x2e,0x1c,0xa6,0xb4,0xc6,0xe8,0xdd,0x74,0x1f,0x4b,0xbd,0x8b,0x8a,
    0x70,0x3e,0xb5,0x66,0x48,0x03,0xf6,0x0e,0x61,0x35,0x57,0xb9,0x86,0xc1,0x1d,0x9e,
    0xe1,0xf8,0x98,0x11,0x69,0xd9,0x8e,0x94,0x9b,0x1e,0x87,0xe9,0xce,0x55,0x28,0xdf,
    0x8c,0xa1,0x89,0x0d,0xbf,0xe6,0x42,0x68,0x41,0x99,0x2d,0x0f,0xb0,0x54,0xbb,0x16,
]
_INV_SBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i
_RCON = (0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36)


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1b) & 0xff if (a & 0x80) else (a << 1)


def _gmul(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        a = _xtime(a)
        b >>= 1
    return p


def _aes128_expand_key(key: bytes) -> list[list[int]]:
    w = [list(key[i:i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        temp = list(w[i - 1])
        if i % 4 == 0:
            temp = [_SBOX[temp[1]] ^ _RCON[i // 4 - 1], _SBOX[temp[2]], _SBOX[temp[3]], _SBOX[temp[0]]]
        w.append([w[i - 4][j] ^ temp[j] for j in range(4)])
    return [[b for word in w[r * 4:(r + 1) * 4] for b in word] for r in range(11)]


def _aes_add_round_key(s: list[int], rk: list[int]):
    for i in range(16):
        s[i] ^= rk[i]


def _aes128_enc_block(block: bytes, rks: list[list[int]]) -> bytes:
    s = list(block)
    _aes_add_round_key(s, rks[0])
    for r in range(1, 11):
        for i in range(16):
            s[i] = _SBOX[s[i]]
        # ShiftRows (column-major)
        s[1], s[5], s[9], s[13] = s[5], s[9], s[13], s[1]
        s[2], s[6], s[10], s[14] = s[10], s[14], s[2], s[6]
        s[3], s[7], s[11], s[15] = s[15], s[3], s[7], s[11]
        if r < 10:
            for c in range(4):
                i = c * 4
                a0, a1, a2, a3 = s[i], s[i + 1], s[i + 2], s[i + 3]
                t = a0 ^ a1 ^ a2 ^ a3
                s[i] ^= t ^ _xtime(a0 ^ a1)
                s[i + 1] ^= t ^ _xtime(a1 ^ a2)
                s[i + 2] ^= t ^ _xtime(a2 ^ a3)
                s[i + 3] ^= t ^ _xtime(a3 ^ a0)
        _aes_add_round_key(s, rks[r])
    return bytes(s)


def _aes128_dec_block(block: bytes, rks: list[list[int]]) -> bytes:
    s = list(block)
    _aes_add_round_key(s, rks[10])
    for r in range(9, -1, -1):
        # InvShiftRows
        s[1], s[5], s[9], s[13] = s[13], s[1], s[5], s[9]
        s[2], s[6], s[10], s[14] = s[10], s[14], s[2], s[6]
        s[3], s[7], s[11], s[15] = s[7], s[11], s[15], s[3]
        for i in range(16):
            s[i] = _INV_SBOX[s[i]]
        _aes_add_round_key(s, rks[r])
        if r > 0:
            for c in range(4):
                i = c * 4
                a0, a1, a2, a3 = s[i], s[i + 1], s[i + 2], s[i + 3]
                s[i] = _gmul(a0, 14) ^ _gmul(a1, 11) ^ _gmul(a2, 13) ^ _gmul(a3, 9)
                s[i + 1] = _gmul(a0, 9) ^ _gmul(a1, 14) ^ _gmul(a2, 11) ^ _gmul(a3, 13)
                s[i + 2] = _gmul(a0, 13) ^ _gmul(a1, 9) ^ _gmul(a2, 14) ^ _gmul(a3, 11)
                s[i + 3] = _gmul(a0, 11) ^ _gmul(a1, 13) ^ _gmul(a2, 9) ^ _gmul(a3, 14)
    return bytes(s)


def _pkcs7_pad(data: bytes) -> bytes:
    pad = 16 - (len(data) % 16)
    return data + bytes([pad]) * pad


def _pkcs7_unpad(data: bytes) -> bytes:
    if not data or len(data) % 16 != 0:
        raise ValueError("invalid padded length")
    pad = data[-1]
    if pad < 1 or pad > 16 or data[-pad:] != bytes([pad]) * pad:
        raise ValueError("invalid pkcs7 padding")
    return data[:-pad]


def aes128_cbc_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives import padding as cpad
        padder = cpad.PKCS7(128).padder()
        padded = padder.update(plaintext) + padder.finalize()
        enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        return enc.update(padded) + enc.finalize()
    except ImportError:
        rks = _aes128_expand_key(key)
        padded = _pkcs7_pad(plaintext)
        prev = iv
        out = bytearray()
        for i in range(0, len(padded), 16):
            blk = bytes(a ^ b for a, b in zip(padded[i:i + 16], prev))
            prev = _aes128_enc_block(blk, rks)
            out.extend(prev)
        return bytes(out)


def aes128_cbc_decrypt(key: bytes, iv: bytes, ciphertext: bytes) -> bytes:
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        from cryptography.hazmat.primitives import padding as cpad
        dec = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
        padded = dec.update(ciphertext) + dec.finalize()
        unpadder = cpad.PKCS7(128).unpadder()
        return unpadder.update(padded) + unpadder.finalize()
    except ImportError:
        if len(ciphertext) % 16 != 0:
            raise ValueError("invalid ciphertext length")
        rks = _aes128_expand_key(key)
        prev = iv
        out = bytearray()
        for i in range(0, len(ciphertext), 16):
            blk = ciphertext[i:i + 16]
            dec_blk = _aes128_dec_block(blk, rks)
            out.extend(a ^ b for a, b in zip(dec_blk, prev))
            prev = blk
        return _pkcs7_unpad(bytes(out))


# ---------------- 139 签名与工具函数 ----------------

_SHARE_AES_KEY = b"PVGDwmcvfs1uV3d1"
_PERSONAL_BASE = "https://personal-kd-njs.yun.139.com/hcy"
_SHARE_BASE = "https://share-kd-njs.yun.139.com/yun-share/richlifeApp/devapp"
_ORIGIN = "https://yun.139.com"
_REFERER = "https://yun.139.com/"
_PC_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Mobile Safari/537.36"
)
_CHANNEL_SOURCE = "10000034"
_DEVICE_INFO = "||9|7.17.9|chrome|116.0.0.0|2cdaf7ada9e353c70eba99092e177991||windows 10|zh-CN|||"
_CLIENT_INFO = _DEVICE_INFO + "dW5kZWZpbmVk||"
_SHARE_DEVICE_INFO = "||3|12.27.0|||||chrome 150.0.0.0|360X444|zh-cn|||"
_SHARE_CHANNEL_SRC = "10245500"
_SHARE_MM_SOURCE = "0002"

_C139_HOST_RE = re.compile(r"^(?:[\w-]+\.)*(?:yun\.139\.com|caiyun\.139\.com)$", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s\"'<>，。；、）】]+", re.IGNORECASE)
_BARE_RE = re.compile(r"(?:[\w-]+\.)*(?:yun\.139\.com|caiyun\.139\.com)/[^\s\"'<>，。；、）】]+", re.IGNORECASE)
_ACCOUNT_RE = re.compile(r"^\+?\d{6,20}$")
_SAFE_CHARS = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_.!~*'()")


def js_encode_uri_component(s: str) -> str:
    if not s:
        return ""
    out = []
    for ch in s:
        if ch in _SAFE_CHARS:
            out.append(ch)
        else:
            for b in ch.encode("utf-8"):
                out.append(f"%{b:02X}")
    return "".join(out)


def _md5_hex(s: str) -> str:
    return hashlib.md5((s or "").encode("utf-8")).hexdigest()


def build_mcloud_sign(body_str: str, rand16: str | None = None) -> str:
    """mcloud-sign: ts,random,MD5(MD5(base64(sorted(encodeURIComponent(body)))) + MD5(ts:random)).upper()"""
    rnd = rand16 or uuid.uuid4().hex[:16]
    bj_now = datetime.datetime.utcnow() + datetime.timedelta(hours=8)
    ts = bj_now.strftime("%Y-%m-%d %H:%M:%S")
    encoded_sorted = "".join(sorted(js_encode_uri_component(body_str)))
    m1 = _md5_hex(base64.b64encode(encoded_sorted.encode("utf-8")).decode("ascii"))
    m2 = _md5_hex(f"{ts}:{rnd}")
    sig = _md5_hex(m1 + m2).upper()
    return f"{ts},{rnd},{sig}"


def encrypt_share_body(plain: str) -> str:
    iv = os.urandom(16)
    cipher = aes128_cbc_encrypt(_SHARE_AES_KEY, iv, (plain or "").encode("utf-8"))
    return base64.b64encode(iv + cipher).decode("ascii")


def decrypt_share_body(payload: str) -> str | None:
    try:
        if not payload:
            return None
        raw = base64.b64decode(payload.strip())
        if len(raw) < 17:
            return None
        iv, cipher = raw[:16], raw[16:]
        plain = aes128_cbc_decrypt(_SHARE_AES_KEY, iv, cipher)
        if len(plain) >= 2 and plain[0] == 0x1f and plain[1] == 0x8b:
            plain = gzip.decompress(plain)
        return plain.decode("utf-8")
    except Exception:
        return None


def _is_ok_code(code) -> bool:
    return str(code or "") in ("0", "0000", "200")


def _b64_utf8(s: str) -> str | None:
    try:
        return base64.b64decode(s).decode("utf-8")
    except Exception:
        return None


class C139Client:
    """中国移动云盘客户端。"""

    def __init__(self, cookie: str = ""):
        self.cookie = ""
        self._cookies: dict[str, str] = {}
        self.authorization = ""
        self.account = ""
        self.nick = ""
        self.update_cookie(cookie)

    def update_cookie(self, cookie: str):
        self.cookie = (cookie or "").strip()
        self._cookies = self._parse_cookies(self.cookie)
        self.authorization = self._resolve_authorization(self._cookies)
        self.account = self._extract_account(self.authorization)
        self.nick = (
            self._cookies.get("orches-i-account-simplify")
            or self._cookies.get("login_usernumber")
            or self.account
            or ""
        )

    @property
    def is_logged_in(self) -> bool:
        return bool(self.authorization)

    def status_summary(self) -> dict:
        return {
            "configured": bool(self.cookie),
            "authorized": self.is_logged_in,
            "nick": self.nick,
        }

    @staticmethod
    def _parse_cookies(cookie_str: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for part in (cookie_str or "").split(";"):
            if "=" not in part:
                continue
            k, v = part.split("=", 1)
            key = k.strip().lower()
            if not key or key in out:
                continue
            val = v.strip()
            try:
                val = urllib.parse.unquote(val)
            except Exception:
                pass
            val = "".join(ch for ch in val if ord(ch) >= 0x20 and ord(ch) != 0x7f)
            out[key] = val
        return out

    @staticmethod
    def _resolve_authorization(cookies: dict[str, str]) -> str:
        direct = cookies.get("authorization") or ""
        if direct.lower().startswith("basic "):
            return direct
        token = cookies.get("auth_token") or ""
        enc_acc = cookies.get("orches-i-account-encrypt") or ""
        if token and enc_acc:
            acc = _b64_utf8(enc_acc)
            if acc and _ACCOUNT_RE.match(acc.strip()):
                raw = f"pc:{acc.strip()}:{token}"
                return "Basic " + base64.b64encode(raw.encode("utf-8")).decode("ascii")
        return ""

    @staticmethod
    def _extract_account(auth_header: str) -> str:
        if not auth_header:
            return ""
        b64 = auth_header[6:].strip() if auth_header.lower().startswith("basic ") else auth_header.strip()
        raw = _b64_utf8(b64)
        if not raw:
            return ""
        parts = raw.split(":")
        return parts[1] if len(parts) >= 2 else ""

    @classmethod
    def detect_from_text(cls, text: str) -> bool:
        t = (text or "").strip()
        if not t:
            return False
        m = _URL_RE.search(t)
        raw = m.group(0).rstrip(".,;)]}") if m else ""
        if not raw:
            bm = _BARE_RE.search(t)
            if bm:
                raw = "https://" + bm.group(0).rstrip(".,;)]}")
        if not raw:
            return False
        try:
            host = (urllib.parse.urlparse(raw).hostname or "").lower()
        except Exception:
            return False
        return bool(_C139_HOST_RE.match(host))

    @classmethod
    def parse_share_link(cls, text: str) -> dict:
        res = {"link_id": "", "passcode": ""}
        if not cls.detect_from_text(text):
            return res
        clean = re.sub(r"/\*.*?\*/", "", text or "", flags=re.S)
        m = _URL_RE.search(clean)
        raw = m.group(0).rstrip(".,;)]}") if m else ""
        if not raw:
            bm = _BARE_RE.search(clean)
            if bm:
                raw = "https://" + bm.group(0).rstrip(".,;)]}")
        if not raw:
            return res
        second_http = raw.lower().find("http", 1)
        if second_http > 0:
            raw = raw[:second_http]

        link_id = ""
        for pat in (
            r"yun\.139\.com/shareweb/[^\"'\s]*?/w/i/([A-Za-z0-9_-]+)",
            r"/w/i/([A-Za-z0-9_-]+)",
            r"/m/i\?([A-Za-z0-9_-]+)",
            r"[?&](?:linkID|linkId|linkid)=([A-Za-z0-9_-]+)",
        ):
            mm = re.search(pat, raw)
            if mm:
                link_id = mm.group(1)
                break
        if not link_id:
            for mm in re.finditer(r"/w/([A-Za-z0-9_-]+)", raw):
                cand = mm.group(1)
                if cand not in ("i", "login", "shareweb"):
                    link_id = cand
                    break
        if not link_id:
            path_part = re.split(r"[?#]", raw, 1)[0]
            mm = re.search(r"([A-Za-z0-9_-]{8,})$", path_part)
            if mm:
                link_id = mm.group(1)
        res["link_id"] = link_id

        pm = re.search(r"[?&]pwd=([A-Za-z0-9]{1,12})", raw, re.IGNORECASE)
        if pm:
            res["passcode"] = pm.group(1)
        else:
            pwd_re = re.compile(r"(?<![/A-Za-z0-9])(?:提取码|访问码|密码)[：:\s]*([A-Za-z0-9]{4,8})")
            src = text or ""
            cm = pwd_re.search(src)
            if not cm and "%" in src:
                cm = pwd_re.search(urllib.parse.unquote(src))
            if cm:
                res["passcode"] = cm.group(1)
        return res

    # ---------- 底层 HTTP ----------

    def _post_personal_sync(self, path: str, body: dict) -> dict:
        plain = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        headers = {
            "Content-Type": "application/json",
            "User-Agent": _PC_UA,
            "Authorization": self.authorization,
            "mcloud-sign": build_mcloud_sign(plain),
            "x-yun-channel-source": _CHANNEL_SOURCE,
            "x-yun-app-channel": _CHANNEL_SOURCE,
            "x-huawei-channelSrc": _CHANNEL_SOURCE,
            "mcloud-version": "7.17.9",
            "mcloud-client": "10701",
            "mcloud-channel": "1000101",
            "mcloud-route": "001",
            "x-yun-module-type": "100",
            "x-yun-api-version": "v1",
            "x-yun-svc-type": "1",
            "x-SvcType": "1",
            "caller": "web",
            "x-inner-ntwk": "2",
            "CMS-DEVICE": "default",
            "x-m4c-src": "10002",
            "x-m4c-caller": "PC",
            "X-Deviceinfo": _DEVICE_INFO,
            "x-yun-client-info": _CLIENT_INFO,
            "INNER-HCY-ROUTER-HTTPS": "1",
            "Origin": _ORIGIN,
            "Referer": _REFERER,
        }
        try:
            with cffi_requests.Session(impersonate="chrome120", timeout=30) as sess:
                resp = sess.post(_PERSONAL_BASE + path, data=plain.encode("utf-8"), headers=headers, timeout=30)
            if resp.status_code >= 400:
                return {"_ok": False, "code": str(resp.status_code), "message": f"HTTP {resp.status_code}"}
            obj = resp.json()
            code = obj.get("code") if obj.get("code") is not None else obj.get("resultCode")
            if not _is_ok_code(code):
                return {
                    "_ok": False,
                    "code": str(code or ""),
                    "message": str(obj.get("desc") or obj.get("message") or f"业务码 {code}"),
                }
            return {"_ok": True, "data": obj}
        except Exception as e:
            return {"_ok": False, "code": "-1", "message": f"网络请求失败: {e}"}

    def _post_share_sync(self, path: str, envelope: dict, authenticated: bool = False) -> dict:
        plain = json.dumps(envelope, ensure_ascii=False, separators=(",", ":"))
        enc_body = encrypt_share_body(plain)
        headers = {
            "Content-Type": "application/json",
            "User-Agent": _MOBILE_UA,
            "hcy-cool-flag": "1",
            "x-deviceinfo": _SHARE_DEVICE_INFO,
            "x-huawei-channelsrc": _SHARE_CHANNEL_SRC,
            "x-mm-source": _SHARE_MM_SOURCE,
            "Origin": _ORIGIN,
            "Referer": _REFERER,
        }
        if authenticated:
            # 关键：分享通道 mcloud-sign 签的是实际发送的密文 body
            headers["Authorization"] = self.authorization
            headers["mcloud-sign"] = build_mcloud_sign(enc_body)
            skey = self._cookies.get("skey")
            if skey:
                headers["mcloud-skey"] = skey
            auth_tok = self._cookies.get("auth_token")
            if auth_tok:
                headers["x-m4c-token"] = auth_tok
            enc_acc = self._cookies.get("orches-i-account-encrypt")
            if enc_acc:
                headers["x-m4c-account"] = enc_acc
        try:
            with cffi_requests.Session(impersonate="chrome120", timeout=30) as sess:
                resp = sess.post(_SHARE_BASE + path, data=enc_body.encode("utf-8"), headers=headers, timeout=30)
            if resp.status_code >= 400:
                return {"_ok": False, "code": str(resp.status_code), "message": f"HTTP {resp.status_code}"}
            text = resp.text
            decoded = decrypt_share_body(text)
            obj = json.loads(decoded if decoded is not None else text)
            code = obj.get("resultCode") if obj.get("resultCode") is not None else obj.get("code")
            # 移动网关部分业务错误仍会返回 success=true（如 200000727 分享不存在），有业务码时以业务码为准
            if code is not None and str(code) != "":
                ok = _is_ok_code(code)
            else:
                ok = bool(obj.get("success"))
            if not ok:
                return {
                    "_ok": False,
                    "code": str(code or ""),
                    "message": str(obj.get("desc") or obj.get("message") or f"业务码 {code}"),
                }
            return {"_ok": True, "data": obj.get("data") if obj.get("data") is not None else obj}
        except Exception as e:
            return {"_ok": False, "code": "-1", "message": f"分享请求失败: {e}"}

    async def _post_personal(self, path: str, body: dict) -> dict:
        return await asyncio.get_running_loop().run_in_executor(None, self._post_personal_sync, path, body)

    async def _post_share(self, path: str, envelope: dict, authenticated: bool = False) -> dict:
        return await asyncio.get_running_loop().run_in_executor(
            None, self._post_share_sync, path, envelope, authenticated
        )

    # ---------- 业务接口 ----------

    async def validate(self) -> tuple[bool, str]:
        if not self.is_logged_in:
            return False, "Cookie 缺少有效 authorization（需含 authorization=Basic 或 auth_token+ORCHES-I-ACCOUNT-ENCRYPT）"
        r = await self._post_personal("/file/list", {
            "pageInfo": {"pageSize": 1, "pageCursor": None},
            "parentFileId": "/",
        })
        if r["_ok"]:
            return True, self.nick or "已登录"
        return False, r["message"]

    async def get_share_passcode(self, link_id: str) -> str:
        r = await self._post_share("/IOutLink/getOutLinkGeneral", {
            "getOutLinkGeneralReq": {"linkID": link_id, "isPasswd": 1, "account": ""},
        }, authenticated=False)
        if not r["_ok"]:
            return ""
        data = r["data"]
        arr = (((data.get("getOutLinkGeneralResp") or {}).get("outLinkGeneral")) if isinstance(data, dict) else None) or []
        if isinstance(arr, list) and arr and isinstance(arr[0], dict):
            return str(arr[0].get("passwd") or "")
        return ""

    async def list_share_dir(self, link_id: str, passcode: str, parent_id: str = "root") -> dict:
        items = []
        seen = set()
        b_num = 1
        while b_num <= 20000:
            r = await self._post_share("/IOutLink/getOutLinkInfoV6", {
                "getOutLinkInfoReq": {
                    "account": "",
                    "linkID": link_id,
                    "passwd": passcode,
                    "caSrt": 1,
                    "coSrt": 1,
                    "srtDr": 0,
                    "pCaID": "root" if not parent_id or parent_id == "0" else parent_id,
                    "bNum": b_num,
                    "eNum": b_num + 199,
                },
            }, authenticated=False)
            if not r["_ok"]:
                return r
            data = r["data"]
            resp = (data.get("getOutLinkInfoResp") if isinstance(data, dict) else None) or data
            page = []
            for o in (resp.get("caLst") or []):
                cid = str(o.get("caID") or "")
                if cid and cid not in seen:
                    seen.add(cid)
                    page.append({"fid": cid, "name": str(o.get("caName") or cid), "size": 0, "isdir": 1})
            for o in (resp.get("coLst") or []):
                cid = str(o.get("coID") or "")
                if cid and cid not in seen:
                    seen.add(cid)
                    is_dir = bool(o.get("isdir")) or int(o.get("coType") or 0) == 2
                    page.append({
                        "fid": cid,
                        "name": str(o.get("coName") or cid),
                        "size": int(o.get("coSize") or 0),
                        "isdir": 1 if is_dir else 0,
                    })
            if not page:
                break
            items.extend(page)
            b_num += 200
        return {"_ok": True, "items": items}

    async def get_share_dlinks(self, link_id: str, entries: list[dict]) -> tuple[list | None, str]:
        if not self.is_logged_in:
            return None, "移动云盘 Cookie 无效或未配置"
        out = []
        for f in entries:
            fid = str(f.get("fid") or f.get("fs_id") or "")
            if not fid:
                continue
            r = await self._post_share("/IOutLink/dlFromOutLinkV3", {
                "dlFromOutLinkReqV3": {
                    "account": self.account,
                    "linkID": link_id,
                    "coIDLst": {"item": [fid]},
                    "commonAccountInfo": {"account": self.account, "accountType": 1},
                },
            }, authenticated=True)
            if not r["_ok"]:
                return None, r["message"]
            data = r["data"] if isinstance(r["data"], dict) else {}
            url = str(data.get("redrUrl") or "")
            if not url:
                return None, "分享未返回直链（redrUrl 为空）"
            out.append({
                "name": f.get("name") or str(data.get("coName") or fid),
                "dlink": url,
                "fs_id": fid,
                "drive": "c139",
                "cookie": "",
                "ua": _PC_UA,
                "referer": _REFERER,
                "transfer_free": True,
                "share_id": link_id,
                "size": int(f.get("size") or data.get("coSize") or 0),
            })
        return out, ""

    async def get_own_dlinks(self, entries: list[dict]) -> tuple[list | None, str]:
        if not self.is_logged_in:
            return None, "移动云盘 Cookie 无效或未配置"
        out = []
        for f in entries:
            fid = str(f.get("fid") or f.get("fs_id") or "")
            if not fid:
                continue
            r = await self._post_personal("/file/getDownloadUrl", {"fileId": fid})
            if not r["_ok"]:
                return None, r["message"]
            data = (r["data"].get("data") if isinstance(r["data"], dict) else None) or {}
            url = str(data.get("url") or data.get("downloadUrl") or "")
            if not url:
                return None, "未返回下载地址"
            out.append({
                "name": f.get("name") or fid,
                "dlink": url,
                "fs_id": fid,
                "drive": "c139",
                "cookie": "",
                "ua": _PC_UA,
                "referer": _REFERER,
                "transfer_free": False,
                "size": int(f.get("size") or data.get("size") or 0),
            })
        return out, ""

    async def list_own_dir(self, parent_id: str = "/") -> dict:
        if not self.is_logged_in:
            return {"_ok": False, "message": "移动云盘未登录"}
        parent = "/" if not parent_id or parent_id in ("0", "root") else parent_id
        retried_root = False
        items = []
        seen = set()
        cursor = None
        for page in range(100):
            r = await self._post_personal("/file/list", {
                "pageInfo": {"pageSize": 100, "pageCursor": cursor},
                "orderBy": "updated_at",
                "orderDirection": "DESC",
                "parentFileId": parent,
                "imageThumbnailStyleList": ["Small", "Large"],
            })
            if not r["_ok"]:
                if page == 0 and not retried_root and parent == "/":
                    retried_root = True
                    parent = "root"
                    r = await self._post_personal("/file/list", {
                        "pageInfo": {"pageSize": 100, "pageCursor": None},
                        "orderBy": "updated_at",
                        "orderDirection": "DESC",
                        "parentFileId": parent,
                        "imageThumbnailStyleList": ["Small", "Large"],
                    })
                    if not r["_ok"]:
                        return r
                else:
                    return r
            data = (r["data"].get("data") if isinstance(r["data"], dict) else None) or {}
            for o in (data.get("items") or []):
                fid = str(o.get("fileId") or "")
                if not fid or fid in seen:
                    continue
                seen.add(fid)
                is_dir = str(o.get("type") or "").lower() == "folder" or bool(o.get("isFolder"))
                items.append({
                    "fid": fid,
                    "name": str(o.get("name") or fid),
                    "size": int(o.get("size") or 0),
                    "isdir": 1 if is_dir else 0,
                    "updated_at": str(o.get("updatedAt") or ""),
                })
            nxt = data.get("nextPageCursor")
            if not nxt or str(nxt).lower() == "null" or nxt == cursor:
                break
            cursor = nxt
        return {"_ok": True, "items": items}

    async def ensure_folder_path(self, path: str) -> str:
        parts = [p for p in (path or "/来自Bot").strip("/").split("/") if p]
        parent = "/"
        for name in parts:
            lr = await self.list_own_dir(parent)
            found = ""
            if lr.get("_ok"):
                for it in lr["items"]:
                    if it["isdir"] and it["name"] == name:
                        found = it["fid"]
                        break
            if found:
                parent = found
                continue
            created = ""
            for p_try in (("/", "root") if parent == "/" else (parent,)):
                mk = await self._post_personal("/file/create", {
                    "parentFileId": p_try,
                    "name": name,
                    "description": "",
                    "type": "folder",
                    "fileRenameMode": "force_rename",
                })
                if mk.get("_ok"):
                    d = (mk["data"].get("data") if isinstance(mk["data"], dict) else None) or {}
                    created = str(d.get("fileId") or mk["data"].get("fileId") or "")
                    if created:
                        break
            if not created:
                raise RuntimeError(f"创建移动云盘目录失败：{name}")
            parent = created
        return parent

    async def save_share_and_get_dlinks(self, link_id: str, files: list[dict],
                                        save_dir: str) -> tuple[list | None, str]:
        if not self.is_logged_in:
            return None, "移动云盘 Cookie 无效或未配置"
        try:
            root_id = await self.ensure_folder_path(save_dir)
        except Exception as e:
            return None, str(e)

        sub_name = "t_" + uuid.uuid4().hex[:10]
        mk = await self._post_personal("/file/create", {
            "parentFileId": root_id,
            "name": sub_name,
            "description": "",
            "type": "folder",
            "fileRenameMode": "force_rename",
        })
        if not mk.get("_ok"):
            return None, f"创建临时目录失败: {mk.get('message')}"
        d = (mk["data"].get("data") if isinstance(mk["data"], dict) else None) or {}
        temp_id = str(d.get("fileId") or mk["data"].get("fileId") or "")
        if not temp_id:
            return None, "创建临时目录未返回 ID"

        content_list = ["/" + str(f["fid"]) for f in files if not f.get("isdir")]
        catalog_list = [str(f["fid"]) for f in files if f.get("isdir")]
        common = {"account": self.account, "accountType": 1}
        tr = await self._post_share("/IBatchOprTask/createOuterLinkBatchOprTask", {
            "createOuterLinkBatchOprTaskReq": {
                "msisdn": self.account,
                "ownerAccount": "",
                "taskType": 1,
                "taskInfo": {
                    "contentInfoList": content_list,
                    "catalogInfoList": catalog_list,
                    "newCatalogID": temp_id,
                    "linkID": link_id,
                    "newCatalogName": sub_name,
                    "needPassword": True,
                },
                "linkID": link_id,
                "needPassword": True,
            },
            "commonAccountInfo": common,
        }, authenticated=True)
        if not tr.get("_ok"):
            return None, f"移动云盘转存失败: {tr.get('message')}"
        tdata = tr["data"] if isinstance(tr["data"], dict) else {}
        task_id = str(tdata.get("taskID") or (tdata.get("data") or {}).get("taskID") or "")
        if not task_id:
            return None, "移动云盘转存未返回任务 ID"

        rst_map = {}
        for _ in range(30):
            qr = await self._post_share("/IBatchOprTask/queryBatchOprTaskDetail", {
                "queryBatchOprTaskDetailReq": {
                    "taskID": task_id,
                    "msisdn": self.account,
                    "commonAccountInfo": common,
                },
                "commonAccountInfo": common,
            }, authenticated=True)
            if qr.get("_ok"):
                qd = qr["data"] if isinstance(qr["data"], dict) else {}
                task = qd.get("batchOprTask") or (qd.get("data") or {}).get("batchOprTask") or {}
                st = str(task.get("taskStatus") or "")
                prog = int(task.get("progress") or 0)
                if st in ("3", "4", "5", "failed", "error"):
                    return None, f"移动云盘转存任务失败（status={st}）"
                if (st == "2" and prog >= 100) or st in ("succeed", "success"):
                    cl = qd.get("contentList") or (qd.get("data") or {}).get("contentList") or {}
                    for e in (cl.get("idRspInfo") or []):
                        src = str(e.get("srcId") or "")
                        rst = str(e.get("rstId") or "")
                        if src and rst:
                            rst_map[src] = rst
                    break
            await asyncio.sleep(0.8)

        if not rst_map:
            return None, "移动云盘转存任务超时或未返回文件 ID"

        own_entries = [
            {"fid": rst_map[str(f["fid"])], "name": f.get("name"), "size": int(f.get("size") or 0)}
            for f in files if str(f.get("fid")) in rst_map
        ]
        return await self.get_own_dlinks(own_entries)

    async def cleanup_old_files(self, save_dir: str, retention_hours: int) -> int:
        if not self.is_logged_in or retention_hours <= 0:
            return 0
        try:
            parts = [p for p in (save_dir or "/来自Bot").strip("/").split("/") if p]
            parent = "/"
            for name in parts:
                lr = await self.list_own_dir(parent)
                if not lr.get("_ok"):
                    return 0
                nxt = next((it["fid"] for it in lr["items"] if it["isdir"] and it["name"] == name), "")
                if not nxt:
                    return 0
                parent = nxt
        except Exception:
            return 0

        cutoff = time.time() - retention_hours * 3600
        stale = []

        async def _walk(fid: str, depth: int = 0):
            if depth > 5:
                return
            lr = await self.list_own_dir(fid)
            if not lr.get("_ok"):
                return
            for it in lr["items"]:
                if it["isdir"]:
                    await _walk(it["fid"], depth + 1)
                else:
                    raw_ts = it.get("updated_at") or ""
                    if not raw_ts:
                        continue
                    try:
                        ts = datetime.datetime.fromisoformat(raw_ts.replace("Z", "+00:00")).timestamp()
                    except Exception:
                        continue
                    if ts < cutoff:
                        stale.append(it["fid"])

        await _walk(parent)
        if not stale:
            return 0
        deleted = 0
        for i in range(0, len(stale), 50):
            batch = stale[i:i + 50]
            r = await self._post_personal("/recyclebin/batchTrash", {"fileIds": batch})
            if r.get("_ok"):
                deleted += len(batch)
        return deleted


class C139Extractor:
    def __init__(self, client: C139Client, cfg: dict):
        self.client = client
        self.cfg = cfg

    async def list_share(self, share_text: str) -> dict:
        parsed = self.client.parse_share_link(share_text)
        link_id = parsed["link_id"]
        if not link_id:
            return {"success": False, "error": "未识别到移动云盘分享链接（需形如 yun.139.com/w/i/xxxx）"}
        passcode = parsed["passcode"] or await self.client.get_share_passcode(link_id)

        files, tree = [], []
        max_depth = 5

        async def _collect(parent_id: str, depth: int = 0, into=None):
            if depth >= max_depth:
                return
            r = await self.client.list_share_dir(link_id, passcode, parent_id)
            if not r.get("_ok"):
                raise RuntimeError(r.get("message") or "列出分享失败")
            for it in r["items"]:
                if it["isdir"]:
                    sub_flat = []
                    await _collect(it["fid"], depth + 1, into=sub_flat)
                    folder = {
                        "name": it["name"],
                        "fid": it["fid"],
                        "size": 0,
                        "isdir": 1,
                        "files": sub_flat,
                        "file_count": len(sub_flat),
                    }
                    (into.append(folder) if into is not None else tree.append(folder))
                else:
                    item = {"name": it["name"], "fid": it["fid"], "size": int(it["size"] or 0), "isdir": 0}
                    files.append(item)
                    (into.append(dict(item)) if into is not None else tree.append(dict(item)))

        try:
            await _collect("root")
        except Exception as e:
            return {"success": False, "error": f"移动云盘分享解析失败: {e}"}

        if not files:
            return {"success": False, "error": "分享中没有可提取的文件"}

        return {
            "success": True,
            "drive": "c139",
            "files": files,
            "tree": tree,
            "share_info": {"link_id": link_id, "passcode": passcode, "share_url": share_text[:300]},
        }

    async def _expand_selected(self, selected_items: list, link_id: str, passcode: str) -> list[dict]:
        out = []
        seen = set()

        async def _walk(parent_id: str, depth: int = 0):
            if depth > 5:
                return
            r = await self.client.list_share_dir(link_id, passcode, parent_id)
            if not r.get("_ok"):
                return
            for it in r["items"]:
                if it["isdir"]:
                    await _walk(it["fid"], depth + 1)
                elif it["fid"] not in seen:
                    seen.add(it["fid"])
                    out.append(it)

        for s in selected_items:
            fid = str(s.get("fs_id") or s.get("fid") or "")
            if not fid:
                continue
            if s.get("isdir"):
                await _walk(fid)
            elif fid not in seen:
                seen.add(fid)
                out.append({"fid": fid, "name": s.get("name", "?"), "size": int(s.get("size") or 0), "isdir": 0})
        return out

    async def dlinks_from_cached(self, cached_files: list) -> dict:
        entries = [
            {"fid": str(f.get("fs_id") or f.get("fid")), "name": f.get("name") or "?", "size": int(f.get("size") or 0)}
            for f in cached_files if (f.get("fs_id") or f.get("fid"))
        ]
        if not entries:
            return {"success": False, "error": "该记录缺少文件标识，无法复用", "dlinks": []}
        dlinks, err = await self.client.get_own_dlinks(entries)
        if not dlinks:
            return {"success": False, "error": f"文件可能已被清理或直链获取失败：{err}", "dlinks": []}
        return {"success": True, "drive": "c139", "dlinks": dlinks, "reused": True}

    async def extract(self, share_text: str, selected_items: list, share_info: dict) -> dict:
        parsed = self.client.parse_share_link(share_text)
        link_id = parsed["link_id"] or share_info.get("link_id", "")
        passcode = parsed["passcode"] or share_info.get("passcode", "")
        if not link_id:
            return {"success": False, "error": "分享信息失效，请重新解析", "dlinks": []}

        flat = await self._expand_selected(selected_items, link_id, passcode)
        if not flat:
            return {"success": False, "error": "没有选中任何文件", "dlinks": []}

        # 1. 优先免转存（OBS 预签名直链，下载端无需 Cookie）
        if bool(self.cfg.get("c139_transfer_free", True)):
            dlinks, err = await self.client.get_share_dlinks(link_id, flat)
            if dlinks:
                return {
                    "success": True,
                    "drive": "c139",
                    "dlinks": dlinks,
                    "files": [d["name"] for d in dlinks],
                    "transfer_free": True,
                    "save_dir": "",
                }
            print(f"[c139] 免转存直链失败（{err}），自动回退转存模式", flush=True)

        # 2. 回退转存模式
        save_dir = self.cfg.get("c139_save_dir", "/来自Bot")
        dlinks, err = await self.client.save_share_and_get_dlinks(link_id, flat, save_dir)
        if not dlinks:
            return {"success": False, "error": f"移动云盘提取失败: {err}", "dlinks": []}
        return {
            "success": True,
            "drive": "c139",
            "dlinks": dlinks,
            "files": [d["name"] for d in dlinks],
            "transfer_free": False,
            "save_dir": save_dir,
        }
