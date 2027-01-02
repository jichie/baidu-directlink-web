"""配置加载：data/config.json 不存在时写入默认值并提示用户编辑。"""
from __future__ import annotations

import json
import os
import secrets

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(BASE_DIR, "data")
CONFIG_PATH = os.path.join(DATA_DIR, "config.json")
DB_PATH = os.path.join(DATA_DIR, "hub.db")

ALL_DRIVES = ("baidu", "quark", "uc", "c139", "tianyi")
DRIVE_LABELS = {
    "baidu": "百度网盘",
    "quark": "夸克网盘",
    "uc": "UC 网盘",
    "c139": "移动云盘",
    "tianyi": "天翼云盘",
}

DEFAULTS = {
    "site_name": "直链提取",
    "site_icon": "",             # 左上角自定义图标：图片 URL / 站内上传路径 / Emoji；留空使用默认图标
    "enabled_drives": list(ALL_DRIVES),  # 开启直链提取的网盘列表
    # 服务
    "host": "0.0.0.0",
    "port": 9600,
    "secret_key": "",            # 留空则每次启动随机生成（重启后所有登录态失效）
    # 管理员（首次启动自动建号）
    "admin_user": "admin",
    "admin_pass": "admin123",
    # 百度网盘（同插件配置语义）
    "baidu_cookies": "",
    "save_dir": "/来自Bot",
    "quark_cookies": "",
    "quark_save_dir": "/来自Bot",
    # 夸克 / UC 分享默认优先免转存直链（不占站长网盘空间；接口拒签/失败自动回退转存）
    "quark_transfer_free": True,
    # UC 网盘（与夸克同构，无需 OpenList；API 主机为 pc-api.uc.cn）
    "uc_cookies": "",
    "uc_save_dir": "/来自Bot",
    # 中国移动云盘（139 / 和彩云）：直链为 OBS 预签名，无需 Cookie
    "c139_cookies": "",
    "c139_save_dir": "/来自Bot",
    "c139_transfer_free": True,
    # 天翼云盘（cloud.189.cn）：必须临时转存再取链；直链为签名 CDN，无需 Cookie
    "tianyi_cookies": "",
    "tianyi_save_dir": "/来自Bot",
    # 夸克口令解析（仅纯口令无链接时调用第三方「星海」服务；只发口令文字，不发任何 Cookie）
    # api_key 为 Cloudn / YunX 开源仓库公开内置的共享 Key，服务端轮换或想禁用时可在此修改
    "quark_kouling_enabled": True,
    "quark_kouling_api_url": "https://starsea-api.qwq.pics/api/resolve",
    "quark_kouling_api_key": "8bfbe163c670ae500aca5f3b2f060ecc8463e1eb1691ba8d",
    # OpenList（获取 access_token / 移动目录）
    "openlist_url": "",
    "openlist_user": "",
    "openlist_pass": "",
    "openlist_pan_path": "/百度",
    # 策略
    "file_retention_hours": 24,   # 0 = 禁用自动清理
    "max_files_per_extract": 50,  # 单次提取文件数上限
    "extract_cooldown_seconds": 30,  # 同一用户两次提取间隔
    "otp_ttl_minutes": 60,       # 一次性验证码有效期
    "otp_prefix": "",
    # AstrBot 联动
    "bot_api_key": "",           # 留空则启动时随机生成并打印
    # GitHub 自动检测与在线更新
    "github_repo": "jichie/baidu-directlink-web",
    "update_auto_check": True,
    "github_token": "",          # 可选：遇 GitHub API 限流（403）时填入只读 Token
}


def load_config() -> dict:
    os.makedirs(DATA_DIR, exist_ok=True)
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                user_cfg = json.load(f)
            if isinstance(user_cfg, dict):
                cfg.update({k: v for k, v in user_cfg.items() if k in DEFAULTS})
        except Exception as e:
            print(f"[config] 读取失败，使用默认值: {e}")
        missing = [k for k in DEFAULTS if k not in cfg]
        if missing:
            print(f"[config] 注意：缺少配置项 {missing}，已用默认值补齐")
    else:
        cfg["secret_key"] = secrets.token_hex(32)
        cfg["bot_api_key"] = secrets.token_urlsafe(24)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        print(f"[config] 已生成默认配置 {CONFIG_PATH}")
        print("[config] 请编辑 baidu_cookies / openlist_* / admin_* 后重新启动")
    # 常量固定值
    if not cfg.get("secret_key"):
        cfg["secret_key"] = secrets.token_hex(32)
    if not cfg.get("bot_api_key"):
        cfg["bot_api_key"] = secrets.token_urlsafe(24)
        print(f"[config] 已随机生成 bot_api_key: {cfg['bot_api_key']}")
    cfg["data_dir"] = DATA_DIR
    cfg["db_path"] = DB_PATH
    return cfg


def get_enabled_drives(cfg: dict) -> list[str]:
    """返回已开启的网盘列表（按规范顺序去重）；旧配置缺省时默认全开。"""
    raw = cfg.get("enabled_drives")
    if raw is None:
        return list(ALL_DRIVES)
    if not isinstance(raw, (list, tuple, set)):
        return list(ALL_DRIVES)
    allowed = {str(x).strip().lower() for x in raw}
    return [d for d in ALL_DRIVES if d in allowed]
