#!/usr/bin/env python3
"""GitHub 仓库爬虫命令行入口。

示例：
    export GITHUB_TOKEN=ghp_xxx   # 可选，但强烈建议设置以避免严格限速
    python main.py --query spark --language scala --min-stars 100 --max-repos 50
    python main.py --query "big data" --topic bigdata --sort stars --max-repos 100
"""

import argparse
import sys

from crawler.client import GitHubAPIError, GitHubClient
from crawler.config import Config
from crawler.crawler import search_repositories
from crawler.logger import setup_logger
from crawler.storage import save_all


def parse_args():
    parser = argparse.ArgumentParser(
        description="通过 GitHub REST API 爬取仓库数据（自动翻页、限速重试、JSON/CSV 落盘）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--config", default="config.yaml", help="YAML 配置文件路径")
    parser.add_argument("--query", help="搜索关键词，如 spark / 'machine learning'")
    parser.add_argument("--language", help="按语言过滤，如 scala / python")
    parser.add_argument("--min-stars", type=int, help="最低 star 数")
    parser.add_argument("--topic", dest="topics", action="append", help="按 topic 过滤，可重复指定")
    parser.add_argument("--sort", choices=["stars", "forks", "updated"], help="排序字段")
    parser.add_argument("--order", choices=["asc", "desc"], help="排序方向")
    parser.add_argument("--max-repos", type=int, help="最多抓取条数（上限 1000）")
    parser.add_argument("--per-page", type=int, help="每页条数（1-100）")
    parser.add_argument("--output-dir", help="输出目录")
    parser.add_argument("--output-name", help="输出文件名（不含扩展名）")
    parser.add_argument("--token", help="GitHub Token（建议改用环境变量 GITHUB_TOKEN）")
    parser.add_argument("--ca-bundle", help="自定义 CA 证书包路径（企业代理环境使用）")
    parser.add_argument("--no-incremental", action="store_true",
                        help="关闭增量合并，直接覆盖已有结果")
    parser.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    overrides = {
        "query": args.query,
        "language": args.language,
        "min_stars": args.min_stars,
        "topics": args.topics,
        "sort": args.sort,
        "order": args.order,
        "max_repos": args.max_repos,
        "per_page": args.per_page,
        "output_dir": args.output_dir,
        "output_name": args.output_name,
        "token": args.token,
        "ca_bundle": args.ca_bundle,
        "log_level": args.log_level,
    }
    cfg = Config.load(args.config, overrides)
    logger = setup_logger(log_file=cfg.log_file, level=cfg.log_level)

    if not cfg.token:
        logger.warning("未配置 GITHUB_TOKEN，未认证请求限速更严格（Search API 约 10 次/分钟）")

    client = GitHubClient(
        token=cfg.token,
        timeout=cfg.timeout,
        max_retries=cfg.max_retries,
        backoff_base=cfg.backoff_base,
        min_interval=cfg.min_interval,
        ca_bundle=cfg.ca_bundle,
        log_file=cfg.log_file,
        log_level=cfg.log_level,
    )

    try:
        repos = search_repositories(
            client,
            query=cfg.query,
            language=cfg.language,
            min_stars=cfg.min_stars,
            topics=cfg.topics,
            sort=cfg.sort,
            order=cfg.order,
            max_repos=cfg.max_repos,
            per_page=cfg.per_page,
        )
    except ValueError as e:
        logger.error("参数错误: %s", e)
        return 2
    except GitHubAPIError as e:
        logger.error("抓取失败: %s", e)
        return 1

    if not repos:
        logger.warning("未抓取到任何仓库，请检查查询条件")
        return 0

    result = save_all(
        repos,
        cfg.output_dir,
        cfg.output_name,
        incremental=not args.no_incremental,
    )
    logger.info("完成：本次抓取 %d 条，累计落盘 %d 条", len(repos), result["count"])
    logger.info("JSON: %s", result["json"])
    logger.info("CSV : %s", result["csv"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
