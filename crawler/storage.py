"""数据存储：支持 JSON / CSV 落盘，并支持增量合并去重。"""

import csv
import json
import os
from typing import Iterable, List

# 输出字段定义（CSV 列顺序以此为准）
FIELDS: List[str] = [
    "id",
    "full_name",
    "name",
    "owner",
    "html_url",
    "homepage",
    "description",
    "language",
    "stargazers_count",
    "forks_count",
    "watchers_count",
    "open_issues_count",
    "size_kb",
    "default_branch",
    "topics",
    "license",
    "archived",
    "fork",
    "created_at",
    "updated_at",
    "pushed_at",
]

# CSV 中需要打平的列表/对象字段
_CSV_TRANSFORM = {
    "topics": lambda v: ";".join(v) if isinstance(v, list) else "",
    "license": lambda v: v.get("spdx_id", "") if isinstance(v, dict) else (v or ""),
}


def extract_repo(item: dict) -> dict:
    """从 GitHub Search API 返回的仓库对象中提取需要的字段。"""
    owner = item.get("owner") or {}
    license_info = item.get("license") or {}
    return {
        "id": item.get("id"),
        "full_name": item.get("full_name"),
        "name": item.get("name"),
        "owner": owner.get("login", ""),
        "html_url": item.get("html_url"),
        "homepage": item.get("homepage") or "",
        "description": item.get("description") or "",
        "language": item.get("language") or "",
        "stargazers_count": item.get("stargazers_count", 0),
        "forks_count": item.get("forks_count", 0),
        "watchers_count": item.get("watchers_count", 0),
        "open_issues_count": item.get("open_issues_count", 0),
        "size_kb": item.get("size", 0),
        "default_branch": item.get("default_branch", ""),
        "topics": item.get("topics") or [],
        "license": license_info.get("spdx_id") or "",
        "archived": item.get("archived", False),
        "fork": item.get("fork", False),
        "created_at": item.get("created_at", ""),
        "updated_at": item.get("updated_at", ""),
        "pushed_at": item.get("pushed_at") or "",
    }


def _merge(existing: Iterable[dict], new_items: Iterable[dict]) -> List[dict]:
    """按 full_name 合并去重，新数据覆盖旧数据，保持原有顺序。"""
    merged: dict = {}
    for item in existing:
        key = item.get("full_name")
        if key:
            merged[key] = item
    for item in new_items:
        key = item.get("full_name")
        if key:
            merged[key] = item
    return list(merged.values())


def load_existing(json_path: str) -> List[dict]:
    """读取已有的 JSON 结果（增量抓取用）。"""
    if not os.path.isfile(json_path):
        return []
    try:
        with open(json_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (ValueError, OSError):
        return []


def save_json(items: List[dict], path: str) -> None:
    """保存为 JSON（UTF-8，带缩进）。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)


def save_csv(items: List[dict], path: str) -> None:
    """保存为 CSV。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS, extrasaction="ignore")
        writer.writeheader()
        for item in items:
            row = {}
            for field in FIELDS:
                value = item.get(field, "")
                transform = _CSV_TRANSFORM.get(field)
                if transform:
                    value = transform(value)
                row[field] = value
            writer.writerow(row)


def save_all(items: List[dict], output_dir: str, output_name: str,
             incremental: bool = True) -> dict:
    """统一落盘入口，返回 {json: 路径, csv: 路径, count: 条数}。

    :param incremental: 为 True 时与已有 JSON 合并去重
    """
    os.makedirs(output_dir, exist_ok=True)
    json_path = os.path.join(output_dir, f"{output_name}.json")
    csv_path = os.path.join(output_dir, f"{output_name}.csv")

    final_items = items
    if incremental:
        existing = load_existing(json_path)
        if existing:
            final_items = _merge(existing, items)

    save_json(final_items, json_path)
    save_csv(final_items, csv_path)
    return {"json": json_path, "csv": csv_path, "count": len(final_items)}
