"""从 GitHub 公开仓库与订阅地址拉取代理节点。"""

import threading
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from .client import GitHubAPIError, GitHubClient
from .nodes import dedup_key, identity_key, node_id, parse_content, parse_node

# 动态发现节点仓库的默认搜索词
DEFAULT_DYNAMIC_QUERIES = [
    "free v2ray nodes",
    "free ssr nodes",
    "free shadowsocks nodes",
    "free vless nodes",
    "free proxy nodes",
    "topic:free-nodes",
    "v2ray subscription",
    "clash free nodes",
    "ssr subscription",
    "free nodes subscription",
]

_FILE_KEYWORDS = (
    "node", "sub", "config", "v2ray", "vmess", "vless", "ssr",
    "shadowsocks", "free", "clash", "proxy", "xray",
)
_FULL_KEYWORDS = (
    "base64", "subscribe", "subscription", "sub_merge", "merge", "full", "all",
)
_FULL_BASENAMES = {
    "v2", "v2ray", "ss", "ssr", "sub", "proxy", "nodes", "xray",
    "clash", "clash.yaml", "clash.yml",
}
_EXCLUDE_PATH_KEYWORDS = (
    "health", "unreachable", "example", "sample", "backup", ".bak",
    "status", "node_modules", "__pycache__",
)
_TEXT_SUFFIXES = (".txt", ".yaml", ".yml", ".json", ".conf", ".ini", ".md")
_BINARY_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp",
    ".zip", ".gz", ".tar", ".xz", ".7z", ".rar", ".pdf", ".exe", ".bin",
    ".so", ".pyc", ".mp4", ".mp3",
)


class RawBreaker:
    """raw.githubusercontent.com 连续网络失败熔断器（线程安全）。"""

    def __init__(self, threshold: int = 3, logger=None):
        self.threshold = max(1, threshold)
        self.failures = 0
        self.disabled = False
        self._lock = threading.Lock()
        self._logger = logger

    def on_success(self) -> None:
        with self._lock:
            self.failures = 0

    def on_failure(self) -> bool:
        """记录一次网络级失败，返回是否已熔断。"""
        with self._lock:
            self.failures += 1
            if not self.disabled and self.failures >= self.threshold:
                self.disabled = True
                if self._logger:
                    self._logger.warning(
                        "raw 连续失败 %d 次，本轮熔断并改用 Git Blob API 拉取文件",
                        self.failures,
                    )
            return self.disabled


def _file_score(path: str) -> Optional[int]:
    """给候选文件打分（越高越优先），返回 None 表示不拉取。"""
    low = path.lower()
    parts = low.split("/")
    base = parts[-1]

    if any(p.startswith(".") for p in parts):
        return None
    if any(k in low for k in _EXCLUDE_PATH_KEYWORDS):
        return None
    if base.endswith((".example", ".sample", ".md5", ".sha256")):
        return None
    if base in ("license", "license.md", "license.txt", "changelog.md"):
        return None
    if base in ("readme.md", "readme_cn.md"):
        # README 仍可能包含节点，但优先度低于正式订阅文件
        return 10

    suffix = "." + base.rsplit(".", 1)[1] if "." in base else ""
    if suffix in _BINARY_SUFFIXES:
        return None
    if suffix and suffix not in _TEXT_SUFFIXES:
        return None

    score = 50
    if base in _FULL_BASENAMES:
        score += 30
    if any(k in low for k in _FULL_KEYWORDS):
        score += 25
    if any(k in low for k in _FILE_KEYWORDS):
        score += 15
    if "/" not in path:
        score += 5
    # 单地区/按国家拆分的小文件降权
    if any(k in low for k in ("by-country", "by_country", "country", "region")):
        score -= 25
    if suffix in (".yaml", ".yml"):
        score -= 10  # Clash 配置可解析，但优先链接订阅
    elif suffix == ".json":
        score -= 5
    elif suffix == ".md":
        score -= 35
    return score


def discover_repos(client: GitHubClient, queries: Optional[List[str]] = None,
                   min_stars: int = 50, days: int = 30, limit: int = 8) -> List[str]:
    """通过 GitHub Search API 动态发现近期活跃的公开节点仓库。"""
    logger = client.logger
    queries = list(queries or DEFAULT_DYNAMIC_QUERIES)
    since = (datetime.now(timezone.utc) - timedelta(days=max(1, days))).strftime("%Y-%m-%d")

    candidates: dict = {}
    for query in queries:
        full_query = (
            f"{query} archived:false fork:false "
            f"stars:>={int(min_stars)} pushed:>={since}"
        )
        try:
            data = client.get(
                "/search/repositories",
                params={
                    "q": full_query,
                    "sort": "updated",
                    "order": "desc",
                    "per_page": 30,
                },
            )
        except GitHubAPIError as e:
            logger.warning("动态搜索失败 [%s]: %s", query, e)
            continue

        items = data.get("items") or []
        for item in items:
            full_name = item.get("full_name")
            if not full_name:
                continue
            if full_name not in candidates:
                item["_hits"] = 1
                candidates[full_name] = item
            else:
                candidates[full_name]["_hits"] = candidates[full_name].get("_hits", 1) + 1
        logger.info("动态搜索 [%s] 命中 %d 个仓库，累计候选 %d 个",
                    query, len(items), len(candidates))

    def _repo_score(item: dict) -> tuple:
        name_desc = f"{item.get('full_name', '')} {item.get('description') or ''}".lower()
        relevant = 1 if any(k in name_desc for k in (
            "node", "v2ray", "clash", "shadow", "ssr", "free", "sub",
        )) else 0
        # 过滤明显是客户端/服务端/教程的工具仓库
        tool_like = 1 if any(k in name_desc for k in (
            "proxy server", "server panel", "client app", "installation",
            "tutorial", "documentation", "-core", " gui",
        )) else 0
        return (relevant * 2 + item.get("_hits", 1) - tool_like * 3,
                item.get("stargazers_count", 0))

    ranked = sorted(candidates.values(), key=_repo_score, reverse=True)
    repos = [x["full_name"] for x in ranked[:max(1, limit)]]
    logger.info("动态发现仓库 %d 个: %s", len(repos), ", ".join(repos))
    return repos


def _select_files(blobs: list, cfg) -> list:
    """按分数、大小选择要拉取的文件，受单文件与单仓库总字节预算限制。"""
    scored = []
    for item in blobs:
        size = item.get("size") or 0
        if size <= 0 or size > cfg.node_max_file_bytes:
            continue
        score = _file_score(item.get("path", ""))
        if score is None:
            continue
        scored.append((score, size, item["path"], item.get("sha", "")))
    # 相关性降序，同分时大文件优先（更可能是完整订阅）
    scored.sort(key=lambda x: (x[0], x[1]), reverse=True)

    selected = []
    total_bytes = 0
    for score, size, path, sha in scored:
        if len(selected) >= cfg.node_max_files_per_repo:
            break
        if total_bytes + size > cfg.node_max_bytes_per_repo:
            continue
        selected.append((path, sha, size))
        total_bytes += size
    return selected, len(scored)


def fetch_repo_texts(client: GitHubClient, repo: str, cfg,
                     raw_breaker: RawBreaker) -> List[str]:
    """拉取单个仓库的节点文件文本；仓库级异常只影响该仓库。"""
    logger = client.logger
    try:
        info = client.get(f"/repos/{repo}")
        branch = info.get("default_branch") or "main"
        tree = client.get(f"/repos/{repo}/git/trees/{branch}", params={"recursive": "1"})
    except GitHubAPIError as e:
        logger.warning("获取仓库信息失败 %s: %s", repo, e)
        return []

    if tree.get("truncated"):
        logger.warning("仓库 %s 文件树被截断（truncated），跳过该仓库", repo)
        return []

    blobs = [item for item in (tree.get("tree") or []) if item.get("type") == "blob"]
    selected, candidate_count = _select_files(blobs, cfg)
    if not selected:
        logger.warning("仓库 %s 无可拉取的候选文件", repo)
        return []
    logger.info("仓库 %s 共 %d 个候选文件，本次拉取 %d 个: %s",
                repo, candidate_count, len(selected),
                ", ".join(p for p, _, _ in selected))

    texts: List[str] = []
    for path, sha, _size in selected:
        text = None
        if cfg.node_raw_first and not raw_breaker.disabled:
            try:
                text = client.fetch_raw(repo, branch, path, max_bytes=cfg.node_max_file_bytes)
                raw_breaker.on_success()
            except GitHubAPIError as e:
                raw_breaker.on_failure()
                logger.debug("raw 拉取失败 %s/%s: %s，回退 Blob API", repo, path, e)
        if text is None and sha:
            try:
                text = client.get_blob_text(repo, sha, max_bytes=cfg.node_max_file_bytes)
            except GitHubAPIError as e:
                logger.warning("Blob 拉取失败 %s/%s: %s", repo, path, e)
                continue
        if text:
            texts.append(text)
    return texts


def fetch_subscription_nodes(client: GitHubClient, url: str, max_bytes: int = 0) -> List[str]:
    """从订阅 URL 拉取内容（无认证、支持明文与 base64 订阅）。"""
    client.logger.info("拉取订阅地址: %s", url)
    try:
        return [client.fetch_text(url, max_bytes=max_bytes or None)]
    except GitHubAPIError as e:
        client.logger.warning("拉取订阅失败 %s: %s", url, e)
        return []


def _normalize_node(node: dict) -> dict:
    """补齐旧节点数据缺失的字段（variant/node_id）。"""
    if not node.get("node_id") or node.get("variant") is None:
        raw = node.get("raw") or ""
        parsed = parse_node(raw) if raw else None
        if parsed:
            for k, v in parsed.items():
                if k not in node or node.get(k) in (None, ""):
                    node[k] = v
        node["node_id"] = node_id(node)
    return node


def merge_node_pool(new_nodes: List[dict], existing: List[dict], cfg,
                    logger=None) -> List[dict]:
    """合并新旧节点池：新数据覆盖，保留期内旧节点保留，超出上限淘汰最旧。"""
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    cutoff = (now - timedelta(days=cfg.node_retention_days)).strftime("%Y-%m-%d")

    merged = {}
    for old in existing or []:
        if not isinstance(old, dict) or not old.get("raw"):
            continue
        old = _normalize_node(old)
        nid = old.get("node_id")
        if nid:
            merged[nid] = old

    for node in new_nodes:
        nid = node.get("node_id") or node_id(node)
        node["node_id"] = nid
        prev = merged.get(nid, {})
        node["first_seen"] = prev.get("first_seen") or today
        node["last_seen"] = today
        merged[nid] = node

    kept = {}
    dropped_expired = 0
    for nid, node in merged.items():
        last_seen = str(node.get("last_seen") or today)
        if nid in {n.get("node_id") for n in new_nodes}:
            kept[nid] = node
        elif last_seen >= cutoff:
            kept[nid] = node
        else:
            dropped_expired += 1

    nodes = list(kept.values())
    from .outbound import build_outbound_ex
    existing_ids = {n.get("node_id") for n in (existing or []) if isinstance(n, dict)}

    def _keep_priority(node: dict) -> tuple:
        valid = 1 if build_outbound_ex(node.get("raw") or "")["status"] == "ok" else 0
        known = 1 if node.get("node_id") in existing_ids else 0
        return (valid, known, str(node.get("last_seen") or ""))

    # 同一真实身份（服务器+端口+凭据）仅保留少量最优变体，避免池容量被同账号占满
    groups: dict = {}
    for node in nodes:
        groups.setdefault(identity_key(node), []).append(node)
    deduped: List[dict] = []
    variants_dropped = 0
    for group in groups.values():
        group.sort(key=_keep_priority, reverse=True)
        keep = group[: cfg.node_max_variants_per_identity]
        variants_dropped += len(group) - len(keep)
        deduped.extend(keep)
    nodes = deduped

    if len(nodes) > cfg.node_pool_max:
        nodes.sort(key=_keep_priority, reverse=True)
        dropped = len(nodes) - cfg.node_pool_max
        nodes = nodes[: cfg.node_pool_max]
        if logger:
            logger.warning("节点池超过上限 %d，按有效性/历史优先淘汰 %d 个", cfg.node_pool_max, dropped)
    if logger and (variants_dropped or dropped_expired):
        logger.info("合并节点池：过期淘汰 %d 个，同身份变体裁剪 %d 个，保留 %d 个",
                    dropped_expired, variants_dropped, len(nodes))
    return nodes


def collect_nodes(client: GitHubClient, cfg, repos: Optional[List[str]] = None,
                  sub_urls: Optional[List[str]] = None,
                  existing_nodes: Optional[List[dict]] = None) -> List[dict]:
    """汇总所有来源的节点，解析去重并与旧节点池合并。"""
    logger = client.logger
    repos = list(repos or [])
    sub_urls = list(sub_urls or [])
    raw_breaker = RawBreaker(cfg.node_raw_failure_threshold, logger)
    texts: List[str] = []

    workers = max(1, cfg.node_fetch_workers)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        futures = {}
        for repo in repos:
            futures[executor.submit(fetch_repo_texts, client, repo, cfg, raw_breaker)] = (
                "repo", repo
            )
        for url in sub_urls:
            futures[executor.submit(
                fetch_subscription_nodes, client, url, cfg.node_max_file_bytes
            )] = ("sub", url)

        for fut in as_completed(futures):
            kind, name = futures[fut]
            try:
                texts.extend(fut.result() or [])
            except Exception as e:
                logger.warning("拉取来源失败 %s %s: %s", kind, name, e)

    nodes: List[dict] = []
    seen = set()
    for text in texts:
        for node in parse_content(text):
            key = dedup_key(node)
            if key in seen:
                continue
            seen.add(key)
            nodes.append(node)

    stats = {}
    for node in nodes:
        p = node["protocol"]
        stats[p] = stats.get(p, 0) + 1
    logger.info("解析完成：本次去重后共 %d 个节点，协议分布: %s", len(nodes), stats)

    if cfg.node_merge_previous:
        pool = merge_node_pool(nodes, existing_nodes or [], cfg, logger)
        logger.info("节点池合并完成：共 %d 个节点", len(pool))
        return pool
    for node in nodes:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        node.setdefault("first_seen", today)
        node["last_seen"] = today
    return nodes
