"""启动脚本：python run.py"""
import uvicorn

from app.config import load_config

if __name__ == "__main__":
    cfg = load_config()
    uvicorn.run("app.main:app", host=cfg.get("host", "0.0.0.0"),
                port=int(cfg.get("port", 9600)), log_level="info")
