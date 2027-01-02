"""GitHub 版本检测与安全在线更新模块（零第三方依赖）。

安全边界：
- 仅覆盖白名单代码路径（app/、run.py、requirements.txt、CHANGELOG.md、README.md）
- 永不触碰 data/（config.json、hub.db）与任何本地未纳管运行数据
- 更新前逐个校验压缩包条目（防目录穿越 / 拒绝符号链接与硬链接）并做 py_compile 语法检查
- 自动保留 app/static/webdl-direct-helper.user.js 中已部署的自定义 @match / @updateURL / @downloadURL
- 若 requirements.txt 有变化先执行 pip install；失败立即中止且不覆盖线上代码
- 更新前将当前代码备份到 /tmp/webdl_update_backup.tar.gz；写入完成后优雅退出触发容器重启
"""
from __future__ import annotations

import io
import json
import os
import py_compile
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request

from .config import BASE_DIR, DATA_DIR
from .version import APP_VERSION, GITHUB_REPO

_CACHE_TTL = 600  # 10 分钟内存缓存，避免频繁触发 GitHub 未认证限流
_MAX_TAR_BYTES = 50 * 1024 * 1024  # 50 MB 上限
_BACKUP_PATH = os.path.join(tempfile.gettempdir(), "webdl_update_backup.tar.gz")
_LAST_UPDATE_FILE = os.path.join(DATA_DIR, ".last_update.json")
_WHITELIST_FILES = ("run.py", "requirements.txt", "CHANGELOG.md", "README.md")
_WHITELIST_DIRS = ("app",)
_USERJS_REL = os.path.join("app", "static", "webdl-direct-helper.user.js")
_PLACEHOLDER_MARKERS = ("your-domain", "example.com", "example.org", "example.net", "<your", "替换为")

_check_lock = threading.Lock()
_update_lock = threading.Lock()
_cache: dict = {"key": "", "ts": 0.0, "data": None}
_state: dict = {
    "updating": False,
    "phase": "idle",  # idle | downloading | verifying | installing_deps | applying | restarting | error | done
    "message": "",
    "target_version": "",
    "current_version": APP_VERSION,
    "last_error": "",
    "started_at": 0,
    "finished_at": 0,
}


def parse_semver(version: str) -> tuple[int, ...]:
    """将 'v1.4.0' / '1.5.2-beta.1' 转为数字元组用于比较。"""
    s = (version or "").strip()
    if s.lower().startswith("v"):
        s = s[1:]
    m = re.match(r"^(\d+(?:\.\d+)*)", s)
    if not m:
        return ()
    return tuple(int(p) for p in m.group(1).split("."))


def is_newer(remote: str, current: str = APP_VERSION) -> bool:
    rt = parse_semver(remote)
    ct = parse_semver(current)
    if not rt or not ct:
        return False
    width = max(len(rt), len(ct))
    rt += (0,) * (width - len(rt))
    ct += (0,) * (width - len(ct))
    return rt > ct


def _normalize_tag(tag: str) -> str:
    t = (tag or "").strip()
    if not t:
        return ""
    return t if t.startswith("v") else f"v{t}"


def _read_last_update() -> dict:
    try:
        if os.path.exists(_LAST_UPDATE_FILE):
            with open(_LAST_UPDATE_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            if isinstance(d, dict):
                return d
    except Exception:
        pass
    return {}


def _write_last_update(info: dict):
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        tmp = _LAST_UPDATE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(info, f, ensure_ascii=False, indent=2)
        os.replace(tmp, _LAST_UPDATE_FILE)
    except Exception:
        pass


def _build_headers(github_token: str = "", accept: str = "application/vnd.github+json") -> dict:
    h = {
        "User-Agent": f"baidu-directlink-web/{APP_VERSION}",
        "Accept": accept,
    }
    tok = (github_token or os.environ.get("GITHUB_TOKEN") or "").strip()
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    return h


def _http_get_json(url: str, github_token: str = "", timeout: int = 12):
    req = urllib.request.Request(url, headers=_build_headers(github_token))
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _http_download_bytes(url: str, github_token: str = "", timeout: int = 60, max_bytes: int = _MAX_TAR_BYTES) -> bytes:
    req = urllib.request.Request(url, headers=_build_headers(github_token, accept="application/octet-stream,*/*"))
    buf = io.BytesIO()
    total = 0
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise RuntimeError(f"更新包超过大小限制（>{max_bytes // (1024 * 1024)} MB）")
            buf.write(chunk)
    return buf.getvalue()


def _valid_repo(repo: str) -> str:
    r = (repo or GITHUB_REPO).strip().strip("/")
    if not re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", r):
        raise ValueError("github_repo 格式必须为 owner/repo")
    return r


def check_update(repo: str = "", force: bool = False, github_token: str = "") -> dict:
    """检查 GitHub 最新 Release / Tag（默认 10 分钟缓存）。"""
    repo_clean = _valid_repo(repo or GITHUB_REPO)
    now = time.time()
    cache_key = repo_clean
    if not force:
        with _check_lock:
            if _cache["data"] and _cache["key"] == cache_key and (now - _cache["ts"]) < _CACHE_TTL:
                out = dict(_cache["data"])
                out["updating"] = bool(_state["updating"])
                out["phase"] = _state["phase"]
                out["cached"] = True
                return out

    with _check_lock:
        if not force and _cache["data"] and _cache["key"] == cache_key and (time.time() - _cache["ts"]) < _CACHE_TTL:
            out = dict(_cache["data"])
            out["updating"] = bool(_state["updating"])
            out["phase"] = _state["phase"]
            out["cached"] = True
            return out

        result = {
            "repo": repo_clean,
            "current_version": _normalize_tag(APP_VERSION),
            "latest_version": "",
            "latest_tag": "",
            "has_update": False,
            "source": "",
            "release_url": f"https://github.com/{repo_clean}/releases",
            "release_notes": "",
            "published_at": "",
            "tarball_url": "",
            "checked_at": int(time.time()),
            "error": "",
            "last_update": _read_last_update(),
            "cached": False,
        }

        try:
            rel = None
            try:
                rel = _http_get_json(f"https://api.github.com/repos/{repo_clean}/releases/latest", github_token)
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
            if isinstance(rel, dict) and rel.get("tag_name"):
                tag = str(rel["tag_name"]).strip()
                result.update({
                    "latest_version": _normalize_tag(tag),
                    "latest_tag": tag,
                    "source": "release",
                    "release_url": str(rel.get("html_url") or f"https://github.com/{repo_clean}/releases/tag/{tag}"),
                    "release_notes": str(rel.get("body") or "")[:4000],
                    "published_at": str(rel.get("published_at") or ""),
                    "tarball_url": str(rel.get("tarball_url") or f"https://codeload.github.com/{repo_clean}/tar.gz/refs/tags/{tag}"),
                })
            else:
                tags = _http_get_json(f"https://api.github.com/repos/{repo_clean}/tags?per_page=15", github_token)
                candidates = []
                if isinstance(tags, list):
                    for t in tags:
                        name = str((t or {}).get("name") or "").strip()
                        sv = parse_semver(name)
                        if name and sv:
                            candidates.append((sv, name, str((t or {}).get("tarball_url") or "")))
                if not candidates:
                    raise RuntimeError("未找到可用的版本 Tag 或 Release")
                candidates.sort(key=lambda x: x[0], reverse=True)
                _, best_tag, tb_url = candidates[0]
                result.update({
                    "latest_version": _normalize_tag(best_tag),
                    "latest_tag": best_tag,
                    "source": "tag",
                    "release_url": f"https://github.com/{repo_clean}/releases/tag/{best_tag}",
                    "release_notes": "",
                    "published_at": "",
                    "tarball_url": tb_url or f"https://codeload.github.com/{repo_clean}/tar.gz/refs/tags/{best_tag}",
                })

            result["has_update"] = is_newer(result["latest_tag"], APP_VERSION)
            _cache["key"] = cache_key
            _cache["ts"] = time.time()
            _cache["data"] = dict(result)
        except urllib.error.HTTPError as e:
            if e.code == 403:
                result["error"] = "GitHub API 限流（403），请稍后再试或在 config.json 配置 github_token"
            else:
                result["error"] = f"GitHub API 返回 HTTP {e.code}"
        except Exception as e:
            result["error"] = f"检测更新失败：{e}"

        result["updating"] = bool(_state["updating"])
        result["phase"] = _state["phase"]
        return result


def get_status() -> dict:
    out = dict(_state)
    out["current_version"] = _normalize_tag(APP_VERSION)
    out["last_update"] = _read_last_update()
    return out


def _is_placeholder(line: str) -> bool:
    low = (line or "").lower()
    return any(m in low for m in _PLACEHOLDER_MARKERS)


def preserve_userscript_headers(old_text: str, new_text: str) -> str:
    """保留线上已部署油猴脚本的真实 @match / @updateURL / @downloadURL，其余以新版本为准。"""
    block_re = re.compile(r"(// ==UserScript==\r?\n)(.*?)(// ==/UserScript==)", re.DOTALL)
    m_old = block_re.search(old_text or "")
    m_new = block_re.search(new_text or "")
    if not m_old or not m_new:
        return new_text

    def _collect(body: str, directive: str) -> list[str]:
        pat = re.compile(rf"^//\s*@{directive}\s+.+$", re.IGNORECASE)
        lines = []
        for ln in body.splitlines():
            if pat.match(ln.strip()) and not _is_placeholder(ln):
                lines.append(ln.rstrip())
        return lines

    kept_by_dir = {}
    for d in ("match", "updateURL", "downloadURL"):
        kept = _collect(m_old.group(2), d)
        if kept:
            kept_by_dir[d] = kept
    if not kept_by_dir:
        return new_text

    new_lines = m_new.group(2).splitlines()
    for d, kept in kept_by_dir.items():
        pat = re.compile(rf"^//\s*@{d}\s+.+$", re.IGNORECASE)
        replaced = False
        out_lines = []
        for ln in new_lines:
            if pat.match(ln.strip()):
                if not replaced:
                    out_lines.extend(kept)
                    replaced = True
                # 丢弃新包中的旧/占位行
                continue
            out_lines.append(ln)
        if not replaced:
            out_lines.extend(kept)
        new_lines = out_lines

    rebuilt = m_new.group(1) + "\n".join(new_lines) + "\n" + m_new.group(3)
    return new_text[:m_new.start()] + rebuilt + new_text[m_new.end():]


def _set_state(phase: str, message: str = "", error: str = "", updating: bool | None = None,
               target_version: str | None = None):
    if updating is not None:
        _state["updating"] = updating
    _state["phase"] = phase
    _state["message"] = message
    _state["last_error"] = error
    if target_version is not None:
        _state["target_version"] = target_version
    if phase in ("done", "error"):
        _state["finished_at"] = int(time.time())


def _safe_extract_tarball(raw_bytes: bytes, dest_dir: str) -> str:
    """安全解压 GitHub tarball，返回顶层源码目录。"""
    dest_real = os.path.realpath(dest_dir)
    with tarfile.open(fileobj=io.BytesIO(raw_bytes), mode="r:gz") as tf:
        members = tf.getmembers()
        if not members:
            raise RuntimeError("更新包为空")
        for m in members:
            if m.issym() or m.islnk() or m.isdev():
                raise RuntimeError(f"更新包包含不安全条目：{m.name}")
            if m.name.startswith("/") or ".." in m.name.replace("\\", "/").split("/"):
                raise RuntimeError(f"更新包路径非法：{m.name}")
            target = os.path.realpath(os.path.join(dest_dir, m.name))
            if target != dest_real and not target.startswith(dest_real + os.sep):
                raise RuntimeError(f"更新包路径越界：{m.name}")
        tf.extractall(dest_dir, members=members)
    entries = [os.path.join(dest_dir, e) for e in os.listdir(dest_dir)]
    dirs = [e for e in entries if os.path.isdir(e)]
    if len(dirs) == 1:
        return dirs[0]
    return dest_dir


def _collect_whitelist_files(src_root: str) -> list[str]:
    """收集白名单内的相对文件路径（POSIX 风格转本地）。"""
    rels: list[str] = []
    for name in _WHITELIST_FILES:
        p = os.path.join(src_root, name)
        if os.path.isfile(p):
            rels.append(name)
    for dname in _WHITELIST_DIRS:
        dpath = os.path.join(src_root, dname)
        if not os.path.isdir(dpath):
            continue
        for root, dirs, files in os.walk(dpath):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            for fn in files:
                if fn.endswith((".pyc", ".pyo")):
                    continue
                full = os.path.join(root, fn)
                rel = os.path.relpath(full, src_root)
                rels.append(rel)
    return rels


def _create_backup(base_dir: str, out_path: str):
    """备份当前白名单代码文件，便于异常时人工回滚。"""
    tmp = out_path + ".tmp"
    with tarfile.open(tmp, "w:gz") as tf:
        for name in _WHITELIST_FILES:
            p = os.path.join(base_dir, name)
            if os.path.isfile(p):
                tf.add(p, arcname=name)
        for dname in _WHITELIST_DIRS:
            dpath = os.path.join(base_dir, dname)
            if not os.path.isdir(dpath):
                continue
            for root, dirs, files in os.walk(dpath):
                dirs[:] = [d for d in dirs if d != "__pycache__"]
                for fn in files:
                    if fn.endswith((".pyc", ".pyo")):
                        continue
                    full = os.path.join(root, fn)
                    tf.add(full, arcname=os.path.relpath(full, base_dir))
    os.replace(tmp, out_path)


def _atomic_copy_file(src: str, dst: str):
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + ".upd_tmp"
    with open(src, "rb") as rf:
        data = rf.read()
    with open(tmp, "wb") as wf:
        wf.write(data)
    os.replace(tmp, dst)


def _purge_pycache(app_dir: str):
    for root, dirs, _ in os.walk(app_dir):
        if "__pycache__" in dirs:
            shutil.rmtree(os.path.join(root, "__pycache__"), ignore_errors=True)
            dirs.remove("__pycache__")


def _schedule_restart(delay_sec: float = 1.5):
    def _do():
        time.sleep(delay_sec)
        if os.path.exists("/.dockerenv"):
            print("[updater] 退出进程，等待 Docker restart: always 拉起新版本…", flush=True)
            os._exit(0)
        print("[updater] 非容器环境，正在热重启进程…", flush=True)
        os.execv(sys.executable, [sys.executable] + sys.argv)

    t = threading.Thread(target=_do, daemon=True, name="webdl-restart")
    t.start()


def apply_update_sync(repo: str, target_tag: str, tarball_url: str, github_token: str = "",
                      restart: bool = True, base_dir: str = BASE_DIR) -> dict:
    """执行完整更新流程（供后台线程或单元测试调用）。"""
    repo_clean = _valid_repo(repo)
    tag_clean = _normalize_tag(target_tag)
    if not tarball_url:
        tarball_url = f"https://codeload.github.com/{repo_clean}/tar.gz/refs/tags/{target_tag}"

    with tempfile.TemporaryDirectory(prefix="webdl_upd_") as tmpdir:
        _set_state("downloading", f"正在下载 {tag_clean} 更新包…", "", True, tag_clean)
        raw = _http_download_bytes(tarball_url, github_token)

        _set_state("verifying", "正在解压并校验更新包…")
        src_root = _safe_extract_tarball(raw, tmpdir)

        if not os.path.isfile(os.path.join(src_root, "app", "main.py")) or not os.path.isfile(os.path.join(src_root, "run.py")):
            raise RuntimeError("更新包缺少 app/main.py 或 run.py，已中止更新")

        rels = _collect_whitelist_files(src_root)
        if not rels:
            raise RuntimeError("更新包白名单内没有可更新文件")

        # 语法预检：所有 .py 文件必须通过 py_compile
        for rel in rels:
            if rel.endswith(".py"):
                py_compile.compile(os.path.join(src_root, rel), doraise=True)

        # 若 requirements.txt 有变化，先装依赖
        new_req = os.path.join(src_root, "requirements.txt")
        cur_req = os.path.join(base_dir, "requirements.txt")
        if os.path.isfile(new_req):
            new_req_txt = open(new_req, "r", encoding="utf-8", errors="ignore").read().strip()
            cur_req_txt = open(cur_req, "r", encoding="utf-8", errors="ignore").read().strip() if os.path.isfile(cur_req) else ""
            if new_req_txt != cur_req_txt:
                _set_state("installing_deps", "检测到依赖变化，正在安装 Python 依赖…")
                proc = subprocess.run(
                    [sys.executable, "-m", "pip", "install", "--no-cache-dir", "-r", new_req],
                    capture_output=True, text=True, timeout=180,
                )
                if proc.returncode != 0:
                    raise RuntimeError(f"依赖安装失败（code={proc.returncode}）：{(proc.stderr or proc.stdout)[-300:]}")

        # 保留线上油猴脚本自定义域名
        src_userjs = os.path.join(src_root, _USERJS_REL)
        cur_userjs = os.path.join(base_dir, _USERJS_REL)
        if os.path.isfile(src_userjs) and os.path.isfile(cur_userjs):
            old_js = open(cur_userjs, "r", encoding="utf-8").read()
            new_js = open(src_userjs, "r", encoding="utf-8").read()
            merged_js = preserve_userscript_headers(old_js, new_js)
            if merged_js != new_js:
                with open(src_userjs, "w", encoding="utf-8", newline="\n") as wf:
                    wf.write(merged_js)

        _set_state("applying", f"正在备份当前版本并写入 {len(rels)} 个文件…")
        if base_dir == BASE_DIR:
            try:
                _create_backup(base_dir, _BACKUP_PATH)
            except Exception as e:
                print(f"[updater] 备份失败（继续尝试更新）: {e}", flush=True)

        for rel in rels:
            _atomic_copy_file(os.path.join(src_root, rel), os.path.join(base_dir, rel))
        _purge_pycache(os.path.join(base_dir, "app"))

        info = {
            "from_version": _normalize_tag(APP_VERSION),
            "to_version": tag_clean,
            "updated_at": int(time.time()),
            "file_count": len(rels),
        }
        if base_dir == BASE_DIR:
            _write_last_update(info)
            with _check_lock:
                _cache["ts"] = 0.0
                _cache["data"] = None

        if restart:
            _set_state("restarting", f"已更新至 {tag_clean}，正在重启服务…", "", True, tag_clean)
            _schedule_restart(1.5)
        else:
            _set_state("done", f"已更新至 {tag_clean}", "", False, tag_clean)
        return info


def start_update(repo: str = "", force: bool = False, github_token: str = "") -> dict:
    """校验最新版本并在后台线程启动在线更新。"""
    if not _update_lock.acquire(blocking=False):
        return {"success": False, "error": "正在更新中，请勿重复点击"}
    try:
        info = check_update(repo=repo, force=True, github_token=github_token)
        if info.get("error"):
            _update_lock.release()
            return {"success": False, "error": info["error"]}
        if not info.get("has_update") and not force:
            _update_lock.release()
            return {"success": False, "error": f"当前已是最新版本（{info['current_version']}）"}
        target_tag = info.get("latest_tag") or ""
        tarball_url = info.get("tarball_url") or ""
        if not target_tag:
            _update_lock.release()
            return {"success": False, "error": "未获取到目标版本 Tag"}

        _state["started_at"] = int(time.time())
        _state["finished_at"] = 0
        _set_state("downloading", f"准备下载 {_normalize_tag(target_tag)}…", "", True, _normalize_tag(target_tag))

        def _worker():
            try:
                apply_update_sync(repo or GITHUB_REPO, target_tag, tarball_url, github_token, restart=True)
            except Exception as e:
                print(f"[updater] 更新失败: {e}", flush=True)
                _set_state("error", f"更新失败：{e}", str(e), False, _normalize_tag(target_tag))
            finally:
                try:
                    _update_lock.release()
                except RuntimeError:
                    pass

        threading.Thread(target=_worker, daemon=True, name="webdl-updater").start()
        return {
            "success": True,
            "started": True,
            "target_version": _normalize_tag(target_tag),
            "current_version": _normalize_tag(APP_VERSION),
        }
    except Exception as e:
        try:
            _update_lock.release()
        except RuntimeError:
            pass
        return {"success": False, "error": str(e)}
