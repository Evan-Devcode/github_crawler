"""仓库搜索抓取逻辑：构造查询条件并自动翻页。"""

from typing import List, Optional

from .client import GitHubAPIError, GitHubClient
from .storage import extract_repo

# GitHub Search API 单次查询最多返回 1000 条
SEARCH_RESULT_LIMIT = 1000


def build_query(query: str, language: str = "", min_stars: int = 0,
                topics: Optional[List[str]] = None) -> str:
    """根据条件拼接 GitHub 搜索语法。

    例如：spark language:scala stars:>=100 topic:bigdata
    """
    parts = [query.strip()] if query and query.strip() else []
    if language:
        parts.append(f"language:{language}")
    if min_stars and min_stars > 0:
        parts.append(f"stars:>={int(min_stars)}")
    for topic in topics or []:
        if topic:
            parts.append(f"topic:{topic}")
    return " ".join(parts)


def search_repositories(client: GitHubClient, query: str, language: str = "",
                        min_stars: int = 0, topics: Optional[List[str]] = None,
                        sort: str = "stars", order: str = "desc",
                        max_repos: int = 200, per_page: int = 100) -> List[dict]:
    """按条件搜索仓库并翻页抓取。

    :return: 提取字段后的仓库字典列表
    """
    logger = client.logger
    full_query = build_query(query, language, min_stars, topics)
    if not full_query:
        raise ValueError("查询条件不能为空，请至少指定 --query / --language / --min-stars / --topics 之一")

    target = min(max_repos, SEARCH_RESULT_LIMIT)
    logger.info("搜索条件: %s | sort=%s order=%s | 目标条数: %d", full_query, sort, order, target)

    results: List[dict] = []
    seen = set()
    page = 1

    while len(results) < target:
        data = client.get(
            "/search/repositories",
            params={
                "q": full_query,
                "sort": sort,
                "order": order,
                "per_page": per_page,
                "page": page,
            },
        )
        items = data.get("items") or []
        total_count = data.get("total_count", 0)

        if not items:
            logger.info("第 %d 页无数据，结束翻页", page)
            break

        added = 0
        for item in items:
            repo = extract_repo(item)
            full_name = repo.get("full_name")
            if not full_name or full_name in seen:
                continue
            seen.add(full_name)
            results.append(repo)
            added += 1
            if len(results) >= target:
                break

        logger.info(
            "第 %d 页完成：本页 %d 条，新增 %d 条，累计 %d/%d（API 报告总数 %d）",
            page, len(items), added, len(results), target, total_count,
        )

        if len(results) >= target:
            break
        if len(items) < per_page:
            break
        if page * per_page >= SEARCH_RESULT_LIMIT:
            if total_count > SEARCH_RESULT_LIMIT:
                logger.warning(
                    "已达 Search API 单次查询 %d 条上限（实际匹配 %d 条），"
                    "如需更多请拆分查询条件（如按语言/star 区间）",
                    SEARCH_RESULT_LIMIT, total_count,
                )
            break
        page += 1

    return results
