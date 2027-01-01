"""夸克 / UC 提取编排：
1. 优先尝试免转存直链（POST /1/clouddrive/file/download 携带 fids_token/pwd_id/stoken），
   不占站长网盘空间、无需清理。
2. 免转存失败或关闭时自动回退：转存到目标目录 → 按 save_as_top_fids 收集 → 取链。

不依赖 OpenList：凭证全部来自夸克 / UC Cookie 本身。
"""
from __future__ import annotations

import asyncio
import re


class QuarkExtractor:
    def __init__(self, client, cfg: dict):
        self.client = client
        self.cfg = cfg
        self.drive = getattr(client, "drive", "quark")
        self.label = "UC" if self.drive == "uc" else "夸克"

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
            hint = "https://drive.uc.cn/s/xxxx" if self.drive == "uc" else "https://pan.quark.cn/s/xxxx"
            return {"success": False, "error": f"未识别到{self.label}分享链接（需形如 {hint}）"}
        pwd_id, passcode = parsed["pwd_id"], parsed["passcode"]
        start_fid = parsed.get("start_fid") or "0"

        await self._report(None, "🔑 验证分享...")
        st = await self.client.get_stoken(pwd_id, passcode)
        if st.get("code") != 0:
            msg = st.get("message") or f"code={st.get('code')}"
            if st.get("code") == 41008 or "passcode" in msg.lower():
                return {"success": False, "error": f"提取码错误或缺失（{msg}）"}
            return {"success": False, "error": f"分享验证失败: {msg}"}
        stoken = (st.get("data") or {}).get("stoken", "")

        await self._report(None, "📋 获取分享文件列表...")
        detail = await self.client.get_detail(pwd_id, stoken, start_fid)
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

        share_url = self.client.profile["share_url_fmt"].format(pwd_id=pwd_id)
        return {
            "success": True, "drive": self.drive,
            "files": files, "tree": tree,
            "share_info": {"pwd_id": pwd_id, "stoken": stoken, "start_fid": start_fid,
                           "share_url": share_url},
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
        return {"success": True, "drive": self.drive, "dlinks": dlinks, "reused": True}

    async def _refresh_fid_tokens(self, pwd_id: str, passcode: str, fid_list: list,
                                  start_fid: str = "0") -> tuple[str, dict | None, str]:
        """重新获取 stoken 并单次 BFS 重建 fid -> share_fid_token 映射。"""
        st = await self.client.get_stoken(pwd_id, passcode)
        if st.get("code") != 0:
            return "", None, f"分享凭证刷新失败: {st.get('message')}"
        stoken = (st.get("data") or {}).get("stoken", "")
        need = set(fid_list)
        fid_token_map = {}
        queue, seen = [start_fid or "0"], {start_fid or "0"}
        if "0" not in seen:
            queue.append("0")
            seen.add("0")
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
        return stoken, fid_token_map, ""

    async def _expand_selected_for_share(self, selected_items: list, pwd_id: str,
                                         stoken: str) -> list[dict]:
        """把选中的文件与文件夹递归展开为平铺文件条目 [{name, fid, fid_token, size}]。"""
        out = []
        seen = set()

        async def _walk_dir(pdir_fid: str, depth: int = 0):
            if depth > 5:
                return
            d = await self.client.get_detail(pwd_id, stoken, pdir_fid)
            if d.get("code") != 0:
                return
            for f in (d.get("data") or {}).get("list") or []:
                fid = f.get("fid")
                if not fid:
                    continue
                if f.get("dir"):
                    await _walk_dir(fid, depth + 1)
                elif fid not in seen:
                    seen.add(fid)
                    out.append({
                        "name": f.get("file_name", "?"),
                        "fid": fid,
                        "fid_token": f.get("share_fid_token", ""),
                        "size": int(f.get("size") or 0),
                    })

        for it in selected_items:
            fid = it.get("fs_id") or it.get("fid")
            if not fid:
                continue
            if it.get("isdir"):
                if it.get("files"):
                    for sub in it["files"]:
                        sfid = sub.get("fs_id") or sub.get("fid")
                        if sfid and not sub.get("isdir") and sfid not in seen:
                            seen.add(sfid)
                            out.append({
                                "name": sub.get("name", "?"),
                                "fid": sfid,
                                "fid_token": sub.get("fid_token", ""),
                                "size": int(sub.get("size") or 0),
                            })
                else:
                    await _walk_dir(fid)
            elif fid not in seen:
                seen.add(fid)
                out.append({
                    "name": it.get("name", "?"),
                    "fid": fid,
                    "fid_token": it.get("fid_token", ""),
                    "size": int(it.get("size") or 0),
                })
        return out

    async def extract(self, share_text: str, selected_items: list,
                      share_info: dict, progress=None) -> dict:
        """优先免转存直链；失败或关闭时自动回退到转存 + 取链。"""
        parsed = self.client.parse_share_link(share_text)
        pwd_id = parsed["pwd_id"] or share_info.get("pwd_id", "")
        passcode = parsed.get("passcode", "")
        stoken = share_info.get("stoken", "")
        start_fid = parsed.get("start_fid") or share_info.get("start_fid") or "0"
        if not pwd_id or not stoken:
            return {"success": False, "error": "分享信息失效，请重新解析", "dlinks": []}

        fid_list = [s.get("fs_id") or s.get("fid") for s in selected_items
                    if (s.get("fs_id") or s.get("fid"))]
        fid_token_list = [s.get("fid_token", "") for s in selected_items
                          if (s.get("fs_id") or s.get("fid"))]
        if not fid_list:
            return {"success": False, "error": "没有选中任何文件", "dlinks": []}

        # ---- 0. 优先免转存直链 ----
        transfer_free_enabled = bool(self.cfg.get("quark_transfer_free", True))
        if transfer_free_enabled:
            await self._report(progress, f"⚡ 正在尝试{self.label}免转存直链...")
            flat_entries = await self._expand_selected_for_share(selected_items, pwd_id, stoken)
            if flat_entries and all(e.get("fid_token") for e in flat_entries):
                dlinks, err, err_code = await self.client.get_share_dlinks(
                    flat_entries, pwd_id, stoken
                )
                if not dlinks and err_code in (41020, 41008):
                    await self._report(progress, "🔑 刷新分享凭证...")
                    new_stoken, token_map, ref_err = await self._refresh_fid_tokens(
                        pwd_id, passcode, [e["fid"] for e in flat_entries], start_fid
                    )
                    if not ref_err and token_map and all(e["fid"] in token_map for e in flat_entries):
                        stoken = new_stoken
                        for e in flat_entries:
                            e["fid_token"] = token_map[e["fid"]]
                        dlinks, err, err_code = await self.client.get_share_dlinks(
                            flat_entries, pwd_id, stoken
                        )
                if dlinks:
                    await self._report(progress, f"🎉 免转存提取完成，共 {len(dlinks)} 个文件")
                    return {
                        "success": True,
                        "drive": self.drive,
                        "dlinks": dlinks,
                        "files": [d["name"] for d in dlinks],
                        "transfer_free": True,
                        "save_dir": "",
                    }
                print(f"[{self.drive}] 免转存直链失败（{err}），自动回退转存模式", flush=True)

        # ---- 1. 回退转存：确保目标目录存在 ----
        save_dir_key = "uc_save_dir" if self.drive == "uc" else "quark_save_dir"
        save_dir = self.cfg.get(save_dir_key, "/来自Bot")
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
            await self._report(progress, "🔑 刷新分享凭证...")
            new_stoken, fid_token_map, ref_err = await self._refresh_fid_tokens(
                pwd_id, passcode, fid_list, start_fid
            )
            if ref_err:
                return {"success": False, "error": ref_err, "dlinks": []}
            missing = [fid for fid in fid_list if fid not in fid_token_map]
            if missing:
                return {"success": False, "error": "无法刷新分享凭证（部分文件未找到），请重新解析后再试", "dlinks": []}
            stoken = new_stoken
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
            top_fids = ((task.get("data") or {}).get("save_as") or {}).get("save_as_top_fids") or []

        await self._report(progress, f"✅ 转存完成（{len(fid_list)} 项）")

        # ---- 3. 枚举本次转存的文件 ----
        await self._report(progress, "🔍 收集转存后的文件...")
        fid_set = set(top_fids or fid_list)
        entries = await self.client.collect_dir_files(to_pdir_fid)

        want = set()
        for s_ in selected_items:
            if s_.get("isdir"):
                for it in (s_.get("files") or []):
                    want.add(it["name"])
            else:
                want.add(s_["name"])

        def _logical(n: str) -> str:
            cur = n
            for _ in range(3):
                m = re.match(r"^(.*?)\s*\(\d+\)(\.[^.]*)?$", cur)
                if not m:
                    break
                cur = m.group(1) + (m.group(2) or "")
            return cur

        if top_fids:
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
            matched = [e for e in entries
                       if e["name"] in want or _logical(e["name"]) in {_logical(w) for w in want}]
        if not matched:
            return {"success": False, "error": "转存文件匹配失败，请重新提取重试", "dlinks": []}

        # ---- 4. 直链 ----
        await self._report(progress, f"🔗 获取{self.label}直链...")
        dlinks, err = await self.client.get_dlinks(matched)
        if dlinks is None:
            return {"success": False, "error": f"获取直链失败: {err}", "dlinks": []}

        await self._report(progress, f"🎉 提取完成，共 {len(dlinks)} 个文件")
        return {"success": True, "drive": self.drive, "dlinks": dlinks,
                "files": [d["name"] for d in dlinks], "transfer_free": False,
                "save_dir": save_dir}
