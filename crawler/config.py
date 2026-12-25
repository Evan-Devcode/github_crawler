"""配置加载：合并 YAML 配置、环境变量与命令行参数。"""

import os
from dataclasses import dataclass, field
from typing import Optional

import yaml


# 默认配置
DEFAULT_CONFIG = {
    "token": "",                # GitHub Token，建议通过环境变量 GITHUB_TOKEN 提供
    "timeout": 15,              # 单次请求超时（秒）
    "ca_bundle": "",            # 自定义 CA 证书包路径（企业代理环境可指定）
    "max_retries": 5,           # 失败最大重试次数
    "backoff_base": 2.0,        # 指数退避基数（秒）
    "min_interval": 2.0,        # 两次请求之间的最小间隔（秒），用于限速
    "per_page": 100,            # 每页条数（Search API 最大 100）
    "max_repos": 200,           # 最多抓取的仓库数量（Search API 上限 1000）
    "sort": "stars",            # 排序字段：stars / forks / updated
    "order": "desc",            # 排序方向：asc / desc
    "query": "",                # 搜索关键词
    "language": "",             # 按编程语言过滤，如 scala / python
    "min_stars": 0,             # 最低 star 数过滤
    "topics": [],               # 按 topic 过滤（列表）
    "output_dir": "data",       # 输出目录
    "output_name": "repos",     # 输出文件名（不含扩展名）
    "log_level": "INFO",        # 日志级别
    "log_file": "logs/crawler.log",
    # ---- 代理节点拉取（fetch_nodes.py）相关 ----
    "node_sources": [],         # GitHub 公开节点仓库列表，如 ["freefq/free"]
    "node_sub_urls": [],        # 节点订阅地址列表
    "node_max_files_per_repo": 8,   # 每个仓库最多拉取的文件数
    "node_output_dir": "nodes",     # 节点输出目录
    "node_output_name": "nodes",    # 节点输出文件名（不含扩展名）
    # ---- 动态发现节点仓库 ----
    "node_dynamic_enabled": True,   # 是否启用动态搜索发现仓库
    "node_dynamic_queries": [],     # 动态搜索词列表，为空则使用内置默认搜索词
    "node_dynamic_min_stars": 50,   # 动态发现仓库的最低 star 数
    "node_dynamic_days": 30,        # 仅保留最近 N 天内有推送的仓库
    "node_dynamic_max_repos": 8,    # 动态发现的最大仓库数
    # ---- 测速（speedtest.py）----
    "speedtest_top_n": 100,              # 每轮最多测速的节点数
    "speedtest_concurrency": 8,          # 并发测速数（每个节点一个临时内核进程）
    "speedtest_timeout": 8,              # 单节点超时（秒）
    "speedtest_max_bytes": 1048576,      # 单节点最大下载字节数（达到即停止）
    "speedtest_test_url": "https://speed.cloudflare.com/__down?bytes=1048576",
    "speedtest_kernel_path": "bin/sing-box",  # sing-box 内核路径，不存在时自动下载
    "speedtest_random_sample": True,     # 节点数超过 top_n 时按天随机轮测
}


@dataclass
class Config:
    """运行配置。"""

    token: str = ""
    timeout: int = 15
    ca_bundle: str = ""
    max_retries: int = 5
    backoff_base: float = 2.0
    min_interval: float = 2.0
    per_page: int = 100
    max_repos: int = 200
    sort: str = "stars"
    order: str = "desc"
    query: str = ""
    language: str = ""
    min_stars: int = 0
    topics: list = field(default_factory=list)
    output_dir: str = "data"
    output_name: str = "repos"
    log_level: str = "INFO"
    log_file: str = "logs/crawler.log"
    node_sources: list = field(default_factory=list)
    node_sub_urls: list = field(default_factory=list)
    node_max_files_per_repo: int = 8
    node_output_dir: str = "nodes"
    node_output_name: str = "nodes"
    node_dynamic_enabled: bool = True
    node_dynamic_queries: list = field(default_factory=list)
    node_dynamic_min_stars: int = 50
    node_dynamic_days: int = 30
    node_dynamic_max_repos: int = 8
    speedtest_top_n: int = 100
    speedtest_concurrency: int = 8
    speedtest_timeout: int = 8
    speedtest_max_bytes: int = 1048576
    speedtest_test_url: str = "https://speed.cloudflare.com/__down?bytes=1048576"
    speedtest_kernel_path: str = "bin/sing-box"
    speedtest_random_sample: bool = True

    @classmethod
    def load(cls, config_path: Optional[str] = None, overrides: Optional[dict] = None) -> "Config":
        """加载配置：默认值 < YAML 文件 < 环境变量 < 命令行覆盖。

        :param config_path: YAML 配置文件路径
        :param overrides: 命令行参数覆盖字典（值为 None 的项会被忽略）
        """
        data = dict(DEFAULT_CONFIG)

        # 1. 读取 YAML 配置文件
        if config_path and os.path.isfile(config_path):
            with open(config_path, "r", encoding="utf-8") as f:
                yaml_data = yaml.safe_load(f) or {}
            data.update({k: v for k, v in yaml_data.items() if v is not None})

        # 2. 环境变量覆盖（常用项）
        env_token = os.environ.get("GITHUB_TOKEN")
        if env_token:
            data["token"] = env_token

        # 3. 命令行参数覆盖
        if overrides:
            data.update({k: v for k, v in overrides.items() if v is not None})

        # 类型容错与校验
        data["min_stars"] = int(data.get("min_stars") or 0)
        data["max_repos"] = min(int(data.get("max_repos") or 200), 1000)
        data["per_page"] = max(1, min(int(data.get("per_page") or 100), 100))
        data["topics"] = list(data.get("topics") or [])
        data["node_sources"] = list(data.get("node_sources") or [])
        data["node_sub_urls"] = list(data.get("node_sub_urls") or [])
        data["node_max_files_per_repo"] = max(1, int(data.get("node_max_files_per_repo") or 8))
        data["node_dynamic_queries"] = list(data.get("node_dynamic_queries") or [])
        data["node_dynamic_min_stars"] = max(0, int(data.get("node_dynamic_min_stars") or 0))
        data["node_dynamic_days"] = max(1, int(data.get("node_dynamic_days") or 30))
        data["node_dynamic_max_repos"] = max(1, int(data.get("node_dynamic_max_repos") or 8))
        data["speedtest_top_n"] = max(1, int(data.get("speedtest_top_n") or 100))
        data["speedtest_concurrency"] = max(1, int(data.get("speedtest_concurrency") or 8))
        data["speedtest_timeout"] = max(1, int(data.get("speedtest_timeout") or 8))
        data["speedtest_max_bytes"] = max(1, int(data.get("speedtest_max_bytes") or 1048576))

        fields = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in data.items() if k in fields})
