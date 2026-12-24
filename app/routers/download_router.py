"""下载路由：NAS 中转流式下载（浏览器直下百度 dlink 不可行——UA 硬校验，实测全部 403）。

方案：后端持有 UA 代理拉流，浏览器侧表现为普通 HTTP 下载（支持 Range 续传）。
凭证不出 NAS：ticket 为签名票据（JWT），不含任何百度凭证本身。

重要：dlink 的 sign 有短时效（实测远短于标称 8h，可能几十分钟即 403 sign error），
因此 ticket 只存 fs_id + path，下载时实时用 access_token 换新 dlink。
"""
from __future__ import annotations

import re
import time

import aiohttp
import jwt
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse

from .. import auth

router = APIRouter(prefix="/api/download", tags=["download"])

_UA_PAN = "pan.baidu.com"
_CHUNK = 256 * 1024
# API 下载走 NAS 上行中转，限小文件；大文件请推送到下载器（直连满速）
_MAX_API_DOWNLOAD_BYTES = 100 * 1024 * 1024


def make_ticket(name: str, path: str, fs_id: int, size: int, username: str) -> str:
    """签发 30 分钟有效的下载票据（只存文件标识，不存会过期的 dlink）。"""
    return jwt.encode(
        {"n": name, "p": path, "f": fs_id, "s": size, "u": username,
         "iat": int(time.time()), "exp": int(time.time()) + 1800},
        auth.SECRET, algorithm="HS256",
    )


@router.post("/ticket")
async def issue_ticket(body: dict, request: Request):
    """用文件标识换下载票据（需要登录）。

    drive=baidu：票据存 fs_id，下载时实时换取（dlink 短时效）。
    drive=quark：票据同样只存 fid——不封存客户端提交的 URL（SSRF 面），
                 下载时服务端用管理员 Cookie 实时签发直链并代拉。
    """
    user = auth.require_user(request)
    name = (body.get("name") or "download").strip()[:200]
    size = int(body.get("size") or 0)
    if size > _MAX_API_DOWNLOAD_BYTES:
        raise HTTPException(400, "API 下载仅支持 100MB 以内文件，大文件请使用「推送到下载器」")
    drive = (body.get("drive") or "baidu").strip()

    if drive == "quark":
        fid = str(body.get("fs_id") or body.get("fid") or "").strip()
        if not fid or len(fid) > 64 or not re.fullmatch(r"[0-9a-zA-Z]+", fid):
            raise HTTPException(400, "缺少文件标识（fid）")
        return {"success": True, "ticket": jwt.encode(
            {"n": name, "f": fid, "s": size, "u": user["username"], "v": "quark",
             "iat": int(time.time()), "exp": int(time.time()) + 1800},
            auth.SECRET, algorithm="HS256")}

    path = (body.get("path") or "").strip()
    fs_id = int(body.get("fs_id") or 0)
    if not path.startswith("/") or not fs_id:
        raise HTTPException(400, "缺少文件标识（path / fs_id）")
    return {"success": True, "ticket": make_ticket(name, path, fs_id, size, user["username"])}


async def _fresh_dlink(fs_id: int) -> str:
    """实时换取新 dlink（缓存 token 失效自动刷新重试，同步方法放线程池跑）。"""
    import asyncio

    from ..main import app_state_client
    client = app_state_client()
    was_cached = bool(client.access_token and time.time() < client._token_expire)
    if not was_cached:
        ok = await client.refresh_access_token()
        if not ok or not client.access_token:
            raise HTTPException(502, "access_token 不可用（OpenList 未配置或失效）")
    loop = asyncio.get_running_loop()
    dlinks = await loop.run_in_executor(
        None, lambda: client.get_dlinks(None, None, fs_id, None, allow_fallback=not was_cached)
    )
    if not dlinks and (was_cached or not client.access_token):
        if was_cached:
            client.invalidate_token()
        if await client.refresh_access_token() and client.access_token:
            dlinks = await loop.run_in_executor(
                None, lambda: client.get_dlinks(None, None, fs_id, None, allow_fallback=True)
            )
    if not dlinks:
        raise HTTPException(502, "获取下载地址失败（百度端点暂不可用，请稍后重试）")
    return dlinks[0]["dlink"]


async def _fresh_quark_dlink(fid: str) -> tuple:
    """服务端用管理员 Cookie 实时签发夸克直链，返回 (dlink, cookie, ua)。"""
    import asyncio

    from ..main import app_state_quark
    quark = app_state_quark()
    if not quark.cookie:
        raise HTTPException(502, "夸克 Cookie 未配置")
    loop = asyncio.get_running_loop()
    dlinks, err = await loop.run_in_executor(
        None, lambda: asyncio.run(quark.get_dlinks([{"name": "f", "fid": fid}])))
    if not dlinks:
        raise HTTPException(502, f"获取夸克下载地址失败: {err or '未知'}")
    d = dlinks[0]
    return d["dlink"], d.get("cookie", ""), d.get("ua", "")

@router.get("/file")
async def download_file(ticket: str, request: Request):
    """流式代理下载：浏览器可直连本端点，带 Range 支持。"""
    try:
        payload = jwt.decode(ticket, auth.SECRET, algorithms=["HS256"])
    except jwt.PyJWTError:
        raise HTTPException(403, "下载票据无效或已过期，请重新提取后再试")
    name = payload["n"]
    size = int(payload.get("s") or 0)

    if payload.get("v") == "quark":
        fid = payload.get("f")
        if not fid:
            raise HTTPException(403, "票据缺少文件标识，请重新提取")
        dlink, ck, ua = await _fresh_quark_dlink(fid)
        headers = {"User-Agent": ua or _UA_PAN}
        if ck:
            headers["Cookie"] = ck
    else:
        fs_id = int(payload.get("f") or 0)
        if not fs_id:
            raise HTTPException(403, "票据缺少文件标识，请重新提取")
        dlink = await _fresh_dlink(fs_id)
        headers = {"User-Agent": _UA_PAN}

    rng = request.headers.get("range")
    if rng and "=" in rng:
        headers["Range"] = f"bytes={rng.split('=', 1)[1]}"

    timeout = aiohttp.ClientTimeout(total=None, connect=15, sock_read=60)
    session = aiohttp.ClientSession(timeout=timeout)
    try:
        upstream = await session.get(dlink, headers=headers, allow_redirects=True)
    except Exception as e:
        await session.close()
        raise HTTPException(502, f"连接下载源失败: {e}")

    if upstream.status not in (200, 206):
        body = await upstream.text()
        await session.close()
        raise HTTPException(502, f"下载源返回 {upstream.status}: {body[:120]}")

    out_headers = {}
    if upstream.status == 206 and upstream.headers.get("Content-Range"):
        out_headers["Content-Range"] = upstream.headers["Content-Range"]
        out_headers["Accept-Ranges"] = "bytes"
    else:
        cl = upstream.headers.get("Content-Length") or (str(size) if size else None)
        if cl:
            out_headers["Content-Length"] = cl
            out_headers["Accept-Ranges"] = "bytes"

    import urllib.parse
    quoted = urllib.parse.quote(name)
    out_headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quoted}"
    ctype = upstream.headers.get("Content-Type", "application/octet-stream")
    if ";" in ctype:
        ctype = ctype.split(";")[0]

    served = 0

    async def _stream():
        nonlocal served
        try:
            async for chunk in upstream.content.iter_chunked(_CHUNK):
                served += len(chunk)
                if served > _MAX_API_DOWNLOAD_BYTES + 1024 * 1024:
                    # 硬限制：实际字节超限（含 1MB 头部余量）即中断，防 size=0 绕过
                    raise HTTPException(413, "文件超出 API 下载大小上限")
                yield chunk
        finally:
            await upstream.release()
            await session.close()

    return StreamingResponse(
        _stream(), status_code=upstream.status, media_type=ctype,
        headers=out_headers,
    )
