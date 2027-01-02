"""后台管理路由：记录 / 用户 / 验证码 / 设置。"""
from __future__ import annotations

import base64
import json
import os
import re
import time

from fastapi import APIRouter, HTTPException, Request

from .. import auth, db, updater
from ..config import ALL_DRIVES, CONFIG_PATH, DATA_DIR, get_enabled_drives
from ..version import APP_VERSION, GITHUB_REPO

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
            "site_icon": cfg.get("site_icon", ""),
            "enabled_drives": get_enabled_drives(cfg),
            "save_dir": cfg.get("save_dir", ""),
            "file_retention_hours": cfg.get("file_retention_hours", 0),
            "max_files_per_extract": cfg.get("max_files_per_extract", 50),
            "extract_cooldown_seconds": cfg.get("extract_cooldown_seconds", 30),
            "otp_ttl_minutes": cfg.get("otp_ttl_minutes", 60),
            "save_dir_quark": cfg.get("quark_save_dir", ""),
            "save_dir_uc": cfg.get("uc_save_dir", ""),
            "save_dir_c139": cfg.get("c139_save_dir", ""),
            "save_dir_tianyi": cfg.get("tianyi_save_dir", ""),
            "quark_transfer_free": bool(cfg.get("quark_transfer_free", True)),
            "c139_transfer_free": bool(cfg.get("c139_transfer_free", True)),
            "openlist_url": cfg.get("openlist_url", ""),
            "openlist_pan_path": cfg.get("openlist_pan_path", ""),
            "cookie_configured": bool(cfg.get("baidu_cookies")),
            "quark_cookie_configured": bool(cfg.get("quark_cookies")),
            "uc_cookie_configured": bool(cfg.get("uc_cookies")),
            "c139_cookie_configured": bool(cfg.get("c139_cookies")),
            "tianyi_cookie_configured": bool(cfg.get("tianyi_cookies")),
            "quark_puus": request.app.state.quark.puus_status(),
            "uc_puus": request.app.state.uc.puus_status(),
            "c139_status": request.app.state.c139.status_summary(),
            "tianyi_status": request.app.state.tianyi.status_summary(),
            "bot_api_key": cfg.get("bot_api_key", ""),
            "app_version": f"v{APP_VERSION}" if not APP_VERSION.startswith("v") else APP_VERSION,
            "github_repo": cfg.get("github_repo", GITHUB_REPO),
            "update_auto_check": bool(cfg.get("update_auto_check", True)),
        },
    }


@router.post("/settings")
async def update_settings(body: dict, request: Request):
    auth.require_admin(request)
    cfg = request.app.state.cfg
    editable = ["site_name", "site_icon", "enabled_drives", "save_dir", "file_retention_hours",
                "max_files_per_extract", "extract_cooldown_seconds",
                "otp_ttl_minutes", "quark_save_dir", "uc_save_dir",
                "c139_save_dir", "tianyi_save_dir",
                "quark_transfer_free", "c139_transfer_free", "update_auto_check"]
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
        if k == "enabled_drives":
            if not isinstance(v, list):
                raise HTTPException(400, "enabled_drives 必须是列表")
            allowed = {str(x).strip().lower() for x in v}
            cleaned = [d for d in ALL_DRIVES if d in allowed]
            if not cleaned:
                raise HTTPException(400, "至少需要开启一个网盘")
            v = cleaned
        elif k == "site_icon":
            v = str(v or "").strip()[:500]
            if v:
                if re.match(r"^(?:https?://|/)", v, re.IGNORECASE):
                    if re.search(r"[\s<>\"']", v):
                        raise HTTPException(400, "图标地址包含非法字符")
                else:
                    if len(v) > 16 or re.search(r"[<>\"':/\\]", v):
                        raise HTTPException(400, "图标仅支持图片链接（http/https/相对路径）或简短 Emoji")
        elif k in ("quark_transfer_free", "c139_transfer_free", "update_auto_check"):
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
        if k in ("save_dir", "quark_save_dir", "uc_save_dir", "c139_save_dir", "tianyi_save_dir"):
            if not v.startswith("/") or len(v) < 2:
                raise HTTPException(400, f"{k} 必须是以 / 开头的非根路径")
        cfg[k] = v
        changed[k] = v
    # save_dir 变更即时生效（BaiduClient.__init__ 只读一次）
    request.app.state.baidu.save_dir = cfg.get("save_dir", "/来自Bot")
    # 百度 Cookie 单独接口（避免 settings 页面意外覆盖）
    save = {k: cfg[k] for k in cfg if k not in ("data_dir", "db_path")}
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(save, f, ensure_ascii=False, indent=2)
    except Exception as e:
        raise HTTPException(500, f"保存配置失败: {e}")
    return {"success": True, "changed": changed}


_ALLOWED_ICON_MIMES = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/webp": "webp",
    "image/gif": "gif",
    "image/x-icon": "ico",
    "image/vnd.microsoft.icon": "ico",
}


def _detect_icon_ext(raw: bytes) -> str | None:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "webp"
    if raw.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if raw.startswith(b"\x00\x00\x01\x00"):
        return "ico"
    return None


@router.post("/site-icon")
async def upload_site_icon(body: dict, request: Request):
    """上传自定义站点左上角图标（base64 Data URL，限 1MB，仅允许安全位图格式）。"""
    auth.require_admin(request)
    data_url = str((body or {}).get("data_url") or "").strip()
    m = re.match(r"^data:([a-zA-Z0-9.+/-]+);base64,([A-Za-z0-9+/=\s]+)$", data_url)
    if not m:
        raise HTTPException(400, "无效的图片数据")
    mime = m.group(1).lower()
    if mime not in _ALLOWED_ICON_MIMES:
        raise HTTPException(400, "仅支持 PNG / JPG / WebP / GIF / ICO 格式图片")
    try:
        raw = base64.b64decode(m.group(2), validate=True)
    except Exception:
        raise HTTPException(400, "图片 Base64 解码失败")
    if not raw or len(raw) > 1024 * 1024:
        raise HTTPException(400, "图标文件不能超过 1MB")
    ext = _detect_icon_ext(raw)
    if not ext:
        raise HTTPException(400, "图片内容校验失败，请上传有效的 PNG/JPG/WebP/GIF/ICO 文件")

    os.makedirs(DATA_DIR, exist_ok=True)
    for old_ext in ("png", "jpg", "webp", "gif", "ico"):
        old_path = os.path.join(DATA_DIR, f"site_icon.{old_ext}")
        if old_ext != ext and os.path.exists(old_path):
            try:
                os.remove(old_path)
            except OSError:
                pass
    target = os.path.join(DATA_DIR, f"site_icon.{ext}")
    tmp = target + ".tmp"
    with open(tmp, "wb") as f:
        f.write(raw)
    os.replace(tmp, target)

    cfg = request.app.state.cfg
    icon_url = f"/api/site/icon?v={int(time.time())}"
    cfg["site_icon"] = icon_url
    save = {k: cfg[k] for k in cfg if k not in ("data_dir", "db_path")}
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(save, f, ensure_ascii=False, indent=2)
    return {"success": True, "site_icon": icon_url}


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


@router.post("/c139-cookies")
async def update_c139_cookies(body: dict, request: Request):
    auth.require_admin(request)
    cookies = (body.get("c139_cookies") or "").strip()
    if not cookies:
        raise HTTPException(400, "Cookie 不能为空")
    cfg = request.app.state.cfg
    cfg["c139_cookies"] = cookies
    request.app.state.c139.update_cookie(cookies)
    import json
    from ..config import CONFIG_PATH
    save = {k: cfg[k] for k in cfg if k not in ("data_dir", "db_path")}
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(save, f, ensure_ascii=False, indent=2)
    return {"success": True, "status": request.app.state.c139.status_summary()}


@router.post("/tianyi-cookies")
async def update_tianyi_cookies(body: dict, request: Request):
    auth.require_admin(request)
    cookies = (body.get("tianyi_cookies") or "").strip()
    if not cookies:
        raise HTTPException(400, "Cookie 不能为空")
    cfg = request.app.state.cfg
    cfg["tianyi_cookies"] = cookies
    request.app.state.tianyi.update_cookie(cookies)
    import json
    from ..config import CONFIG_PATH
    save = {k: cfg[k] for k in cfg if k not in ("data_dir", "db_path")}
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(save, f, ensure_ascii=False, indent=2)
    return {"success": True, "status": request.app.state.tianyi.status_summary()}


@router.post("/validate-drive")
async def validate_drive(body: dict, request: Request):
    """在线校验移动云盘 / 天翼云盘 Cookie 是否有效（不回显任何 Cookie）。"""
    auth.require_admin(request)
    drive = str((body or {}).get("drive") or "").strip().lower()
    if drive == "c139":
        ok, msg = await request.app.state.c139.validate()
        return {"success": ok, "drive": drive, "message": msg, "status": request.app.state.c139.status_summary()}
    if drive == "tianyi":
        ok, msg = await request.app.state.tianyi.validate()
        return {"success": ok, "drive": drive, "message": msg, "status": request.app.state.tianyi.status_summary()}
    raise HTTPException(400, "drive 必须是 c139 或 tianyi")


# ---------------- GitHub 自动检测与在线更新 ----------------

@router.get("/update/check")
async def check_github_update(request: Request, force: int = 0):
    """检查 GitHub 最新版本（默认 10 分钟缓存；force=1 强制拉取）。"""
    import asyncio
    auth.require_admin(request)
    cfg = request.app.state.cfg
    repo = str(cfg.get("github_repo") or GITHUB_REPO)
    token = str(cfg.get("github_token") or "")
    auto_check = bool(cfg.get("update_auto_check", True))
    if not force and not auto_check:
        st = updater.get_status()
        return {
            "success": True,
            "auto_check_disabled": True,
            "repo": repo,
            "current_version": st["current_version"],
            "has_update": False,
            "updating": st["updating"],
            "phase": st["phase"],
            "last_update": st.get("last_update") or {},
        }
    res = await asyncio.get_running_loop().run_in_executor(
        None, updater.check_update, repo, bool(force), token
    )
    return {"success": not bool(res.get("error")), **res}


@router.get("/update/status")
async def github_update_status(request: Request):
    auth.require_admin(request)
    return {"success": True, **updater.get_status()}


@router.post("/update/apply")
async def apply_github_update(request: Request, body: dict | None = None):
    """后台下载并校验最新 GitHub Release/Tag，保留 data/ 与油猴自定义域名后自动重启。"""
    import asyncio
    auth.require_admin(request)
    cfg = request.app.state.cfg
    repo = str(cfg.get("github_repo") or GITHUB_REPO)
    token = str(cfg.get("github_token") or "")
    force = bool((body or {}).get("force"))
    res = await asyncio.get_running_loop().run_in_executor(
        None, updater.start_update, repo, force, token
    )
    if not res.get("success"):
        raise HTTPException(400, res.get("error") or "启动更新失败")
    return res
