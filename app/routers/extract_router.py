"""提取路由：解析分享 → 转存+提取直链（百度 + 夸克双网盘）。

一次性验证码用户成功完成一次提取后立即吊销 token（只能提取一次）。
"""
from __future__ import annotations

import asyncio
import re
import time

from fastapi import APIRouter, Depends, HTTPException, Request

from .. import auth, db
from ..baidu_client import BaiduClient
from ..c139_client import C139Client, C139Extractor
from ..config import DRIVE_LABELS, get_enabled_drives
from ..extractor import Extractor
from ..quark_client import QuarkClient
from ..quark_extractor import QuarkExtractor
from ..tianyi_client import TianyiClient, TianyiExtractor

router = APIRouter(prefix="/api/extract", tags=["extract"])

# 简单内存冷却：username -> 上次提取时间
_cooldowns: dict = {}


def _detect_drive(share_text: str) -> str:
    """按链接主机名或口令特征识别网盘类型：c139 / tianyi / uc / quark / baidu。"""
    if C139Client.detect_from_text(share_text):
        return "c139"
    if TianyiClient.detect_from_text(share_text):
        return "tianyi"
    detected = QuarkClient.detect_drive_from_text(share_text)
    if detected in ("uc", "quark"):
        return detected
    if QuarkClient.is_kouling(share_text):
        return "quark"
    return "baidu"


async def _resolve_quark_share_text(share_text: str, quark: QuarkClient, cfg: dict) -> tuple[str, dict | None, str | None]:
    """若输入为纯夸克/UC口令，则先还原为标准链接；返回 (处理后文本, 口令元信息或 None, 识别到的网盘或 None)。"""
    if QuarkClient.detect_drive_from_text(share_text) in ("quark", "uc") or not QuarkClient.is_kouling(share_text):
        return share_text, None, None
    kr = await quark.resolve_kouling(share_text, cfg)
    if not kr.get("success"):
        raise HTTPException(400, kr.get("error", "口令解析失败"))
    # 若原口令文本同时附带了提取码，保留到合成文本中供 parse_share_link 使用
    m_pwd = re.search(r"(?:提取码|密码|访问码)[：:\s]*([0-9a-zA-Z]{4})", share_text, re.IGNORECASE)
    resolved = kr["url"] + (f" 提取码:{m_pwd.group(1)}" if m_pwd else "")
    return resolved, kr, kr.get("drive") or "quark"


def _get_quark_like_client(request: Request, drive: str) -> QuarkClient:
    return request.app.state.uc if drive == "uc" else request.app.state.quark


def _ensure_drive_enabled(cfg: dict, drive: str) -> None:
    enabled = get_enabled_drives(cfg)
    if drive not in enabled:
        label = DRIVE_LABELS.get(drive, drive)
        raise HTTPException(403, f"站点未开启{label}直链提取")


def _enabled_drives_hint(cfg: dict) -> str:
    enabled = get_enabled_drives(cfg)
    if not enabled:
        return "当前未开启任何网盘"
    return " / ".join(DRIVE_LABELS.get(d, d) for d in enabled)


@router.post("/parse")
async def parse_share(body: dict, request: Request):
    """第一步：解析分享链接，返回文件树（平铺 + 目录浏览）。支持百度 / 夸克 / UC。"""
    user = auth.require_user(request)
    share_text = (body.get("share_text") or "").strip()
    if not share_text:
        raise HTTPException(400, "请输入分享链接")

    # parse 也限速：解析会以管理员 Cookie 对网盘发多条请求，高频会触发风控
    # 键独立于 run（parse:u / run:u），避免正常流程 parse→选文件→run 撞冷却
    pcd = int(request.app.state.cfg.get("extract_cooldown_seconds", 30))
    now = time.time()
    last = _cooldowns.get("parse:" + user["username"], 0)
    if pcd > 0 and now - last < pcd:
        raise HTTPException(429, f"操作太频繁，请 {int(pcd - (now - last)) + 1} 秒后再试")
    _cooldowns["parse:" + user["username"]] = now

    drive = _detect_drive(share_text)
    cfg = request.app.state.cfg
    loop = asyncio.get_running_loop()

    if drive == "c139":
        _ensure_drive_enabled(cfg, "c139")
        ce = C139Extractor(request.app.state.c139, cfg)
        lr = await ce.list_share(share_text)
        if not lr.get("success"):
            raise HTTPException(400, lr.get("error", "解析失败"))
        files, tree = lr["files"], lr.get("tree") or lr["files"]
        return {
            "success": True, "drive": "c139",
            "total_files": len(files),
            "tree": _slim_quark(tree, with_children=True),
            "tree_full": _slim_quark(tree),
            "share_text": share_text,
            "share_info": lr.get("share_info", {}),
        }

    if drive == "tianyi":
        _ensure_drive_enabled(cfg, "tianyi")
        if not request.app.state.tianyi.is_logged_in:
            raise HTTPException(400, "站点未配置天翼云盘 Cookie，请联系管理员")
        te = TianyiExtractor(request.app.state.tianyi, cfg)
        lr = await te.list_share(share_text)
        if not lr.get("success"):
            raise HTTPException(400, lr.get("error", "解析失败"))
        files, tree = lr["files"], lr.get("tree") or lr["files"]
        return {
            "success": True, "drive": "tianyi",
            "total_files": len(files),
            "tree": _slim_quark(tree, with_children=True),
            "tree_full": _slim_quark(tree),
            "share_text": share_text,
            "share_info": lr.get("share_info", {}),
        }

    if drive in ("quark", "uc"):
        effective_text, kr = share_text, None
        is_pure_kouling = (
            drive == "quark"
            and QuarkClient.detect_drive_from_text(share_text) is None
            and QuarkClient.is_kouling(share_text)
        )
        if is_pure_kouling:
            enabled_now = get_enabled_drives(cfg)
            if "quark" not in enabled_now and "uc" not in enabled_now:
                raise HTTPException(403, "站点未开启夸克 / UC 网盘直链提取")
            effective_text, kr, k_drive = await _resolve_quark_share_text(
                share_text, request.app.state.quark, cfg
            )
            if k_drive in ("quark", "uc"):
                drive = k_drive
        _ensure_drive_enabled(cfg, drive)
        client_qk = _get_quark_like_client(request, drive)
        label = "UC" if drive == "uc" else "夸克"
        if not client_qk.cookie:
            raise HTTPException(400, f"站点未配置 {label} 网盘 Cookie，请联系管理员")
        qe = QuarkExtractor(client_qk, cfg)
        lr = await qe.list_share(effective_text)
        if not lr.get("success"):
            raise HTTPException(400, lr.get("error", "解析失败"))
        files, tree = lr["files"], lr.get("tree") or lr["files"]
        resp = {
            "success": True, "drive": drive,
            "total_files": len(files),
            "tree": _slim_quark(tree, with_children=True),
            "tree_full": _slim_quark(tree),
            "share_text": effective_text,
            "share_info": lr.get("share_info", {}),
        }
        if kr:
            resp["resolved_from_kouling"] = True
            resp["resolved_url"] = kr["url"]
        return resp

    client: BaiduClient = request.app.state.baidu
    parsed = client.parse_share_link(share_text)
    if not parsed["surl"]:
        raise HTTPException(400, f"未识别到分享链接（当前支持：{_enabled_drives_hint(cfg)}）")
    _ensure_drive_enabled(cfg, "baidu")

    lr = await loop.run_in_executor(
        None, client.list_share_files, parsed["surl"], parsed["pwd"]
    )
    if not lr.get("success"):
        raise HTTPException(400, lr.get("error", "解析失败"))

    files = lr["files"]
    tree = lr.get("tree") or files
    # 只传前端需要的字段
    def slim(it, with_children=False):
        d = {"name": it.get("name"), "fs_id": it.get("fs_id"),
             "size": it.get("size", 0), "isdir": it.get("isdir", 0)}
        if with_children and it.get("isdir"):
            d["file_count"] = it.get("file_count", len(it.get("files") or []))
        return d

    return {
        "success": True, "drive": "baidu",
        "total_files": len(files),
        "tree": [slim(t, with_children=True) for t in tree],
        # 前端可用的完整树（含子层）单独给，浏览模式展开用
        "tree_full": _slim_tree(tree),
        "share_text": share_text,
        "share_info": {
            "uk": lr.get("uk"), "share_id": lr.get("share_id"),
            "bdstoken": lr.get("bdstoken", ""), "share_url": lr.get("share_url", ""),
            "files": lr.get("files", []),
            "tree": lr.get("tree") or files,
        },
    }


@router.get("/history")
async def extract_history(request: Request, page: int = 1, page_size: int = 15):
    """当前用户的全部提取记录（分页）：保留期内可复用直链，超期可一键重新提取。"""
    user = auth.require_user(request)
    hours = db.cache_window_hours(request.app.state.cfg)
    page_size = max(1, min(int(page_size or 15), 50))
    page = max(1, int(page or 1))
    if user.get("otp"):
        return {
            "success": True, "hours": hours, "total": 0, "reusable_count": 0,
            "page": 1, "page_size": page_size, "total_pages": 1, "records": [],
        }

    now = int(time.time())
    since = now - hours * 3600
    cache_rows = db.list_transfer_cache(user["username"], hours, limit=200)
    hist_rows = db.list_user_ok_records(user["username"], limit=1000)

    combined = []
    active_urls = set()
    for r in cache_rows:
        share = (r.get("share_url") or "").strip()
        created = int(r.get("created_at") or 0)
        expires_in = max(0, (created + hours * 3600) - now)
        reusable = expires_in > 0
        if share and reusable:
            active_urls.add(share[:200])
        combined.append({
            "id": r["id"],
            "source": "cache",
            "reusable": reusable,
            "drive": r.get("drive") or _detect_drive(share),
            "share_url": share,
            "save_dir": r.get("save_dir", ""),
            "file_count": len(r.get("files") or []),
            "files": [{"name": f.get("name"), "size": f.get("size", 0)}
                      for f in (r.get("files") or [])][:50],
            "created_at": created,
            "expires_in": expires_in,
        })

    for r in hist_rows:
        share = (r.get("share_url") or "").strip()
        if not share:
            continue
        created = int(r.get("created_at") or 0)
        # 保留期内且已有活跃转存缓存的同链接记录不再重复展示（含复用动作写入的流水）
        if created >= since and share[:200] in active_urls:
            continue
        names = r.get("file_names") or []
        combined.append({
            "id": "rec:" + str(r["id"]),
            "source": "record",
            "reusable": False,
            "drive": _detect_drive(share),
            "share_url": share,
            "save_dir": "",
            "file_count": int(r.get("file_count") or len(names)),
            "files": [{"name": fn, "size": 0} for fn in names][:50],
            "created_at": created,
            "expires_in": 0,
        })

    combined.sort(key=lambda x: x.get("created_at", 0), reverse=True)
    total = len(combined)
    reusable_count = sum(1 for x in combined if x.get("reusable"))
    total_pages = max(1, (total + page_size - 1) // page_size)
    if page > total_pages:
        page = total_pages
    start = (page - 1) * page_size
    page_items = combined[start: start + page_size]

    return {
        "success": True,
        "hours": hours,
        "total": total,
        "reusable_count": reusable_count,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
        "records": page_items,
    }


@router.post("/reuse")
async def reuse_transfer(body: dict, request: Request):
    """复用保留期内的转存结果直接取直链（不重新转存、不计入提取次数）。"""
    user = auth.require_user(request)
    if user.get("otp"):
        raise HTTPException(403, "一次性验证码会话不支持复用历史记录")

    rid = (body.get("id") or "").strip()
    if not rid:
        raise HTTPException(400, "缺少记录 id")

    hours = db.cache_window_hours(request.app.state.cfg)
    rec = db.get_transfer_cache(rid, user["username"])
    if not rec:
        raise HTTPException(404, "记录不存在或不属于当前账号")
    if int(time.time()) - int(rec.get("created_at") or 0) > hours * 3600:
        raise HTTPException(410, f"该记录已超过 {hours} 小时，请重新提取")

    drive = rec.get("drive") or "baidu"
    _ensure_drive_enabled(request.app.state.cfg, drive)
    if drive == "c139":
        if not request.app.state.c139.is_logged_in:
            raise HTTPException(400, "站点未配置移动云盘 Cookie，请联系管理员")
        extractor = C139Extractor(request.app.state.c139, request.app.state.cfg)
    elif drive == "tianyi":
        if not request.app.state.tianyi.is_logged_in:
            raise HTTPException(400, "站点未配置天翼云盘 Cookie，请联系管理员")
        extractor = TianyiExtractor(request.app.state.tianyi, request.app.state.cfg)
    elif drive in ("quark", "uc"):
        client_qk = _get_quark_like_client(request, drive)
        label = "UC" if drive == "uc" else "夸克"
        if not client_qk.cookie:
            raise HTTPException(400, f"站点未配置 {label} 网盘 Cookie，请联系管理员")
        extractor = QuarkExtractor(client_qk, request.app.state.cfg)
    else:
        client: BaiduClient = request.app.state.baidu
        extractor = Extractor(client, request.app.state.cfg)

    try:
        result = await extractor.dlinks_from_cached(rec.get("files") or [])
    except Exception as e:
        raise HTTPException(500, f"复用失败：{str(e)[:200]}")

    if not result.get("success"):
        raise HTTPException(400, result.get("error", "复用失败，请重新提取"))

    names = [d.get("name") for d in result.get("dlinks", [])]
    db.add_record(user["username"], (rec.get("share_url") or "")[:200], "ok",
                  len(result.get("dlinks", [])), names, "")
    return {**result, "reused": True,
            "message": f"已复用 {hours} 小时内的转存结果，无需重新转存"}


@router.delete("/history")
async def delete_all_history(request: Request):
    user = auth.require_user(request)
    if user.get("otp"):
        return {"success": True, "cache": 0, "records": 0, "deleted": 0}
    res = db.delete_all_user_history(user["username"])
    return {"success": True, **res}


@router.delete("/history/{rid}")
async def delete_history(rid: str, request: Request):
    user = auth.require_user(request)
    if rid.startswith("rec:"):
        ok = db.delete_user_record(rid[4:], user["username"])
        if not ok:
            raise HTTPException(404, "记录不存在")
        return {"success": True}
    rec = db.get_transfer_cache(rid, user["username"])
    if not rec:
        raise HTTPException(404, "记录不存在")
    db.delete_transfer_cache(rid)
    return {"success": True}


def _slim_quark(tree: list, with_children: bool = False) -> list:
    out = []
    for it in tree:
        d = {"name": it.get("name"), "fs_id": it.get("fid"),
             "fid_token": it.get("fid_token", ""),
             "size": it.get("size", 0), "isdir": it.get("isdir", 0)}
        if it.get("isdir"):
            d["files"] = _slim_quark(it.get("files") or [])
            if with_children:
                d["file_count"] = it.get("file_count", len(d["files"]))
        out.append(d)
    return out


def _slim_tree(tree: list) -> list:
    out = []
    for it in tree:
        d = {"name": it.get("name"), "fs_id": it.get("fs_id"),
             "size": it.get("size", 0), "isdir": it.get("isdir", 0)}
        if it.get("isdir"):
            d["files"] = _slim_tree(it.get("files") or [])
            d["file_count"] = it.get("file_count", len(d["files"]))
        out.append(d)
    return out


@router.post("/run")
async def run_extract(body: dict, request: Request):
    """第二步：转存选中项并提取直链。"""
    user = auth.require_user(request)

    # 一次性验证码：只能提取一次（完成态持久化在 DB，按码记录）
    if user.get("otp"):
        if db.is_otp_extracted(user["otp_code"]):
            raise HTTPException(403, "此验证码的提取次数已用完")

    # 冷却（run 独立计时；otp 会话本身一次性，不设冷却）
    cd = int(request.app.state.cfg.get("extract_cooldown_seconds", 30))
    if cd > 0 and not user.get("otp"):
        last = _cooldowns.get("run:" + user["username"], 0)
        if time.time() - last < cd:
            wait = int(cd - (time.time() - last)) + 1
            raise HTTPException(429, f"操作太频繁，请 {wait} 秒后再试")

    share_text = (body.get("share_text") or "").strip()
    share_info = body.get("share_info") or {}
    selected = body.get("selected") or []
    if not share_text or not selected:
        raise HTTPException(400, "参数缺失：share_text / selected")

    drive = _detect_drive(share_text)
    cfg = request.app.state.cfg
    max_files = int(cfg.get("max_files_per_extract", 50))
    total = sum((it.get("file_count") or 1) if it.get("isdir") else 1 for it in selected)
    if total > max_files:
        raise HTTPException(400, f"单次最多提取 {max_files} 个文件（当前 {total}）")

    if drive == "c139":
        _ensure_drive_enabled(cfg, "c139")
        if not request.app.state.c139.is_logged_in:
            raise HTTPException(400, "站点未配置移动云盘 Cookie，请联系管理员")
        extractor = C139Extractor(request.app.state.c139, cfg)
    elif drive == "tianyi":
        _ensure_drive_enabled(cfg, "tianyi")
        if not request.app.state.tianyi.is_logged_in:
            raise HTTPException(400, "站点未配置天翼云盘 Cookie，请联系管理员")
        extractor = TianyiExtractor(request.app.state.tianyi, cfg)
    elif drive in ("quark", "uc"):
        if drive == "quark" and QuarkClient.detect_drive_from_text(share_text) is None and QuarkClient.is_kouling(share_text):
            enabled_now = get_enabled_drives(cfg)
            if "quark" not in enabled_now and "uc" not in enabled_now:
                raise HTTPException(403, "站点未开启夸克 / UC 网盘直链提取")
            share_text, _, k_drive = await _resolve_quark_share_text(
                share_text, request.app.state.quark, cfg
            )
            if k_drive in ("quark", "uc"):
                drive = k_drive
        _ensure_drive_enabled(cfg, drive)
        client_qk = _get_quark_like_client(request, drive)
        label = "UC" if drive == "uc" else "夸克"
        if not client_qk.cookie:
            raise HTTPException(400, f"站点未配置 {label} 网盘 Cookie，请联系管理员")
        extractor = QuarkExtractor(client_qk, cfg)
    else:
        _ensure_drive_enabled(cfg, "baidu")
        client: BaiduClient = request.app.state.baidu
        extractor = Extractor(client, cfg)

    # 预占一次性名额（原子：DB 条件更新，防并发重放；进程内存集合仅作进程内加速缓存）
    if user.get("otp"):
        if not hasattr(request.app.state, "otp_used"):
            request.app.state.otp_used = set()
        if user["otp_code"] in request.app.state.otp_used or \
                not db.occupy_otp(user["otp_code"]):
            raise HTTPException(403, "此验证码的提取次数已用完")
        request.app.state.otp_used.add(user["otp_code"])

    try:
        result = await extractor.extract(share_text, selected, share_info)
    except Exception as e:
        # 失败时退还一次性名额，让朋友可以重试
        if user.get("otp"):
            request.app.state.otp_used.discard(user["otp_code"])
            db.release_otp(user["otp_code"])
        db.add_record(user["username"], share_text[:200], "failed", 0, [], str(e)[:500])
        raise HTTPException(500, "提取异常，请稍后重试")

    ok = result.get("success")
    if ok and not user.get("otp"):
        _cooldowns["run:" + user["username"]] = time.time()
    names = [d["name"] for d in result.get("dlinks", [])]
    db.add_record(user["username"], share_text[:200],
                  "ok" if ok else "failed",
                  len(result.get("dlinks", [])) if ok else 0,
                  names if ok else [],
                  "" if ok else result.get("error", ""))

    # 成功提取后记录转存结果，供保留期内复用（免转存未写入站长网盘，不写复用缓存）
    if ok and not result.get("transfer_free"):
        try:
            path_by_fsid = {it.get("fs_id"): it.get("path")
                            for it in (result.get("files") or [])
                            if isinstance(it, dict) and it.get("fs_id")}
            cached_files = []
            for d in result.get("dlinks", []):
                fs_id = d.get("fs_id")
                cached_files.append({
                    "name": d.get("name"),
                    "fs_id": fs_id,
                    "path": d.get("path") or path_by_fsid.get(fs_id) or "",
                    "size": d.get("size", 0) or 0,
                })
            if cached_files and not user.get("otp"):
                db.add_transfer_cache(user["username"], drive, share_text,
                                      result.get("save_dir", ""), cached_files)
        except Exception:
            pass

    if ok and user.get("otp"):
        db.mark_otp_extracted(user["otp_code"])
        return {**result, "otp_done": True,
                "message": "提取成功。当前验证码已完成一次性任务，如需再次提取请申请新验证码。"}

    if not ok:
        # 提取失败也退还一次性名额（转存成功但没拿到链，属于失败）
        if user.get("otp"):
            request.app.state.otp_used.discard(user["otp_code"])
            db.release_otp(user["otp_code"])
        raise HTTPException(400, result.get("error", "提取失败"))
    return result

