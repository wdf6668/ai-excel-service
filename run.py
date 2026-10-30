"""服务入口：python run.py"""
from __future__ import annotations

import logging

import uvicorn

from app.config import get_config
from app.logging_setup import setup_logging


def main() -> None:
    setup_logging()
    cfg = get_config()
    log = logging.getLogger("run")

    from app.main import create_app

    app = create_app()  # 先建 app（含 init_db），下面告警要读 settings 表
    if cfg.llm.mode == "api":
        from app.services.llm_client import global_llm_configured

        if not global_llm_configured():
            log.warning("⚠️ LLM 尚未配置（config.yaml 与管理页「统一API」均未填写），"
                        "聊天与处理功能将返回明确提示，其余功能可用")
    log.info("启动服务 http://%s:%s", cfg.server.host, cfg.server.port)
    uvicorn.run(app, host=cfg.server.host, port=cfg.server.port, log_level="info")


if __name__ == "__main__":
    main()
