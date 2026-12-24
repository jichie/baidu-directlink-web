"""提取编排：转存 → 扫描 → 直链 → 移动 → 清理（移植自插件 _scan_and_dlinks / _run_dlinks）。

把插件里 yield 消息的异步生成器改成返回结构化结果，进度通过回调上报。
"""
from __future__ import annotations

import asyncio
import time

from .baidu_client import BaiduClient


class Extractor:
    def __init__(self, client: BaiduClient, cfg: dict):
        self.client = client
        self.cfg = cfg

    async def _report(self, progress, text: str):
        if progress:
            try:
                progress(text)
            except Exception:
                pass

    async def extract(self, share_text: str, selected_items: list, share_info: dict,
                      progress=None) -> dict:
        """对已选中的条目执行转存+提取直链，返回 {success, dlinks, error, files}。"""
        parsed = self.client.parse_share_link(share_text)
        surl, pwd = parsed["surl"], parsed["pwd"]

        # ---- 1. 转存 ----
        await self._report(progress, "📦 转存中...")
        loop = asyncio.get_running_loop()
        tr = await loop.run_in_executor(
            None, self.client.transfer_files, surl, pwd, selected_items, share_info
        )
        if not tr.get("success"):
            return {"success": False, "error": tr.get("error", "转存失败"), "dlinks": []}

        save_dir = tr.get("save_dir", self.client.save_dir)
        transfer_files = tr.get("files", [])

        await self._report(progress, f"✅ 转存成功（{len(transfer_files)} 项）")

        # 把文件夹名展开为内部文件相对路径（用 share_info 的 tree）
        expanded = self._expand_folders(transfer_files, share_info)
        if expanded != transfer_files:
            transfer_files = expanded

        # ---- 2. 扫描 + 取链（失败自动重试，处理网盘同步延迟）----
        # 转存刚提交时文件可能还没出现在网盘列表里；先等 3 秒扫描，未取到链
        # 再等 5/8 秒重试。cutoff_time 固定为本次请求开始时间，重试不会漏文件。
        cutoff_time = int(time.time()) - 300
        files, dlinks = [], []
        for attempt, delay in enumerate((3, 5, 8)):
            if attempt:
                await self._report(progress, "⏳ 网盘同步中，重试获取直链...")
            await asyncio.sleep(delay)
            files, dlinks, save_dir = await self._scan_and_dlinks(
                transfer_files, save_dir, cutoff_time
            )
            if dlinks:
                break
            if not self.client.access_token:
                break   # 没拿到 token，继续等网盘同步没有意义

        # ---- 4. 整理（移动 + 清理空日期目录）----
        if dlinks:
            await self._report(progress, "📁 整理网盘目录...")
            if (save_dir != self.client.save_dir
                    and not save_dir.startswith(self.client.save_dir)
                    and "/sharelink" not in save_dir):
                await loop.run_in_executor(
                    None, self.client.move_single_dir, save_dir, self.client.save_dir
                )
            await loop.run_in_executor(
                None, self.client.move_sharelink_dir, self.client.save_dir
            )
            if save_dir and (save_dir != self.client.save_dir
                             and "/sharelink" not in save_dir):
                await loop.run_in_executor(
                    None, self.client.cleanup_date_dirs, save_dir, self.client.access_token
                )

        if not dlinks:
            found = any(it.get("fs_id") for it in files)
            if not self.client.access_token:
                err = "未能获取直链：OpenList 未连接或 access_token 获取失败，请检查 OpenList 配置"
            elif not found:
                err = "转存已提交，但未在网盘找到文件（可能是同步延迟），请稍后重试"
            else:
                err = "已找到文件但获取直链失败（可能触发网盘风控），请稍后重试"
            return {"success": False, "error": err, "dlinks": [], "files": files}

        await self._report(progress, f"🎉 提取完成，共 {len(dlinks)} 个文件")
        return {"success": True, "dlinks": dlinks, "files": files, "save_dir": save_dir}

    async def _scan_and_dlinks(self, transfer_files: list, save_dir: str,
                               cutoff_time: int):
        """扫描本次转存结果并按 fs_id / 文件名取链；返回 (files, dlinks, save_dir)。"""
        loop = asyncio.get_running_loop()
        files = []
        was_cached = bool(self.client.access_token and
                          time.time() < self.client._token_expire)

        token_ok = await self.client.refresh_access_token()
        if token_ok and self.client.access_token:
            at = self.client.access_token
            files, final_dir = await loop.run_in_executor(
                None, self.client.scan_files, at,
                transfer_files if transfer_files else None,
                self.client.save_dir, save_dir, cutoff_time,
            )
            if final_dir:
                save_dir = final_dir

        # 缓存 token 失效重试（同插件）
        if not files and was_cached and transfer_files:
            self.client.invalidate_token()
            was_cached = False
            token_ok = await self.client.refresh_access_token()
            if token_ok and self.client.access_token:
                at = self.client.access_token
                files, final_dir = await loop.run_in_executor(
                    None, self.client.scan_files, at,
                    transfer_files if transfer_files else None,
                    self.client.save_dir, save_dir, cutoff_time,
                )
                if final_dir:
                    save_dir = final_dir

        # 兜底：按原始文件名拼路径（同插件）；files 统一为 [{path, fs_id}]
        if not files:
            files = [{"path": f"{save_dir}/{fn}", "fs_id": None, "mtime": 0}
                     for fn in transfer_files]
        else:
            matched = set()
            for it in files:
                b = it["path"].rsplit("/", 1)[-1]
                matched.add(b)
                matched.add(self.client._strip_dup_suffix(b))
            missing = [fn for fn in transfer_files if fn not in matched]
            if missing:
                files = files + [{"path": f"{save_dir}/{fn}", "fs_id": None, "mtime": 0}
                                 for fn in missing]

        dlinks = []
        if self.client.access_token:
            exact = all(it.get("fs_id") for it in files)
            search_dirs = None
            name_list = None
            if not exact:
                dirs = {self.client.save_dir}
                for it in files:
                    parts = it["path"].strip("/").split("/")
                    if len(parts) > 1:
                        dirs.add("/" + "/".join(parts[:-1]))
                search_dirs = list(dirs)
                name_list = [it["path"].rsplit("/", 1)[-1] for it in files]

            def _fetch(allow_fallback: bool):
                if exact:
                    return self.client.get_dlinks(None, None, None, files, allow_fallback=allow_fallback)
                return self.client.get_dlinks(search_dirs, name_list, allow_fallback=allow_fallback)

            dlinks = await loop.run_in_executor(None, _fetch, not was_cached)
            # 主端点遇过期/9019 会主动 invalidate_token()；缓存 token 失败则强制刷新后再重试一次
            if not dlinks and (was_cached or not self.client.access_token):
                if was_cached:
                    self.client.invalidate_token()
                if await self.client.refresh_access_token() and self.client.access_token:
                    dlinks = await loop.run_in_executor(None, _fetch, True)
        return files, dlinks or [], save_dir

    async def dlinks_from_cached(self, cached_files: list) -> dict:
        """复用已转存文件直接取链（不重新转存）。

        cached_files: [{name, fs_id, path, size}]；fs_id 在账号内长期稳定，
        文件仍在我们网盘里（保留期内）即可直接取新直链。
        """
        loop = asyncio.get_running_loop()
        was_cached = bool(self.client.access_token and
                          time.time() < self.client._token_expire)
        if not await self.client.refresh_access_token() or not self.client.access_token:
            return {"success": False, "error": "OpenList 未连接或 access_token 获取失败，请稍后重试",
                    "dlinks": []}
        entries = [{"path": f.get("path") or f"/{f.get('name','')}",
                    "fs_id": f.get("fs_id")} for f in cached_files if f.get("fs_id")]
        if not entries:
            return {"success": False, "error": "该记录缺少文件标识，无法复用，请重新提取", "dlinks": []}
        dlinks = await loop.run_in_executor(
            None, lambda: self.client.get_dlinks(None, None, None, entries, allow_fallback=not was_cached)
        )
        if not dlinks and (was_cached or not self.client.access_token):
            if was_cached:
                self.client.invalidate_token()
            if await self.client.refresh_access_token() and self.client.access_token:
                dlinks = await loop.run_in_executor(
                    None, lambda: self.client.get_dlinks(None, None, None, entries, allow_fallback=True)
                )
        if not dlinks:
            return {"success": False,
                    "error": "文件可能已被清理或直链获取失败，请重新提取", "dlinks": []}
        return {"success": True, "dlinks": dlinks, "reused": True}

    def _expand_folders(self, transfer_files: list, share_info: dict) -> list:
        """文件夹整体转存时，返回的是文件夹名；展开为内部文件相对路径。"""
        tree = share_info.get("tree") if share_info else None
        if not tree:
            return transfer_files
        folder_map = {}

        def _collect(items):
            for it in items:
                if it.get("isdir"):
                    folder_map[it["name"]] = _find_folder(tree, it["name"]) or []
                    _collect(it.get("files") or [])

        def _find_folder(t, folder_name, prefix=""):
            for it in t:
                if it.get("isdir"):
                    full = prefix + it["name"]
                    if it["name"] == folder_name:
                        return [f"{full}/{f.get('name', '')}" for f in (it.get("files") or [])
                                if not f.get("isdir")]
                    sub = _find_folder(it.get("files") or [], folder_name, full + "/")
                    if sub:
                        return sub
            return []

        _collect(tree)
        expanded = []
        for fn in transfer_files:
            if fn in folder_map and folder_map[fn]:
                expanded.extend(folder_map[fn])
            else:
                expanded.append(fn)
        return expanded
