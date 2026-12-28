"""基于 sing-box 内核的全量可用性 + 下载测速。

架构：每批 N 个节点共用一个 sing-box 进程（N 个 mixed 入站 + N 个出站 +
按入站标签匹配的路由规则，默认出口阻断），进程内并发通过各节点本地端口
请求测速 URL；批次启动失败时二分拆批定位非法出站。
"""

import base64
import json
import os
import platform
import shutil
import socket
import subprocess
import tarfile
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import List, Optional, Tuple

import requests

from .compat import check_shadowrocket, normalize_shadowrocket
from .nodes import (
    credential_key,
    identity_key,
    node_id as compute_node_id,
    parse_node,
)
from .outbound import build_outbound_ex


class SpeedtestInfrastructureError(Exception):
    """内核/目标地址/运行环境级错误，不能把节点批量判坏。"""


class SpeedtestBudgetError(Exception):
    """超出时间预算，本次结果不完整。"""


class SpeedtestValidationError(Exception):
    """结果校验失败（可用数不足、Top50 不满足要求等）。"""


# ---------------------------------------------------------------------- 内核管理
def ensure_kernel(kernel_path: str, version: str, ca_bundle: str = "",
                  download: bool = True, logger=None) -> str:
    """确保固定版本的 sing-box 内核可用；不存在时按固定版本 URL 下载并原子替换。"""
    if kernel_path and os.path.isfile(kernel_path) and os.access(kernel_path, os.X_OK):
        return kernel_path
    found = shutil.which("sing-box")
    if found:
        return found
    if not download:
        raise RuntimeError(f"未找到 sing-box 内核（{kernel_path}），且已禁用自动下载")

    logger = logger or _dummy_logger()
    verify = ca_bundle or True
    arch_map = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
    arch = arch_map.get(platform.machine().lower(), "amd64")
    version = str(version or "").lstrip("v")
    asset_name = f"sing-box-{version}-linux-{arch}.tar.gz"
    url = (f"https://github.com/SagerNet/sing-box/releases/download/"
           f"v{version}/{asset_name}")

    kernel_dir = os.path.dirname(kernel_path) or "bin"
    os.makedirs(kernel_dir, exist_ok=True)
    tmp_tar = None
    tmp_bin = None
    logger.info("下载 sing-box %s（%s）...", version, url)
    try:
        fd, tmp_tar = tempfile.mkstemp(prefix="sing-box-", suffix=".tar.gz", dir=kernel_dir)
        os.close(fd)
        with requests.get(url, headers={"User-Agent": "github-repo-crawler/1.0"},
                          timeout=120, verify=verify, stream=True) as r:
            r.raise_for_status()
            with open(tmp_tar, "wb") as f:
                for chunk in r.iter_content(chunk_size=1024 * 256):
                    if chunk:
                        f.write(chunk)

        with tarfile.open(tmp_tar, "r:gz") as tf:
            member = None
            for m in tf.getmembers():
                if m.isfile() and os.path.basename(m.name) == "sing-box":
                    member = m
                    break
            if member is None:
                raise RuntimeError("发布包中未找到 sing-box 可执行文件")
            fd2, tmp_bin = tempfile.mkstemp(prefix="sing-box-bin-", dir=kernel_dir)
            os.close(fd2)
            with open(tmp_bin, "wb") as out:
                shutil.copyfileobj(tf.extractfile(member), out)
        os.chmod(tmp_bin, 0o755)

        # 校验可执行与版本
        res = subprocess.run([tmp_bin, "version"], capture_output=True, text=True, timeout=10)
        if res.returncode != 0:
            raise RuntimeError(f"sing-box 版本校验失败: {res.stderr[:200]}")
        os.replace(tmp_bin, kernel_path)
        tmp_bin = None
        logger.info("sing-box 内核就绪: %s（版本 %s）", kernel_path, res.stdout.strip()[:80])
        return kernel_path
    finally:
        for p in (tmp_tar, tmp_bin):
            if p and os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


# ---------------------------------------------------------------------- 单节点测速
def _base_result(node: dict, test_url: str, stage: str) -> dict:
    return {
        "node_id": node.get("node_id") or compute_node_id(node),
        "protocol": node.get("protocol", ""),
        "name": node.get("name", ""),
        "server": node.get("server", ""),
        "port": node.get("port", 0),
        "raw": node.get("raw") or "",
        "usable": False,
        "speed_kbps": 0.0,
        "downloaded_bytes": 0,
        "elapsed_ms": 0,
        "ttfb_ms": 0,
        "download_ms": 0,
        "speed_complete": False,
        "tls_insecure": False,
        "compat_shadowrocket": False,
        "rank_score": 0.0,
        "geo_ip": node.get("geo_ip", ""),
        "geo_country": node.get("geo_country", ""),
        "geo_region": node.get("geo_region", ""),
        "geo_city": node.get("geo_city", ""),
        "geo_asn": node.get("geo_asn", ""),
        "geo_org": node.get("geo_org", ""),
        "geo_hosting": bool(node.get("geo_hosting", False)),
        "geo_factor": float(node.get("geo_factor", 1.0) or 1.0),
        "last_seen": node.get("last_seen", ""),
        "error_code": "",
        "error": "",
        "test_url": test_url,
        "tested_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stage": stage,
    }


def test_node_via_proxy(result: dict, port: int, test_url: str, cfg,
                        verify=True, deadline: Optional[float] = None) -> dict:
    """通过本地 mixed 代理端口测速单个节点，填充 result。"""
    if deadline is not None and time.monotonic() > deadline:
        result["error_code"] = "budget_exceeded"
        result["error"] = "超出测速时间预算"
        return result

    timeout = cfg.speedtest_timeout
    connect_timeout = cfg.speedtest_connect_timeout
    probe_bytes = cfg.speedtest_probe_bytes
    max_bytes = cfg.speedtest_max_bytes
    proxies = {"http": f"http://127.0.0.1:{port}", "https": f"http://127.0.0.1:{port}"}
    session = requests.Session()
    session.trust_env = False  # 不使用环境代理，显式走节点回环代理
    start = time.monotonic()
    hard_deadline = start + timeout
    if deadline is not None:
        hard_deadline = min(hard_deadline, deadline)
    downloaded = 0
    headers_done = None
    first_body = None
    last_body = None
    timed_out = False
    warmup_bytes = min(65536, max_bytes // 8)
    post_first = None
    try:
        resp = session.get(
            test_url,
            stream=True,
            timeout=(min(connect_timeout, timeout), timeout),
            proxies=proxies,
            verify=verify,
            allow_redirects=False,
            headers={"Accept-Encoding": "identity", "User-Agent": "github-repo-crawler/1.0"},
        )
        try:
            headers_done = time.monotonic()
            result["ttfb_ms"] = round((headers_done - start) * 1000, 1)
            if resp.status_code != 200:
                result["error_code"] = f"http_{resp.status_code}"
                result["error"] = f"HTTP {resp.status_code}"
                return result
            for chunk in resp.iter_content(chunk_size=64 * 1024):
                if not chunk:
                    continue
                now = time.monotonic()
                if first_body is None:
                    first_body = now
                last_body = now
                downloaded += len(chunk)
                if downloaded > warmup_bytes and post_first is None:
                    post_first = now
                if downloaded >= max_bytes:
                    result["speed_complete"] = True
                    break
                if now >= hard_deadline:
                    timed_out = True
                    break
        finally:
            resp.close()
    except requests.exceptions.Timeout as e:
        if downloaded >= probe_bytes and first_body is not None:
            timed_out = True
        else:
            result["error_code"] = "timeout"
            result["error"] = f"Timeout: {str(e)[:150]}"
            result["downloaded_bytes"] = downloaded
            result["elapsed_ms"] = int((time.monotonic() - start) * 1000)
            return result
    except requests.exceptions.SSLError as e:
        result["downloaded_bytes"] = downloaded
        result["error_code"] = "tls"
        result["error"] = f"SSLError: {str(e)[:150]}"
        result["elapsed_ms"] = int((time.monotonic() - start) * 1000)
        return result
    except (requests.exceptions.ConnectionError, requests.exceptions.ProxyError) as e:
        # 流式读取中途读超时会被 requests 包装为 ConnectionError；
        # 若已收到足够正文，仍视为可用（只是未测完）
        if downloaded >= probe_bytes and first_body is not None:
            timed_out = True
        else:
            result["downloaded_bytes"] = downloaded
            result["elapsed_ms"] = int((time.monotonic() - start) * 1000)
            result["error_code"] = "connect"
            result["error"] = f"ConnectionError: {str(e)[:150]}"
            return result
    except requests.RequestException as e:
        if downloaded >= probe_bytes and first_body is not None:
            timed_out = True
        else:
            result["downloaded_bytes"] = downloaded
            result["elapsed_ms"] = int((time.monotonic() - start) * 1000)
            result["error_code"] = "request_error"
            result["error"] = f"{type(e).__name__}: {str(e)[:150]}"
            return result
    finally:
        session.close()

    elapsed = max(time.monotonic() - start, 0.001)
    result["downloaded_bytes"] = downloaded
    result["elapsed_ms"] = int(elapsed * 1000)

    if downloaded < probe_bytes:
        if timed_out:
            result["error_code"] = "short_body_timeout"
        else:
            result["error_code"] = "short_body"
        result["error"] = f"正文不足 {probe_bytes} 字节（收到 {downloaded}）"
        return result

    end_ts = last_body or time.monotonic()
    begin_ts = first_body or headers_done or start
    body_sec = end_ts - begin_ts
    if body_sec <= 0.001:
        body_sec = max(end_ts - (headers_done or start), 0.001)
    result["download_ms"] = round(body_sec * 1000, 1)
    if not timed_out and downloaded >= probe_bytes:
        result["speed_complete"] = True
    result["usable"] = True
    # 稳态速度：扣除预热字节后按后段正文时间计算，降低短突发/缓冲高估
    post_bytes = max(downloaded - warmup_bytes, 0)
    post_sec = (end_ts - post_first) if post_first is not None else 0.0
    if post_bytes > 0 and post_sec > 0.001:
        result["speed_kbps"] = round(post_bytes / 1024.0 / post_sec, 1)
    else:
        result["speed_kbps"] = round(downloaded / 1024.0 / body_sec, 1)
    if timed_out:
        result["speed_complete"] = False
        result["error_code"] = "timeout_partial"
    return result


# ---------------------------------------------------------------------- 批量测速
def _allocate_ports(count: int) -> List[int]:
    sockets = []
    ports = []
    try:
        for _ in range(count):
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind(("127.0.0.1", 0))
            ports.append(s.getsockname()[1])
            sockets.append(s)
        return ports
    finally:
        for s in sockets:
            try:
                s.close()
            except OSError:
                pass


def _wait_ports(ports: List[int], proc: subprocess.Popen, timeout: float = 2.5) -> bool:
    deadline = time.time() + timeout
    pending = set(ports)
    while pending and time.time() < deadline:
        if proc.poll() is not None:
            return False
        for port in list(pending):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    pending.remove(port)
            except OSError:
                pass
        if pending:
            time.sleep(0.05)
    return not pending


def _build_batch_config(items: List[Tuple[dict, dict]], ports: List[int]) -> dict:
    """items: [(node, outbound)]；每个入站显式路由到自己的出站，默认出口阻断。"""
    inbounds = []
    outbounds = [{"type": "socks", "tag": "blocked", "server": "127.0.0.1", "server_port": 1}]
    rules = []
    for idx, (_node, outbound) in enumerate(items):
        in_tag, out_tag = f"in{idx}", f"out{idx}"
        inbounds.append({
            "type": "mixed", "tag": in_tag, "listen": "127.0.0.1", "listen_port": ports[idx],
        })
        ob = dict(outbound)
        ob["tag"] = out_tag
        outbounds.append(ob)
        rules.append({"inbound": [in_tag], "action": "route", "outbound": out_tag})
    return {
        "log": {"level": "error"},
        "inbounds": inbounds,
        "outbounds": outbounds,
        "route": {"rules": rules, "final": "blocked"},
    }


def _terminate(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass


def _try_batch(kernel: str, items: List[Tuple[dict, dict]], cfg, test_url: str,
               verify, workers: int, deadline: Optional[float], stage: str):
    """尝试用共享进程测一批节点；启动失败返回 (None, error_text)。"""
    ports = _allocate_ports(len(items))
    config = _build_batch_config(items, ports)
    with tempfile.TemporaryDirectory() as td:
        cfg_path = os.path.join(td, "config.json")
        err_path = os.path.join(td, "stderr.log")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(config, f)
        with open(err_path, "wb") as errfile:
            proc = subprocess.Popen(
                [kernel, "run", "-c", cfg_path],
                stdout=subprocess.DEVNULL,
                stderr=errfile,
            )
        try:
            if not _wait_ports(ports, proc, timeout=2.5):
                _terminate(proc)
                err_text = ""
                try:
                    with open(err_path, "rb") as f:
                        err_text = f.read().decode("utf-8", errors="ignore").strip()[-300:]
                except OSError:
                    pass
                return None, err_text or "sing-box 启动超时"

            results: List[Optional[dict]] = [None] * len(items)
            with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
                futures = {}
                for idx, (node, _ob) in enumerate(items):
                    base = _base_result(node, test_url, stage)
                    futures[executor.submit(
                        test_node_via_proxy, base, ports[idx], test_url, cfg, verify, deadline
                    )] = idx
                for fut in as_completed(futures):
                    idx = futures[fut]
                    try:
                        results[idx] = fut.result()
                    except Exception as e:
                        node = items[idx][0]
                        r = _base_result(node, test_url, stage)
                        r["error_code"] = "internal_error"
                        r["error"] = f"{type(e).__name__}: {str(e)[:150]}"
                        results[idx] = r
            return [r for r in results if r is not None], ""
        finally:
            _terminate(proc)


def _test_chunk(kernel: str, items: List[Tuple[dict, dict]], cfg, test_url: str,
                verify, workers: int, deadline: Optional[float], stage: str,
                health: dict, health_lock: threading.Lock, logger) -> List[dict]:
    """测一个批次；启动失败时二分拆批。"""
    res, err = _try_batch(kernel, items, cfg, test_url, verify, workers, deadline, stage)
    if res is not None:
        with health_lock:
            health["tested"] += len(res)
            health["usable"] += sum(1 for r in res if r.get("usable"))
        return res

    if len(items) > 1:
        mid = len(items) // 2
        left = _test_chunk(kernel, items[:mid], cfg, test_url, verify, workers,
                           deadline, stage, health, health_lock, logger)
        right = _test_chunk(kernel, items[mid:], cfg, test_url, verify, workers,
                            deadline, stage, health, health_lock, logger)
        return left + right

    # 单节点仍启动失败：记录为配置错误；若连续大量单节点失败，判定环境故障
    node = items[0][0]
    r = _base_result(node, test_url, stage)
    r["error_code"] = "config_error"
    r["error"] = f"sing-box 启动失败: {err[:200]}"
    with health_lock:
        health["tested"] += 1
        health["config_error"] += 1
        if health["config_error"] >= 10 and health["usable"] == 0:
            raise SpeedtestInfrastructureError(
                f"sing-box 连续 {health['config_error']} 个配置启动失败且无可用节点，"
                f"疑似内核/配置格式不兼容: {err[:200]}"
            )
    return [r]


def run_speedtest(nodes: List[dict], kernel: str, test_url: str, cfg,
                  verify=True, stage: str = "full", logger=None,
                  deadline: Optional[float] = None) -> List[dict]:
    """全量测速：返回所有节点的终态结果（含 excluded）。"""
    logger = logger or _dummy_logger()
    results: List[dict] = []
    test_items: List[Tuple[dict, dict]] = []
    tls_insecure_by_id: dict = {}
    compat_ok_ids: set = set()

    for node in nodes:
        compat = check_shadowrocket(node)
        if not compat["ok"]:
            r = _base_result(node, test_url, "excluded")
            r["error_code"] = "compat_excluded"
            r["error"] = compat["reason"]
            results.append(r)
            continue
        ex = build_outbound_ex(node.get("raw") or "")
        if ex["status"] != "ok":
            r = _base_result(node, test_url, "excluded")
            r["error_code"] = ex["status"]
            r["error"] = ex["reason"]
            results.append(r)
            continue
        nid = node.get("node_id") or compute_node_id(node)
        tls_insecure_by_id[nid] = bool(ex.get("tls_insecure"))
        compat_ok_ids.add(nid)
        test_items.append((node, ex["outbound"]))

    total = len(test_items)
    logger.info("开始测速[%s]：受支持 %d 个，excluded %d 个，批次大小 %d，批次进程 %d，并发 %d",
                stage, total, len(results), cfg.speedtest_batch_size,
                cfg.speedtest_batch_processes, cfg.speedtest_concurrency)
    if total == 0:
        return results

    batch_size = max(1, cfg.speedtest_batch_size)
    batches = [list(range(i, min(i + batch_size, total))) for i in range(0, total, batch_size)]
    # 每个节点预先构造结果对象，批次完成后回填
    result_slots: List[Optional[dict]] = [None] * total
    batch_processes = max(1, cfg.speedtest_batch_processes)
    workers = max(1, cfg.speedtest_concurrency // batch_processes)
    health = {"tested": 0, "usable": 0, "config_error": 0}
    health_lock = threading.Lock()
    done = 0
    started = time.monotonic()

    executor = ThreadPoolExecutor(max_workers=batch_processes)
    futures = {}
    try:
        for batch_idx in batches:
            items = [test_items[i] for i in batch_idx]
            label = f"{stage}-{batch_idx[0]}"
            fut = executor.submit(
                _test_chunk, kernel, items, cfg, test_url, verify, workers,
                deadline, stage, health, health_lock, logger,
            )
            futures[fut] = batch_idx
        for fut in as_completed(futures):
            batch_idx = futures[fut]
            batch_res = fut.result()  # 基础设施错误直接向上抛
            for i, r in zip(batch_idx, batch_res):
                result_slots[i] = r
            done += len(batch_res)
            if deadline is not None and time.monotonic() > deadline:
                raise SpeedtestBudgetError("超出测速时间预算")
            usable_done = sum(1 for r in result_slots if r and r.get("usable"))
            logger.info("[%s] 批次完成 %d/%d，已可用 %d，耗时 %.1fs",
                        stage, done, total, usable_done, time.monotonic() - started)
    except Exception:
        for f in futures:
            f.cancel()
        raise
    finally:
        executor.shutdown(wait=False, cancel_futures=True)

    for r in result_slots:
        if r is not None:
            nid = r.get("node_id")
            r["tls_insecure"] = tls_insecure_by_id.get(nid, False)
            r["compat_shadowrocket"] = nid in compat_ok_ids
            if r.get("error_code") == "budget_exceeded":
                raise SpeedtestBudgetError("部分节点因超出测速时间预算未完成")
            results.append(r)

    # 目标地址整体故障检测
    tested = [r for r in results if r.get("stage") != "excluded"]
    usable = [r for r in tested if r.get("usable")]
    if tested and not usable:
        from collections import Counter
        top_code, top_count = Counter(r.get("error_code") for r in tested).most_common(1)[0]
        if top_code and top_code not in ("config_error", "budget_exceeded") \
                and top_count >= 0.9 * len(tested):
            raise SpeedtestInfrastructureError(
                f"全部 {len(tested)} 个节点失败且集中在 {top_code}（{top_count} 个），"
                f"疑似测速地址或网络故障"
            )

    logger.info("测速[%s]完成：受支持 %d，可用 %d，耗时 %.1fs",
                stage, total, len(usable), time.monotonic() - started)
    return results


# ---------------------------------------------------------------------- 校验与发布
def rank_usable(results: List[dict]) -> List[dict]:
    """响应完整且可用的节点按综合分排序（速度 / 延迟惩罚）。"""
    items = [r for r in results if r.get("usable") and r.get("speed_complete")]
    for r in items:
        speed = float(r.get("speed_kbps", 0.0))
        ttfb = float(r.get("ttfb_ms", 0.0) or 0.0)
        geo = float(r.get("geo_factor", 1.0) or 1.0)
        r["rank_score"] = round(speed / (1.0 + ttfb / 1000.0) * geo, 1)
    items.sort(key=lambda r: (
        -r.get("rank_score", 0.0), -r.get("speed_kbps", 0.0), r.get("ttfb_ms", 0.0),
    ))
    return items


def select_top_nodes(usable: List[dict], cfg) -> List[dict]:
    """严格多样性选择 TopN：同一身份/凭据/服务器满足配额，宁缺毋滥。"""
    selected: List[dict] = []
    identities = set()
    cred_counts: dict = {}
    server_counts: dict = {}
    asn_counts: dict = {}
    for r in usable:
        node = parse_node(r.get("raw") or "")
        if not node:
            continue
        ident = identity_key(node)
        cred = credential_key(node)
        server = str(r.get("server") or node.get("server") or "").lower()
        asn = str(r.get("geo_asn") or "")
        if ident in identities:
            continue
        if cred_counts.get(cred, 0) >= cfg.speedtest_top_max_per_credential:
            continue
        if server_counts.get(server, 0) >= cfg.speedtest_top_max_per_server:
            continue
        if asn and asn_counts.get(asn, 0) >= cfg.speedtest_top_max_per_asn:
            continue
        selected.append(r)
        identities.add(ident)
        cred_counts[cred] = cred_counts.get(cred, 0) + 1
        server_counts[server] = server_counts.get(server, 0) + 1
        if asn:
            asn_counts[asn] = asn_counts.get(asn, 0) + 1
        if len(selected) >= cfg.speedtest_output_top_n:
            break
    return selected


def validate_top(top: List[dict], cfg) -> None:
    if len(top) < cfg.speedtest_min_usable or len(top) > cfg.speedtest_output_top_n:
        raise SpeedtestValidationError(
            f"Top 数量需在 {cfg.speedtest_min_usable}-{cfg.speedtest_output_top_n} 之间: {len(top)}"
        )
    if not all(r.get("usable") for r in top):
        raise SpeedtestValidationError("Top 列表包含不可用节点")
    if not all(r.get("speed_complete") for r in top):
        raise SpeedtestValidationError("Top 列表包含未完成测速的节点")
    if not all(r.get("compat_shadowrocket") for r in top):
        raise SpeedtestValidationError("Top 列表包含不兼容 Shadowrocket 的节点")
    ids = [r.get("node_id") for r in top]
    if len(set(ids)) != len(ids):
        raise SpeedtestValidationError("Top 列表存在重复节点")
    if any(not r.get("raw") for r in top):
        raise SpeedtestValidationError("Top 列表存在缺少链接的节点")

    identities = set()
    cred_counts: dict = {}
    server_counts: dict = {}
    asn_counts: dict = {}
    for r in top:
        node = parse_node(r.get("raw") or "")
        if not node:
            raise SpeedtestValidationError("Top 列表存在无法解析的节点")
        ident = identity_key(node)
        if ident in identities:
            raise SpeedtestValidationError("Top 列表存在重复身份节点")
        identities.add(ident)
        cred = credential_key(node)
        cred_counts[cred] = cred_counts.get(cred, 0) + 1
        if cred_counts[cred] > cfg.speedtest_top_max_per_credential:
            raise SpeedtestValidationError("Top 列表超出同凭据配额")
        server = str(r.get("server") or node.get("server") or "").lower()
        server_counts[server] = server_counts.get(server, 0) + 1
        if server_counts[server] > cfg.speedtest_top_max_per_server:
            raise SpeedtestValidationError("Top 列表超出同服务器配额")
        asn = str(r.get("geo_asn") or "")
        if asn:
            asn_counts[asn] = asn_counts.get(asn, 0) + 1
            if asn_counts[asn] > cfg.speedtest_top_max_per_asn:
                raise SpeedtestValidationError("Top 列表超出同 ASN 配额")


def publish_results(all_results: List[dict], top_nodes: List[dict], meta: dict,
                    cfg, output_dir: str, output_name: str) -> dict:
    """校验后写入暂存目录并逐文件原子替换；元数据最后写入。"""
    validate_top(top_nodes, cfg)
    os.makedirs(output_dir, exist_ok=True)
    staging = tempfile.mkdtemp(prefix=".staging-", dir=output_dir)
    try:
        files = {}

        def _write(name: str, content: str):
            path = os.path.join(staging, name)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
            files[name] = path

        _write(f"{output_name}_speed.json", json.dumps(all_results, ensure_ascii=False, indent=2))
        top_json = json.dumps(top_nodes, ensure_ascii=False, indent=2)
        _write(f"{output_name}_top50.json", top_json)
        _write(f"{output_name}_usable.json", top_json)
        links = [r["raw"] for r in top_nodes]
        txt = "\n".join(links) + "\n"
        sub = base64.b64encode("\n".join(links).encode("utf-8")).decode("ascii")
        for prefix in (f"{output_name}_top50", f"{output_name}_usable"):
            _write(f"{prefix}.txt", txt)
            _write(f"{prefix}_sub.txt", sub)

        # Shadowrocket 专用规范化订阅
        sr_nodes = []
        sr_links = []
        for r in top_nodes:
            norm = normalize_shadowrocket(r)
            if not norm:
                raise SpeedtestValidationError(
                    f"Shadowrocket 规范化失败: {r.get('name')}"
                )
            entry = dict(r)
            entry["original_raw"] = r["raw"]
            entry["raw"] = norm
            sr_nodes.append(entry)
            sr_links.append(norm)
        _write(f"{output_name}_shadowrocket.json",
               json.dumps(sr_nodes, ensure_ascii=False, indent=2))
        sr_txt = "\n".join(sr_links) + "\n"
        _write(f"{output_name}_shadowrocket.txt", sr_txt)
        _write(f"{output_name}_shadowrocket_sub.txt",
               base64.b64encode("\n".join(sr_links).encode("utf-8")).decode("ascii"))

        _write(f"{output_name}_meta.json", json.dumps(meta, ensure_ascii=False, indent=2))

        # 逐文件原子替换，meta 最后
        ordered = [n for n in files if not n.endswith("_meta.json")] + \
                  [n for n in files if n.endswith("_meta.json")]
        for name in ordered:
            os.replace(files[name], os.path.join(output_dir, name))
    finally:
        shutil.rmtree(staging, ignore_errors=True)

    return {
        "speed": os.path.join(output_dir, f"{output_name}_speed.json"),
        "top_json": os.path.join(output_dir, f"{output_name}_top50.json"),
        "top_txt": os.path.join(output_dir, f"{output_name}_top50.txt"),
        "top_sub": os.path.join(output_dir, f"{output_name}_top50_sub.txt"),
        "usable_json": os.path.join(output_dir, f"{output_name}_usable.json"),
        "usable_txt": os.path.join(output_dir, f"{output_name}_usable.txt"),
        "usable_sub": os.path.join(output_dir, f"{output_name}_usable_sub.txt"),
        "sr_json": os.path.join(output_dir, f"{output_name}_shadowrocket.json"),
        "sr_txt": os.path.join(output_dir, f"{output_name}_shadowrocket.txt"),
        "sr_sub": os.path.join(output_dir, f"{output_name}_shadowrocket_sub.txt"),
        "meta": os.path.join(output_dir, f"{output_name}_meta.json"),
    }


def precheck_url(url: str, verify=True, timeout: float = 10.0) -> None:
    """测速前直连检查目标 URL 是否可用。"""
    try:
        resp = requests.get(url, stream=True, timeout=timeout, verify=verify,
                            allow_redirects=False,
                            headers={"User-Agent": "github-repo-crawler/1.0"})
        try:
            if resp.status_code != 200:
                raise SpeedtestInfrastructureError(
                    f"测速目标不可用: HTTP {resp.status_code} {url}"
                )
        finally:
            resp.close()
    except requests.RequestException as e:
        raise SpeedtestInfrastructureError(f"测速目标直连失败: {e}")


def summarize_results(results: List[dict], top_nodes: List[dict]) -> dict:
    # 只统计第一轮全量结果，复测结果不重复计入总数
    primary = [r for r in results if r.get("stage") not in ("confirm", "confirm_verify")]
    tested = [r for r in primary if r.get("stage") != "excluded"]
    usable = [r for r in primary if r.get("usable")]
    by_proto: dict = {}
    for r in top_nodes:
        p = r.get("protocol", "")
        by_proto[p] = by_proto.get(p, 0) + 1
    avg = round(sum(r.get("speed_kbps", 0) for r in top_nodes) / len(top_nodes), 1) \
        if top_nodes else 0
    return {
        "total": len(primary),
        "tested": len(tested),
        "excluded": len(primary) - len(tested),
        "usable": len(usable),
        "published": len(top_nodes),
        "top_by_protocol": by_proto,
        "top_avg_speed_kbps": avg,
    }


def new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:6]


def _dummy_logger():
    class _L:
        def info(self, *a, **k):
            pass

        def warning(self, *a, **k):
            pass

        def debug(self, *a, **k):
            pass
    return _L()
