"""天翼云盘（cloud.189.cn）核心客户端与提取编排。

协议要点：
- 主站 API：https://cloud.189.cn/api/<path>.action（携带 Cookie + Sign-Type: 1）
- 根目录 ID 为 "-11"（注意："0" 是「我的同步」特殊目录）
- Set-Cookie 轮换：服务端会定期轮换 COOKIE_LOGIN_USER / LOGIN_USER / JSESSIONID，
  必须合并回写并原子落盘，否则会话很快 InvalidSessionKey
- 分享提取：天翼必须先转存到临时目录（SHARE_SAVE）再调 open/file/getFileDownloadUrl
- 直链特性：签名 CDN URL，下载端禁止携带 Cookie（仅需 UA + Referer: https://cloud.189.cn/web/）；
  只还原 &amp; 转义，不重建 query；http://download.cloud.189.cn 升级为 https://
"""
from __future__ import annotations

import asyncio
import datetime
import json
import re
import threading
import time
import urllib.parse
import uuid

from curl_cffi import requests as cffi_requests


_API_BASE = "https://cloud.189.cn/api/"
_REFERER = "https://cloud.189.cn/web/"
_ORIGIN = "https://cloud.189.cn"
_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
_ROOT_FOLDER = "-11"
_ROTATE_KEYS = {"COOKIE_LOGIN_USER", "LOGIN_USER", "JSESSIONID"}

_TIANYI_HOST_RE = re.compile(r"^(?:[\w-]+\.)*189\.cn$", re.IGNORECASE)
_URL_RE = re.compile(r"https?://[^\s\"'<>，。；、）】]+", re.IGNORECASE)
_BARE_RE = re.compile(r"(?:[\w-]+\.)*cloud\.189\.cn/[^\s\"'<>，。；、）】]+", re.IGNORECASE)


class TianyiClient:
    """天翼云盘 API 客户端。"""

    def __init__(self, cookie: str = "", on_cookie_rotated=None):
        self.cookie = (cookie or "").strip()
        self._on_cookie_rotated = on_cookie_rotated
        self._lock = threading.Lock()
        self._last_rotated_at = 0.0
        self._nick = ""
        self._last_error = ""

    def update_cookie(self, cookie: str):
        with self._lock:
            self.cookie = (cookie or "").strip()
            self._last_error = ""

    @property
    def is_logged_in(self) -> bool:
        low = self.cookie.lower()
        return "cookie_login_user=" in low or "login_user=" in low

    def status_summary(self) -> dict:
        return {
            "configured": bool(self.cookie),
            "has_login_key": self.is_logged_in,
            "nick": self._nick,
            "last_rotated_at": int(self._last_rotated_at) if self._last_rotated_at else 0,
            "last_error": self._last_error,
        }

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
        return bool(_TIANYI_HOST_RE.match(host))

    @classmethod
    def parse_share_link(cls, text: str) -> dict:
        res = {"share_code": "", "passcode": ""}
        if not cls.detect_from_text(text):
            return res
        m = _URL_RE.search(text or "")
        raw = m.group(0).rstrip(".,;)]}") if m else ""
        if not raw:
            bm = _BARE_RE.search(text or "")
            if bm:
                raw = "https://" + bm.group(0).rstrip(".,;)]}")
        if not raw:
            return res
        second_http = raw.lower().find("http", 1)
        if second_http > 0:
            raw = raw[:second_http]

        cm = re.search(r"[?&]code=([A-Za-z0-9]+)", raw)
        if not cm:
            cm = re.search(r"/t/([A-Za-z0-9]+)", raw)
        if cm:
            res["share_code"] = cm.group(1)

        am = re.search(r"[?&]accessCode=([A-Za-z0-9]{1,16})", raw)
        if am:
            res["passcode"] = am.group(1)
        else:
            pwd_re = re.compile(r"(?<![/A-Za-z0-9])(?:提取码|访问码|密码)[：:\s]*([A-Za-z0-9]{1,16})")
            src = text or ""
            pm = pwd_re.search(src)
            if not pm and "%" in src:
                pm = pwd_re.search(urllib.parse.unquote(src))
            if pm:
                res["passcode"] = pm.group(1)
        return res

    # ---------- Set-Cookie 自动合并与落盘 ----------

    @staticmethod
    def _merge_cookie_str(base_cookie: str, updates: dict[str, str]) -> str:
        pairs: list[tuple[str, str]] = []
        idx: dict[str, int] = {}
        for seg in (base_cookie or "").split(";"):
            t = seg.strip()
            if not t or "=" not in t:
                continue
            k, v = t.split("=", 1)
            k, v = k.strip(), v.strip()
            kl = k.lower()
            if kl in idx:
                continue
            idx[kl] = len(pairs)
            pairs.append((k, v))
        for k, v in updates.items():
            kl = k.lower()
            if kl in idx:
                pairs[idx[kl]] = (k, v)
            else:
                idx[kl] = len(pairs)
                pairs.append((k, v))
        return "; ".join(f"{k}={v}" for k, v in pairs)

    def _accept_set_cookies(self, resp):
        """解析响应 Set-Cookie 中的天翼关键会话键并回调落盘。"""
        try:
            raw_headers = []
            if hasattr(resp.headers, "get_list"):
                raw_headers = resp.headers.get_list("set-cookie") or []
            else:
                sc = resp.headers.get("set-cookie")
                if sc:
                    raw_headers = [sc]
            updates: dict[str, str] = {}
            for hdr in raw_headers:
                parts = [p.strip() for p in hdr.split(";")]
                if not parts or "=" not in parts[0]:
                    continue
                name, value = parts[0].split("=", 1)
                name, value = name.strip(), value.strip()
                if name.upper() not in _ROTATE_KEYS or not value:
                    continue
                deleted = False
                domain = None
                for p in parts[1:]:
                    pl = p.lower()
                    if pl.startswith("max-age=0"):
                        deleted = True
                        break
                    if pl.startswith("domain="):
                        domain = p[7:].strip().lstrip(".").lower()
                if deleted:
                    continue
                if domain is not None and domain not in ("cloud.189.cn", "189.cn"):
                    continue
                updates[name] = value
            if not updates:
                return
            with self._lock:
                old_cookie = self.cookie
                merged = self._merge_cookie_str(old_cookie, updates)
                if merged == old_cookie:
                    return
                self.cookie = merged
                self._last_rotated_at = time.time()
            if callable(self._on_cookie_rotated):
                try:
                    self._on_cookie_rotated("tianyi", old_cookie, merged)
                except Exception:
                    pass
        except Exception:
            pass

    # ---------- 底层请求 ----------

    def _request_sync(self, path: str, query: str = "", form_body: str = "",
                      extra_cookies: dict | None = None, base_url: str = "") -> dict:
        no_cache = str(int(time.time() * 1000))
        base = base_url or _API_BASE
        url = f"{base}{path}.action?" + (f"{query}&" if query else "") + f"noCache={no_cache}"
        cookie_hdr = self.cookie
        if extra_cookies:
            cookie_hdr = self._merge_cookie_str(cookie_hdr, extra_cookies)
        headers = {
            "User-Agent": _UA,
            "Accept": "application/json;charset=UTF-8",
            "Sign-Type": "1",
            "Referer": _REFERER,
            "Origin": _ORIGIN,
            "Cookie": cookie_hdr,
        }
        try:
            with cffi_requests.Session(impersonate="chrome120", timeout=30) as sess:
                if form_body:
                    headers["Content-Type"] = "application/x-www-form-urlencoded"
                    resp = sess.post(url, data=form_body.encode("utf-8"), headers=headers,
                                     allow_redirects=False, timeout=30)
                else:
                    resp = sess.get(url, headers=headers, allow_redirects=False, timeout=30)
                self._accept_set_cookies(resp)
            status = int(resp.status_code)
            if status == 401 or 300 <= status < 400:
                self._last_error = "会话已过期（重定向/401）"
                return {"_ok": False, "code": "InvalidSessionKey", "message": "天翼会话已过期（重定向/401），请更新 Cookie"}
            try:
                obj = resp.json()
            except Exception:
                return {"_ok": False, "code": "InvalidSessionKey", "message": "天翼响应不是 JSON（可能 Cookie 已过期）"}
            code = obj.get("res_code")
            if code is None:
                code = obj.get("errorCode")
            if code is None:
                code = obj.get("code")
            code_str = "" if code is None else str(code)
            if status >= 400 and code_str == "":
                msg = str(obj.get("res_message") or obj.get("errorMsg") or obj.get("message") or obj.get("error") or f"HTTP {status}").strip()
                self._last_error = msg
                return {"_ok": False, "code": str(status), "message": msg}
            ok = code_str in ("", "0", "Success", "success")
            if obj.get("success") is False:
                ok = False
            if not ok:
                raw_msg = str(obj.get("res_message") or obj.get("errorMsg") or obj.get("message") or "").strip()
                if not raw_msg or raw_msg.lower() in ("成功", "ok", "success"):
                    msg = "接口返回失败（success=false）" if obj.get("success") is False else f"错误码 {code_str or 'unknown'}"
                else:
                    msg = raw_msg
                if "check ip error" in msg.lower():
                    msg = "天翼登录 IP 与当前服务器出口 IP 不一致（check ip error），请在同网络出口重新获取 Cookie"
                self._last_error = msg
                return {"_ok": False, "code": code_str, "message": msg}
            self._last_error = ""
            return {"_ok": True, "data": obj}
        except Exception as e:
            self._last_error = str(e)
            return {"_ok": False, "code": "-1", "message": f"天翼请求失败: {e}"}

    async def _request(self, path: str, query: str = "", form_body: str = "",
                       extra_cookies: dict | None = None, base_url: str = "") -> dict:
        return await asyncio.get_running_loop().run_in_executor(
            None, self._request_sync, path, query, form_body, extra_cookies, base_url
        )

    # ---------- 业务接口 ----------

    async def validate(self) -> tuple[bool, str]:
        if not self.is_logged_in:
            return False, "Cookie 中缺少 COOKIE_LOGIN_USER 或 LOGIN_USER"
        r = await self._request("open/user/getUserInfoForPortal")
        if r["_ok"]:
            d = r["data"]
            self._nick = str(d.get("nickName") or (d.get("userExtResp") or {}).get("nickName") or d.get("loginName") or "")
            return True, self._nick or "已登录"
        return False, r["message"]

    @staticmethod
    def _map_entries(ao: dict) -> list[dict]:
        items = []
        for o in (ao.get("folderList") or []):
            items.append({
                "fid": str(o.get("id") or o.get("fileId") or ""),
                "name": str(o.get("name") or o.get("fileName") or ""),
                "size": 0,
                "isdir": 1,
                "last_op_time": str(o.get("lastOpTime") or ""),
            })
        for o in (ao.get("fileList") or []):
            items.append({
                "fid": str(o.get("id") or o.get("fileId") or ""),
                "name": str(o.get("name") or o.get("fileName") or ""),
                "size": int(o.get("size") or 0),
                "isdir": 0,
                "last_op_time": str(o.get("lastOpTime") or ""),
            })
        return [it for it in items if it["fid"]]

    async def resolve_share_info(self, share_code: str, passcode: str = "") -> dict:
        r = await self._request(
            "open/share/getShareInfoByCodeV2",
            f"shareCode={urllib.parse.quote(share_code, safe='')}",
        )
        if not r["_ok"]:
            return r
        info = r["data"]
        share_id = str(info.get("shareId") or "")
        share_mode = str(info.get("shareMode") or "1")
        need_code = bool(info.get("needAccessCode")) or int(info.get("shareType") or 0) == 3
        # 注意：天翼部分公开/免密分享（如 shareMode=3）的 getShareInfoByCodeV2 也会返回 needAccessCode=1，
        # 但同时已返回 shareId，直接 listShareDir 即可成功；此时调 checkAccessCode("") 会返回 res_code=0, success=false。
        # 仅当用户提供了提取码，或响应未返回 shareId 时，才调用 checkAccessCode。
        if passcode or not share_id:
            if not passcode and need_code:
                return {"_ok": False, "message": "该天翼分享需要提取码，请在链接后附上提取码（如：提取码 xxxx）"}
            chk = await self._request(
                "open/share/checkAccessCode",
                f"shareCode={urllib.parse.quote(share_code, safe='')}&accessCode={urllib.parse.quote(passcode or '', safe='')}",
            )
            if not chk["_ok"]:
                if chk.get("message", "").startswith("接口返回失败"):
                    return {"_ok": False, "code": chk.get("code", ""), "message": "访问码错误或分享已失效"}
                return chk
            cd = chk["data"]
            if isinstance(cd, dict):
                share_id = str(cd.get("shareId") or share_id)
            elif cd:
                share_id = str(cd)
        if not share_id:
            return {"_ok": False, "message": "未返回 shareId（可能缺少或错误访问码）"}
        return {
            "_ok": True,
            "share_id": share_id,
            "file_id": str(info.get("fileId") or ""),
            "is_folder": bool(info.get("isFolder")),
            "share_mode": share_mode,
            "access_code": passcode or "",
            "need_code": need_code,
        }

    async def list_share_dir(self, share_info: dict, file_id: str, is_folder: bool) -> dict:
        share_id = share_info["share_id"]
        access_code = share_info.get("access_code", "")
        extra_ck = {f"share_{share_id}": access_code} if access_code else None
        out = []
        seen = set()
        for page in range(1, 201):
            q = (
                f"fileId={urllib.parse.quote(file_id, safe='')}"
                + (f"&shareDirFileId={urllib.parse.quote(file_id, safe='')}" if is_folder else "")
                + f"&isFolder={'true' if is_folder else 'false'}"
                + f"&shareId={urllib.parse.quote(share_id, safe='')}"
                + f"&shareMode={urllib.parse.quote(share_info.get('share_mode', '1'), safe='')}"
                + f"&accessCode={urllib.parse.quote(access_code, safe='')}"
                + f"&pageNum={page}&pageSize=60&iconOption=5&orderBy=lastOpTime&descending=true"
            )
            r = await self._request("open/share/listShareDir", q, extra_cookies=extra_ck)
            if not r["_ok"]:
                return r
            ao = r["data"].get("fileListAO") or r["data"]
            entries = self._map_entries(ao)
            added = 0
            for e in entries:
                if e["fid"] not in seen:
                    seen.add(e["fid"])
                    out.append(e)
                    added += 1
            count = int(ao.get("count") or 0)
            if added == 0 or (count > 0 and len(out) >= count):
                break
        return {"_ok": True, "items": out}

    async def list_own_dir(self, folder_id: str = _ROOT_FOLDER) -> dict:
        fid = _ROOT_FOLDER if not folder_id or folder_id in ("0", "/") else folder_id
        out = []
        seen = set()
        for page in range(1, 201):
            q = (
                f"folderId={urllib.parse.quote(fid, safe='')}"
                f"&pageNum={page}&pageSize=60&iconOption=5"
                "&orderBy=lastOpTime&descending=true&mediaType=0"
            )
            r = await self._request("open/file/listFiles", q)
            if not r["_ok"]:
                return r
            ao = r["data"].get("fileListAO") or r["data"]
            entries = self._map_entries(ao)
            added = 0
            for e in entries:
                if e["fid"] not in seen:
                    seen.add(e["fid"])
                    out.append(e)
                    added += 1
            count = int(ao.get("count") or 0)
            if added == 0 or (count > 0 and len(out) >= count) or len(out) >= 10000:
                break
        return {"_ok": True, "items": out}

    async def ensure_folder_path(self, path: str) -> str:
        parts = [p for p in (path or "/来自Bot").strip("/").split("/") if p]
        parent = _ROOT_FOLDER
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
            mk = await self._request(
                "open/file/createFolder",
                form_body=(
                    f"parentFolderId={urllib.parse.quote(parent, safe='')}"
                    f"&folderName={urllib.parse.quote(name, safe='')}"
                ),
            )
            if not mk.get("_ok"):
                raise RuntimeError(f"创建天翼目录失败: {mk.get('message')}")
            d = mk["data"]
            cid = str(d.get("id") or (d.get("data") or {}).get("id") or "")
            if not cid:
                raise RuntimeError(f"创建天翼目录未返回 ID: {name}")
            parent = cid
        return parent

    async def _wait_batch(self, task_id: str, task_type: str, expected: int = 0) -> tuple[bool, str]:
        if not task_id:
            return False, "未返回 taskId"
        for _ in range(60):
            r = await self._request(
                "open/batch/checkBatchTask",
                form_body=f"taskId={urllib.parse.quote(task_id, safe='')}&type={task_type}",
            )
            if not r["_ok"]:
                return False, r["message"]
            d = r["data"]
            status = int(d.get("taskStatus") or 0)
            if status == 4:
                failed = int(d.get("failedCount") or 0)
                if failed > 0:
                    return False, f"批量任务部分失败（failedCount={failed}）"
                succ = int(d.get("successedCount") or 0)
                if expected > 0 and 0 < succ < expected:
                    return False, f"批量任务未全部成功（{succ}/{expected}）"
                return True, ""
            if status == 2:
                return False, "目标目录存在同名文件"
            if status in (-1, 5):
                return False, f"批量任务失败（status={status}）"
            await asyncio.sleep(0.8)
        return False, "批量任务超时"

    async def get_own_dlinks(self, entries: list[dict]) -> tuple[list | None, str]:
        if not self.is_logged_in:
            return None, "天翼云盘 Cookie 无效或未配置"
        out = []
        for f in entries:
            fid = str(f.get("fid") or f.get("fs_id") or "")
            if not fid:
                continue
            q = f"fileId={urllib.parse.quote(fid, safe='')}&dt=1"
            r = await self._request("open/file/getFileDownloadUrl", q)
            if not r["_ok"]:
                err_code = str(r.get("code") or "").lower()
                err_msg = str(r.get("message") or "").lower()
                # 非会员账号调用 open/file/getFileDownloadUrl 下载 >4GB 文件会返回 FileTooLarge，
                # 回退到 /v2/getFileDownloadUrl.action 可绕过该限制获取签名直链。
                if err_code == "filetoolarge" or "file too large" in err_msg:
                    r = await self._request("v2/getFileDownloadUrl", q, base_url="https://cloud.189.cn/")
            if not r["_ok"]:
                return None, r["message"]
            url = str(r["data"].get("fileDownloadUrl") or "").replace("&amp;", "&")
            if url.lower().startswith("http://download.cloud.189.cn"):
                url = "https://" + url[len("http://"):]
            if not url:
                return None, "天翼未返回直链"
            out.append({
                "name": f.get("name") or fid,
                "dlink": url,
                "fs_id": fid,
                "drive": "tianyi",
                "cookie": "",
                "ua": _UA,
                "referer": _REFERER,
                "transfer_free": False,
                "size": int(f.get("size") or 0),
            })
        return out, ""

    async def cleanup_old_files(self, save_dir: str, retention_hours: int) -> int:
        if not self.is_logged_in or retention_hours <= 0:
            return 0
        try:
            parts = [p for p in (save_dir or "/来自Bot").strip("/").split("/") if p]
            parent = _ROOT_FOLDER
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

        async def _walk(folder_id: str, depth: int = 0):
            if depth > 5:
                return
            lr = await self.list_own_dir(folder_id)
            if not lr.get("_ok"):
                return
            for it in lr["items"]:
                if it["isdir"]:
                    await _walk(it["fid"], depth + 1)
                else:
                    raw = it.get("last_op_time") or ""
                    if not raw:
                        continue
                    try:
                        # 形如 "2026-12-30 12:34:56"（北京时间）
                        dt = datetime.datetime.strptime(raw[:19], "%Y-%m-%d %H:%M:%S")
                        ts = dt.replace(tzinfo=datetime.timezone(datetime.timedelta(hours=8))).timestamp()
                    except Exception:
                        continue
                    if ts < cutoff:
                        stale.append(it)

        await _walk(parent)
        if not stale:
            return 0
        deleted = 0
        for i in range(0, len(stale), 50):
            batch = stale[i:i + 50]
            infos = [{"fileId": it["fid"], "fileName": it["name"], "isFolder": 0} for it in batch]
            r = await self._request(
                "open/batch/createBatchTask",
                form_body="type=DELETE&taskInfos=" + urllib.parse.quote(json.dumps(infos, ensure_ascii=False), safe=""),
            )
            if r["_ok"]:
                ok, _ = await self._wait_batch(str(r["data"].get("taskId") or ""), "DELETE", 0)
                if ok:
                    deleted += len(batch)
        return deleted


class TianyiExtractor:
    def __init__(self, client: TianyiClient, cfg: dict):
        self.client = client
        self.cfg = cfg

    async def list_share(self, share_text: str) -> dict:
        parsed = self.client.parse_share_link(share_text)
        code = parsed["share_code"]
        if not code:
            return {"success": False, "error": "未识别到天翼云盘分享链接（需形如 cloud.189.cn/t/xxxx 或 ?code=xxxx）"}
        if not self.client.is_logged_in:
            return {"success": False, "error": "站点未配置天翼云盘 Cookie，请联系管理员"}

        si = await self.client.resolve_share_info(code, parsed["passcode"])
        if not si.get("_ok"):
            return {"success": False, "error": f"天翼分享验证失败: {si.get('message')}"}

        files, tree = [], []
        max_depth = 5

        async def _collect(fid: str, is_folder: bool, depth: int = 0, into=None):
            if depth >= max_depth:
                return
            r = await self.client.list_share_dir(si, fid, is_folder)
            if not r.get("_ok"):
                raise RuntimeError(r.get("message") or "列出分享失败")
            for it in r["items"]:
                if it["isdir"]:
                    sub_flat = []
                    await _collect(it["fid"], True, depth + 1, into=sub_flat)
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
            await _collect(si["file_id"], si["is_folder"])
        except Exception as e:
            hint = "（该分享可能需要提取码，请在链接后附上提取码重试）" if (not parsed["passcode"] and si.get("need_code")) else ""
            return {"success": False, "error": f"天翼分享目录解析失败: {e}{hint}"}

        if not files:
            return {"success": False, "error": "分享中没有可提取的文件"}

        return {
            "success": True,
            "drive": "tianyi",
            "files": files,
            "tree": tree,
            "share_info": {
                "share_code": code,
                "share_id": si["share_id"],
                "passcode": parsed["passcode"],
                "share_url": share_text[:300],
            },
        }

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
        return {"success": True, "drive": "tianyi", "dlinks": dlinks, "reused": True}

    async def extract(self, share_text: str, selected_items: list, share_info: dict) -> dict:
        parsed = self.client.parse_share_link(share_text)
        share_code = parsed["share_code"] or share_info.get("share_code", "")
        passcode = parsed["passcode"] or share_info.get("passcode", "")
        if not share_code:
            return {"success": False, "error": "分享信息失效，请重新解析", "dlinks": []}
        if not selected_items:
            return {"success": False, "error": "没有选中任何文件", "dlinks": []}

        # 1. 确保目标目录存在并建本次子目录，避免旧文件干扰匹配
        save_dir = self.cfg.get("tianyi_save_dir", "/来自Bot")
        try:
            root_id = await self.client.ensure_folder_path(save_dir)
            sub_name = "t_" + uuid.uuid4().hex[:10]
            mk = await self.client._request(
                "open/file/createFolder",
                form_body=(
                    f"parentFolderId={urllib.parse.quote(root_id, safe='')}"
                    f"&folderName={urllib.parse.quote(sub_name, safe='')}"
                ),
            )
            if not mk.get("_ok"):
                return {"success": False, "error": f"创建天翼子目录失败: {mk.get('message')}", "dlinks": []}
            temp_id = str(mk["data"].get("id") or (mk["data"].get("data") or {}).get("id") or "")
            if not temp_id:
                return {"success": False, "error": "创建天翼子目录未返回 ID", "dlinks": []}
        except Exception as e:
            return {"success": False, "error": str(e), "dlinks": []}

        # 2. 验证 shareId 并提交 SHARE_SAVE 批量任务
        si = await self.client.resolve_share_info(share_code, passcode)
        if not si.get("_ok"):
            return {"success": False, "error": f"天翼分享验证失败: {si.get('message')}", "dlinks": []}
        share_id = si["share_id"]
        extra_ck = {f"share_{share_id}": passcode} if passcode else None

        infos = [
            {
                "fileId": str(it.get("fs_id") or it.get("fid")),
                "fileName": str(it.get("name") or ""),
                "isFolder": 1 if it.get("isdir") else 0,
            }
            for it in selected_items if (it.get("fs_id") or it.get("fid"))
        ]
        tr = await self.client._request(
            "open/batch/createBatchTask",
            form_body=(
                "type=SHARE_SAVE&taskInfos="
                + urllib.parse.quote(json.dumps(infos, ensure_ascii=False), safe="")
                + f"&targetFolderId={urllib.parse.quote(temp_id, safe='')}"
                + f"&shareId={urllib.parse.quote(share_id, safe='')}&copyType=1"
            ),
            extra_cookies=extra_ck,
        )
        if not tr.get("_ok"):
            return {"success": False, "error": f"天翼转存提交失败: {tr.get('message')}", "dlinks": []}
        ok, err = await self.client._wait_batch(str(tr["data"].get("taskId") or ""), "SHARE_SAVE", len(infos))
        if not ok:
            return {"success": False, "error": f"天翼转存失败: {err}", "dlinks": []}

        # 3. 递归收集本次临时子目录内所有文件（兼容选了文件夹的情况）
        async def _collect_all(fid: str, depth: int = 0) -> list[dict]:
            if depth > 5:
                return []
            lr = await self.client.list_own_dir(fid)
            if not lr.get("_ok"):
                return []
            out = []
            for it in lr["items"]:
                if it["isdir"]:
                    out.extend(await _collect_all(it["fid"], depth + 1))
                else:
                    out.append(it)
            return out

        saved_files = []
        for _ in range(8):
            saved_files = await _collect_all(temp_id)
            if saved_files:
                break
            await asyncio.sleep(0.8)
        if not saved_files:
            return {"success": False, "error": "天翼转存副本未就绪，请稍后重试", "dlinks": []}

        # 4. 逐文件取签名直链（下载不带 Cookie）
        dlinks, err = await self.client.get_own_dlinks(saved_files)
        if not dlinks:
            return {"success": False, "error": f"获取天翼直链失败: {err}", "dlinks": []}

        return {
            "success": True,
            "drive": "tianyi",
            "dlinks": dlinks,
            "files": [d["name"] for d in dlinks],
            "transfer_free": False,
            "save_dir": save_dir,
        }
