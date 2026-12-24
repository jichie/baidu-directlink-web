"""SQLite 数据层：用户 / 一次性验证码 / 提取记录。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid

_DB_PATH = None


def init_db(db_path: str):
    global _DB_PATH
    _DB_PATH = db_path
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    with _conn() as c:
        try:
            c.execute("ALTER TABLE otp_codes ADD COLUMN extracted_at INTEGER DEFAULT 0")
        except Exception:
            pass
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                is_admin INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                note TEXT DEFAULT '',
                created_at INTEGER NOT NULL,
                last_login_at INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS otp_codes (
                code TEXT PRIMARY KEY,
                created_by TEXT NOT NULL,
                note TEXT DEFAULT '',
                created_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                used_at INTEGER DEFAULT 0,
                used_by TEXT DEFAULT '',
                extracted_at INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS extract_records (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                share_url TEXT NOT NULL,
                status TEXT NOT NULL,           -- ok / failed / expired-link
                file_count INTEGER DEFAULT 0,
                file_names TEXT DEFAULT '[]',
                error TEXT DEFAULT '',
                created_at INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS transfer_cache (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                drive TEXT NOT NULL,            -- baidu / quark
                share_url TEXT NOT NULL,
                save_dir TEXT DEFAULT '',
                files TEXT NOT NULL,            -- JSON [{name, fs_id, path, size}]
                created_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_transfer_cache_user
                ON transfer_cache (username, created_at DESC);
            """
        )


def _conn():
    return sqlite3.connect(_DB_PATH)


def _row_dict(cursor, row):
    return {d[0]: row[i] for i, d in enumerate(cursor.description)}


# ---------------- 用户 ----------------

def create_user(username: str, password_hash: str, is_admin: bool = False, note: str = "") -> bool:
    with _conn() as c:
        try:
            c.execute(
                "INSERT INTO users (id, username, password_hash, is_admin, enabled, note, created_at) "
                "VALUES (?,?,?,?,1,?,?)",
                (uuid.uuid4().hex, username, password_hash, int(is_admin), note, int(time.time())),
            )
            return True
        except sqlite3.IntegrityError:
            return False


def get_user(username: str):
    with _conn() as c:
        cur = c.execute("SELECT * FROM users WHERE username=?", (username,))
        row = cur.fetchone()
        return _row_dict(cur, row) if row else None


def list_users():
    with _conn() as c:
        cur = c.execute(
            "SELECT id, username, is_admin, enabled, note, created_at, last_login_at FROM users ORDER BY created_at"
        )
        return [_row_dict(cur, r) for r in cur.fetchall()]


def update_user(username: str, *, password_hash: str = None, enabled: bool = None,
                note: str = None, last_login: bool = False):
    sets, vals = [], []
    if password_hash is not None:
        sets.append("password_hash=?"); vals.append(password_hash)
    if enabled is not None:
        sets.append("enabled=?"); vals.append(int(enabled))
    if note is not None:
        sets.append("note=?"); vals.append(note)
    if last_login:
        sets.append("last_login_at=?"); vals.append(int(time.time()))
    if not sets:
        return
    vals.append(username)
    with _conn() as c:
        c.execute(f"UPDATE users SET {', '.join(sets)} WHERE username=?", vals)


def delete_user(username: str) -> bool:
    with _conn() as c:
        cur = c.execute("DELETE FROM users WHERE username=? AND is_admin=0", (username,))
        return cur.rowcount > 0


# ---------------- 一次性验证码 ----------------

def create_otp(code: str, created_by: str, ttl_minutes: int, note: str = "") -> dict:
    now = int(time.time())
    with _conn() as c:
        c.execute(
            "INSERT OR REPLACE INTO otp_codes (code, created_by, note, created_at, expires_at) "
            "VALUES (?,?,?,?,?)",
            (code, created_by, note, now, now + ttl_minutes * 60),
        )
    return {"code": code, "expires_at": now + ttl_minutes * 60, "ttl_minutes": ttl_minutes}


def get_otp(code: str):
    with _conn() as c:
        cur = c.execute("SELECT * FROM otp_codes WHERE code=?", (code,))
        row = cur.fetchone()
        return _row_dict(cur, row) if row else None


def occupy_otp(code: str) -> bool:
    """原子预占（提取开始时）：占用中 occupied=1；已完成/已过期返回 False。

    used_at 是登录时置的（登录即视为开始使用），与提取完成无关；
    一次性语义看 extracted_at。occupied 列防并发重复提取。
    """
    with _conn() as c:
        try:
            c.execute("ALTER TABLE otp_codes ADD COLUMN occupied INTEGER DEFAULT 0")
        except Exception:
            pass
        cur = c.execute(
            "UPDATE otp_codes SET occupied=1 WHERE code=? AND occupied=0 "
            "AND extracted_at=0 AND expires_at>?",
            (code, int(time.time())),
        )
        return cur.rowcount == 1


def release_otp(code: str) -> bool:
    """退还预占（提取失败时），仅在占用态生效。"""
    with _conn() as c:
        cur = c.execute(
            "UPDATE otp_codes SET occupied=0 WHERE code=? AND occupied=1",
            (code,),
        )
        return cur.rowcount == 1


def mark_otp_extracted(code: str) -> bool:
    """标记验证码已完成提取（一次性语义的持久化依据）。"""
    with _conn() as c:
        cur = c.execute(
            "UPDATE otp_codes SET extracted_at=? WHERE code=?",
            (int(time.time()), code),
        )
        return cur.rowcount == 1


def is_otp_extracted(code: str) -> bool:
    with _conn() as c:
        cur = c.execute("SELECT extracted_at FROM otp_codes WHERE code=?", (code,))
        row = cur.fetchone()
        return bool(row and row[0])


def use_otp(code: str, username: str) -> bool:
    """原子地把未使用且未过期的验证码标记为已用（只能成功一次）。"""
    with _conn() as c:
        cur = c.execute(
            "UPDATE otp_codes SET used_at=?, used_by=? "
            "WHERE code=? AND used_at=0 AND expires_at>?",
            (int(time.time()), username, code, int(time.time())),
        )
        return cur.rowcount == 1


def list_otps():
    with _conn() as c:
        cur = c.execute("SELECT * FROM otp_codes ORDER BY created_at DESC LIMIT 200")
        return [_row_dict(cur, r) for r in cur.fetchall()]


def delete_otp(code: str) -> bool:
    with _conn() as c:
        cur = c.execute("DELETE FROM otp_codes WHERE code=?", (code,))
        return cur.rowcount > 0


# ---------------- 提取记录 ----------------

def add_record(username: str, share_url: str, status: str, file_count: int,
               file_names: list, error: str = ""):
    with _conn() as c:
        c.execute(
            "INSERT INTO extract_records (id, username, share_url, status, file_count, file_names, error, created_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (uuid.uuid4().hex, username, share_url, status, file_count,
             json.dumps(file_names[:50], ensure_ascii=False), error, int(time.time())),
        )


def list_records(limit: int = 200, username: str = None):
    with _conn() as c:
        if username:
            cur = c.execute(
                "SELECT * FROM extract_records WHERE username=? ORDER BY created_at DESC LIMIT ?",
                (username, limit),
            )
        else:
            cur = c.execute(
                "SELECT * FROM extract_records ORDER BY created_at DESC LIMIT ?", (limit,)
            )
        rows = [_row_dict(cur, r) for r in cur.fetchall()]
    for r in rows:
        try:
            r["file_names"] = json.loads(r.get("file_names") or "[]")
        except Exception:
            r["file_names"] = []
    return rows


def delete_record(record_id: str) -> bool:
    with _conn() as c:
        cur = c.execute("DELETE FROM extract_records WHERE id=?", (record_id,))
        return cur.rowcount > 0


def delete_all_records() -> int:
    with _conn() as c:
        cur = c.execute("DELETE FROM extract_records")
        return int(cur.rowcount or 0)


def delete_user_record(record_id: str, username: str) -> bool:
    with _conn() as c:
        cur = c.execute(
            "DELETE FROM extract_records WHERE id=? AND username=?",
            (record_id, username),
        )
        return cur.rowcount > 0


def delete_all_user_history(username: str) -> dict:
    """清空某用户的全部前台提取记录（转存缓存 + 成功提取记录）。"""
    with _conn() as c:
        c1 = c.execute("DELETE FROM transfer_cache WHERE username=?", (username,))
        c2 = c.execute(
            "DELETE FROM extract_records WHERE username=? AND status='ok'",
            (username,),
        )
        n1 = int(c1.rowcount or 0)
        n2 = int(c2.rowcount or 0)
        return {"cache": n1, "records": n2, "deleted": n1 + n2}


def list_user_ok_records(username: str, limit: int = 1000):
    """列出某用户的全部成功提取记录（新的在前，用于前台历史分页）。"""
    with _conn() as c:
        cur = c.execute(
            "SELECT * FROM extract_records WHERE username=? AND status='ok' "
            "ORDER BY created_at DESC LIMIT ?",
            (username, limit),
        )
        rows = [_row_dict(cur, r) for r in cur.fetchall()]
    for r in rows:
        try:
            r["file_names"] = json.loads(r.get("file_names") or "[]")
        except Exception:
            r["file_names"] = []
    return rows


def clear_expired_otps():
    with _conn() as c:
        c.execute("DELETE FROM otp_codes WHERE expires_at < ?", (int(time.time()) - 86400,))


# ---------------- 转存缓存（保留期内可直接复用，无需重新转存） ----------------

# 后台未设置保留时长（file_retention_hours=0，即不自动清理）时的复用上限，
# 与缓存行的最长寿命保持一致，避免记录永久堆积。
CACHE_FALLBACK_HOURS = 24 * 7


def cache_window_hours(cfg: dict) -> int:
    """复用窗口 = 后台「转存文件保留小时数」。

    文件在保留期内不会被清理，因此记录在同期内都可复用；后台设为 0
    （不自动清理）时退回 CACHE_FALLBACK_HOURS。
    """
    try:
        hours = int(cfg.get("file_retention_hours", 0) or 0)
    except Exception:
        hours = 0
    return hours if hours > 0 else CACHE_FALLBACK_HOURS


def add_transfer_cache(username: str, drive: str, share_url: str, save_dir: str,
                       files: list) -> str:
    """记录一次成功转存的结果，供保留期内复用取链。"""
    rid = uuid.uuid4().hex
    with _conn() as c:
        c.execute(
            "INSERT INTO transfer_cache (id, username, drive, share_url, save_dir, files, created_at) "
            "VALUES (?,?,?,?,?,?,?)",
            (rid, username, drive, share_url[:500], save_dir or "",
             json.dumps(files[:200], ensure_ascii=False), int(time.time())),
        )
    return rid


def list_transfer_cache(username: str, hours: int, limit: int = 30):
    """最近 N 小时该用户的转存记录（新的在前）。"""
    since = int(time.time()) - hours * 3600
    with _conn() as c:
        cur = c.execute(
            "SELECT * FROM transfer_cache WHERE username=? AND created_at>=? "
            "ORDER BY created_at DESC LIMIT ?",
            (username, since, limit),
        )
        rows = [_row_dict(cur, r) for r in cur.fetchall()]
    for r in rows:
        try:
            r["files"] = json.loads(r.get("files") or "[]")
        except Exception:
            r["files"] = []
    return rows


def get_transfer_cache(rid: str, username: str = None):
    """按 id 取一条转存记录（可选校验归属，防越权复用他人记录）。"""
    with _conn() as c:
        if username:
            cur = c.execute(
                "SELECT * FROM transfer_cache WHERE id=? AND username=?", (rid, username))
        else:
            cur = c.execute("SELECT * FROM transfer_cache WHERE id=?", (rid,))
        row = cur.fetchone()
        if not row:
            return None
        d = _row_dict(cur, row)
    try:
        d["files"] = json.loads(d.get("files") or "[]")
    except Exception:
        d["files"] = []
    return d


def delete_transfer_cache(rid: str) -> bool:
    with _conn() as c:
        cur = c.execute("DELETE FROM transfer_cache WHERE id=?", (rid,))
        return cur.rowcount > 0


def clear_old_transfer_cache(hours: int):
    """清理已过复用窗口的转存缓存（窗口外记录不可能再被复用）。"""
    try:
        hours = int(hours)
    except Exception:
        hours = CACHE_FALLBACK_HOURS
    if hours <= 0:
        hours = CACHE_FALLBACK_HOURS
    with _conn() as c:
        c.execute("DELETE FROM transfer_cache WHERE created_at < ?",
                  (int(time.time()) - hours * 3600,))
