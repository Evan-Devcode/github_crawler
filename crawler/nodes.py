"""代理节点解析：支持 ss / ssr / vmess / vless / trojan / hysteria2 / tuic。

从文本（明文链接或 base64 订阅）中提取节点链接并解析出基础字段，
用于去重与汇总输出。
"""

import base64
import json
import re
import urllib.parse
from typing import List, Optional

# 匹配常见代理协议的分享链接（大小写不敏感）
NODE_RE = re.compile(
    r"(?:ssr?|vmess|vless|trojan|hysteria2?|hy2|tuic)://[^\s\"'<>`\\]+",
    re.IGNORECASE,
)

# 链接尾部可能粘连的标点
_TRAILING = ",;)]}>"


def b64_decode(text: str) -> str:
    """宽容的 Base64 解码：兼容 urlsafe 字符集与缺少填充。"""
    s = "".join(text.split())
    s = s.replace("-", "+").replace("_", "/")
    s += "=" * ((-len(s)) % 4)
    try:
        return base64.b64decode(s, validate=False).decode("utf-8", errors="ignore")
    except Exception:
        return ""


def b64_encode(text: str) -> str:
    """标准 Base64 编码（无换行），用于生成订阅内容。"""
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _split_host_port(hostport: str):
    """拆分 host:port，兼容 IPv6 的 [::1]:443 形式。"""
    hostport = hostport.strip().strip("/")
    if hostport.startswith("["):
        end = hostport.find("]")
        if end == -1:
            return "", 0
        host = hostport[1:end]
        rest = hostport[end + 1:]
        port = rest[1:] if rest.startswith(":") else ""
    else:
        host, sep, port = hostport.rpartition(":")
        if not sep:
            return "", 0
    try:
        return host.strip(), int(port)
    except (TypeError, ValueError):
        return "", 0


def _clean_link(link: str) -> str:
    """清理链接尾部误匹配的标点。"""
    while link and link[-1] in _TRAILING:
        link = link[:-1]
    return link


def parse_ss(link: str) -> Optional[dict]:
    """解析 ss:// 链接（SIP002 或整段 base64 形式）。"""
    body = link[len("ss://"):]
    body, _, frag = body.partition("#")
    name = urllib.parse.unquote(frag)
    body = body.split("?", 1)[0]  # 去掉 plugin 等参数

    if "@" in body:
        userinfo, hostport = body.rsplit("@", 1)
        if ":" in userinfo:
            # 明文 method:password（百分号编码）
            userinfo = urllib.parse.unquote(userinfo)
        else:
            decoded = b64_decode(userinfo)
            userinfo = decoded if ":" in decoded else urllib.parse.unquote(userinfo)
    else:
        decoded = b64_decode(body)
        if "@" not in decoded:
            return None
        userinfo, hostport = decoded.rsplit("@", 1)

    method, _, password = userinfo.partition(":")
    host, port = _split_host_port(hostport)
    if not host or not port:
        return None
    return {
        "protocol": "ss",
        "name": name or f"{host}:{port}",
        "server": host,
        "port": port,
        "method": method,
        "password": password,
        "raw": link,
    }


def parse_ssr(link: str) -> Optional[dict]:
    """解析 ssr:// 链接（整段 base64）。"""
    body = link[len("ssr://"):].split("#", 1)[0]
    decoded = b64_decode(body)
    if not decoded:
        return None
    main, _, query = decoded.partition("/?")
    parts = main.split(":")
    if len(parts) < 6:
        return None
    server = parts[0]
    try:
        port = int(parts[1])
    except ValueError:
        return None
    protocol, method, obfs, pass_b64 = parts[2], parts[3], parts[4], parts[5]
    password = b64_decode(pass_b64)
    params = urllib.parse.parse_qs(query)
    name = b64_decode(params.get("remarks", [""])[0]) if params.get("remarks") else ""
    if not server or not port:
        return None
    return {
        "protocol": "ssr",
        "name": name or f"{server}:{port}",
        "server": server,
        "port": port,
        "method": method,
        "password": password,
        "raw": link,
    }


def parse_vmess(link: str) -> Optional[dict]:
    """解析 vmess:// 链接（base64 JSON）。"""
    body = link[len("vmess://"):].split("#", 1)[0]
    decoded = b64_decode(body)
    try:
        obj = json.loads(decoded)
    except (ValueError, TypeError):
        return None
    server = str(obj.get("add") or "").strip()
    try:
        port = int(obj.get("port"))
    except (TypeError, ValueError):
        return None
    if not server or not port:
        return None
    return {
        "protocol": "vmess",
        "name": str(obj.get("ps") or f"{server}:{port}"),
        "server": server,
        "port": port,
        "uuid": str(obj.get("id") or ""),
        "raw": link,
    }


def parse_uri(link: str, protocol: str) -> Optional[dict]:
    """解析标准 URI 形式：vless / trojan / hysteria2 / hy2 / tuic 等。"""
    try:
        parsed = urllib.parse.urlsplit(link)
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not host:
        return None
    if not port:
        port = 443
    name = urllib.parse.unquote(parsed.fragment or "")
    username = urllib.parse.unquote(parsed.username or "")
    password = urllib.parse.unquote(parsed.password or "")
    node = {
        "protocol": protocol,
        "name": name or f"{host}:{port}",
        "server": host,
        "port": port,
        "raw": link,
    }
    if protocol == "vless":
        node["uuid"] = username
    else:
        node["password"] = password or username
    return node


def parse_node(link: str) -> Optional[dict]:
    """按协议分发解析单个节点链接，解析失败返回 None。"""
    link = _clean_link(link.strip())
    low = link.lower()
    try:
        if low.startswith("ssr://"):
            return parse_ssr(link)
        if low.startswith("ss://"):
            return parse_ss(link)
        if low.startswith("vmess://"):
            return parse_vmess(link)
        if low.startswith("vless://"):
            return parse_uri(link, "vless")
        if low.startswith("trojan://"):
            return parse_uri(link, "trojan")
        if low.startswith("hysteria2://") or low.startswith("hy2://"):
            return parse_uri(link, "hysteria2")
        if low.startswith("hysteria://"):
            return parse_uri(link, "hysteria")
        if low.startswith("tuic://"):
            return parse_uri(link, "tuic")
    except Exception:  # 单条异常不影响整体
        return None
    return None


def dedup_key(node: dict) -> tuple:
    """生成节点唯一标识：协议 + 服务器 + 端口 + 凭据。"""
    credential = node.get("uuid") or node.get("password") or ""
    method = node.get("method") or ""
    return (
        node["protocol"],
        node["server"].lower(),
        node["port"],
        method,
        credential,
    )


def extract_links(text: str) -> List[str]:
    """从文本中提取节点链接。支持明文与整段 base64 订阅。"""
    if not text:
        return []

    links = [_clean_link(m.group(0)) for m in NODE_RE.finditer(text)]
    if links:
        return links

    # 无明文链接时，尝试将整段内容按 base64 订阅解码
    plain = b64_decode(text)
    if plain:
        return [_clean_link(m.group(0)) for m in NODE_RE.finditer(plain)]
    return []


def parse_content(text: str) -> List[dict]:
    """解析文本中的所有节点，返回去重后的节点列表。"""
    nodes, seen = [], set()
    for link in extract_links(text):
        node = parse_node(link)
        if not node:
            continue
        key = dedup_key(node)
        if key in seen:
            continue
        seen.add(key)
        nodes.append(node)
    return nodes


def summarize(nodes: List[dict]) -> dict:
    """按协议统计节点数量。"""
    stats: dict = {}
    for node in nodes:
        p = node["protocol"]
        stats[p] = stats.get(p, 0) + 1
    return stats
