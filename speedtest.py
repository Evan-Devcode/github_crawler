#!/usr/bin/env python3
"""节点全量可用性 + 下载测速命令行入口（基于 sing-box 内核）。

读取 nodes/nodes.json，对全部受支持节点测速，按速度取 Top 50 并校验后原子发布：
    nodes_top50.json/.txt/_sub.txt   固定 Top50 发布集合（速度降序）
    nodes_usable.*                   兼容旧订阅地址，内容同 Top50
    nodes_meta.json                  本次运行元数据（完整状态、内核版本等）
    nodes_speed.json                 全部节点结果（作为 artifact 上传，不每日提交）
"""

import argparse
import dataclasses
import json
import os
import sys
import time
from datetime import datetime, timezone

from crawler.config import Config
from crawler.geo import enrich_nodes_geo
from crawler.logger import setup_logger
from crawler.nodes import (
    credential_key,
    identity_key,
    node_id as compute_node_id,
    parse_node,
)
from crawler.speedtest import (
    SpeedtestBudgetError,
    SpeedtestInfrastructureError,
    SpeedtestValidationError,
    ensure_kernel,
    new_run_id,
    precheck_url,
    publish_results,
    rank_usable,
    run_speedtest,
    select_top_nodes,
    summarize_results,
)


def parse_args():
    parser = argparse.ArgumentParser(
        description="节点全量可用性与下载测速（sing-box 内核），发布 Top50 可用节点",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--config", default="config.yaml", help="YAML 配置文件路径")
    parser.add_argument("--input", help="节点 JSON 路径，默认 nodes/<node_output_name>.json")
    parser.add_argument("--kernel", help="sing-box 内核路径")
    parser.add_argument("--no-kernel-download", action="store_true", help="内核不存在时不自动下载")
    parser.add_argument("--skip-url-check", action="store_true", help="跳过测速目标直连预检（调试用）")
    parser.add_argument("--no-geo", action="store_true", help="禁用地缘归属查询（调试用）")
    parser.add_argument("--no-confirm", action="store_true", help="跳过 Top 候选复测")
    parser.add_argument("--limit", type=int, help="只取输入前 N 个节点（调试用）")
    parser.add_argument("--top", type=int, help="输出 Top N（默认 config speedtest_output_top_n）")
    parser.add_argument("--min-usable", type=int, help="最低可用数要求")
    parser.add_argument("--batch-size", type=int, help="每批节点数")
    parser.add_argument("--batch-processes", type=int, help="同时运行的批次进程数")
    parser.add_argument("--concurrency", type=int, help="全局并发数")
    parser.add_argument("--timeout", type=int, help="单节点超时（秒）")
    parser.add_argument("--test-url", help="测速 URL（调试用）")
    parser.add_argument("--verify-url", help="复测阶段第二测速目标，传空字符串可禁用（调试用）")
    parser.add_argument("--budget", type=int, help="全量测速时间预算（秒）")
    parser.add_argument("--confirm-candidates", type=int, help="复测候选数（0 表示不复测）")
    parser.add_argument("--output-dir", help="输出目录")
    parser.add_argument("--output-name", help="输出文件名前缀")
    parser.add_argument("--token", help="GitHub Token（可选）")
    parser.add_argument("--ca-bundle", help="自定义 CA 证书包路径")
    parser.add_argument("--log-level", choices=["DEBUG", "INFO", "WARNING", "ERROR"])
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    overrides = {
        "speedtest_kernel_path": args.kernel,
        "speedtest_output_top_n": args.top,
        "speedtest_min_usable": args.min_usable,
        "speedtest_batch_size": args.batch_size,
        "speedtest_batch_processes": args.batch_processes,
        "speedtest_concurrency": args.concurrency,
        "speedtest_timeout": args.timeout,
        "speedtest_test_url": args.test_url,
        "speedtest_verify_url": args.verify_url,
        "speedtest_budget_seconds": args.budget,
        "speedtest_confirm_candidates": args.confirm_candidates,
        "node_output_dir": args.output_dir,
        "node_output_name": args.output_name,
        "token": args.token,
        "ca_bundle": args.ca_bundle,
        "log_level": args.log_level,
    }
    if args.no_geo:
        overrides["speedtest_geo_enabled"] = False
    try:
        cfg = Config.load(args.config, overrides)
    except ValueError as e:
        print(f"配置错误: {e}", file=sys.stderr)
        return 2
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
    if args.limit and args.limit > 0:
        nodes = nodes[: args.limit]
        logger.info("调试模式：仅取前 %d 个节点", len(nodes))

    # 统一补齐 node_id
    for n in nodes:
        if not n.get("node_id"):
            n["node_id"] = compute_node_id(n)

    # 地域归属标注（优先 HK/JP/SG/TW/KR，降低美国西海岸权重）
    enrich_nodes_geo(nodes, cfg, logger=logger)

    try:
        kernel = ensure_kernel(
            kernel_path=cfg.speedtest_kernel_path,
            version=cfg.speedtest_kernel_version,
            ca_bundle=cfg.ca_bundle,
            download=not args.no_kernel_download,
            logger=logger,
        )
    except Exception as e:
        logger.error("准备 sing-box 内核失败: %s", e)
        return 1

    verify = cfg.ca_bundle if cfg.ca_bundle else cfg.speedtest_tls_verify
    start_ts = time.monotonic()
    deadline = start_ts + cfg.speedtest_budget_seconds
    run_id = new_run_id()

    try:
        if not args.skip_url_check:
            precheck_url(cfg.speedtest_test_url, verify=verify)

        verify_url = (cfg.speedtest_verify_url or "").strip()
        if verify_url and verify_url == cfg.speedtest_test_url:
            verify_url = ""
        if verify_url and not args.skip_url_check:
            try:
                precheck_url(verify_url, verify=verify)
            except SpeedtestInfrastructureError as e:
                logger.warning("第二测速目标不可用，仅使用主目标: %s", e)
                verify_url = ""
        if verify_url:
            logger.info("第二测速目标（复测阶段）: %s", verify_url)

        # 1. 全量测速（严格证书校验 + Shadowrocket 兼容预过滤）
        full_results = run_speedtest(
            nodes, kernel=kernel, test_url=cfg.speedtest_test_url,
            cfg=cfg, verify=verify, stage="full", logger=logger, deadline=deadline,
        )
        full_usable = rank_usable(full_results)
        if len(full_usable) < cfg.speedtest_min_usable:
            raise SpeedtestValidationError(
                f"第一轮严格可用节点不足: {len(full_usable)} < {cfg.speedtest_min_usable}"
            )

        all_results = list(full_results)
        top_nodes = full_usable

        # 2. 候选复测（主目标 + 可选非 Cloudflare 第二目标）
        if cfg.speedtest_confirm_candidates > 0 and not args.no_confirm:
            # 候选按多样性预选（每凭据/服务器最多 4 条），避免前 N 被同账号变体占满
            cand_cfg = dataclasses.replace(
                cfg,
                speedtest_output_top_n=cfg.speedtest_confirm_candidates,
                speedtest_top_max_per_credential=max(4, cfg.speedtest_top_max_per_credential),
                speedtest_top_max_per_server=max(4, cfg.speedtest_top_max_per_server),
                speedtest_top_max_per_asn=max(10, cfg.speedtest_top_max_per_asn),
            )
            candidates = select_top_nodes(full_usable, cand_cfg)
            cand_ids = {r["node_id"] for r in candidates}
            node_by_id = {n["node_id"]: n for n in nodes}
            cand_nodes = [node_by_id[i] for i in cand_ids if i in node_by_id]
            logger.info("候选复测：从第一轮 %d 个可用节点中按多样性选出 %d 个候选",
                        len(full_usable), len(cand_nodes))
            confirm_cfg = dataclasses.replace(
                cfg,
                speedtest_batch_size=min(cfg.speedtest_batch_size, cfg.speedtest_confirm_concurrency),
                speedtest_batch_processes=1,
                speedtest_concurrency=cfg.speedtest_confirm_concurrency,
            )
            confirm_results = run_speedtest(
                cand_nodes, kernel=kernel, test_url=cfg.speedtest_test_url,
                cfg=confirm_cfg, verify=verify, stage="confirm",
                logger=logger, deadline=deadline,
            )
            all_results.extend(confirm_results)
            confirm_usable = rank_usable(confirm_results)
            if len(confirm_usable) < cfg.speedtest_min_usable:
                raise SpeedtestValidationError(
                    f"主目标复测可用节点不足: {len(confirm_usable)} < {cfg.speedtest_min_usable}"
                )

            if verify_url and confirm_usable:
                primary_ids = {r["node_id"] for r in confirm_usable}
                verify_nodes = [node_by_id[i] for i in primary_ids if i in node_by_id]
                if verify_nodes:
                    verify_cfg = dataclasses.replace(
                        confirm_cfg, speedtest_test_url=verify_url
                    )
                    verify_results = run_speedtest(
                        verify_nodes, kernel=kernel, test_url=verify_url,
                        cfg=verify_cfg, verify=verify, stage="confirm_verify",
                        logger=logger, deadline=deadline,
                    )
                    all_results.extend(verify_results)
                    verify_map = {
                        r["node_id"]: r for r in verify_results
                        if r.get("usable") and r.get("speed_complete")
                    }
                    combined = []
                    for r in confirm_usable:
                        v = verify_map.get(r["node_id"])
                        if not v:
                            continue
                        item = dict(r)
                        item["verify_speed_kbps"] = v.get("speed_kbps", 0.0)
                        item["verify_ttfb_ms"] = v.get("ttfb_ms", 0.0)
                        item["verify_url"] = verify_url
                        item["speed_kbps"] = round(
                            min(float(r.get("speed_kbps", 0)), float(v.get("speed_kbps", 0))), 1
                        )
                        item["ttfb_ms"] = round(
                            max(float(r.get("ttfb_ms", 0)), float(v.get("ttfb_ms", 0))), 1
                        )
                        combined.append(item)
                    confirm_usable = rank_usable(combined)
                    logger.info("双目标复测交集可用: %d 个", len(confirm_usable))

            top_nodes = select_top_nodes(confirm_usable, cfg)
            if len(top_nodes) < cfg.speedtest_output_top_n:
                raise SpeedtestValidationError(
                    f"去重配额后可用节点不足 Top{cfg.speedtest_output_top_n}: {len(top_nodes)}"
                )
        else:
            top_nodes = select_top_nodes(full_usable, cfg)
            if len(top_nodes) < cfg.speedtest_output_top_n:
                raise SpeedtestValidationError(
                    f"去重配额后可用节点不足 Top{cfg.speedtest_output_top_n}: {len(top_nodes)}"
                )

        # 3. 元数据、校验与原子发布
        elapsed = time.monotonic() - start_ts
        summary = summarize_results(all_results, top_nodes)
        top_idents, top_creds, top_servers = set(), set(), set()
        top_asns, top_countries = set(), {}
        for r in top_nodes:
            node = parse_node(r.get("raw") or "")
            if node:
                top_idents.add(identity_key(node))
                top_creds.add(credential_key(node))
            top_servers.add(str(r.get("server", "")).lower())
            if r.get("geo_asn"):
                top_asns.add(r["geo_asn"])
            cc = str(r.get("geo_country") or "UNKNOWN").upper() or "UNKNOWN"
            top_countries[cc] = top_countries.get(cc, 0) + 1
        meta = {
            "run_id": run_id,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "complete": True,
            "kernel_version": cfg.speedtest_kernel_version,
            "test_url": cfg.speedtest_test_url,
            "verify_url": verify_url,
            "geo_enabled": cfg.speedtest_geo_enabled,
            "pool_count": len(nodes),
            "supported_count": summary["tested"],
            "tested_count": summary["tested"],
            "excluded_count": summary["excluded"],
            "usable_count": summary["usable"],
            "published_count": len(top_nodes),
            "top_unique_identities": len(top_idents),
            "top_unique_credentials": len(top_creds),
            "top_unique_servers": len(top_servers),
            "top_unique_asns": len(top_asns),
            "top_by_country": top_countries,
            "compat_excluded_count": sum(
                1 for r in all_results if r.get("error_code") == "compat_excluded"
            ),
            "top_by_protocol": summary["top_by_protocol"],
            "top_avg_speed_kbps": summary["top_avg_speed_kbps"],
            "elapsed_seconds": round(elapsed, 1),
        }
        output_dir = args.output_dir or cfg.node_output_dir
        output_name = args.output_name or cfg.node_output_name
        saved = publish_results(all_results, top_nodes, meta, cfg, output_dir, output_name)
    except SpeedtestBudgetError as e:
        logger.error("测速超出预算，本次结果不发布: %s", e)
        return 3
    except SpeedtestInfrastructureError as e:
        logger.error("基础设施错误，本次结果不发布: %s", e)
        return 4
    except SpeedtestValidationError as e:
        logger.error("结果校验失败，本次结果不发布: %s", e)
        return 5
    except Exception as e:
        logger.exception("测速异常，本次结果不发布: %s", e)
        return 1

    logger.info("发布成功：Top%d，唯一服务器 %d，平均速度 %.1f KB/s，协议分布 %s，耗时 %.1fs",
                len(top_nodes), meta["top_unique_servers"],
                meta["top_avg_speed_kbps"], meta["top_by_protocol"],
                meta["elapsed_seconds"])
    logger.info("Top50 JSON: %s", saved["top_json"])
    logger.info("Top50 TXT : %s", saved["top_txt"])
    logger.info("Top50 SUB : %s", saved["top_sub"])
    logger.info("SR JSON   : %s", saved["sr_json"])
    logger.info("SR TXT    : %s", saved["sr_txt"])
    logger.info("SR SUB    : %s", saved["sr_sub"])
    logger.info("全量结果  : %s", saved["speed"])
    logger.info("元数据    : %s", saved["meta"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
