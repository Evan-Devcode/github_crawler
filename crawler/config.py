"""配置加载：合并 YAML 配置、环境变量与命令行参数。

Config 数据类字段即唯一默认值来源，YAML 只写需要覆盖的项。
"""

import os
from dataclasses import MISSING, dataclass, field, fields
from typing import Optional

import yaml


@dataclass
class Config:
    """运行配置（dataclass 默认值即唯一默认来源）。"""

    token: str = ""
    timeout: int = 15
    ca_bundle: str = ""
    max_retries: int = 5
    backoff_base: float = 2.0
    min_interval: float = 2.0          # Search API 最小间隔（秒）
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

    # ---- 代理节点拉取 ----
    node_sources: list = field(default_factory=list)
    node_sub_urls: list = field(default_factory=list)
    node_max_files_per_repo: int = 20
    node_max_file_bytes: int = 5 * 1024 * 1024
    node_max_bytes_per_repo: int = 12 * 1024 * 1024
    node_fetch_workers: int = 12
    node_api_min_interval: float = 0.2   # GitHub REST（非 Search）最小间隔
    node_raw_first: bool = True          # 文件优先走 raw.githubusercontent.com
    node_raw_failure_threshold: int = 3  # raw 连续网络失败达到阈值后本轮熔断
    node_merge_previous: bool = True     # 与旧 nodes.json 合并节点池
    node_retention_days: int = 7         # 节点池保留未再发现节点的天数
    node_pool_max: int = 5000
    node_max_variants_per_identity: int = 2  # 同一真实身份（服务器+端口+凭据）最多保留变体数
    node_output_dir: str = "nodes"
    node_output_name: str = "nodes"

    # ---- 动态发现节点仓库 ----
    node_dynamic_enabled: bool = True
    node_dynamic_queries: list = field(default_factory=list)
    node_dynamic_min_stars: int = 50
    node_dynamic_days: int = 30
    node_dynamic_max_repos: int = 8

    # ---- 测速（全量）----
    speedtest_mode: str = "full"
    speedtest_output_top_n: int = 50
    speedtest_min_usable: int = 40
    speedtest_batch_size: int = 32
    speedtest_batch_processes: int = 2
    speedtest_concurrency: int = 32
    speedtest_connect_timeout: int = 3
    speedtest_timeout: int = 8
    speedtest_probe_bytes: int = 32768
    speedtest_max_bytes: int = 1048576
    speedtest_test_url: str = "https://speed.cloudflare.com/__down?bytes=1048576"
    speedtest_kernel_path: str = "bin/sing-box"
    speedtest_kernel_version: str = "1.14.11"
    speedtest_budget_seconds: int = 780
    speedtest_confirm_candidates: int = 200
    speedtest_confirm_concurrency: int = 8
    speedtest_tls_verify: bool = True
    speedtest_verify_url: str = "https://proof.ovh.net/files/10Mb.dat"
    speedtest_top_max_per_credential: int = 1
    speedtest_top_max_per_server: int = 1
    speedtest_top_max_per_asn: int = 5
    # ---- 地域感知（优先 HK/JP/SG/TW/KR，降低美国西海岸权重）----
    speedtest_geo_enabled: bool = True
    speedtest_preferred_countries: list = field(
        default_factory=lambda: ["HK", "JP", "SG", "TW", "KR"]
    )
    speedtest_us_west_regions: list = field(
        default_factory=lambda: ["California", "Oregon", "Washington", "Nevada", "Arizona"]
    )
    speedtest_geo_factor_preferred: float = 1.5
    speedtest_geo_factor_us_west: float = 0.5
    speedtest_geo_factor_us_other: float = 0.7
    speedtest_geo_factor_default: float = 1.0
    speedtest_geo_factor_unknown: float = 0.9
    speedtest_geo_api_url: str = (
        "http://ip-api.com/batch?fields="
        "status,message,country,countryCode,region,regionName,city,isp,org,as,asname,hosting,query"
    )

    @classmethod
    def load(cls, config_path: Optional[str] = None, overrides: Optional[dict] = None) -> "Config":
        """加载配置：默认值 < YAML 文件 < 环境变量 < 命令行覆盖。

        :param config_path: YAML 配置文件路径
        :param overrides: 命令行参数覆盖字典（值为 None 的项会被忽略）
        :raises ValueError: YAML 中存在未知配置项或非法值
        """
        known = {f.name for f in fields(cls)}
        data = {}
        for f in fields(cls):
            if f.default_factory is not MISSING:
                data[f.name] = f.default_factory()
            else:
                data[f.name] = f.default

        # 1. 读取 YAML 配置文件
        if config_path and os.path.isfile(config_path):
            with open(config_path, "r", encoding="utf-8") as f:
                yaml_data = yaml.safe_load(f) or {}
            if not isinstance(yaml_data, dict):
                raise ValueError("配置文件顶层必须是字典")
            unknown = sorted(set(yaml_data) - known)
            if unknown:
                raise ValueError(f"配置文件中存在未知配置项: {', '.join(unknown)}")
            data.update({k: v for k, v in yaml_data.items() if v is not None})

        # 2. 环境变量覆盖
        env_token = os.environ.get("GITHUB_TOKEN")
        if env_token:
            data["token"] = env_token

        # 3. 命令行参数覆盖
        if overrides:
            data.update({k: v for k, v in overrides.items() if v is not None and k in known})

        data = cls._validate(data)
        return cls(**{k: v for k, v in data.items() if k in known})

    @staticmethod
    def _validate(d: dict) -> dict:
        """类型转换与范围校验。"""
        int_fields = [
            "min_stars", "max_repos", "per_page", "timeout", "max_retries",
            "node_max_files_per_repo", "node_max_file_bytes", "node_max_bytes_per_repo",
            "node_fetch_workers", "node_raw_failure_threshold", "node_retention_days",
            "node_pool_max", "node_max_variants_per_identity", "node_dynamic_min_stars", "node_dynamic_days",
            "node_dynamic_max_repos", "speedtest_output_top_n", "speedtest_min_usable",
            "speedtest_batch_size", "speedtest_batch_processes", "speedtest_concurrency",
            "speedtest_connect_timeout", "speedtest_timeout", "speedtest_probe_bytes",
            "speedtest_max_bytes", "speedtest_budget_seconds",
            "speedtest_confirm_candidates", "speedtest_confirm_concurrency",
            "speedtest_top_max_per_credential", "speedtest_top_max_per_server",
            "speedtest_top_max_per_asn",
        ]
        for k in int_fields:
            try:
                d[k] = int(d.get(k))
            except (TypeError, ValueError):
                raise ValueError(f"配置项 {k} 必须为整数: {d.get(k)!r}")

        float_fields = [
            "backoff_base", "min_interval", "node_api_min_interval",
            "speedtest_geo_factor_preferred", "speedtest_geo_factor_us_west",
            "speedtest_geo_factor_us_other", "speedtest_geo_factor_default",
            "speedtest_geo_factor_unknown",
        ]
        for k in float_fields:
            try:
                d[k] = float(d.get(k))
            except (TypeError, ValueError):
                raise ValueError(f"配置项 {k} 必须为数字: {d.get(k)!r}")

        bool_fields = [
            "node_raw_first", "node_merge_previous", "node_dynamic_enabled",
            "speedtest_tls_verify", "speedtest_geo_enabled",
        ]
        for k in bool_fields:
            v = d.get(k)
            if isinstance(v, str):
                d[k] = v.strip().lower() in ("1", "true", "yes", "on")
            else:
                d[k] = bool(v)

        for k in (
            "topics", "node_sources", "node_sub_urls", "node_dynamic_queries",
            "speedtest_preferred_countries", "speedtest_us_west_regions",
        ):
            d[k] = list(d.get(k) or [])

        if d["speedtest_mode"] not in ("full",):
            raise ValueError("speedtest_mode 当前仅支持 full")
        d["max_repos"] = min(max(1, d["max_repos"]), 1000)
        d["per_page"] = max(1, min(d["per_page"], 100))
        d["node_max_files_per_repo"] = max(1, d["node_max_files_per_repo"])
        d["node_max_file_bytes"] = max(1024, d["node_max_file_bytes"])
        d["node_max_bytes_per_repo"] = max(1024, d["node_max_bytes_per_repo"])
        d["node_fetch_workers"] = max(1, min(d["node_fetch_workers"], 32))
        d["node_api_min_interval"] = max(0.0, d["node_api_min_interval"])
        d["node_raw_failure_threshold"] = max(1, d["node_raw_failure_threshold"])
        d["node_retention_days"] = max(1, d["node_retention_days"])
        d["node_pool_max"] = max(50, d["node_pool_max"])
        d["node_max_variants_per_identity"] = max(1, d["node_max_variants_per_identity"])
        d["node_dynamic_min_stars"] = max(0, d["node_dynamic_min_stars"])
        d["node_dynamic_days"] = max(1, d["node_dynamic_days"])
        d["node_dynamic_max_repos"] = max(1, d["node_dynamic_max_repos"])
        d["speedtest_output_top_n"] = max(1, d["speedtest_output_top_n"])
        d["speedtest_min_usable"] = max(1, d["speedtest_min_usable"])
        d["speedtest_batch_size"] = max(1, d["speedtest_batch_size"])
        d["speedtest_batch_processes"] = max(1, d["speedtest_batch_processes"])
        d["speedtest_concurrency"] = max(1, d["speedtest_concurrency"])
        d["speedtest_connect_timeout"] = max(1, d["speedtest_connect_timeout"])
        d["speedtest_timeout"] = max(1, d["speedtest_timeout"])
        d["speedtest_probe_bytes"] = max(1, d["speedtest_probe_bytes"])
        d["speedtest_max_bytes"] = max(d["speedtest_probe_bytes"], d["speedtest_max_bytes"])
        d["speedtest_budget_seconds"] = max(30, d["speedtest_budget_seconds"])
        d["speedtest_confirm_candidates"] = max(0, d["speedtest_confirm_candidates"])
        d["speedtest_confirm_concurrency"] = max(1, d["speedtest_confirm_concurrency"])
        d["speedtest_top_max_per_credential"] = max(1, d["speedtest_top_max_per_credential"])
        d["speedtest_top_max_per_server"] = max(1, d["speedtest_top_max_per_server"])
        d["speedtest_top_max_per_asn"] = max(1, d["speedtest_top_max_per_asn"])
        return d
