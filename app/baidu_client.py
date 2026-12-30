"""百度网盘核心客户端 —— 逻辑移植自 astrbot_plugin_baidu_curl v8.6（main.py）。

移植时保持原策略：
- 列分享：share/verify 验证码 → 页面解析 yunData.setData → share/list 分页递归（5 层）
- 转存：share/transfer，errno 4/12/-33 视为已存在
- 扫描：xpan file list，server_mtime 时间过滤（300s）+ 重命名副本匹配 + sharelink 三阶段搜索
- 直链：xpan multimedia filemetas，dlink 拼接 access_token
- 移动：OpenList fs/move（sharelink 整体 + 单目录），百度 API 清空日期目录
- 清理：xpan filemanager delete 过期文件
"""
from __future__ import annotations

import html
import json
import random
import re
import time
import urllib.parse

import aiohttp
from curl_cffi import requests as cffi_requests


class BaiduClient:
    _UA_PAN = "pan.baidu.com"  # 直链下载必须使用的 UA（会员不限速）
    # 触发 access_token 失效并刷新重试的错误码（-6 认证失败 / 110 无效 / 111 过期 / 9019 旧 token 也会返回 need verify）
    _TOKEN_RETRY_ERRNOS = (-6, 110, 111, 9019)

    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.baidu_cookies: str = cfg.get("baidu_cookies", "")
        self.save_dir: str = cfg.get("save_dir", "/来自Bot")
        self.openlist_url: str = (cfg.get("openlist_url") or "").rstrip("/")
        self.openlist_user: str = cfg.get("openlist_user", "")
        self.openlist_pass: str = cfg.get("openlist_pass", "")
        self.openlist_pan_path: str = cfg.get("openlist_pan_path", "/百度")
        self._access_token: str = ""
        self._token_expire: float = 0
        self._TOKEN_CACHE_TTL = 3600

    def update_cookies(self, cookie_str: str):
        self.baidu_cookies = cookie_str or ""

    # ---------------- Cookie ----------------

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

    def _new_session(self) -> cffi_requests.Session:
        s = cffi_requests.Session(impersonate="chrome120")
        for k, v in self._parse_cookie_string(self.baidu_cookies).items():
            if v:
                s.cookies.set(k, v)
        return s

    @staticmethod
    def _cffi_request(session, method: str, url: str, **kwargs):
        """发起 curl_cffi 请求；遇 curl(61) 解压失败时自动改用 Accept-Encoding: identity 重试。

        百度网盘部分响应（如失效分享的 404 页）会在请求头含压缩编码时返回
        错误的 Content-Encoding（实际响应体未压缩），导致 libcurl 报
        curl: (61) Error while processing content unencoding: incorrect header check。
        """
        try:
            return session.request(method, url, **kwargs)
        except Exception as e:
            err_code = getattr(e, "code", None)
            err_msg = str(e)
            if err_code == 61 or "curl: (61)" in err_msg or "content unencoding" in err_msg.lower():
                print(f"[baidu] curl 解压失败 (code={err_code})，改用 Accept-Encoding: identity 重试: {url}", flush=True)
                req_kwargs = dict(kwargs)
                headers = dict(req_kwargs.get("headers") or {})
                for k in list(headers):
                    if k.lower() == "accept-encoding":
                        del headers[k]
                headers["Accept-Encoding"] = "identity"
                req_kwargs["headers"] = headers
                return session.request(method, url, **req_kwargs)
            raise

    def get_bduss(self) -> str:
        return self._parse_cookie_string(self.baidu_cookies).get("BDUSS", "")

    # ---------------- 分享链接解析 ----------------

    @staticmethod
    def parse_share_link(text: str) -> dict:
        """从任意文本中解析 surl 与提取码（兼容 /s/1xxx、新版 /s/5xxx 及 surl=xxx）。"""
        r = {"surl": "", "pwd": ""}
        for is_short_path, p in [
            (True, r"pan\.baidu\.com/s/([a-zA-Z0-9_-]+)"),
            (False, r"surl=([a-zA-Z0-9_-]+)"),
        ]:
            m = re.search(p, text)
            if m:
                s = m.group(1)
                # 百度短链前缀：传统为 1（/s/1xxx），新版/订阅分享出现 5（/s/5xxx，23 位）
                # /share/verify 与 /s/1{surl} 均要求使用去掉该前缀后的真实 surl
                if len(s) > 1 and (
                    s[0] == "1"
                    or (is_short_path and len(s) == 23 and s[0].isdigit())
                ):
                    s = s[1:]
                r["surl"] = s
                break
        for p in [
            r"提取码[：:\s]*([a-zA-Z0-9]{4})",
            r"密码[：:\s]*([a-zA-Z0-9]{4})",
            r"pwd[=：:\s]*([a-zA-Z0-9]{4})",
            r"[:\s](?=[a-zA-Z0-9]{4}$)(?=[a-zA-Z0-9]*[a-zA-Z])([a-zA-Z0-9]{4})\s*$",
        ]:
            m = re.search(p, text, re.IGNORECASE)
            if m:
                r["pwd"] = m.group(1)
                break
        return r

    @staticmethod
    def _extract_braced_json(text: str, start: int):
        """从 start 位置起按花括号配平提取一段 JSON 文本（兼容字符串内转义）。"""
        brace_count, in_string, escaped, end = 0, False, False, start
        for i, c in enumerate(text[start:], start):
            if in_string:
                if escaped:
                    escaped = False
                elif c == "\\":
                    escaped = True
                elif c == '"':
                    in_string = False
            elif c == '"':
                in_string = True
            elif c == "{":
                brace_count += 1
            elif c == "}":
                brace_count -= 1
                if brace_count == 0:
                    end = i + 1
                    break
        if brace_count == 0 and end > start:
            return text[start:end]
        return None

    @classmethod
    def _parse_share_data(cls, html_text: str):
        """提取分享页内嵌数据：新版 locals-data JSON 优先，旧版 yunData/locals.mset 兜底。"""
        # 新版：<script id="locals-data" type="application/json">{...}</script>
        m = re.search(r'<script[^>]*id=["\']locals-data["\'][^>]*>(.*?)</script>', html_text, re.S)
        if m:
            content = m.group(1).strip()
            # 个别页面会对 JSON 做 HTML 转义，原文解析失败时再 unescape 重试
            for text in (content, html.unescape(content)):
                try:
                    return json.loads(text)
                except ValueError:
                    continue
        # 旧版：yunData.setData({...}) / locals.mset({...})
        m = re.search(r"(?:yunData\.setData|locals\.mset)\(", html_text)
        if m:
            raw = cls._extract_braced_json(html_text, m.end())
            if raw:
                try:
                    return json.loads(raw)
                except ValueError:
                    pass
        return None

    def list_share_files(self, surl: str, pwd: str) -> dict:
        """列出分享中的所有文件（不转存）。返回 {success, files, tree, uk, share_id, ...}"""
        try:
            with self._new_session() as s:
                cookies = self._parse_cookie_string(self.baidu_cookies)
                if not cookies.get("BDUSS"):
                    return {"success": False, "error": "Cookie 中缺少 BDUSS，请检查 baidu_cookies 配置"}
                if not cookies.get("STOKEN"):
                    pass  # 部分分享可能无法转存，不阻断

                share_url = f"https://pan.baidu.com/s/1{surl}"
                init_url = f"https://pan.baidu.com/share/init?surl={surl}"

                # 1. 验证密码
                verify_err = self._verify_share_pwd(s, surl, pwd)
                if verify_err:
                    return verify_err

                # 2. 解析分享页（新版 locals-data JSON 优先，旧版 yunData 兜底）
                resp = self._cffi_request(s, "GET", share_url, timeout=15)
                if resp.status_code == 404:
                    return {"success": False, "error": "分享链接不存在或已失效 (HTTP 404)"}
                shared_data = self._parse_share_data(resp.text)
                if shared_data is None:
                    return {"success": False, "error": "无法解析分享页面，可能 Cookie 已过期或分享已失效"}

                # 新版数据带可用性字段，过期/异常直接报可读错误
                if shared_data.get("expiredType"):
                    return {"success": False, "error": "分享已失效"}
                errno = shared_data.get("errno")
                if errno not in (None, 0) or shared_data.get("error"):
                    return {"success": False,
                            "error": f"分享不可用：{shared_data.get('error') or ('errno=' + str(errno))}"}

                uk = int(shared_data.get("share_uk") or shared_data.get("uk", 0))
                share_id = shared_data.get("shareid")
                bdstoken = shared_data.get("bdstoken", "") or ""
                if not uk or not share_id:
                    return {"success": False, "error": "无法获取分享信息 (uk/shareid 为空)"}

                file_list_raw = shared_data.get("file_list", {})
                if isinstance(file_list_raw, list):
                    root_files = file_list_raw
                elif isinstance(file_list_raw, dict):
                    root_files = file_list_raw.get("list", [])
                else:
                    root_files = []
                if not root_files:
                    return {"success": False, "error": "分享中没有文件"}

                # 3. 递归收集（限制 5 层防风控）
                all_files, tree = [], []
                max_depth = 5

                def _collect(file_items, depth=0, into=None):
                    if depth >= max_depth:
                        return
                    for f in file_items:
                        if f.get("isdir") == 1:
                            dir_path = f.get("path", "")
                            sub_files = self._list_shared_dir(s, dir_path, uk, share_id)
                            folder = {
                                "name": f.get("server_filename") or dir_path.split("/")[-1],
                                "fs_id": f.get("fs_id"),
                                "path": dir_path,
                                "size": f.get("size", 0),
                                "isdir": 1,
                            }
                            sub_flat = []
                            _collect(sub_files, depth + 1, into=sub_flat)
                            folder["files"] = sub_flat
                            folder["file_count"] = len(sub_flat)
                            (into.append(folder) if into is not None else tree.append(folder))
                        else:
                            fs_id = f.get("fs_id")
                            if fs_id:
                                name = f.get("server_filename") or f.get("path", "").split("/")[-1]
                                item = {"name": name, "fs_id": fs_id,
                                        "path": f.get("path", name), "size": f.get("size", 0)}
                                all_files.append(item)
                                (into.append(dict(item)) if into is not None else tree.append(dict(item)))

                _collect(root_files)
                if not all_files:
                    return {"success": False, "error": "没有可转存的文件（可能全是空文件夹）"}

                return {"success": True, "files": all_files, "tree": tree, "uk": uk,
                        "share_id": share_id, "bdstoken": bdstoken, "share_url": share_url}
        except Exception as e:
            return {"success": False, "error": f"列出分享文件异常: {e}"}

    def _list_shared_dir(self, session, dir_path: str, uk: int, share_id: int) -> list:
        """列出分享目录（分页，最多 1000 个文件）。"""
        all_files = []
        page = 1
        while True:
            params = {
                "channel": "chunlei", "clienttype": "0", "web": "1",
                "page": str(page), "num": "100", "dir": dir_path,
                "t": str(random.random()), "uk": str(uk), "shareid": str(share_id),
                "desc": "1", "order": "other", "bdstoken": "null",
                "showempty": "0", "app_id": "250528",
            }
            try:
                resp = self._cffi_request(session, "GET", "https://pan.baidu.com/share/list", params=params, timeout=15)
                data = resp.json()
                if data.get("errno") != 0:
                    break
                file_list = data.get("list", [])
                all_files.extend(file_list)
                if len(file_list) < 100:
                    break
                page += 1
                if page > 10:
                    break
            except Exception:
                break
        return all_files

    # ---------------- 转存 ----------------

    def _verify_share_pwd(self, session, surl: str, pwd: str):
        """校验分享提取码并写入 BDCLND 会话 Cookie；成功返回 None，失败返回错误字典。"""
        if not pwd:
            return None
        init_url = f"https://pan.baidu.com/share/init?surl={surl}"
        params = {
            "surl": surl, "t": str(int(time.time() * 1000)),
            "channel": "chunlei", "web": "1", "bdstoken": "null",
            "clienttype": "0", "app_id": "250528",
        }
        resp = self._cffi_request(
            session,
            "POST",
            "https://pan.baidu.com/share/verify",
            params=params,
            data={"pwd": pwd, "vcode": "", "vcode_str": ""},
            headers={"Referer": init_url},
            timeout=15,
        )
        result = resp.json()
        errno = result.get("errno")
        if errno != 0:
            msg = (result.get("err_msg") or result.get("show_msg") or "").strip()
            detail = f"errno={errno}" + (f": {msg}" if msg else "")
            return {"success": False, "error": f"密码验证失败 ({detail})"}
        return None

    @staticmethod
    def _format_transfer_error(result: dict) -> str:
        errno = result.get("errno", -1)
        if errno == -20:
            return "转存失败: 可能 Cookie 已过期，请更新 BDUSS/STOKEN"
        if errno == -130:
            return "转存失败: 分享已失效或被取消"
        if errno == 200025:
            return "转存失败: 提取码校验失效，请重试 (errno=200025)"
        msg = (result.get("show_msg") or result.get("err_msg") or "").strip()
        if msg:
            return f"转存失败 (errno={errno}: {msg})"
        return f"转存失败 (errno={errno})"

    def transfer_files(self, surl: str, pwd: str, selected_items: list, share_info: dict = None) -> dict:
        """转存选中的条目（文件或文件夹混选）。

        selected_items: [{name, fs_id, isdir}]，直接使用 fsidlist 整体转存。
        """
        try:
            if not selected_items:
                return {"success": False, "error": "没有选中任何文件"}

            if not share_info or not share_info.get("uk") or not share_info.get("share_id"):
                share_info = self.list_share_files(surl, pwd)
                if not share_info.get("success"):
                    return share_info

            uk = share_info["uk"]
            share_id = share_info["share_id"]
            bdstoken = share_info.get("bdstoken", "")
            share_url = share_info.get("share_url") or f"https://pan.baidu.com/s/1{surl}"

            fs_ids = [f["fs_id"] for f in selected_items if f.get("fs_id")]
            file_names = [f["name"] for f in selected_items]
            if not fs_ids:
                return {"success": False, "error": "选中项缺少 fs_id"}

            with self._new_session() as s:
                # transfer 需要验证后的 cookie
                verify_err = self._verify_share_pwd(s, surl, pwd)
                if verify_err:
                    return verify_err

                save_dir = self.save_dir
                self._ensure_dir_exists(s, save_dir)

                result = {}
                for attempt, delay in enumerate((0, 2, 4)):
                    if delay:
                        time.sleep(delay)
                        # 重试时兜底刷新目录与分享页上下文，应对新分享同步延迟或参数过期
                        if attempt == 2:
                            self._ensure_dir_exists(s, save_dir)
                            self._verify_share_pwd(s, surl, pwd)
                            try:
                                sd = self._parse_share_data(
                                    self._cffi_request(s, "GET", share_url, timeout=15).text
                                )
                                if sd and sd.get("bdstoken"):
                                    bdstoken = sd["bdstoken"]
                            except Exception:
                                pass

                    transfer_params = {
                        "shareid": str(share_id), "from": str(uk),
                        "bdstoken": bdstoken if bdstoken else "null",
                        "channel": "chunlei", "clienttype": "0", "web": "1", "app_id": "250528",
                    }
                    transfer_data = {"fsidlist": json.dumps(fs_ids), "path": save_dir}
                    resp = self._cffi_request(
                        s,
                        "POST",
                        "https://pan.baidu.com/share/transfer",
                        params=transfer_params,
                        data=transfer_data,
                        headers={
                            "X-Requested-With": "XMLHttpRequest",
                            "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                            "Origin": "https://pan.baidu.com",
                            "Referer": share_url,
                        },
                        timeout=30,
                    )
                    result = resp.json()
                    errno = result.get("errno", -1)

                    if errno == 0:
                        transferred = [item.get("path", "").split("/")[-1]
                                       for item in result.get("info", []) if item.get("errno") == 0]
                        return {"success": True,
                                "files": transferred if transferred else file_names,
                                "save_dir": save_dir}
                    if errno in (4, 12, -33):
                        return {"success": True, "files": file_names,
                                "save_dir": save_dir, "existed": True}
                    partial = [item.get("path", "").split("/")[-1]
                               for item in result.get("info", []) if item.get("errno") == 0]
                    if partial:
                        return {"success": True, "files": partial, "save_dir": save_dir}

                    print(f"[transfer] attempt={attempt + 1} errno={errno} "
                          f"show_msg={result.get('show_msg', '')!r} newno={result.get('newno', '')!r}")
                    if errno not in (2, 1504):
                        break

                return {"success": False, "error": self._format_transfer_error(result)}
        except Exception as e:
            return {"success": False, "error": f"转存异常: {e}"}

    def _get_bdstoken(self, session) -> str:
        try:
            resp = self._cffi_request(session, "GET", "https://pan.baidu.com/disk/home", timeout=15)
            html = resp.text
            m = re.search(r'bdstoken["\':\s]+([0-9a-f]{32})', html)
            if m:
                return m.group(1)
            m = re.search(r'"bdstoken":"?([0-9a-f]{32})"?', html)
            if m:
                return m.group(1)
        except Exception:
            pass
        return ""

    def _ensure_dir_exists(self, session, dir_path: str):
        if not dir_path or dir_path == "/":
            return
        try:
            chk = session.get(
                "https://pan.baidu.com/api/list",
                params={"dir": dir_path, "num": "1", "web": "1",
                        "app_id": "250528", "channel": "chunlei", "clienttype": "0"},
                headers={"Referer": "https://pan.baidu.com/disk/main"},
                timeout=10,
            )
            if chk.json().get("errno") == 0:
                return
        except Exception:
            pass

        bdstoken = self._get_bdstoken(session)
        parts = dir_path.strip("/").split("/")
        current = ""
        for part in parts:
            current = current + "/" + part
            try:
                resp = session.post(
                    "https://pan.baidu.com/api/create",
                    params={"a": "commit", "channel": "chunlei", "web": "1",
                            "app_id": "250528", "bdstoken": bdstoken or "null", "clienttype": "0"},
                    data={"path": current, "isdir": "1", "rtype": "0"},
                    headers={"Referer": "https://pan.baidu.com/disk/main",
                             "Origin": "https://pan.baidu.com"},
                    timeout=10,
                )
                mk_errno = resp.json().get("errno")
                if mk_errno not in (0, -8):
                    print(f"[mkdir] path={current!r} errno={mk_errno}")
            except Exception:
                pass

    # ---------------- access_token ----------------

    async def refresh_access_token(self) -> bool:
        """从 OpenList 读取百度 AccessToken（缓存 1 小时）。"""
        if self._access_token and self._token_expire and time.time() < self._token_expire:
            return True
        if not (self.openlist_url and self.openlist_user):
            return False
        try:
            async with aiohttp.ClientSession() as sess:
                r = await sess.post(
                    self.openlist_url + "/api/auth/login",
                    json={"username": self.openlist_user, "password": self.openlist_pass},
                    allow_redirects=False, timeout=aiohttp.ClientTimeout(total=10),
                )
                admin_token = (await r.json()).get("data", {}).get("token", "")
                r2 = await sess.get(
                    self.openlist_url + "/api/admin/storage/list",
                    headers={"Authorization": admin_token},
                    timeout=aiohttp.ClientTimeout(total=10),
                )
                for s_ in (await r2.json()).get("data", {}).get("content", []):
                    if "Baidu" in s_.get("driver", ""):
                        a = json.loads(s_.get("addition", "{}"))
                        self._access_token = a.get("AccessToken", "")
                        self._token_expire = time.time() + self._TOKEN_CACHE_TTL
                        return bool(self._access_token)
        except Exception:
            pass
        return False

    def invalidate_token(self, expected_token: str = None):
        if expected_token is not None and self._access_token != expected_token:
            return
        self._access_token = ""
        self._token_expire = 0

    @property
    def access_token(self) -> str:
        return self._access_token

    # ---------------- 扫描与直链 ----------------

    @staticmethod
    def _strip_dup_suffix(fname: str) -> str:
        """剥离转存重命名副本后缀（_1009192706 / (1) 等），最多 3 层。"""
        if not fname:
            return fname
        cur = fname
        for _ in range(3):
            m = re.match(r"^(.*?)(?:[_\-\s]\d{6,14}|[\(（]\d+[\)）])(\.[^.]*)?$", cur)
            if not m:
                break
            cur = m.group(1) + (m.group(2) or "")
        return cur

    @classmethod
    def _is_renamed_variant(cls, fname: str, names) -> bool:
        cur = fname
        for _ in range(3):
            cur = cls._strip_dup_suffix(cur)
            if cur == fname:
                return False
            if cur in names:
                return True
            fname = cur
        return False

    def _list_dir_api(self, session, at, dir_path, timeout=15) -> list:
        encoded = urllib.parse.quote(dir_path, safe="/")
        try:
            resp = session.get(
                f"https://pan.baidu.com/rest/2.0/xpan/file?method=list&dir={encoded}"
                f"&dlink=1&web=1&app_id=250528&access_token={at}",
                timeout=timeout,
            )
            data = resp.json()
            if data.get("errno") != 0:
                if data.get("errno") in self._TOKEN_RETRY_ERRNOS:
                    self.invalidate_token(at)
                return []
            return data.get("list", [])
        except Exception:
            return []

    def _scan_recursive(self, session, at, dir_path, scan_files, min_mtime,
                        depth, files, state):
        """files 收集的是 {path, fs_id}，供直链阶段按 fs_id 精确取链。"""
        if depth > 3 or state["done"]:
            return
        items = self._list_dir_api(session, at, dir_path)
        best, order = {}, []
        for f in items:
            fname = f.get("server_filename", "")
            if f.get("isdir"):
                self._scan_recursive(session, at, f.get("path", ""),
                                     scan_files, min_mtime, depth + 1, files, state)
                continue
            if scan_files is not None and fname not in scan_files:
                if not self._is_renamed_variant(fname, scan_files):
                    continue
            if min_mtime and f.get("server_mtime", 0) < min_mtime:
                continue
            logical = self._strip_dup_suffix(fname) if scan_files is not None else fname
            order.append(logical)
            prev = best.get(logical)
            if prev is None:
                best[logical] = f
            else:
                p_exact = prev.get("server_filename") in scan_files if scan_files is not None else True
                c_exact = fname in scan_files if scan_files is not None else True
                if (c_exact and not p_exact) or (
                    c_exact == p_exact and f.get("server_mtime", 0) > prev.get("server_mtime", 0)
                ):
                    best[logical] = f
        for logical in order:
            f = best.get(logical)
            if f is None or f.get("_dup_taken"):
                continue
            f["_dup_taken"] = True
            files.append({"path": f.get("path", ""), "fs_id": f.get("fs_id"),
                          "mtime": f.get("server_mtime", 0),
                          "size": int(f.get("size") or 0)})
            state["save_dir"] = dir_path

    def scan_files(self, at, scan_files, save_dir_param="/来自Bot",
                   actual_dir=None, min_mtime=0):
        """三阶段扫描：指定目录 → 根目录 sharelink → save_dir 下 sharelink。"""
        files = []
        state = {"save_dir": save_dir_param, "done": False}
        if scan_files is not None:
            scan_files = set(scan_files)
        try:
            with self._new_session() as s:
                dirs_to_scan = []
                if actual_dir:
                    dirs_to_scan.append(actual_dir)
                if save_dir_param not in dirs_to_scan:
                    dirs_to_scan.append(save_dir_param)
                for scan_dir in dirs_to_scan:
                    if files:
                        break
                    self._scan_recursive(s, at, scan_dir, scan_files, min_mtime, 0, files, state)

                if not files:
                    root_items = self._list_dir_api(s, at, "/")
                    for item in root_items:
                        if files:
                            break
                        if item.get("isdir") and "sharelink" in item.get("path", ""):
                            self._scan_recursive(s, at, item["path"], scan_files,
                                                 min_mtime, 0, files, state)
                            if files:
                                state["save_dir"] = item["path"]

                if not files:
                    bot_items = self._list_dir_api(s, at, save_dir_param)
                    for item in bot_items:
                        if files:
                            break
                        if item.get("isdir") and "sharelink" in item.get("path", ""):
                            self._scan_recursive(s, at, item["path"], scan_files,
                                                 min_mtime, 0, files, state)
                            if files:
                                state["save_dir"] = item["path"]
        except Exception:
            pass
        # 跨目录全局去重：同一逻辑文件名只留一份（多目录扫描都可能命中，
        # 例如旧副本在 /来自Bot 根、新转存在子目录），取 mtime 最新的
        seen, best = set(), {}
        for f in files:
            if isinstance(f, dict):
                logical = self._strip_dup_suffix(f["path"].rsplit("/", 1)[-1])
                prev = best.get(logical)
                if prev is None or f.get("mtime", 0) > prev.get("mtime", 0):
                    best[logical] = f
            else:
                best.setdefault(f, f)
        files = list(best.values())
        return files, state["save_dir"]

    def get_dlinks(self, search_dirs: list, file_names: list = None,
                   fs_id_single: int = None, file_entries: list = None,
                   allow_fallback: bool = True) -> list:
        """filemetas 获取直链：返回 [{name, dlink, fs_id, path}]。

        - file_entries: [{path, fs_id}] 精确模式（扫描阶段已知 fs_id，按 fs_id 取链，
          不做目录递归——目录递归会把同名旧副本一并带出）
        - fs_id_single: 单文件模式（下载中转用）
        - 否则退回旧的目录递归 + 文件名过滤模式
        - allow_fallback: False 时若主端点 A 失败直接返回空，供调用方先刷新 token 重试 A
        """
        with self._new_session() as s:
            at = self._access_token
            if not at:
                return []

            if fs_id_single:
                fsids = [fs_id_single]
                nmap = {fs_id_single: "?"}
                return self._filemetas(s, at, fsids, nmap, allow_fallback=allow_fallback)

            if file_entries:
                fsids = [e["fs_id"] for e in file_entries if e.get("fs_id")]
                nmap = {e["fs_id"]: e["path"].rsplit("/", 1)[-1] for e in file_entries if e.get("fs_id")}
                all_files = [{"fs_id": e["fs_id"], "path": e["path"],
                              "server_filename": e["path"].rsplit("/", 1)[-1]}
                             for e in file_entries if e.get("fs_id")]
                return self._filemetas(s, at, fsids, nmap, all_files, allow_fallback=allow_fallback)

            def _list_dir(dir_path, depth=0):
                nonlocal all_files
                if depth > 3:
                    return
                encoded_path = urllib.parse.quote(dir_path)
                url = (f"https://pan.baidu.com/rest/2.0/xpan/file?method=list&dir={encoded_path}"
                       f"&dlink=1&web=1&app_id=250528&access_token={at}")
                try:
                    data = s.get(url, timeout=15).json()
                    if data.get("errno") != 0:
                        if data.get("errno") in self._TOKEN_RETRY_ERRNOS:
                            self.invalidate_token(at)
                        return
                    for f in data.get("list", []):
                        if f.get("isdir"):
                            _list_dir(f.get("path", ""), depth + 1)
                        else:
                            all_files.append(f)
                except Exception:
                    pass

            all_files = []
            for d in search_dirs or []:
                _list_dir(d)

            if file_names:
                name_set = set()
                for n in file_names:
                    name_set.add(n.split("/")[-1] if "/" in n else n)
                # 同时接受转存时被重命名的副本（name(1).ext / name_123456789.ext），
                # 否则「文件已存在」触发的兜底搜索会漏掉带后缀的新副本
                all_files = [
                    f for f in all_files
                    if f.get("server_filename") in name_set
                    or self._is_renamed_variant(f.get("server_filename", ""), name_set)
                ]
                # 兜底递归会扫出跨目录同名副本（如旧提取残留），按逻辑名去重取 mtime 最新
                best, order = {}, []
                for f in all_files:
                    logical = self._strip_dup_suffix(f.get("server_filename", ""))
                    if logical not in best:
                        order.append(logical)
                        best[logical] = f
                    elif f.get("server_mtime", 0) > best[logical].get("server_mtime", 0):
                        best[logical] = f
                all_files = [best[k] for k in order]

            fsids = [f["fs_id"] for f in all_files]
            nmap = {f["fs_id"]: f.get("server_filename", "?") for f in all_files}
            if not fsids:
                return []

            return self._filemetas(s, at, fsids, nmap, all_files, allow_fallback=allow_fallback)

    def _is_dlink_usable(self, session, url: str) -> bool:
        """轻量探测备用直链是否可用（Range: bytes=0-0 + UA=pan.baidu.com），避免下发 403/sign error 坏链。"""
        if not url:
            return False
        resp = None
        try:
            resp = session.get(
                url,
                headers={"User-Agent": self._UA_PAN, "Range": "bytes=0-0"},
                allow_redirects=True,
                stream=True,
                timeout=10,
            )
            return resp.status_code in (200, 206)
        except Exception:
            return False
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass

    def _filemetas(self, s, at, fsids, nmap, all_files=None, allow_fallback: bool = True):
        """取 dlink：优先 xpan multimedia；遇过期/9019 先失效 token，备用端点须探测 200/206 才放行。"""
        # fs_id -> path 映射（all_files 为空时用 nmap 的文件名兜底）
        path_map = {}
        for f in (all_files or []):
            if f.get("fs_id"):
                path_map[f["fs_id"]] = f.get("path", "")

        def _collect(d2, append_token: bool = True):
            # multimedia 端点键为 list，dlna/网页版端点键为 info
            out = []
            if d2.get("errno") == 0:
                for f in (d2.get("list") or d2.get("info") or []):
                    dl = f.get("dlink", "")
                    if dl:
                        if append_token:
                            dl = dl + "&access_token=" + at
                        fid = f.get("fs_id") or f.get("from_fs_id")
                        name = (f.get("server_filename") or f.get("filename")
                                or (f.get("path", "").split("/")[-1] if f.get("path") else None)
                                or nmap.get(fid) or "?")
                        out.append({"name": name, "dlink": dl,
                                    "fs_id": fid,
                                    "path": f.get("path", "") or path_map.get(fid, ""),
                                    "size": int(f.get("size") or 0)})
            return out

        # A. xpan multimedia（主端点，支持 UA=pan.baidu.com 满速下载）
        try:
            r2 = s.get(
                "https://pan.baidu.com/rest/2.0/xpan/multimedia?method=filemetas"
                f"&dlink=1&fsids={json.dumps(fsids)}&access_token={at}",
                timeout=15,
            )
            d2 = r2.json()
            dlinks = _collect(d2)
            if dlinks:
                return dlinks
            errno_a = d2.get("errno")
            print(f"[baidu] multimedia filemetas 失败: errno={errno_a} errmsg={d2.get('errmsg', '')}", flush=True)
            if errno_a in self._TOKEN_RETRY_ERRNOS:
                # 失效当前 token；若调用方仍允许重试主端点（allow_fallback=False），立即返回供其刷新 token
                self.invalidate_token(at)
                if not allow_fallback:
                    return []
        except Exception as e:
            print(f"[baidu] multimedia filemetas 异常: {e}", flush=True)

        if not allow_fallback:
            return []

        # B. xpan file + origin=dlna（实测当前可能返回 31362 sign error，必须探测 200/206 才返回）
        try:
            r3 = s.get(
                "https://pan.baidu.com/rest/2.0/xpan/file?method=filemetas"
                f"&dlink=1&fsids={json.dumps(fsids)}&access_token={at}"
                "&origin=dlna&clienttype=4",
                timeout=15,
            )
            d3 = r3.json()
            if d3.get("errno") in self._TOKEN_RETRY_ERRNOS:
                self.invalidate_token(at)
            else:
                dlinks = _collect(d3)
                if dlinks and self._is_dlink_usable(s, dlinks[0]["dlink"]):
                    return dlinks
                if dlinks:
                    print("[baidu] dlna 备用直链探测不可用（已拦截，避免下发 403/sign error 坏链）", flush=True)
        except Exception:
            pass

        # C. 网页版 api/filemetas（cookie 会话 + bdstoken，同样必须探测 200/206 才返回）
        try:
            if not all_files:
                return []
            bd = self._get_bdstoken(s)
            targets = [f.get("path", "") for f in all_files if f.get("path")]
            if not targets:
                return []
            r4 = s.get(
                "https://pan.baidu.com/api/filemetas",
                params={"dlink": "1", "target": json.dumps(targets), "bdstoken": bd},
                headers={
                    "Referer": "https://pan.baidu.com/disk/main",
                    "Origin": "https://pan.baidu.com",
                    "X-Requested-With": "XMLHttpRequest",
                },
                timeout=15,
            )
            d4 = r4.json()
            dlinks = _collect(d4, append_token=False)
            if dlinks and self._is_dlink_usable(s, dlinks[0]["dlink"]):
                return dlinks
            if dlinks:
                print("[baidu] 网页版备用直链探测不可用（已拦截，避免下发 403/sign error 坏链）", flush=True)
        except Exception:
            pass
        return []

    # ---------------- 移动与清理（OpenList + 百度 API） ----------------

    def _openlist_login(self, session):
        try:
            r = session.post(
                f"{self.openlist_url}/api/auth/login",
                json={"username": self.openlist_user, "password": self.openlist_pass},
                allow_redirects=False, timeout=15,
            )
            token = r.json().get("data", {}).get("token", "")
            if not token:
                return None, None
            return {"Authorization": token}, self.openlist_pan_path
        except Exception:
            return None, None

    def move_single_dir(self, from_dir: str, to_dir: str) -> bool:
        """移动单目录到 to_dir 并逐级删空源目录（OpenList）。"""
        if not (self.openlist_url and self.openlist_user):
            return False
        try:
            with cffi_requests.Session(impersonate="chrome120") as s:
                headers, pan_prefix = self._openlist_login(s)
                if not headers:
                    return False
                src_path = f"{pan_prefix}{from_dir}"
                resp = s.post(f"{self.openlist_url}/api/fs/list", headers=headers,
                              json={"path": src_path, "page": 1, "per_page": 100, "refresh": True},
                              timeout=10)
                data = resp.json()
                if data.get("code") != 200:
                    return False
                files = [f.get("name") for f in (data.get("data", {}).get("content") or [])]
                if not files:
                    return True
                folder_name = from_dir.rstrip("/").split("/")[-1]
                dst_path = f"{pan_prefix}{to_dir}/{folder_name}"
                s.post(f"{self.openlist_url}/api/fs/mkdir", headers=headers,
                       json={"path": dst_path}, timeout=10)
                move_resp = s.post(f"{self.openlist_url}/api/fs/move", headers=headers,
                                   json={"src_dir": src_path, "dst_dir": dst_path, "names": files},
                                   timeout=30)
                if move_resp.json().get("code") == 200:
                    parts = from_dir.strip("/").split("/")
                    for i in range(len(parts), 0, -1):
                        parent = "/" + "/".join(parts[: i - 1]) if i > 1 else ""
                        name = parts[i - 1]
                        s.post(f"{self.openlist_url}/api/fs/remove", headers=headers,
                               json={"dir": pan_prefix + parent, "names": [name]}, timeout=10)
                    return True
                return False
        except Exception:
            return False

    def move_sharelink_dir(self, to_dir: str) -> bool:
        """扫描根目录最新的 sharelink 文件夹并移动（OpenList）。"""
        if not (self.openlist_url and self.openlist_user):
            return False
        try:
            with cffi_requests.Session(impersonate="chrome120") as s:
                headers, pan_prefix = self._openlist_login(s)
                if not headers:
                    return False
                resp = s.post(f"{self.openlist_url}/api/fs/list", headers=headers,
                              json={"path": f"{pan_prefix}/", "page": 1, "per_page": 100,
                                    "refresh": True},
                              timeout=10)
                data = resp.json()
                if data.get("code") != 200:
                    return False
                sharelink_dirs = [
                    {"name": it.get("name", ""), "modified": it.get("modified", 0)}
                    for it in (data.get("data", {}).get("content") or [])
                    if it.get("name", "").startswith("sharelink") and it.get("is_dir")
                ]
                if not sharelink_dirs:
                    return True
                sharelink_dirs.sort(key=lambda x: x["modified"], reverse=True)
                newest = sharelink_dirs[0]
                src_path = f"{pan_prefix}/{newest['name']}"
                dst_path = f"{pan_prefix}{to_dir}/{newest['name']}"
                resp2 = s.post(f"{self.openlist_url}/api/fs/list", headers=headers,
                               json={"path": src_path, "page": 1, "per_page": 100, "refresh": True},
                               timeout=10)
                files = [f.get("name") for f in (resp2.json().get("data", {}).get("content") or [])]
                if not files:
                    return False
                s.post(f"{self.openlist_url}/api/fs/mkdir", headers=headers,
                       json={"path": dst_path}, timeout=10)
                move_resp = s.post(f"{self.openlist_url}/api/fs/move", headers=headers,
                                   json={"src_dir": src_path, "dst_dir": dst_path, "names": files},
                                   timeout=30)
                result = move_resp.json()
                if result.get("code") == 200:
                    s.post(f"{self.openlist_url}/api/fs/remove", headers=headers,
                           json={"dir": f"{pan_prefix}", "names": [newest["name"]]}, timeout=10)
                    return True
                if "exists" in result.get("message", ""):
                    s.post(f"{self.openlist_url}/api/fs/remove", headers=headers,
                           json={"dir": f"{pan_prefix}", "names": [newest["name"]]}, timeout=10)
                    return True
                return False
        except Exception:
            return False

    def cleanup_date_dirs(self, dir_path: str, at: str):
        """用百度 API 逐级删除空日期目录。"""
        if not at:
            return
        try:
            with self._new_session() as s:
                parts = dir_path.strip("/").split("/")
                for i in range(len(parts), 0, -1):
                    path = "/" + "/".join(parts[:i])
                    url = ("https://pan.baidu.com/rest/2.0/xpan/file?method=filemanager"
                           f"&opera=delete&access_token={at}")
                    s.post(url, data={"async": 0, "filelist": json.dumps([path]),
                                      "ondup": "fail"}, timeout=15)
        except Exception:
            pass

    def cleanup_old_files(self, retention_hours: int, at: str) -> int:
        """清理 save_dir 中超过保留时长的文件，返回删除数。"""
        if not retention_hours or not at:
            return 0
        cutoff = int(time.time()) - retention_hours * 3600
        all_files = []
        try:
            with self._new_session() as s:
                def _list_recursive(dir_path, depth=0):
                    if depth > 3:
                        return
                    try:
                        encoded = urllib.parse.quote(dir_path, safe="/")
                        resp = s.get(
                            "https://pan.baidu.com/rest/2.0/xpan/file?method=list"
                            f"&dir={encoded}&dlink=1&web=1&app_id=250528&access_token={at}",
                            timeout=15,
                        )
                        for f in resp.json().get("list", []):
                            if f.get("isdir"):
                                _list_recursive(f.get("path", ""), depth + 1)
                            else:
                                if f.get("server_mtime", 0) < cutoff:
                                    all_files.append(f.get("path", ""))
                    except Exception:
                        pass

                _list_recursive(self.save_dir)
                if not all_files:
                    return 0
                deleted = 0
                for i in range(0, len(all_files), 100):
                    batch = all_files[i: i + 100]
                    url = ("https://pan.baidu.com/rest/2.0/xpan/file?method=filemanager"
                           f"&opera=delete&access_token={at}")
                    resp = s.post(url, data={"async": 0, "filelist": json.dumps(batch),
                                             "ondup": "fail"}, timeout=30)
                    if resp.json().get("errno") == 0:
                        deleted += len(batch)
                return deleted
        except Exception:
            return 0
