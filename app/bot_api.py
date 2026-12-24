"""AstrBot 联动 API：生成一次性验证码（供 astrbot_plugin_webdl 插件调用）。"""
from __future__ import annotations

import secrets

from fastapi import APIRouter, Header, HTTPException

from . import auth, db

router = APIRouter(prefix="/api/bot", tags=["bot"])

_tips = [
    "打开网站 → 一次性验证码登录 → 粘贴验证码即可提取一次",
    "验证码只能完整使用一次，提取完成后立即失效",
    "下载页面点「推送到下载器」支持 Motrix / aria2（JSON-RPC）和 Gopeed（REST API）",
]


def check_bot_key(x_api_key: str, cfg) -> None:
    import hmac as _hmac
    if not x_api_key or not _hmac.compare_digest(x_api_key, cfg["bot_api_key"]):
        raise HTTPException(401, "无效的 API Key（检查网站 config.json 的 bot_api_key）")


@router.post("/otp")
async def create_otp(note: str = "", count: int = 1,
                    authorization: str = Header(default=""),
                    x_api_key: str = Header(default="")):
    """生成一次性验证码。count 1~10。AstrBot 插件用 bot_api_key 鉴权。"""
    from .main import CFG
    key = x_api_key or (authorization[7:] if authorization.startswith("Bearer ") else "")
    check_bot_key(key, CFG)
    note = (note or "")[:100]
    count = max(1, min(10, count))
    ttl = int(CFG.get("otp_ttl_minutes", 60))

    results = []
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去掉 0/O/1/I 防误认
    for _ in range(count):
        code = (CFG.get("otp_prefix", "")
                + "".join(secrets.choice(alphabet) for _ in range(10)))
        db.create_otp(code, "bot", ttl, note)
        results.append(code)
    tip = _tips[len(results) % len(_tips)]
    return {"success": True, "codes": results, "ttl_minutes": ttl,
            "login_url": "/", "tip": tip}


@router.get("/otp/list")
async def list_otp(x_api_key: str = Header(default="")):
    from .main import CFG
    check_bot_key(x_api_key, CFG)
    return {"success": True, "otps": db.list_otps()}
