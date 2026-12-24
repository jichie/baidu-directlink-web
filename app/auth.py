"""认证：密码哈希（PBKDF2）、JWT 签发与校验、FastAPI 依赖。"""
from __future__ import annotations

import hashlib
import hmac
import os
import time

import jwt
from fastapi import Depends, HTTPException, Request

SECRET = "change-me"
_ALGO = "HS256"
_TTL = 30 * 86400  # 长期账号 30 天


def set_secret(s: str):
    global SECRET
    SECRET = s


# ---------------- 密码 ----------------

def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 120_000)
    return salt.hex() + "$" + dk.hex()


def verify_password(password: str, stored: str) -> bool:
    try:
        salt_hex, dk_hex = stored.split("$", 1)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt_hex), 120_000)
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


# ---------------- JWT ----------------

def make_token(username: str, is_admin: bool = False, otp: bool = False,
               otp_code: str = "", ttl: int = _TTL) -> str:
    payload = {
        "sub": username,
        "admin": bool(is_admin),
        "otp": bool(otp),
        "otp_code": otp_code,
        "iat": int(time.time()),
        "exp": int(time.time()) + ttl,
    }
    return jwt.encode(payload, SECRET, algorithm=_ALGO)


def _extract_token(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:]
    return request.cookies.get("token", "")


def current_user(request: Request) -> dict:
    token = _extract_token(request)
    if not token:
        raise HTTPException(401, "未登录")
    try:
        payload = jwt.decode(token, SECRET, algorithms=[_ALGO])
    except jwt.PyJWTError:
        raise HTTPException(401, "登录已过期，请重新登录")
    u = {
        "username": payload.get("sub", ""),
        "is_admin": bool(payload.get("admin")),
        "otp": bool(payload.get("otp")),
        "otp_code": payload.get("otp_code", ""),
    }
    # 回查 DB：让「禁用用户 / 删除验证码 / 完成提取」能真正吊销已签发的 token。
    # otp 会话例外：提取完成后仍允许访问下载中转（/api/download/*）以及
    # /api/auth/me、/api/auth/logout —— 否则刷新页面就被踢回登录页，
    # 已提取的直链和「直连下载」按钮全部丢失；一次性限制只锁提取写操作。
    allow_extracted = False
    try:
        path = request.url.path
        allow_extracted = (
            path.startswith("/api/download/")
            or path == "/api/auth/me"
            or path == "/api/auth/logout"
        )
    except Exception:
        pass
    if u["otp"]:
        from . import db as _db
        otp_row = _db.get_otp(u["otp_code"]) if u["otp_code"] else None
        if not otp_row:
            raise HTTPException(403, "验证码已被删除，会话已失效")
        if not allow_extracted and _db.is_otp_extracted(u["otp_code"]):
            raise HTTPException(403, "此验证码已完成提取，会话已失效")
    else:
        from . import db as _db
        row = _db.get_user(u["username"])
        if not row or not row["enabled"]:
            raise HTTPException(403, "账号已被禁用或删除")
    return u


def require_user(request: Request) -> dict:
    return current_user(request)


def require_admin(request: Request) -> dict:
    u = current_user(request)
    if not u["is_admin"]:
        raise HTTPException(403, "需要管理员权限")
    return u
