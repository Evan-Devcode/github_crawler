#!/usr/bin/env python3
"""拉取公开代理节点命令行入口。

从 GitHub 公开仓库、订阅 URL 拉取 ss / ssr / vmess / vless / trojan 等节点，
解析、去重后生成：
    nodes.json  节点明细（协议、名称、服务器、端口、原始链接）
    nodes.txt   纯链接列表（每行一个）
    sub.txt     Base64 订阅内容（可直接导入 v2rayN / xray 等客户端）

示例：
    python fetch_nodes.py --repo freefq/free --repo aiboboxx/v2rayfree \
        --ca-bundle /etc/ssl/certs/ca-certificates.crt
    python fetch_nodes.py --sub-url https://example.com/sub
"""

import argparse
import base64
import json
import os
import sys

from crawler.client import GitHubAPIError, GitHubClient
from crawler.config import Config
from crawler.logger import setup_logger
from crawler.node_fetcher import collect_nodes, discover_repos


def parse_args():
    parser = argparse.ArgumentParser(
        description="从 GitHub 公开仓库/订阅地址拉取 ss/ssr/xray(vmess/vless) 等代理节点",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--config", default="config.yaml", help="YAML 配置文件路径")
    parser.add_argument("--repo", dest="repos", action="append",
                        help="GitHub 仓库（owner/repo），可重复指定；不传则使用配置文件 node_sources")
    parser.add_argument("--sub-url", dest="sub_urls", action="append",
                        help="订阅地址（明文或 base64），可重复指定；不传则使用配置文件 node_sub_urls")
    parser.add_argument("--max-files-per-repo", type=int, help="每个仓库最多拉取的文件数")
    dynamic_group = parser.add_mutually_exclusive_group()
    dynamic_group.add_argument("--dynamic", dest="dynamic", action="store_true", default=None,
                               help="强制启用动态搜索发现仓库（即使指定了 --repo）")
    dynamic_group.add_argument("--no-dynamic", dest="dynamic", action="store_false",
                               help="禁用动态搜索发现仓库")
    parser.add_argument("--dynamic-query", dest="dynamic_queries", action="append",
                        help="动态搜索词，可重复指定；不传则使用配置/内置默认搜索词")
    parser.add_argument("--dynamic-min-stars", type=int, help="动态发现仓库的最低 star 数")
    parser.add_argument("--dynamic-days", type=int, help="动态发现仅保留最近 N 天内推送过的仓库")
    parser.add_argument("--dynamic-max-repos", type=int, help="动态发现的最多仓库数")
    parser.add_argument("--output-dir", help="输出目录")
    parser.add_argument("--output-name", help="输出文件名（不含扩展名）")
    parser.add_argument("--token", help="GitHub Token（建议改用环境变量 GITHUB_TOKEN）")
    parser.add_argument("--ca-bundle", help="自定义 CA 证书包路径（企业代理环境使用）")
    parser.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser.parse_args()


def save_nodes(nodes, output_dir: str, output_name: str) -> dict:
    """保存节点输出文件，返回路径字典。"""
    os.makedirs(output_dir, exist_ok=True)
    json_path = os.path.join(output_dir, f"{output_name}.json")
    txt_path = os.path.join(output_dir, f"{output_name}.txt")
    sub_path = os.path.join(output_dir, f"{output_name}_sub.txt")

    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(nodes, f, ensure_ascii=False, indent=2)

    links = [n["raw"] for n in nodes]
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(links) + ("\n" if links else ""))

    # 标准订阅格式：所有链接按行拼接后整体 Base64 编码
    sub_content = base64.b64encode("\n".join(links).encode("utf-8")).decode("ascii")
    with open(sub_path, "w", encoding="utf-8") as f:
        f.write(sub_content)

    return {"json": json_path, "txt": txt_path, "sub": sub_path, "count": len(nodes)}


def main() -> int:
    args = parse_args()
    overrides = {
        "token": args.token,
        "ca_bundle": args.ca_bundle,
        "node_output_dir": args.output_dir,
        "node_output_name": args.output_name,
        "node_max_files_per_repo": args.max_files_per_repo,
        "node_dynamic_enabled": args.dynamic,
        "node_dynamic_queries": args.dynamic_queries,
        "node_dynamic_min_stars": args.dynamic_min_stars,
        "node_dynamic_days": args.dynamic_days,
        "node_dynamic_max_repos": args.dynamic_max_repos,
        "log_level": args.log_level,
    }
    try:
        cfg = Config.load(args.config, overrides)
    except ValueError as e:
        print(f"配置错误: {e}", file=sys.stderr)
        return 2

    static_repos = args.repos if args.repos is not None else cfg.node_sources
    sub_urls = args.sub_urls if args.sub_urls is not None else cfg.node_sub_urls
    node_output_dir = args.output_dir or cfg.node_output_dir
    node_output_name = args.output_name or cfg.node_output_name

    # 动态发现开关：显式 --dynamic/--no-dynamic 优先；
    # 未显式指定且通过 --repo 指定了仓库时，默认只抓指定仓库（不额外动态发现）
    if args.dynamic is not None:
        dynamic_enabled = args.dynamic
    elif args.repos is not None:
        dynamic_enabled = False
    else:
        dynamic_enabled = cfg.node_dynamic_enabled

    logger = setup_logger(log_file=cfg.log_file, level=cfg.log_level)
    if not static_repos and not sub_urls and not dynamic_enabled:
        logger.error("未指定任何节点来源：请在 config.yaml 的 node_sources/node_sub_urls 中配置，"
                     "或通过 --repo / --sub-url / --dynamic 指定")
        return 2
    if not cfg.token:
        logger.warning("未配置 GITHUB_TOKEN：未认证 API 仅 60 次/小时（Search API 约 10 次/分钟），"
                       "建议设置环境变量 GITHUB_TOKEN")

    client = GitHubClient(
        token=cfg.token,
        timeout=cfg.timeout,
        max_retries=cfg.max_retries,
        backoff_base=cfg.backoff_base,
        min_interval=cfg.min_interval,
        request_interval=cfg.node_api_min_interval,
        ca_bundle=cfg.ca_bundle,
        log_file=cfg.log_file,
        log_level=cfg.log_level,
    )

    # 组装仓库列表：固定来源 + 动态发现（去重）
    repos = list(static_repos)
    if dynamic_enabled:
        try:
            discovered = discover_repos(
                client,
                queries=cfg.node_dynamic_queries or None,
                min_stars=cfg.node_dynamic_min_stars,
                days=cfg.node_dynamic_days,
                limit=cfg.node_dynamic_max_repos,
            )
        except GitHubAPIError as e:
            logger.warning("动态发现失败，仅使用固定来源: %s", e)
            discovered = []
        for repo in discovered:
            if repo not in repos:
                repos.append(repo)
        logger.info("仓库来源：固定 %d 个，动态新增 %d 个，合计 %d 个",
                    len(static_repos), len(repos) - len(static_repos), len(repos))

    # 读取旧节点池用于合并（保留期内的旧节点和上一版 Top50 仍参加后续全量测速）
    existing_nodes = []
    if cfg.node_merge_previous:
        prev_path = os.path.join(node_output_dir, f"{node_output_name}.json")
        if os.path.isfile(prev_path):
            try:
                with open(prev_path, "r", encoding="utf-8") as f:
                    prev = json.load(f)
                if isinstance(prev, list):
                    existing_nodes = prev
                    logger.info("读取旧节点池: %d 个节点", len(existing_nodes))
            except (ValueError, OSError) as e:
                logger.warning("读取旧节点池失败，忽略: %s", e)

    try:
        nodes = collect_nodes(client, cfg, repos=repos, sub_urls=sub_urls,
                              existing_nodes=existing_nodes)
    except GitHubAPIError as e:
        logger.error("拉取失败: %s", e)
        return 1

    if not nodes:
        logger.warning("未解析到任何节点")
        return 0

    result = save_nodes(nodes, node_output_dir, node_output_name)
    logger.info("完成：共 %d 个节点", result["count"])
    logger.info("JSON: %s", result["json"])
    logger.info("TXT : %s", result["txt"])
    logger.info("SUB : %s", result["sub"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
