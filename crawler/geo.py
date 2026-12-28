"""地域感知：解析节点服务器 IP，查询国家/地区/ASN 并计算排名权重因子。

查询源默认使用 ip-api.com 批量接口（免费，100 IP/请求，45 请求/分钟）。
查询失败时自动降级为“未知地域”默认因子，不影响主流程。
"""

import ipaddress
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List

import requests

DEFAULT_GEO_API = (
    "http://ip-api.com/batch?fields="
    "status,message,country,countryCode,region,regionName,city,isp,org,as,asname,hosting,query"
)


def resolve_server_ip(server: str) -> str:
    """将 server（IP 或域名）解析为 IPv4 地址，失败返回空字符串。"""
    if not server:
        return ""
    try:
        ipaddress.ip_address(server.strip("[]"))
        return server.strip("[]")
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(server, None, family=socket.AF_INET, proto=socket.IPPROTO_TCP)
        for info in infos:
            ip = info[4][0]
            if ip:
                return ip
    except OSError:
        pass
    return ""


def lookup_ips(ips: List[str], api_url: str = DEFAULT_GEO_API, timeout: int = 15,
               batch_size: int = 100, interval: float = 1.5, logger=None) -> Dict[str, dict]:
    """批量查询 IP 归属信息，返回 {ip: info}；失败时静默降级。"""
    results: Dict[str, dict] = {}
    unique = [ip for ip in dict.fromkeys(ips) if ip]
    for start in range(0, len(unique), batch_size):
        chunk = unique[start:start + batch_size]
        payload = [{"query": ip} for ip in chunk]
        try:
            resp = requests.post(api_url, json=payload, timeout=timeout)
            if resp.status_code == 200:
                data = resp.json()
                if isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict) and item.get("query"):
                            results[item["query"]] = item
                elif isinstance(data, dict) and data.get("query"):
                    results[data["query"]] = data
            elif logger:
                logger.warning("地域查询返回 HTTP %d，将使用未知地域权重", resp.status_code)
                break
        except Exception as e:
            if logger:
                logger.warning("地域查询失败，将使用未知地域权重: %s", str(e)[:120])
            break
        if start + batch_size < len(unique):
            time.sleep(interval)
    return results


def geo_factor(info: dict, cfg) -> float:
    """根据国家/地区计算排名权重因子。"""
    if not info:
        return float(cfg.speedtest_geo_factor_unknown)
    cc = str(info.get("countryCode") or "").upper()
    region = str(info.get("regionName") or "")
    preferred = {str(x).upper() for x in (cfg.speedtest_preferred_countries or [])}
    if cc in preferred:
        return float(cfg.speedtest_geo_factor_preferred)
    if cc == "US":
        us_west = [str(x).lower() for x in (cfg.speedtest_us_west_regions or [])]
        if any(r in region.lower() for r in us_west):
            return float(cfg.speedtest_geo_factor_us_west)
        return float(cfg.speedtest_geo_factor_us_other)
    return float(cfg.speedtest_geo_factor_default)


def enrich_nodes_geo(nodes: List[dict], cfg, logger=None) -> List[dict]:
    """为节点补充 geo_* 字段与 geo_factor（原地修改并返回）。"""
    if not cfg.speedtest_geo_enabled:
        for node in nodes:
            node.setdefault("geo_factor", 1.0)
        return nodes

    servers = sorted({str(n.get("server") or "").lower() for n in nodes if n.get("server")})
    workers = min(16, max(1, len(servers)))
    resolved: Dict[str, str] = {}
    if servers:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            for server, ip in zip(servers, executor.map(resolve_server_ip, servers)):
                resolved[server] = ip

    ips = [ip for ip in resolved.values() if ip]
    api_url = cfg.speedtest_geo_api_url or DEFAULT_GEO_API
    infos = lookup_ips(ips, api_url=api_url, logger=logger)

    country_counts: Dict[str, int] = {}
    for node in nodes:
        server = str(node.get("server") or "").lower()
        ip = resolved.get(server, "") or (server if _looks_like_ip(server) else "")
        info = infos.get(ip, {})
        cc = str(info.get("countryCode") or "").upper()
        node["geo_ip"] = ip
        node["geo_country"] = cc
        node["geo_region"] = str(info.get("regionName") or "")
        node["geo_city"] = str(info.get("city") or "")
        node["geo_asn"] = str(info.get("as") or "").split(" ")[0] if info.get("as") else ""
        node["geo_org"] = str(info.get("org") or info.get("isp") or "")
        node["geo_hosting"] = bool(info.get("hosting"))
        node["geo_factor"] = round(geo_factor(info, cfg), 3)
        if cc:
            country_counts[cc] = country_counts.get(cc, 0) + 1

    if logger:
        top_countries = sorted(country_counts.items(), key=lambda x: -x[1])[:10]
        logger.info("地域标注完成：%d 个唯一 IP，国家分布 Top: %s",
                    len(ips), ", ".join(f"{k}:{v}" for k, v in top_countries))
    return nodes


def _looks_like_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value.strip("[]"))
        return True
    except ValueError:
        return False
