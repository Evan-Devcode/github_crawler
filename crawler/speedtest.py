"""基于 sing-box 内核的真实可用性 + 下载测速。

每个节点独立生成 sing-box 配置并启动临时进程，监听本机随机端口的 mixed 代理，
通过该代理请求测速 URL，统计是否可用与下载速率（KB/s），测完立即停止进程。
"""

import base64
import json
import os
import platform
import random
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from typing import List, Optional

import requests

from .outbound import build_outbound, is_supported

SING_BOX_RELEASE_API = "https://api.github.com/repos/SagerNet/sing-box/releases/latest"


# ---------------------------------------------------------------------- 内核管理
def ensure_kernel(kernel_path: str, token: str = "", ca_bundle: str = "",
                  download: bool = True, logger=None) -> str:
    """确保 sing-box 内核可用；不存在时从 GitHub Releases 自动下载。"""
    if kernel_path and os.path.isfile(kernel_path) and os.access(kernel_path, os.X_OK):
        return kernel_path
    found = shutil.which("sing-box")
    if found:
        return found
    if not download:
        raise RuntimeError(f"未找到 sing-box 内核（{kernel_path}），且已禁用自动下载")

    logger = logger or _dummy_logger()
    verify = ca_bundle or True
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "github-repo-crawler/1.0",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    logger.info("未找到 sing-box 内核，从 GitHub Releases 下载最新版本...")
    resp = requests.get(SING_BOX_RELEASE_API, headers=headers, timeout=30, verify=verify)
    resp.raise_for_status()
    release = resp.json()
    tag = release.get("tag_name", "")
    assets = release.get("assets") or []

    arch_map = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}
    arch = arch_map.get(platform.machine().lower(), "amd64")
    suffix = f"linux-{arch}.tar.gz"
    candidates = [a for a in assets if a.get("name", "").endswith(suffix)]
    if not candidates:
        raise RuntimeError(f"未找到适配当前平台的 sing-box 发布包: {suffix}")
    # 优先非 musl 构建
    non_musl = [a for a in candidates if "musl" not in a["name"]]
    asset = (non_musl or candidates)[0]

    kernel_dir = os.path.dirname(kernel_path) or "bin"
    os.makedirs(kernel_dir, exist_ok=True)
    tmp_path = kernel_path + ".download"

    logger.info("下载 %s（%.1f MB）...", asset["name"], asset.get("size", 0) / 1024 / 1024)
    with requests.get(asset["browser_download_url"], headers={"User-Agent": headers["User-Agent"]},
                      timeout=120, verify=verify, stream=True) as r:
        r.raise_for_status()
        with open(tmp_path, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 256):
                if chunk:
                    f.write(chunk)

    # 解压出 sing-box 二进制
    try:
        with tarfile.open(tmp_path, "r:gz") as tf:
            member = None
            for m in tf.getmembers():
                if m.isfile() and os.path.basename(m.name) == "sing-box":
                    member = m
                    break
            if member is None:
                raise RuntimeError("发布包中未找到 sing-box 可执行文件")
            src = tf.extractfile(member)
            with open(kernel_path, "wb") as out:
                shutil.copyfileobj(src, out)
    finally:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)

    os.chmod(kernel_path, 0o755)
    logger.info("sing-box 内核就绪: %s（版本 %s）", kernel_path, tag)
    return kernel_path


# ---------------------------------------------------------------------- 单节点测速
def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_port(port: int, proc: subprocess.Popen, timeout: float = 2.0) -> bool:
    """等待 sing-box 本地代理端口就绪；进程提前退出返回 False。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return True
        except OSError:
            time.sleep(0.05)
    return False


def _read_stderr(proc: subprocess.Popen) -> str:
    try:
        data = proc.stderr.read() if proc.stderr else b""
        return data.decode("utf-8", errors="ignore").strip()[:300]
    except Exception:
        return ""


def test_node(node: dict, kernel: str, test_url: str, timeout: float = 8.0,
              max_bytes: int = 1024 * 1024, verify=True) -> dict:
    """测试单个节点：返回带 usable / speed_kbps 等字段的结果字典。"""
    raw = node.get("raw") or ""
    result = {
        "protocol": node.get("protocol", ""),
        "name": node.get("name", ""),
        "server": node.get("server", ""),
        "port": node.get("port", 0),
        "raw": raw,
        "usable": False,
        "speed_kbps": 0.0,
        "downloaded_bytes": 0,
        "elapsed_ms": 0,
        "error": "",
        "test_url": test_url,
        "tested_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }

    if not raw or not is_supported(raw):
        result["error"] = "unsupported protocol"
        return result
    outbound = build_outbound(raw)
    if outbound is None:
        result["error"] = "invalid node config"
        return result

    port = _free_port()
    config = {
        "log": {"level": "error"},
        "inbounds": [{"type": "mixed", "listen": "127.0.0.1", "listen_port": port}],
        "outbounds": [outbound],
    }

    with tempfile.TemporaryDirectory() as td:
        cfg_path = os.path.join(td, "config.json")
        with open(cfg_path, "w", encoding="utf-8") as f:
            json.dump(config, f)

        proc = subprocess.Popen(
            [kernel, "run", "-c", cfg_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
        try:
            if not _wait_port(port, proc, timeout=2.5):
                proc.terminate()
                try:
                    proc.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                err = _read_stderr(proc)
                result["error"] = f"sing-box 启动失败: {err}" if err else "sing-box 启动超时"
                return result

            proxies = {
                "http": f"http://127.0.0.1:{port}",
                "https": f"http://127.0.0.1:{port}",
            }
            start = time.monotonic()
            downloaded = 0
            with requests.get(
                test_url,
                stream=True,
                timeout=(timeout, timeout),
                proxies=proxies,
                verify=verify,
            ) as resp:
                if resp.status_code != 200:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                for chunk in resp.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    downloaded += len(chunk)
                    if downloaded >= max_bytes or time.monotonic() - start > timeout:
                        break

            elapsed = max(time.monotonic() - start, 0.001)
            if downloaded <= 0:
                raise RuntimeError("下载内容为空")
            result["usable"] = True
            result["downloaded_bytes"] = downloaded
            result["elapsed_ms"] = int(elapsed * 1000)
            result["speed_kbps"] = round(downloaded / 1024.0 / elapsed, 1)
        except Exception as e:
            result["error"] = f"{type(e).__name__}: {str(e)[:200]}"
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            if proc.stderr:
                try:
                    proc.stderr.close()
                except Exception:
                    pass
    return result


# ---------------------------------------------------------------------- 批量测速
def run_speedtest(nodes: List[dict], kernel: str, test_url: str,
                  timeout: float = 8.0, max_bytes: int = 1024 * 1024,
                  concurrency: int = 8, top: Optional[int] = None,
                  random_sample: bool = False, seed: Optional[int] = None,
                  verify=True, logger=None) -> List[dict]:
    """并发测试节点，返回与输入顺序对应的结果列表（top 采样时为采样子集）。"""
    targets = list(nodes)
    if top and 0 < top < len(targets):
        if random_sample:
            rng = random.Random(seed if seed is not None else int(time.time() // 86400))
            targets = rng.sample(targets, top)
        else:
            targets = targets[:top]

    total = len(targets)
    logger = logger or _dummy_logger()
    logger.info("开始测速：共 %d 个节点，并发 %d，单节点超时 %.0fs，测速地址 %s",
                total, concurrency, timeout, test_url)

    results: List[Optional[dict]] = [None] * total
    done = 0
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as executor:
        futures = {
            executor.submit(
                test_node, node, kernel, test_url, timeout, max_bytes, verify
            ): idx
            for idx, node in enumerate(targets)
        }
        for fut in as_completed(futures):
            idx = futures[fut]
            try:
                res = fut.result()
            except Exception as e:  # 兜底，避免单个线程异常影响整体
                node = targets[idx]
                res = {
                    "protocol": node.get("protocol", ""),
                    "name": node.get("name", ""),
                    "server": node.get("server", ""),
                    "port": node.get("port", 0),
                    "raw": node.get("raw", ""),
                    "usable": False,
                    "speed_kbps": 0.0,
                    "downloaded_bytes": 0,
                    "elapsed_ms": 0,
                    "error": f"{type(e).__name__}: {str(e)[:200]}",
                    "test_url": test_url,
                    "tested_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                }
            results[idx] = res
            done += 1
            if res["usable"]:
                logger.info("[%d/%d] ✓ %s %s %.1f KB/s",
                            done, total, res["protocol"], res["name"], res["speed_kbps"])
            else:
                logger.debug("[%d/%d] ✗ %s %s %s",
                             done, total, res["protocol"], res["name"], res["error"])

    usable = sum(1 for r in results if r and r["usable"])
    logger.info("测速完成：可用 %d / %d", usable, total)
    return [r for r in results if r is not None]


def save_results(results: List[dict], output_dir: str, output_name: str) -> dict:
    """保存测速结果与可用节点精简订阅。"""
    os.makedirs(output_dir, exist_ok=True)
    speed_path = os.path.join(output_dir, f"{output_name}_speed.json")
    usable_json = os.path.join(output_dir, f"{output_name}_usable.json")
    usable_txt = os.path.join(output_dir, f"{output_name}_usable.txt")
    usable_sub = os.path.join(output_dir, f"{output_name}_usable_sub.txt")

    with open(speed_path, "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=2)

    usable_nodes = sorted(
        [r for r in results if r.get("usable")],
        key=lambda r: r.get("speed_kbps", 0),
        reverse=True,
    )
    with open(usable_json, "w", encoding="utf-8") as f:
        json.dump(usable_nodes, f, ensure_ascii=False, indent=2)

    links = [r["raw"] for r in usable_nodes]
    with open(usable_txt, "w", encoding="utf-8") as f:
        f.write("\n".join(links) + ("\n" if links else ""))

    sub_content = base64.b64encode("\n".join(links).encode("utf-8")).decode("ascii")
    with open(usable_sub, "w", encoding="utf-8") as f:
        f.write(sub_content)

    return {
        "speed": speed_path,
        "usable_json": usable_json,
        "usable_txt": usable_txt,
        "usable_sub": usable_sub,
        "usable_count": len(usable_nodes),
        "total": len(results),
    }


def summarize_results(results: List[dict]) -> dict:
    """汇总可用节点协议分布与平均速度。"""
    usable = [r for r in results if r.get("usable")]
    by_proto: dict = {}
    for r in usable:
        p = r.get("protocol", "")
        by_proto[p] = by_proto.get(p, 0) + 1
    avg = round(sum(r.get("speed_kbps", 0) for r in usable) / len(usable), 1) if usable else 0
    return {"total": len(results), "usable": len(usable), "by_protocol": by_proto,
            "avg_speed_kbps": avg}


def _dummy_logger():
    class _L:
        def info(self, *a, **k):
            pass

        def warning(self, *a, **k):
            pass

        def debug(self, *a, **k):
            pass
    return _L()
