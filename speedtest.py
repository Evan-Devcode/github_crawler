#!/usr/bin/env python3
"""节点真实可用性 + 下载测速命令行入口（基于 sing-box 内核）。

读取 nodes.json，挑选 Top N 节点，为每个节点启动临时 sing-box 进程，
通过代理请求测速 URL，输出：
    nodes_speed.json       全部被测节点结果（usable / speed_kbps / error 等）
    nodes_usable.json      可用节点（按速度降序）
    nodes_usable.txt       可用节点链接
    nodes_usable_sub.txt   可用节点 Base64 订阅

示例：
    python speedtest.py --top 100 --concurrency 8
    python speedtest.py --top 20 --timeout 5 --ca-bundle /etc/ssl/certs/ca-certificates.crt
"""

import argparse
import json
import os
import sys

from crawler.config import Config
from crawler.logger import setup_logger
from crawler.speedtest import (
    ensure_kernel,
    run_speedtest,
    save_results,
    summarize_results,
)


def parse_args():
    parser = argparse.ArgumentParser(
        description="节点真实可用性与下载测速（sing-box 内核）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--config", default="config.yaml", help="YAML 配置文件路径")
    parser.add_argument("--input", help="节点 JSON 文件路径，默认 nodes/<node_output_name>.json")
    parser.add_argument("--top", type=int, help="最多测速节点数")
    parser.add_argument("--concurrency", type=int, help="并发测速数")
    parser.add_argument("--timeout", type=int, help="单节点超时（秒）")
    parser.add_argument("--max-bytes", type=int, help="单节点最大下载字节数")
    parser.add_argument("--test-url", help="测速 URL")
    parser.add_argument("--kernel", help="sing-box 内核路径")
    parser.add_argument("--no-kernel-download", action="store_true",
                        help="内核不存在时不自动下载")
    parser.add_argument("--no-random-sample", action="store_true",
                        help="超出 top 时按列表顺序截取而非随机采样")
    parser.add_argument("--output-dir", help="输出目录")
    parser.add_argument("--output-name", help="输出文件名前缀")
    parser.add_argument("--token", help="GitHub Token（下载内核用，建议环境变量 GITHUB_TOKEN）")
    parser.add_argument("--ca-bundle", help="自定义 CA 证书包路径")
    parser.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    overrides = {
        "speedtest_top_n": args.top,
        "speedtest_concurrency": args.concurrency,
        "speedtest_timeout": args.timeout,
        "speedtest_max_bytes": args.max_bytes,
        "speedtest_test_url": args.test_url,
        "speedtest_kernel_path": args.kernel,
        "node_output_dir": args.output_dir,
        "node_output_name": args.output_name,
        "token": args.token,
        "ca_bundle": args.ca_bundle,
        "log_level": args.log_level,
    }
    if args.no_random_sample:
        overrides["speedtest_random_sample"] = False
    cfg = Config.load(args.config, overrides)
    logger = setup_logger(log_file=cfg.log_file, level=cfg.log_level)

    input_path = args.input or os.path.join(
        cfg.node_output_dir, f"{cfg.node_output_name}.json"
    )
    if not os.path.isfile(input_path):
        logger.error("未找到节点文件: %s（请先运行 fetch_nodes.py）", input_path)
        return 2
    try:
        with open(input_path, "r", encoding="utf-8") as f:
            nodes = json.load(f)
    except (ValueError, OSError) as e:
        logger.error("读取节点文件失败: %s", e)
        return 2
    if not isinstance(nodes, list) or not nodes:
        logger.error("节点文件为空或格式错误: %s", input_path)
        return 2

    try:
        kernel = ensure_kernel(
            kernel_path=cfg.speedtest_kernel_path,
            token=cfg.token,
            ca_bundle=cfg.ca_bundle,
            download=not args.no_kernel_download,
            logger=logger,
        )
    except Exception as e:
        logger.error("准备 sing-box 内核失败: %s", e)
        return 1

    # 测速目标 URL 的 TLS 校验：有自定义 CA 包则用之，否则用系统默认证书
    verify = cfg.ca_bundle if cfg.ca_bundle else True

    results = run_speedtest(
        nodes,
        kernel=kernel,
        test_url=cfg.speedtest_test_url,
        timeout=cfg.speedtest_timeout,
        max_bytes=cfg.speedtest_max_bytes,
        concurrency=cfg.speedtest_concurrency,
        top=cfg.speedtest_top_n,
        random_sample=cfg.speedtest_random_sample,
        verify=verify,
        logger=logger,
    )

    output_dir = args.output_dir or cfg.node_output_dir
    output_name = args.output_name or cfg.node_output_name
    saved = save_results(results, output_dir, output_name)
    summary = summarize_results(results)

    logger.info("汇总：被测 %d 个，可用 %d 个，平均速度 %.1f KB/s，可用协议分布: %s",
                summary["total"], summary["usable"], summary["avg_speed_kbps"],
                summary["by_protocol"])
    logger.info("结果: %s", saved["speed"])
    logger.info("可用JSON: %s", saved["usable_json"])
    logger.info("可用TXT : %s", saved["usable_txt"])
    logger.info("可用SUB : %s", saved["usable_sub"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
