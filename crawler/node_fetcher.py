"""从 GitHub 公开仓库与订阅地址拉取代理节点。"""

import urllib.parse
from typing import List, Optional

from .client import GitHubAPIError, GitHubClient
from .nodes import b64_decode, dedup_key, parse_content

# 节点相关文件名关键词（用于优先选择要拉取的文件）
_FILE_KEYWORDS = (
    "node", "sub", "config", "v2ray", "vmess", "vless", "ssr",
    "shadowsocks", "free", "clash", "proxy", "xray",
)
_TEXT_SUFFIXES = (".txt", ".yaml", ".yml", ".json", ".conf", ".ini", ".md")
_MAX_FILE_SIZE = 512 * 1024  # 跳过大于 512KB 的文件


def _file_score(path: str) -> Optional[int]:
    """给候选文件打分（越小越优先），返回 None 表示不拉取。"""
    low = path.lower()
    base = low.rsplit("/", 1)[-1]
    if any(low.startswith(p) for p in (".github/", "node_modules/")):
        return None
    if base in ("license", "license.md", "license.txt", "changelog.md"):
        return None
    if base in ("v2", "v2ray", "ss", "ssr", "sub", "proxy", "nodes", "xray"):
        return 0
    if any(k in low for k in _FILE_KEYWORDS):
        return 0
    if "." not in base:  # 无扩展名的订阅文件
        return 2
    if low.endswith(".md"):
        return 1
    if low.endswith(_TEXT_SUFFIXES):
        return 2
    return None


def fetch_repo_nodes(client: GitHubClient, repo: str, max_files: int = 8) -> List[str]:
    """通过 GitHub API 拉取一个公开仓库中的节点内容，返回解析前的原始文本块列表。

    :param repo: 仓库全名，如 freefq/free
    :param max_files: 单仓库最多拉取的文件数（控制 API 配额消耗）
    """
    logger = client.logger
    logger.info("拉取仓库: %s", repo)

    info = client.get(f"/repos/{repo}")
    branch = info.get("default_branch") or "main"

    tree = client.get(f"/repos/{repo}/git/trees/{branch}", params={"recursive": "1"})
    blobs = [
        item for item in (tree.get("tree") or [])
        if item.get("type") == "blob" and 0 < (item.get("size") or 0) <= _MAX_FILE_SIZE
    ]
    if not blobs:
        logger.warning("仓库 %s 无可用文本文件", repo)
        return []

    scored = []
    for item in blobs:
        score = _file_score(item.get("path", ""))
        if score is not None:
            scored.append((score, item.get("size") or 0, item["path"]))
    scored.sort(key=lambda x: (x[0], x[1]))
    selected = [p for _, _, p in scored[:max_files]]
    logger.info("仓库 %s 共发现 %d 个候选文件，本次拉取 %d 个: %s",
                repo, len(scored), len(selected), ", ".join(selected))

    texts: List[str] = []
    for path in selected:
        try:
            quoted = urllib.parse.quote(path, safe="/")
            data = client.get(
                f"/repos/{repo}/contents/{quoted}",
                params={"ref": branch},
            )
        except GitHubAPIError as e:
            logger.warning("拉取文件失败 %s/%s: %s", repo, path, e)
            continue

        content = data.get("content") if isinstance(data, dict) else None
        if not content:
            continue
        text = b64_decode(content)
        if text:
            texts.append(text)
    return texts


def fetch_subscription_nodes(client: GitHubClient, url: str) -> List[str]:
    """直接从订阅 URL 拉取内容（支持明文链接与 base64 订阅）。"""
    client.logger.info("拉取订阅地址: %s", url)
    try:
        return [client.fetch_text(url)]
    except GitHubAPIError as e:
        client.logger.warning("拉取订阅失败 %s: %s", url, e)
        return []


def collect_nodes(client: GitHubClient, repos: Optional[List[str]] = None,
                  sub_urls: Optional[List[str]] = None,
                  max_files_per_repo: int = 8) -> List[dict]:
    """汇总所有来源的节点，解析并全局去重。"""
    logger = client.logger
    texts: List[str] = []
    for repo in repos or []:
        texts.extend(fetch_repo_nodes(client, repo, max_files=max_files_per_repo))
    for url in sub_urls or []:
        texts.extend(fetch_subscription_nodes(client, url))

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
        stats[node["protocol"]] = stats.get(node["protocol"], 0) + 1
    logger.info("解析完成：去重后共 %d 个节点，协议分布: %s", len(nodes), stats)
    return nodes
