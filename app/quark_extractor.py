"""夸克提取编排：stoken → 列分享 → 转存 → 收集已存文件 → 直链。

不依赖 OpenList：access_token/cookie 全部来自夸克 Cookie 本身。
"""
from __future__ import annotations

import asyncio
import re
import time


class QuarkExtractor:
    def __init__(self, client, cfg: dict):
        self.client = client
        self.cfg = cfg

    async def _report(self, progress, text: str):
        if progress:
            try:
                progress(text)
            except Exception:
                pass

    async def list_share(self, share_text: str) -> dict:
        """解析并列出分享文件，返回与百度版结构兼容的 parse 响应。"""
        parsed = self.client.parse_share_link(share_text)
        if not parsed["pwd_id"]:
            return {"success": False, "error": "未识别到夸克分享链接（需形如 https://pan.quark.cn/s/xxxx）"}
        pwd_id, passcode = parsed["pwd_id"], parsed["passcode"]

        await self._report(None, "🔑 验证分享...")
        st = await self.client.get_stoken(pwd_id, passcode)
        if st.get("code") != 0:
            msg = st.get("message") or f"code={st.get('code')}"
            if st.get("code") == 41008 or "passcode" in msg.lower():
                return {"success": False, "error": f"提取码错误或缺失（{msg}）"}
            return {"success": False, "error": f"分享验证失败: {msg}"}
        stoken = (st.get("data") or {}).get("stoken", "")

        await self._report(None, "📋 获取分享文件列表...")
        detail = await self.client.get_detail(pwd_id, stoken)
        if detail.get("code") != 0:
            return {"success": False, "error": f"列出分享失败: {detail.get('message')}"}
        root = (detail.get("data") or {}).get("list") or []
        if not root:
            return {"success": False, "error": "分享中没有文件"}

        files, tree = [], []
        max_depth = 5

        async def _collect(items, depth=0, into=None):
            if depth >= max_depth:
                return
            for f in items:
                if f.get("dir"):
                    sub = await self.client.get_detail(pwd_id, stoken, f.get("fid", "0"))
                    sub_items = (sub.get("data") or {}).get("list") or []
                    folder = {
                        "name": f.get("file_name") or f.get("fid", "?"),
                        "fid": f.get("fid"),
                        "fid_token": f.get("share_fid_token", ""),
                        "size": int(f.get("size") or 0),
                        "isdir": 1,
                    }
                    sub_flat = []
                    await _collect(sub_items, depth + 1, into=sub_flat)
                    folder["files"] = sub_flat
                    folder["file_count"] = len(sub_flat)
                    (into.append(folder) if into is not None else tree.append(folder))
                else:
                    fid = f.get("fid")
                    if fid:
                        item = {"name": f.get("file_name", "?"), "fid": fid,
                                "fid_token": f.get("share_fid_token", ""),
                                "size": int(f.get("size") or 0), "isdir": 0}
                        files.append(item)
                        (into.append(dict(item)) if into is not None else tree.append(dict(item)))

        await _collect(root)
        if not files:
            return {"success": False, "error": "没有可转存的文件（可能全是空文件夹）"}

        return {
            "success": True, "drive": "quark",
            "files": files, "tree": tree,
            "share_info": {"pwd_id": pwd_id, "stoken": stoken,
                           "share_url": f"https://pan.quark.cn/s/{pwd_id}"},
        }

    async def dlinks_from_cached(self, cached_files: list) -> dict:
        """复用已转存文件直接取链（不重新转存、不需要分享凭证）。"""
        entries = [{"name": f.get("name") or "?", "fid": f.get("fs_id") or f.get("fid"),
                    "size": int(f.get("size") or 0)}
                   for f in cached_files if (f.get("fs_id") or f.get("fid"))]
        if not entries:
            return {"success": False, "error": "该记录缺少文件标识，无法复用，请重新提取", "dlinks": []}
        dlinks, err = await self.client.get_dlinks(entries)
        if not dlinks:
            return {"success": False,
                    "error": f"文件可能已被清理或直链获取失败：{err}", "dlinks": []}
        return {"success": True, "drive": "quark", "dlinks": dlinks, "reused": True}

    async def extract(self, share_text: str, selected_items: list,
                      share_info: dict, progress=None) -> dict:
        """转存选中项并提取直链。"""
        parsed = self.client.parse_share_link(share_text)
        pwd_id = parsed["pwd_id"]
        passcode = parsed.get("passcode", "")
        stoken = share_info.get("stoken", "")
        if not pwd_id or not stoken:
            return {"success": False, "error": "分享信息失效，请重新解析", "dlinks": []}

        save_dir = self.cfg.get("quark_save_dir", "/来自Bot")
        # 前端 selected 统一用 fs_id 键（parse 时 fid→fs_id），此处兼容两种键名
        fid_list = [s.get("fs_id") or s.get("fid") for s in selected_items
                    if (s.get("fs_id") or s.get("fid"))]
        fid_token_list = [s.get("fid_token", "") for s in selected_items
                          if (s.get("fs_id") or s.get("fid"))]
        if not fid_list:
            return {"success": False, "error": "没有选中任何文件", "dlinks": []}

        # ---- 1. 确保目标目录存在 ----
        await self._report(progress, "📁 准备网盘目录...")
        fids = await self.client.get_fids([save_dir])
        if fids and fids[0].get("fid"):
            to_pdir_fid = fids[0]["fid"]
        else:
            mk = await self.client.mkdir(save_dir)
            if mk.get("code") != 0:
                return {"success": False, "error": f"创建目录失败: {mk.get('message')}", "dlinks": []}
            fids = await self.client.get_fids([save_dir])
            to_pdir_fid = fids[0]["fid"] if fids else "0"

        # ---- 2. 转存（token 失效自动刷新重试）----
        await self._report(progress, "📦 转存中...")
        save = await self.client.save_file(fid_list, fid_token_list, to_pdir_fid,
                                           pwd_id, stoken)
        if save.get("code") != 0 and save.get("code") in (41020, 41008):
            # stoken/fid_token 会话级失效（页面停留太久或链接被重新解析过）——
            # 取新 stoken 后单次 BFS 遍历分享树建 fid→fid_token 映射，重试一次
            await self._report(progress, "🔑 刷新分享凭证...")
            st = await self.client.get_stoken(pwd_id, passcode)
            if st.get("code") != 0:
                return {"success": False,
                        "error": f"分享凭证刷新失败: {st.get('message')}", "dlinks": []}
            stoken = (st.get("data") or {}).get("stoken", "")
            need = set(fid_list)
            fid_token_map = {}
            queue, seen = ["0"], {"0"}
            while queue and need - fid_token_map.keys():
                pdir = queue.pop(0)
                d = await self.client.get_detail(pwd_id, stoken, pdir)
                if d.get("code") != 0:
                    continue
                for f in (d.get("data") or {}).get("list") or []:
                    fid = f.get("fid")
                    if f.get("dir"):
                        if fid and fid not in seen:
                            seen.add(fid)
                            queue.append(fid)
                    elif fid in need:
                        fid_token_map[fid] = f.get("share_fid_token", "")
            missing = [fid for fid in fid_list if fid not in fid_token_map]
            if missing:
                return {"success": False, "error": "无法刷新分享凭证（部分文件未找到），请重新解析后再试", "dlinks": []}
            fid_token_list = [fid_token_map.get(fid, "") for fid in fid_list]
            save = await self.client.save_file(fid_list, fid_token_list, to_pdir_fid,
                                               pwd_id, stoken)
        if save.get("code") != 0:
            msg = save.get("message") or f"code={save.get('code')}"
            return {"success": False, "error": f"转存失败: {msg}", "dlinks": []}
        task_id = ((save.get("data") or {}).get("task_id"))
        top_fids = []
        if task_id:
            task = await self.client.query_task(task_id)
            # save_as_top_fids = 本次转存的确切顶层 fid（与 fid_list 顺序对应）——
            # 用它精确圈定本次文件，避免目录里历次提取的旧文件混入
            top_fids = ((task.get("data") or {}).get("save_as") or {}).get("save_as_top_fids") or []

        await self._report(progress, f"✅ 转存完成（{len(fid_list)} 项）")

        # ---- 3. 枚举本次转存的文件 ----
        await self._report(progress, "🔍 收集转存后的文件...")
        fid_set = set(top_fids or fid_list)
        entries = await self.client.collect_dir_files(to_pdir_fid)

        # 把选中的名字映射到已存文件（转存重名时夸克自动改名，按逻辑名匹配）；
        # 只接受属于本次转存 fid（或其子文件）的条目
        want = set()
        for s_ in selected_items:
            if s_.get("isdir"):
                for it in (s_.get("files") or []):
                    want.add(it["name"])
            else:
                want.add(s_["name"])

        def _logical(n: str) -> str:
            # 夸克重名副本形如 "name(1).ext"
            cur = n
            for _ in range(3):
                m = re.match(r"^(.*?)\s*\(\d+\)(\.[^.]*)?$", cur)
                if not m:
                    break
                cur = m.group(1) + (m.group(2) or "")
            return cur

        if top_fids:
            # 有本次转存 fid：目录里的旧文件直接排除。
            # fid_set 含文件夹顶层 fid 时，collect_dir_files 需按目录展开——
            # collect_dir_files 是递归整个目录的，这里改为只对本次 fid 对应的
            # 条目（或其所在子树）收集：遍历目录树，仅取 fid 在 fid_set 内的
            # 文件或「父目录在 fid_set 内」的文件
            async def _collect_by_fids(pdir, out):
                r = await self.client.ls_dir(pdir)
                for item in r.get("data", {}).get("list", []):
                    if item.get("dir"):
                        if item["fid"] in fid_set:
                            sub = await self.client.collect_dir_files(item["fid"])
                            out.extend(sub)
                        else:
                            await _collect_by_fids(item["fid"], out)
                    elif item["fid"] in fid_set:
                        out.append({"name": item.get("file_name", "?"),
                                    "fid": item["fid"],
                                    "size": int(item.get("size") or 0)})
            scoped = []
            await _collect_by_fids(to_pdir_fid, scoped)
            entries = scoped or entries
            matched = [e for e in entries
                       if e["name"] in want or _logical(e["name"]) in {_logical(w) for w in want}]
        else:
            # 无 top_fids（旧接口兜底）：按名字匹配 + 去重
            matched = [e for e in entries
                       if e["name"] in want or _logical(e["name"]) in {_logical(w) for w in want}]
        if not matched:
            return {"success": False, "error": "转存文件匹配失败，请重新提取重试", "dlinks": []}

        # ---- 4. 直链 ----
        await self._report(progress, "🔗 获取夸克直链...")
        dlinks, err = await self.client.get_dlinks(matched)
        if dlinks is None:
            return {"success": False, "error": f"获取直链失败: {err}", "dlinks": []}

        await self._report(progress, f"🎉 提取完成，共 {len(dlinks)} 个文件")
        return {"success": True, "drive": "quark", "dlinks": dlinks,
                "files": [d["name"] for d in dlinks], "save_dir": save_dir}
