"""FastAPI 入口。"""
from __future__ import annotations

import asyncio
import os
import threading
import time

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import auth, db
from .baidu_client import BaiduClient
from .quark_client import QuarkClient
from .bot_api import router as bot_router
from .config import load_config
from .routers.admin_router import router as admin_router
from .routers.auth_router import router as auth_router
from .routers.download_router import router as download_router
from .routers.extract_router import router as extract_router

CFG = load_config()
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

app = FastAPI(title=CFG.get("site_name", "直链提取站"))

app.state.cfg = CFG
app.state.baidu = BaiduClient(CFG)
app.state.quark = QuarkClient(CFG.get("quark_cookies", ""))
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


@app.get("/")
async def index():
    return FileResponse(os.path.join(STATIC_DIR, "index.html"), headers=_NO_CACHE)


@app.get("/admin")
async def admin_page():
    return FileResponse(os.path.join(STATIC_DIR, "admin.html"), headers=_NO_CACHE)


# ---------------- 后台清理线程 ----------------

def _cleanup_loop():
    """每小时清理一次过期网盘文件（百度 + 夸克）+ 过期验证码记录。"""
    from .config import CONFIG_PATH
    while True:
        time.sleep(3600)
        try:
            retention = int(CFG.get("file_retention_hours", 0) or 0)
            if retention > 0:
                client = app.state.baidu
                if asyncio.run(client.refresh_access_token()) and client.access_token:
                    deleted = client.cleanup_old_files(retention, client.access_token)
                    if deleted:
                        print(f"[cleanup] 百度已删除 {deleted} 个过期文件")
                # 夸克同样按 file_retention_hours 清理（无需 OpenList）
                quark = app.state.quark
                if quark.cookie:
                    q_deleted = asyncio.run(
                        quark.cleanup_old_files(CFG.get("quark_save_dir", "/来自Bot"), retention)
                    )
                    if q_deleted:
                        print(f"[cleanup] 夸克已删除 {q_deleted} 个过期文件")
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
