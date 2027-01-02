"""FastAPI 入口。"""
from __future__ import annotations

import asyncio
import os
import threading
import time

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from . import auth, db
from .version import APP_VERSION
from .baidu_client import BaiduClient
from .c139_client import C139Client
from .quark_client import QuarkClient
from .tianyi_client import TianyiClient
from .bot_api import router as bot_router
from .config import DATA_DIR, get_enabled_drives, load_config
from .routers.admin_router import router as admin_router
from .routers.auth_router import router as auth_router
from .routers.download_router import router as download_router
from .routers.extract_router import router as extract_router

CFG = load_config()
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

_cfg_lock = threading.Lock()


def _persist_rotated_cookie(drive: str, old_cookie: str, new_cookie: str):
    """Cookie 自动续期/轮换后原子写回 data/config.json（仅当配置未被管理员手动覆盖）。"""
    key_map = {"uc": "uc_cookies", "quark": "quark_cookies", "tianyi": "tianyi_cookies"}
    key = key_map.get(drive)
    if not key or not new_cookie or new_cookie == old_cookie:
        return
    with _cfg_lock:
        if CFG.get(key) != old_cookie:
            return
        CFG[key] = new_cookie
        try:
            import json as _json
            from .config import CONFIG_PATH
            _save = {k: CFG[k] for k in CFG if k not in ("data_dir", "db_path")}
            tmp = CONFIG_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                _json.dump(_save, f, ensure_ascii=False, indent=2)
            os.replace(tmp, CONFIG_PATH)
            print(f"[keepalive] {drive} Cookie 已自动更新并落盘", flush=True)
        except Exception as e:
            print(f"[keepalive] {drive} Cookie 落盘失败: {e}", flush=True)


app = FastAPI(title=CFG.get("site_name", "直链提取站"))

app.state.cfg = CFG
app.state.baidu = BaiduClient(CFG)
app.state.quark = QuarkClient(CFG.get("quark_cookies", ""), drive="quark", on_cookie_rotated=_persist_rotated_cookie)
app.state.uc = QuarkClient(CFG.get("uc_cookies", ""), drive="uc", on_cookie_rotated=_persist_rotated_cookie)
app.state.c139 = C139Client(CFG.get("c139_cookies", ""))
app.state.tianyi = TianyiClient(CFG.get("tianyi_cookies", ""), on_cookie_rotated=_persist_rotated_cookie)
app.state.otp_used = set()

auth.set_secret(CFG["secret_key"])
db.init_db(CFG["db_path"])

# 首次启动建管理员（默认弱密码时强制改为随机密码，防公网接管）
if not db.get_user(CFG.get("admin_user", "admin")):
    admin_pass = CFG.get("admin_pass") or ""
    if admin_pass == "admin123" or not admin_pass:
        import secrets as _secrets
        admin_pass = _secrets.token_urlsafe(9)
        CFG["admin_pass"] = admin_pass
        try:
            import json as _json
            from .config import CONFIG_PATH
            _save = {k: CFG[k] for k in CFG if k not in ("data_dir", "db_path")}
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                _json.dump(_save, f, ensure_ascii=False, indent=2)
        except Exception:
            pass
    db.create_user(CFG["admin_user"], auth.hash_password(admin_pass),
                   is_admin=True, note="初始管理员")
    print(f"[init] 已创建管理员 {CFG['admin_user']}，初始密码：{admin_pass}")
    print("[init] 请立即登录后台修改密码（初始密码已写入 data/config.json）")

app.include_router(auth_router)
app.include_router(extract_router)
app.include_router(download_router)
app.include_router(admin_router)
app.include_router(bot_router)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def app_state_client() -> BaiduClient:
    """download_router 取共享 BaiduClient（避免循环导入）。"""
    return app.state.baidu


def app_state_quark() -> QuarkClient:
    """download_router 取共享 QuarkClient。"""
    return app.state.quark


def app_state_uc() -> QuarkClient:
    """download_router 取共享 UC QuarkClient。"""
    return app.state.uc


def app_state_c139() -> C139Client:
    """download_router 取共享 C139Client。"""
    return app.state.c139


def app_state_tianyi() -> TianyiClient:
    """download_router 取共享 TianyiClient。"""
    return app.state.tianyi


_NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate", "Pragma": "no-cache"}


@app.get("/healthz")
async def healthz():
    """免鉴权健康检查（Docker HEALTHCHECK 用）。"""
    return {"status": "ok"}


@app.get("/webdl-direct-helper.user.js")
async def helper_script():
    """配套油猴脚本（免鉴权，供用户安装）。"""
    return FileResponse(
        os.path.join(STATIC_DIR, "webdl-direct-helper.user.js"),
        media_type="text/javascript; charset=utf-8",
        headers=_NO_CACHE,
    )


_ICON_MEDIA_TYPES = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "webp": "image/webp",
    "gif": "image/gif",
    "ico": "image/x-icon",
}


def _site_info_payload() -> dict:
    ver = APP_VERSION if APP_VERSION.startswith("v") else f"v{APP_VERSION}"
    return {
        "site_name": (CFG.get("site_name") or "").strip() or "直链提取",
        "site_icon": (CFG.get("site_icon") or "").strip(),
        "enabled_drives": get_enabled_drives(CFG),
        "app_version": ver,
    }


@app.get("/api/site/info")
async def site_info():
    """免鉴权站点公开元信息（左上角名称、图标、开启的网盘列表与版本）。"""
    return {"success": True, **_site_info_payload()}


@app.get("/api/site/icon")
async def site_icon_file():
    """免鉴权返回管理员上传的自定义站点图标。"""
    for ext, media in _ICON_MEDIA_TYPES.items():
        path = os.path.join(DATA_DIR, f"site_icon.{ext}")
        if os.path.isfile(path):
            return FileResponse(
                path,
                media_type=media,
                headers={"Cache-Control": "public, max-age=86400"},
            )
    raise HTTPException(404, "未上传自定义图标")


def _render_html(filename: str) -> HTMLResponse:
    """注入当前版本号与站点公开配置，避免静态页面硬编码过期或首屏闪烁。"""
    import json as _json
    info = _site_info_payload()
    ver = info["app_version"]
    info_json = (
        _json.dumps(info, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    with open(os.path.join(STATIC_DIR, filename), "r", encoding="utf-8") as f:
        html = (
            f.read()
            .replace("__APP_VERSION__", ver)
            .replace("__SITE_INFO_JSON__", info_json)
        )
    return HTMLResponse(html, headers=_NO_CACHE)


@app.get("/")
async def index():
    return _render_html("index.html")


@app.get("/admin")
async def admin_page():
    return _render_html("admin.html")


# ---------------- 后台清理与保活线程 ----------------

def _cleanup_loop():
    """每 30 分钟检查一次 __puus 保活续期（内部 90 分钟节流）；每小时清理过期文件与缓存。"""
    tick = 0
    while True:
        time.sleep(1800)
        tick += 1
        try:
            # 1) 夸克 / UC __puus 自动续期
            for label, client in (("夸克", app.state.quark), ("UC", app.state.uc)):
                if client.cookie and client.puus_status().get("has_pus"):
                    ok = asyncio.run(client.keep_alive())
                    if not ok:
                        st = client.puus_status()
                        if st.get("last_error"):
                            print(f"[keepalive] {label}续期失败: {st['last_error']}", flush=True)

            # 2) 每小时执行一次过期文件与缓存清理
            if tick % 2 == 0:
                retention = int(CFG.get("file_retention_hours", 0) or 0)
                if retention > 0:
                    client = app.state.baidu
                    if asyncio.run(client.refresh_access_token()) and client.access_token:
                        deleted = client.cleanup_old_files(retention, client.access_token)
                        if deleted:
                            print(f"[cleanup] 百度已删除 {deleted} 个过期文件")
                    quark = app.state.quark
                    if quark.cookie:
                        q_deleted = asyncio.run(
                            quark.cleanup_old_files(CFG.get("quark_save_dir", "/来自Bot"), retention)
                        )
                        if q_deleted:
                            print(f"[cleanup] 夸克已删除 {q_deleted} 个过期文件")
                    uc = app.state.uc
                    if uc.cookie:
                        u_deleted = asyncio.run(
                            uc.cleanup_old_files(CFG.get("uc_save_dir", "/来自Bot"), retention)
                        )
                        if u_deleted:
                            print(f"[cleanup] UC 已删除 {u_deleted} 个过期文件")
                    c139 = app.state.c139
                    if c139.is_logged_in:
                        c_deleted = asyncio.run(
                            c139.cleanup_old_files(CFG.get("c139_save_dir", "/来自Bot"), retention)
                        )
                        if c_deleted:
                            print(f"[cleanup] 移动云盘已删除 {c_deleted} 个过期文件")
                    tianyi = app.state.tianyi
                    if tianyi.is_logged_in:
                        t_deleted = asyncio.run(
                            tianyi.cleanup_old_files(CFG.get("tianyi_save_dir", "/来自Bot"), retention)
                        )
                        if t_deleted:
                            print(f"[cleanup] 天翼云盘已删除 {t_deleted} 个过期文件")
                db.clear_expired_otps()
                db.clear_old_transfer_cache(db.cache_window_hours(CFG))
        except Exception as e:
            print(f"[cleanup] 失败: {e}")


@app.on_event("startup")
async def _start_bg():
    t = threading.Thread(target=_cleanup_loop, daemon=True)
    t.start()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host=CFG.get("host", "0.0.0.0"), port=int(CFG.get("port", 9600)))
