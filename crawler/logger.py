"""日志配置：同时输出到控制台和文件。"""

import logging
import os
from logging.handlers import RotatingFileHandler


def setup_logger(name: str = "github_crawler", log_file: str = "logs/crawler.log",
                 level: str = "INFO") -> logging.Logger:
    """初始化日志记录器。

    :param name: 日志记录器名称
    :param log_file: 日志文件路径，目录不存在会自动创建
    :param level: 日志级别（DEBUG/INFO/WARNING/ERROR）
    :return: 配置好的 Logger 对象
    """
    logger = logging.getLogger(name)
    if logger.handlers:  # 避免重复添加 handler
        return logger

    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    fmt = logging.Formatter(
        "%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # 控制台输出
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    logger.addHandler(console)

    # 文件输出（自动滚动，单文件最大 5MB，保留 3 个备份）
    log_dir = os.path.dirname(log_file)
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
    file_handler = RotatingFileHandler(
        log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    file_handler.setFormatter(fmt)
    logger.addHandler(file_handler)

    logger.propagate = False
    return logger
