"""后台管理路由：记录 / 用户 / 验证码 / 设置。"""
from __future__ import annotations

import time

from fastapi import APIRouter, HTTPException, Request

from .. import auth, db

router = APIRouter(prefix="/api/admin", tags=["admin"],
                   dependencies=[])


@router.get("/records")
async def records(request: Request, limit: int = 200):
    auth.require_admin(request)
    return {"success": True, "records": db.list_records(limit=min(limit, 1000))}


@router.delete("/records")
async def del_all_records(request: Request):
    auth.require_admin(request)
    deleted = db.delete_all_records()
    return {"success": True, "deleted": deleted}


@router.delete("/records/{record_id}")
async def del_record(record_id: str, request: Request):
    auth.require_admin(request)
    ok = db.delete_record(record_id)
    return {"success": ok}


@router.get("/users")
async def users(request: Request):
    auth.require_admin(request)
    return {"success": True, "users": db.list_users()}


@router.post("/users")
async def create_user(body: dict, request: Request):
    admin = auth.require_admin(request)
    username = (body.get("username") or "").strip()
    password = body.get("password") or ""
    note = (body.get("note") or "")[:200]
    if not username or len(password) < 6:
        raise HTTPException(400, "用户名必填，密码至少 6 位")
    ok = db.create_user(username, auth.hash_password(password), is_admin=False, note=note)
    if not ok:
        raise HTTPException(400, "用户名已存在")
    return {"success": True, "created_by": admin["username"]}


@router.post("/users/{username}/password")
async def reset_password(username: str, body: dict, request: Request):
    auth.require_admin(request)
    password = body.get("password") or ""
    if len(password) < 6:
        raise HTTPException(400, "密码至少 6 位")
    if not db.get_user(username):
        raise HTTPException(404, "用户不存在")
    db.update_user(username, password_hash=auth.hash_password(password))
    return {"success": True}


@router.post("/users/{username}/enabled")
async def toggle_user(username: str, body: dict, request: Request):
    auth.require_admin(request)
    u = db.get_user(username)
    if not u:
        raise HTTPException(404, "用户不存在")
    if u["is_admin"]:
        raise HTTPException(400, "不能禁用管理员")
    db.update_user(username, enabled=bool(body.get("enabled")))
    return {"success": True}


@router.post("/users/{username}/note")
async def set_note(username: str, body: dict, request: Request):
    auth.require_admin(request)
    if not db.get_user(username):
        raise HTTPException(404, "用户不存在")
    db.update_user(username, note=(body.get("note") or "")[:200])
    return {"success": True}


@router.delete("/users/{username}")
async def del_user(username: str, request: Request):
    auth.require_admin(request)
    ok = db.delete_user(username)
    if not ok:
        raise HTTPException(400, "删除失败（管理员或不存在）")
    return {"success": True}


# ---------------- 验证码管理 ----------------

@router.get("/otps")
async def otps(request: Request):
    auth.require_admin(request)
    rows = db.list_otps()
    now = int(time.time())
    for r in rows:
        r["expired"] = r["expires_at"] < now
        r["used"] = bool(r["used_at"])
    return {"success": True, "otps": rows}


@router.post("/otps")
async def create_otp(body: dict, request: Request):
    admin = auth.require_admin(request)
    import secrets
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    code = "".join(secrets.choice(alphabet) for _ in range(10))
    ttl = int(request.app.state.cfg.get("otp_ttl_minutes", 60))
    row = db.create_otp(code, admin["username"], ttl, (body.get("note") or "")[:100])
    return {"success": True, **row}


@router.delete("/otps/{code}")
async def del_otp(code: str, request: Request):
    auth.require_admin(request)
    return {"success": db.delete_otp(code)}


# ---------------- 站点设置 ----------------

@router.get("/settings")
async def get_settings(request: Request):
    auth.require_admin(request)
    cfg = request.app.state.cfg
    return {
        "success": True,
        "settings": {
            "site_name": cfg.get("site_name", ""),
            "save_dir": cfg.get("save_dir", ""),
            "file_retention_hours": cfg.get("file_retention_hours", 0),
            "max_files_per_extract": cfg.get("max_files_per_extract", 50),
            "extract_cooldown_seconds": cfg.get("extract_cooldown_seconds", 30),
            "otp_ttl_minutes": cfg.get("otp_ttl_minutes", 60),
            "save_dir_quark": cfg.get("quark_save_dir", ""),
            "save_dir_uc": cfg.get("uc_save_dir", ""),
            "quark_transfer_free": bool(cfg.get("quark_transfer_free", True)),
            "openlist_url": cfg.get("openlist_url", ""),
            "openlist_pan_path": cfg.get("openlist_pan_path", ""),
            "cookie_configured": bool(cfg.get("baidu_cookies")),
            "quark_cookie_configured": bool(cfg.get("quark_cookies")),
            "uc_cookie_configured": bool(cfg.get("uc_cookies")),
            "quark_puus": request.app.state.quark.puus_status(),
            "uc_puus": request.app.state.uc.puus_status(),
            "bot_api_key": cfg.get("bot_api_key", ""),
        },
    }


@router.post("/settings")
async def update_settings(body: dict, request: Request):
    auth.require_admin(request)
    cfg = request.app.state.cfg
    editable = ["site_name", "save_dir", "file_retention_hours",
                "max_files_per_extract", "extract_cooldown_seconds",
                "otp_ttl_minutes", "quark_save_dir", "uc_save_dir",
                "quark_transfer_free"]
    # 数值项校验（int 且合理范围）
    int_limits = {
        "file_retention_hours": (0, 24 * 365),
        "max_files_per_extract": (1, 500),
        "extract_cooldown_seconds": (0, 3600),
        "otp_ttl_minutes": (1, 24 * 60),
    }
    changed = {}
    for k in editable:
        if k not in body:
            continue
        v = body[k]
        if k == "quark_transfer_free":
            v = bool(v)
        elif k in int_limits:
            lo, hi = int_limits[k]
            try:
                v = int(v)
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k} 必须是整数")
            if not (lo <= v <= hi):
                raise HTTPException(400, f"{k} 超出合理范围（{lo}~{hi}）")
        else:
            v = str(v)[:100]
        # 目录项：必须以 / 开头且不是根（根目录会被自动清理误删全盘旧文件）
        if k in ("save_dir", "quark_save_dir", "uc_save_dir"):
            if not v.startswith("/") or len(v) < 2:
                raise HTTPException(400, f"{k} 必须是以 / 开头的非根路径")
        cfg[k] = v
        changed[k] = v
    # save_dir 变更即时生效（BaiduClient.__init__ 只读一次）
    request.app.state.baidu.save_dir = cfg.get("save_dir", "/来自Bot")
    # 百度 Cookie 单独接口（避免 settings 页面意外覆盖）
    import json
    from ..config import CONFIG_PATH
    save = {k: cfg[k] for k in cfg if k not in ("data_dir", "db_path")}
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(save, f, ensure_ascii=False, indent=2)
    except Exception as e:
        raise HTTPException(500, f"保存配置失败: {e}")
    return {"success": True, "changed": changed}


@router.post("/baidu-cookies")
async def update_cookies(body: dict, request: Request):
    auth.require_admin(request)
    cookies = (body.get("baidu_cookies") or "").strip()
    if not cookies:
        raise HTTPException(400, "Cookie 不能为空")
    cfg = request.app.state.cfg
    cfg["baidu_cookies"] = cookies
    request.app.state.baidu.update_cookies(cookies)
    import json
    from ..config import CONFIG_PATH
    save = {k: cfg[k] for k in cfg if k not in ("data_dir", "db_path")}
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(save, f, ensure_ascii=False, indent=2)
    return {"success": True}


@router.post("/quark-cookies")
async def update_quark_cookies(body: dict, request: Request):
    auth.require_admin(request)
    cookies = (body.get("quark_cookies") or "").strip()
    if not cookies:
        raise HTTPException(400, "Cookie 不能为空")
    cfg = request.app.state.cfg
    cfg["quark_cookies"] = cookies
    request.app.state.quark.update_cookie(cookies)
    import json
    from ..config import CONFIG_PATH
    save = {k: cfg[k] for k in cfg if k not in ("data_dir", "db_path")}
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(save, f, ensure_ascii=False, indent=2)
    return {"success": True}


@router.post("/uc-cookies")
async def update_uc_cookies(body: dict, request: Request):
    auth.require_admin(request)
    cookies = (body.get("uc_cookies") or "").strip()
    if not cookies:
        raise HTTPException(400, "Cookie 不能为空")
    cfg = request.app.state.cfg
    cfg["uc_cookies"] = cookies
    request.app.state.uc.update_cookie(cookies)
    import json
    from ..config import CONFIG_PATH
    save = {k: cfg[k] for k in cfg if k not in ("data_dir", "db_path")}
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(save, f, ensure_ascii=False, indent=2)
    return {"success": True}


@router.post("/refresh-puus")
async def refresh_puus(body: dict, request: Request):
    """手动触发夸克或 UC 的 __puus 自动续期（不回显任何 Cookie 值）。"""
    auth.require_admin(request)
    drive = str((body or {}).get("drive") or "quark").strip().lower()
    if drive not in ("quark", "uc"):
        raise HTTPException(400, "drive 必须是 quark 或 uc")
    client = request.app.state.uc if drive == "uc" else request.app.state.quark
    if not client.cookie:
        raise HTTPException(400, f"{drive} Cookie 尚未配置")
    ok = await client.refresh_puus(force=True)
    return {"success": ok, "drive": drive, "status": client.puus_status()}
