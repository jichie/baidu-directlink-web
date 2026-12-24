"""夸克网盘核心客户端 —— 逻辑移植自 astrbot_plugin_quark_curl（QuarkClient）。

与百度链路的关键差异：
- 凭证是夸克 Cookie（BDUSS 式长效），无需 OpenList/access_token
- 转存 = save_file + query_task；直链 = file/download 接口（PC 通道 + "暗号"加速令牌）
- 直链必须配套 Cookie + UA（PC 客户端 UA）才能满速，推送下载器时需一并下发
"""
from __future__ import annotations

import asyncio
import random
import re
import time

from curl_cffi import requests as cffi_requests


class QuarkClient:
    """夸克网盘 API 封装（参考 quark-auto-save / astrbot_plugin_quark_curl）。"""

    BASE_URL = "https://drive-pc.quark.cn"
    BASE_URL_APP = "https://drive-m.quark.cn"
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) quark-cloud-drive/3.20.0 Chrome/112.0.5615.165 "
        "Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch"
    )
    MOBILE_UA = (
        "Mozilla/5.0 (Linux; U; Android 13; zh-CN; M2011K2C Build/TKQ1.220829.002) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/100.0.4896.58 "
        "Quark/7.4.5.680 Mobile Safari/537.36"
    )
    MOBILE_PARAMS = {
        "device_model": "M2011K2C",
        "entry": "default_clouddrive",
        "_t_group": "0%3A_s_vp%3A1",
        "dmn": "Mi%2B11",
        "fr": "android",
        "pf": "3300",
        "bi": "35937",
        "ve": "7.4.5.680",
        "ss": "411x875",
        "mi": "M2011K2C",
        "nt": "5",
        "nw": "0",
        "kt": "4",
        "pr": "ucpro",
        "sv": "release",
        "dt": "phone",
        "data_from": "ucapi",
        "app": "clouddrive",
        "kkkk": "1",
    }

    def __init__(self, cookie: str):
        self.cookie = cookie.strip()
        self.mparam = self._match_mparam(self.cookie)
        self._sessions: dict = {}
        self._social_token = ""
        self._social_token_expired = 0.0

    def update_cookie(self, cookie: str):
        self.cookie = (cookie or "").strip()
        self.mparam = self._match_mparam(self.cookie)
        self.close()

    # ---------- 会话 ----------

    @staticmethod
    def _match_mparam(cookie: str) -> dict:
        mparam = {}
        kps = re.search(r"(?<!\w)kps=([a-zA-Z0-9%+/=]+)[;&]?", cookie)
        sign = re.search(r"(?<!\w)sign=([a-zA-Z0-9%+/=]+)[;&]?", cookie)
        vcode = re.search(r"(?<!\w)vcode=([a-zA-Z0-9%+/=]+)[;&]?", cookie)
        if kps and sign and vcode:
            mparam = {
                "kps": kps.group(1).replace("%25", "%"),
                "sign": sign.group(1).replace("%25", "%"),
                "vcode": vcode.group(1).replace("%25", "%"),
            }
        return mparam

    @staticmethod
    def _parse_cookie_string(cookie_str: str) -> dict:
        cookies = {}
        if not cookie_str:
            return cookies
        for item in cookie_str.split(";"):
            item = item.strip()
            if "=" in item:
                k, v = item.split("=", 1)
                cookies[k.strip()] = v.strip()
        return cookies

    def _get_sync_session(self, with_cookie: bool = True):
        key = "auth" if with_cookie else "bare"
        if self._sessions.get(key) is None:
            s = cffi_requests.Session(impersonate="chrome120", timeout=25)
            if with_cookie:
                for k, v in self._parse_cookie_string(self.cookie).items():
                    if v:
                        s.cookies.set(k, v)
            self._sessions[key] = s
        return self._sessions[key]

    @staticmethod
    def _jar_cookie_string(sess) -> str:
        try:
            return "; ".join(f"{k}={v}" for k, v in dict(sess.cookies).items())
        except Exception:
            return ""

    def close(self):
        for s in self._sessions.values():
            try:
                s.close()
            except Exception:
                pass
        self._sessions = {}

    def _request_sync(self, method, url, params, body, with_cookie=True) -> dict:
        h = {
            "referer": "https://pan.quark.cn/",
            "user-agent": self.USER_AGENT,
        }
        if method == "POST":
            h["content-type"] = "application/json"
            h["origin"] = "https://pan.quark.cn"
        sess = self._get_sync_session(with_cookie)
        try:
            if method == "POST":
                r = sess.post(url, params=params, json=body, headers=h, timeout=25)
            else:
                r = sess.get(url, params=params, headers=h, timeout=25)
            return r.json()
        except Exception as e:
            return {"status": 500, "code": -1, "message": f"网络请求失败: {e}"}

    async def _request(self, method, url, *, params=None, body=None, with_cookie=True) -> dict:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self._request_sync, method, url, params, body, with_cookie
        )

    # ---------- 分享解析 ----------

    _KOULING_MARKER_RE = re.compile(r"/~[A-Za-z0-9]+~:/?")
    _KOULING_MAX_LEN = 200
    _KOULING_WRAPPERS = [("「", "」"), ("『", "』"), ("【", "】"), ("“", "”"), ('"', '"'), ("《", "》")]
    _PWD_ID_RE = re.compile(r"^[A-Za-z0-9]{4,64}$")

    @classmethod
    def _clean_kouling(cls, text: str) -> str:
        t = (text or "").strip()
        for op, cl in cls._KOULING_WRAPPERS:
            if len(t) >= 2 and t[0] == op and t[-1] == cl:
                inner = t[1:-1]
                if op not in inner and cl not in inner:
                    t = inner.strip()
                break
        return t

    @classmethod
    def is_kouling(cls, text: str) -> bool:
        """判断文本是否为不含 URL 的夸克 APP 分享口令（如 /~31563chbu6~:/）。"""
        t = cls._clean_kouling(text)
        if not t or len(t) > cls._KOULING_MAX_LEN:
            return False
        low = t.lower()
        if "http://" in low or "https://" in low or "pan.quark.cn" in low or "pan.baidu.com" in low:
            return False
        if cls._KOULING_MARKER_RE.search(t):
            return True
        return "夸克" in t and any(k in t for k in ("分享", "获取", "口令", "打开"))

    def _resolve_kouling_sync(self, text: str, api_url: str, api_key: str) -> dict:
        """同步调用口令解析服务（仅 step=parse 换取 pwdId，绝不发送夸克 Cookie）。"""
        cleaned = self._clean_kouling(text)
        if not cleaned or len(cleaned) > self._KOULING_MAX_LEN:
            return {"success": False, "error": "口令为空或过长"}
        headers = {
            "X-API-Key": api_key,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        payload = {
            "clipboard": cleaned,
            "platform": "auto",
            "step": "parse",
        }
        try:
            with cffi_requests.Session(impersonate="chrome120", timeout=15) as sess:
                resp = sess.post(api_url, json=payload, headers=headers, timeout=15)
                status = resp.status_code
                try:
                    body = resp.json()
                except Exception:
                    body = {}
        except Exception as e:
            return {"success": False, "error": f"口令解析服务连接失败: {e}"}

        if not isinstance(body, dict) or not body.get("success"):
            server_msg = str((body or {}).get("msg") or "").strip() if isinstance(body, dict) else ""
            if server_msg:
                return {"success": False, "error": f"口令解析失败: {server_msg}"}
            if status in (401, 403):
                return {"success": False, "error": "口令解析服务鉴权失败（API Key 可能已轮换）"}
            if status == 404:
                return {"success": False, "error": "口令解析服务暂不可用"}
            if status == 413:
                return {"success": False, "error": "口令文本过长"}
            if status == 429:
                return {"success": False, "error": "口令解析服务繁忙，请稍后再试"}
            if 200 <= status < 300:
                return {"success": False, "error": "无法识别该夸克口令，请改用完整分享链接"}
            return {"success": False, "error": f"口令解析失败（HTTP {status}）"}

        data = body.get("data")
        if not isinstance(data, dict):
            return {"success": False, "error": "口令解析失败：响应缺少 data"}
        platform = str(data.get("platform") or "").strip().lower()
        if platform == "uc":
            return {"success": False, "error": "检测到 UC 网盘口令，当前仅支持百度/夸克网盘"}
        pwd_id = str(data.get("pwdId") or "").strip()
        if not pwd_id or not self._PWD_ID_RE.match(pwd_id):
            return {"success": False, "error": "口令解析失败：未获取到有效的分享 ID"}
        return {
            "success": True,
            "pwd_id": pwd_id,
            "url": f"https://pan.quark.cn/s/{pwd_id}",
            "title": str(data.get("title") or "").strip(),
        }

    async def resolve_kouling(self, text: str, cfg: dict | None = None) -> dict:
        """将夸克 APP 分享口令还原为标准 pan.quark.cn/s/<pwd_id> 链接。"""
        c = cfg or {}
        if not c.get("quark_kouling_enabled", True):
            return {
                "success": False,
                "error": "站点未启用夸克口令解析，请在夸克 APP 打开后复制完整 pan.quark.cn/s/... 链接",
            }
        api_url = str(c.get("quark_kouling_api_url") or "").strip()
        api_key = str(c.get("quark_kouling_api_key") or "").strip()
        if not api_url or not api_key:
            return {
                "success": False,
                "error": "站点未配置口令解析服务（quark_kouling_api_url / quark_kouling_api_key）",
            }
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self._resolve_kouling_sync, text, api_url, api_key
        )

    @staticmethod
    def parse_share_link(text: str) -> dict:
        """从消息中解析夸克分享 pwd_id 与提取码。"""
        r = {"pwd_id": "", "passcode": ""}
        m = re.search(r"https?://pan\.quark\.cn/s/(\w+)", text)
        if m:
            r["pwd_id"] = m.group(1)
        for p in [
            r"[?&]pwd=(\w+)",
            r"(?:提取码|密码|访问码)[：:\s]*([0-9a-zA-Z]{4})",
        ]:
            m = re.search(p, text, re.IGNORECASE)
            if m:
                r["passcode"] = m.group(1)
                break
        return r

    # ---------- 分享 API ----------

    async def get_stoken(self, pwd_id: str, passcode: str = "") -> dict:
        url = f"{self.BASE_URL}/1/clouddrive/share/sharepage/token"
        return await self._request(
            "POST", url,
            params={"pr": "ucpro", "fr": "pc"},
            body={"pwd_id": pwd_id, "passcode": passcode},
        )

    async def get_detail(self, pwd_id: str, stoken: str, pdir_fid: str = "0") -> dict:
        items, page = [], 1
        while True:
            url = f"{self.BASE_URL}/1/clouddrive/share/sharepage/detail"
            params = {
                "pr": "ucpro", "fr": "pc", "pwd_id": pwd_id, "stoken": stoken,
                "pdir_fid": str(pdir_fid), "force": "0", "_page": str(page),
                "_size": "50", "_fetch_banner": "0", "_fetch_share": "0",
                "_fetch_total": "1", "_sort": "file_type:asc,updated_at:desc",
                "ver": "2", "fetch_share_full_path": "0",
            }
            r = await self._request("GET", url, params=params)
            if r.get("code") != 0:
                return r
            lst = (r.get("data") or {}).get("list") or []
            if not lst:
                break
            items += lst
            total = int((r.get("metadata") or {}).get("_total") or 0)
            if total and len(items) >= total:
                break
            page += 1
            if page > 40:
                break
        return {"code": 0, "status": 200, "data": {"list": items}}

    # ---------- 网盘操作 ----------

    async def get_fids(self, paths: list) -> list:
        out = []
        while paths:
            batch, paths = paths[:50], paths[50:]
            url = f"{self.BASE_URL}/1/clouddrive/file/info/path_list"
            r = await self._request(
                "POST", url, params={"pr": "ucpro", "fr": "pc"},
                body={"file_path": batch, "namespace": "0"},
            )
            if r.get("code") == 0:
                out += r.get("data") or []
            else:
                break
        return out

    async def mkdir(self, dir_path: str) -> dict:
        url = f"{self.BASE_URL}/1/clouddrive/file"
        return await self._request(
            "POST", url, params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
            body={"pdir_fid": "0", "file_name": "", "dir_path": dir_path,
                  "dir_init_lock": False},
        )

    async def save_file(self, fid_list, fid_token_list, to_pdir_fid,
                        pwd_id: str, stoken: str) -> dict:
        url = f"{self.BASE_URL}/1/clouddrive/share/sharepage/save"
        params = {
            "pr": "ucpro", "fr": "pc", "uc_param_str": "", "app": "clouddrive",
            "__dt": str(int(random.uniform(1, 5) * 60 * 1000)),
            "__t": str(time.time()),
        }
        body = {
            "fid_list": fid_list, "fid_token_list": fid_token_list,
            "to_pdir_fid": to_pdir_fid, "pwd_id": pwd_id, "stoken": stoken,
            "pdir_fid": "0", "scene": "link",
        }
        return await self._request("POST", url, params=params, body=body)

    async def query_task(self, task_id: str, max_retry: int = 60) -> dict:
        for retry in range(max_retry):
            url = f"{self.BASE_URL}/1/clouddrive/task"
            params = {
                "pr": "ucpro", "fr": "pc", "uc_param_str": "", "task_id": task_id,
                "retry_index": str(retry),
                "__dt": str(int(random.uniform(1, 5) * 60 * 1000)),
                "__t": str(time.time()),
            }
            r = await self._request("GET", url, params=params)
            if r.get("status") != 200:
                return r
            if (r.get("data") or {}).get("status") == 2:
                return r
            await asyncio.sleep(0.5)
        return {"status": 408, "code": -1, "message": "任务执行超时"}

    async def ls_dir(self, pdir_fid: str) -> dict:
        items, page = [], 1
        while True:
            url = f"{self.BASE_URL}/1/clouddrive/file/sort"
            params = {
                "pr": "ucpro", "fr": "pc", "uc_param_str": "",
                "pdir_fid": str(pdir_fid), "_page": str(page), "_size": "50",
                "_fetch_total": "1", "_fetch_sub_dirs": "0",
                "_sort": "file_type:asc,updated_at:desc",
                "_fetch_full_path": "0", "fetch_all_file": "1",
                "fetch_risk_file_name": "1",
            }
            r = await self._request("GET", url, params=params)
            if r.get("code") != 0:
                return r
            lst = (r.get("data") or {}).get("list") or []
            if not lst:
                break
            items += lst
            total = int((r.get("metadata") or {}).get("_total") or 0)
            if total and len(items) >= total:
                break
            page += 1
            if page > 40:
                break
        return {"code": 0, "status": 200, "data": {"list": items}}

    # ---------- "暗号"加速令牌 ----------

    async def get_social_token(self) -> str:
        """获取加速令牌（缓存 1 小时，失败返回空串不阻塞）。"""
        now_ms = time.time() * 1000
        if self._social_token and self._social_token_expired > now_ms + 60000:
            return self._social_token
        ts = int(time.time())
        url = (
            "https://drive-social-api.quark.cn/1/clouddrive/chat/conv/file/acquire_dl_token"
            "?pr=ucpro&fr=pc&sys=win32&ve=3.20.0&fr=win&la=zh-CN"
            "&ch=pckk%40product_guanwan"
        )
        r = await self._request(
            "POST", url,
            body={"conversation_id": "300000" + str(ts),
                  "conversation_type": 3, "msg_id": str(ts) + "000"},
        )
        data = r.get("data") or {}
        token = data.get("token", "")
        if r.get("code") == 0 and token:
            self._social_token = token
            self._social_token_expired = float(
                data.get("expired_timestamp") or (now_ms + 3600 * 1000)
            )
            return token
        return ""

    # ---------- 删除与清理 ----------

    async def delete(self, fids: list) -> dict:
        """删除文件/目录（进回收站）。"""
        url = f"{self.BASE_URL}/1/clouddrive/file/delete"
        params = {
            "pr": "ucpro", "fr": "pc", "uc_param_str": "",
            "__dt": str(int(random.uniform(1, 5) * 60 * 1000)),
            "__t": str(time.time()),
        }
        return await self._request(
            "POST", url, params=params,
            body={"action_type": 2, "filelist": fids, "exclude_fids": []},
        )

    async def cleanup_old_files(self, save_dir: str, retention_hours: int) -> int:
        """清理 save_dir 中超过保留时长的文件（后台线程调用）。

        只删过期文件；返回删除数。
        """
        cutoff = time.time() - retention_hours * 3600
        fids = await self.get_fids([save_dir])
        if not fids or not fids[0].get("fid"):
            return 0
        to_pdir_fid = fids[0]["fid"]
        stale = []

        async def _walk(pdir_fid, depth=0):
            if depth > 5:
                return
            r = await self.ls_dir(pdir_fid)
            for item in r.get("data", {}).get("list", []):
                if item.get("dir"):
                    await _walk(item["fid"], depth + 1)
                else:
                    updated = item.get("updated_at") or 0
                    if updated and updated < cutoff:
                        stale.append(item["fid"])

        await _walk(to_pdir_fid)
        if not stale:
            return 0
        deleted = 0
        for i in range(0, len(stale), 50):
            batch = stale[i: i + 50]
            r = await self.delete(batch)
            if r.get("code") == 0:
                task_id = (r.get("data") or {}).get("task_id")
                if task_id:
                    t = await self.query_task(task_id)
                    if (t.get("data") or {}).get("status") == 2:
                        deleted += len(batch)
                else:
                    deleted += len(batch)
        return deleted

    # ---------- 直链 ----------

    def _download_pc_sync(self, fids: list):
        url = f"{self.BASE_URL}/1/clouddrive/file/download"
        params = {"pr": "ucpro", "fr": "pc", "sys": "win32", "ve": "3.20.0"}
        body = {"fids": fids}
        if self._social_token:
            body["speedup_session"] = ""
            body["token"] = self._social_token
        h = {
            "content-type": "application/json",
            "user-agent": self.USER_AGENT,
            "referer": "https://pan.quark.cn/",
            "origin": "https://pan.quark.cn",
        }
        try:
            sess = self._get_sync_session(True)
            r = sess.post(url, params=params, json=body, headers=h, timeout=25)
            return r.json(), self._jar_cookie_string(sess)
        except Exception as e:
            return {"status": 500, "code": -1, "message": f"网络请求失败: {e}"}, ""

    def _download_mobile_sync(self, fids: list):
        params = dict(self.MOBILE_PARAMS)
        params.update(self.mparam)
        url = f"{self.BASE_URL_APP}/1/clouddrive/file/download"
        body = {"fids": fids}
        if self._social_token:
            body["speedup_session"] = ""
            body["token"] = self._social_token
        h = {"content-type": "application/json", "user-agent": self.MOBILE_UA}
        try:
            sess = self._get_sync_session(True)
            r = sess.post(url, params=params, json=body, headers=h, timeout=25)
            return r.json(), self._jar_cookie_string(sess)
        except Exception as e:
            return {"status": 500, "code": -1, "message": str(e)}, ""

    async def download(self, fids: list):
        loop = asyncio.get_running_loop()
        data, ck = await loop.run_in_executor(None, self._download_pc_sync, fids)
        if data.get("code") == 0 and data.get("data"):
            return data, ck, self.USER_AGENT
        if self.mparam:
            mdata, mck = await loop.run_in_executor(
                None, self._download_mobile_sync, fids
            )
            if mdata.get("code") == 0 and mdata.get("data"):
                return mdata, mck, self.MOBILE_UA
        return data, ck, self.USER_AGENT

    async def collect_dir_files(self, pdir_fid: str, depth: int = 0, out=None) -> list:
        """递归收集自己网盘目录下所有文件，返回 [{name, fid, size}]"""
        if out is None:
            out = []
        if depth > 5:
            return out
        r = await self.ls_dir(pdir_fid)
        for item in r.get("data", {}).get("list", []):
            if item.get("dir"):
                await self.collect_dir_files(item["fid"], depth + 1, out)
            else:
                out.append({
                    "name": item.get("file_name", "?"),
                    "fid": item["fid"],
                    "size": int(item.get("size") or 0),
                })
        return out

    async def get_dlinks(self, file_entries: list) -> tuple:
        """批量获取直链。file_entries: [{name, fid, size}]

        返回 (dlinks, err)；dlinks 每条含配套 cookie 与 ua（推送下载器必须携带）。
        """
        await self.get_social_token()
        dlinks = []
        for i in range(0, len(file_entries), 15):
            batch = file_entries[i: i + 15]
            if i:
                await asyncio.sleep(1)
            data, set_cookie, ua = await self.download([f["fid"] for f in batch])
            if data.get("code") != 0 or not data.get("data"):
                return None, str(data.get("message") or "获取直链失败")
            cookie = set_cookie or self.cookie
            ent_map = {f["fid"]: f for f in batch}
            for item in data["data"]:
                e = ent_map.get(item.get("fid"), {})
                dlinks.append({
                    "name": e.get("name") or item.get("file_name", "未知文件"),
                    "dlink": item.get("download_url", ""),
                    "fs_id": item.get("fid") or e.get("fid"),
                    "drive": "quark",
                    "cookie": cookie,
                    "ua": ua,
                    "size": e.get("size", 0) or 0,
                })
        return dlinks, ""
