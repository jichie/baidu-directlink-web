"""认证路由：长期账号登录 + 一次性验证码登录 + 登出。"""
from __future__ import annotations

import ipaddress
import threading
import time
from collections import defaultdict, deque

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from .. import auth, db

router = APIRouter(prefix="/api/auth", tags=["auth"])

# ---------------- 登录失败限流（防在线爆破） ----------------
# 按用户名计数：15 分钟内失败 12 次后暂时拒绝，成功登录清零。
# 说明：公网请求经隧道转发后源 IP 往往相同，按 IP 限流会误伤所有访客，
# 因此这里只按用户名限流；一次性验证码本身有 32^10 的熵，不需要同一套限流。
_LOGIN_FAILS = defaultdict(deque)
_LOGIN_LOCK = threading.Lock()
_LOGIN_WINDOW = 15 * 60
_LOGIN_MAX_FAILS = 12


def _fail_key(username: str) -> str:
    return "u:" + username.strip().lower()[:64]


def _login_blocked(key: str) -> bool:
    now = time.time()
    with _LOGIN_LOCK:
        q = _LOGIN_FAILS.get(key)
        if not q:
            return False
        while q and now - q[0] > _LOGIN_WINDOW:
            q.popleft()
        return len(q) >= _LOGIN_MAX_FAILS


def _record_login_fail(key: str) -> None:
    now = time.time()
    with _LOGIN_LOCK:
        _LOGIN_FAILS[key].append(now)
        # 防止内存无限增长：条目过多时清理过期队列
        if len(_LOGIN_FAILS) > 5000:
            for k in [k for k, q in _LOGIN_FAILS.items()
                      if not q or now - q[-1] > _LOGIN_WINDOW]:
                _LOGIN_FAILS.pop(k, None)


def _clear_login_fail(key: str) -> None:
    with _LOGIN_LOCK:
        _LOGIN_FAILS.pop(key, None)


def _is_https(request: Request) -> bool:
    """判断是否 HTTPS 访问：公网域名默认按 HTTPS 处理，局域网 IP 仍允许 HTTP。"""
    if request.url.scheme == "https":
        return True
    xfp = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if xfp == "https":
        return True
    host = (request.headers.get("host") or "").split(":")[0].strip().lower()
    if not host or host in ("localhost", "127.0.0.1", "::1"):
        return False
    try:
        ip = ipaddress.ip_address(host)
        return not (ip.is_private or ip.is_loopback or ip.is_link_local)
    except ValueError:
        return True   # 域名访问 → 公网 HTTPS，Cookie 加 Secure


class LoginIn(BaseModel):
    username: str
    password: str


class OtpIn(BaseModel):
    code: str


def _issue(request: Request, resp: Response, token: str, result: dict) -> dict:
    resp.set_cookie("token", token, httponly=True, path="/", samesite="lax",
                    secure=_is_https(request))
    return result


@router.post("/login")
async def login(body: LoginIn, request: Request, response: Response):
    username = body.username.strip()
    key = _fail_key(username)
    if _login_blocked(key):
        raise HTTPException(429, "登录失败次数过多，请 15 分钟后再试")

    u = db.get_user(username)
    if not u or not auth.verify_password(body.password, u["password_hash"]):
        _record_login_fail(key)
        raise HTTPException(401, "用户名或密码错误")
    if not u["enabled"]:
        _record_login_fail(key)
        raise HTTPException(403, "账号已被禁用")
    _clear_login_fail(key)
    db.update_user(username, last_login=True)
    token = auth.make_token(u["username"], is_admin=bool(u["is_admin"]))
    return _issue(request, response, token,
                  {"success": True, "username": u["username"], "is_admin": bool(u["is_admin"])})


@router.post("/otp-login")
async def otp_login(body: OtpIn, request: Request, response: Response):
    code = body.code.strip().upper()
    otp = db.get_otp(code)
    if not otp:
        raise HTTPException(401, "验证码不存在")
    if otp["used_at"]:
        raise HTTPException(401, "验证码已被使用")
    if otp["expires_at"] < __import__("time").time():
        raise HTTPException(401, "验证码已过期，请重新获取")

    # 一次性：原子占用，防止并发重放
    username = f"otp:{otp['created_by']}"
    if not db.use_otp(code, username):
        raise HTTPException(401, "验证码已被使用")

    # 有效期：剩余时间（最长 2 小时），只够完成一次提取
    remain = max(60, otp["expires_at"] - int(time.time()))
    ttl = min(remain, 2 * 3600)
    token = auth.make_token(username, is_admin=False, otp=True, otp_code=code, ttl=ttl)
    return _issue(request, response, token,
                  {"success": True, "username": username, "is_admin": False, "otp": True})


@router.post("/logout")
async def logout(response: Response):
    response.delete_cookie("token", path="/")
    return {"success": True}


@router.get("/me")
async def me(request: Request):
    u = auth.current_user(request)
    return {"success": True, **u}
