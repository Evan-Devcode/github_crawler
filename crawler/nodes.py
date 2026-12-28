"""代理节点解析：支持 ss / ssr / vmess / vless / trojan / hysteria2 / tuic。

从文本（明文链接或 base64 订阅）中提取节点链接并解析出基础字段，
用于去重与汇总输出。
"""

import base64
import hashlib
import json
import re
import urllib.parse
from typing import List, Optional

import yaml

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
    """解析 ss:// 链接（SIP002 或整段 base64 形式），保留 plugin 参数。"""
    body = link[len("ss://"):]
    body, _, frag = body.partition("#")
    name = urllib.parse.unquote(frag)
    main, _, query = body.partition("?")
    plugin = ""
    if query:
        q = urllib.parse.parse_qs(query)
        plugin = (q.get("plugin") or [""])[0]

    if "@" in main:
        userinfo, hostport = main.rsplit("@", 1)
        if ":" in userinfo:
            # 明文 method:password（百分号编码）
            userinfo = urllib.parse.unquote(userinfo)
        else:
            decoded = b64_decode(userinfo)
            userinfo = decoded if ":" in decoded else urllib.parse.unquote(userinfo)
    else:
        decoded = b64_decode(main)
        if "@" not in decoded:
            return None
        userinfo, hostport = decoded.rsplit("@", 1)

    method, _, password = userinfo.partition(":")
    host, port = _split_host_port(hostport)
    if not host or not port or not method or not password:
        return None
    return {
        "protocol": "ss",
        "name": name or f"{host}:{port}",
        "server": host,
        "port": port,
        "method": method,
        "password": password,
        "plugin": urllib.parse.unquote(plugin),
        "variant": f"plugin={urllib.parse.unquote(plugin)}" if plugin else "",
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
    if not server or not port or not obj.get("id"):
        return None
    variant = "|".join([
        str(obj.get("net") or ""), str(obj.get("type") or ""),
        str(obj.get("host") or ""), str(obj.get("path") or ""),
        str(obj.get("tls") or ""), str(obj.get("sni") or ""),
        str(obj.get("alpn") or ""), str(obj.get("fp") or ""),
    ])
    return {
        "protocol": "vmess",
        "name": str(obj.get("ps") or f"{server}:{port}"),
        "server": server,
        "port": port,
        "uuid": str(obj.get("id") or ""),
        "variant": variant,
        "raw": link,
    }


_VARIANT_KEYS = (
    "type", "path", "host", "sni", "security", "flow", "fp", "pbk", "sid",
    "alpn", "obfs", "obfs-password", "serviceName", "insecure", "protocol",
    "peer", "congestion_control",
)


def _uri_variant(link: str) -> str:
    """提取影响连接参数的规范化字符串，用于去重键。"""
    try:
        parsed = urllib.parse.urlsplit(link)
        q = urllib.parse.parse_qs(parsed.query)
    except ValueError:
        return ""
    parts = []
    for key in _VARIANT_KEYS:
        if key in q:
            parts.append(f"{key}={','.join(sorted(q[key]))}")
    return "|".join(parts)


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
        "variant": _uri_variant(link),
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
            node = parse_uri(link, "vless")
            return node if node and node.get("uuid") else None
        if low.startswith("trojan://"):
            node = parse_uri(link, "trojan")
            return node if node and node.get("password") else None
        if low.startswith("hysteria2://") or low.startswith("hy2://"):
            node = parse_uri(link, "hysteria2")
            return node if node and node.get("password") else None
        if low.startswith("hysteria://"):
            node = parse_uri(link, "hysteria")
            return node if node and (node.get("password") or "auth=" in link) else None
        if low.startswith("tuic://"):
            node = parse_uri(link, "tuic")
            return node if node and node.get("password") else None
    except Exception:  # 单条异常不影响整体
        return None
    return None


def dedup_key(node: dict) -> tuple:
    """生成节点唯一标识：协议 + 服务器 + 端口 + 凭据 + 连接参数。"""
    credential = node.get("uuid") or node.get("password") or ""
    method = node.get("method") or ""
    return (
        node["protocol"],
        node["server"].lower(),
        node["port"],
        method,
        credential,
        node.get("variant") or "",
    )


def node_id(node: dict) -> str:
    """稳定的节点 ID（由去重键哈希得到）。"""
    raw = "|".join(str(x) for x in dedup_key(node))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def identity_key(node: dict) -> tuple:
    """真实连接身份：协议 + 服务器 + 端口 + 加密方式 + 凭据（忽略 variant）。

    同一身份的不同 variant（path/host/sni 等）在客户端看来是同一账号，
    用于 Top 选择时强制唯一性，避免同账号刷满榜。
    """
    credential = node.get("uuid") or node.get("password") or ""
    return (
        node.get("protocol", ""),
        str(node.get("server", "")).lower(),
        int(node.get("port") or 0),
        node.get("method") or "",
        credential,
    )


def credential_key(node: dict) -> tuple:
    """凭据键：协议 + 凭据（用于限制同一账号重复入选）。"""
    credential = node.get("uuid") or node.get("password") or ""
    return (node.get("protocol", ""), credential)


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


def _b64(s: str) -> str:
    return base64.b64encode(s.encode("utf-8")).decode("ascii")


def _q_add(params: dict, key: str, value) -> None:
    if value is not None and value != "" and value is not False:
        if isinstance(value, bool):
            value = "1" if value else "0"
        params[key] = str(value)


def _clash_proxy_to_link(p: dict) -> Optional[str]:
    """将 Clash proxies 中单个条目转为标准分享链接，不支持的返回 None。"""
    if not isinstance(p, dict):
        return None
    ptype = str(p.get("type") or "").lower()
    server = str(p.get("server") or "").strip()
    try:
        port = int(p.get("port"))
    except (TypeError, ValueError):
        return None
    if not server or not port:
        return None
    hostport = f"[{server}]:{port}" if ":" in server and not server.startswith("[") else f"{server}:{port}"
    name = urllib.parse.quote(str(p.get("name") or f"{server}:{port}"))

    if ptype == "ss":
        cipher = p.get("cipher") or ""
        password = p.get("password") or ""
        if not cipher or not password:
            return None
        link = f"ss://{_b64(f'{cipher}:{password}')}@{hostport}"
        plugin = p.get("plugin")
        if plugin:
            opts = p.get("plugin-opts") or {}
            if isinstance(opts, dict):
                opt_str = ";".join(f"{k}={v}" if v is not True else str(k) for k, v in opts.items())
                plugin = f"{plugin};{opt_str}" if opt_str else str(plugin)
            link += "?plugin=" + urllib.parse.quote(str(plugin))
        return f"{link}#{name}"

    if ptype == "vmess":
        uuid = p.get("uuid") or ""
        if not uuid:
            return None
        ws_opts = p.get("ws-opts") or {}
        grpc_opts = p.get("grpc-opts") or {}
        network = str(p.get("network") or "tcp")
        path = ws_opts.get("path", "") if isinstance(ws_opts, dict) else ""
        host = ""
        if isinstance(ws_opts, dict):
            headers = ws_opts.get("headers") or {}
            if isinstance(headers, dict):
                host = headers.get("Host") or headers.get("host") or ""
        obj = {
            "v": "2", "ps": str(p.get("name") or ""), "add": server, "port": str(port),
            "id": uuid, "aid": str(p.get("alterId") or p.get("alterid") or 0),
            "scy": str(p.get("cipher") or "auto"), "net": network,
            "type": "none", "host": host, "path": path,
            "tls": "tls" if p.get("tls") else "", "sni": p.get("servername") or p.get("sni") or "",
        }
        if network == "grpc" and isinstance(grpc_opts, dict):
            obj["path"] = str(grpc_opts.get("grpc-service-name") or "")
        return "vmess://" + _b64(json.dumps(obj, ensure_ascii=False))

    if ptype in ("vless", "trojan"):
        if ptype == "vless":
            credential = p.get("uuid") or ""
        else:
            credential = p.get("password") or ""
        if not credential:
            return None
        params = {}
        network = str(p.get("network") or "tcp")
        _q_add(params, "type", network)
        ws_opts = p.get("ws-opts") or {}
        if isinstance(ws_opts, dict):
            _q_add(params, "path", ws_opts.get("path"))
            headers = ws_opts.get("headers") or {}
            if isinstance(headers, dict):
                _q_add(params, "host", headers.get("Host") or headers.get("host"))
        grpc_opts = p.get("grpc-opts") or {}
        if isinstance(grpc_opts, dict):
            _q_add(params, "serviceName", grpc_opts.get("grpc-service-name"))
        if p.get("tls"):
            _q_add(params, "security", "reality" if p.get("reality-opts") else "tls")
            _q_add(params, "sni", p.get("servername") or p.get("sni"))
            _q_add(params, "fp", p.get("client-fingerprint"))
            reality = p.get("reality-opts") or {}
            if isinstance(reality, dict):
                _q_add(params, "pbk", reality.get("public-key"))
                _q_add(params, "sid", reality.get("short-id"))
            _q_add(params, "alpn", ",".join(p.get("alpn") or []) if isinstance(p.get("alpn"), list) else p.get("alpn"))
        _q_add(params, "flow", p.get("flow"))
        query = urllib.parse.urlencode(params)
        scheme = "vless" if ptype == "vless" else "trojan"
        return f"{scheme}://{urllib.parse.quote(str(credential))}@{hostport}" + (f"?{query}" if query else "") + f"#{name}"

    if ptype == "hysteria2":
        password = p.get("password") or ""
        params = {}
        _q_add(params, "sni", p.get("sni") or p.get("servername"))
        _q_add(params, "obfs", p.get("obfs"))
        _q_add(params, "obfs-password", p.get("obfs-password"))
        _q_add(params, "insecure", p.get("skip-cert-verify"))
        alpn = p.get("alpn")
        _q_add(params, "alpn", ",".join(alpn) if isinstance(alpn, list) else alpn)
        query = urllib.parse.urlencode(params)
        return f"hy2://{urllib.parse.quote(str(password))}@{hostport}" + (f"?{query}" if query else "") + f"#{name}"

    if ptype == "tuic":
        uuid = p.get("uuid") or ""
        password = p.get("password") or ""
        params = {}
        _q_add(params, "sni", p.get("sni") or p.get("servername"))
        alpn = p.get("alpn")
        _q_add(params, "alpn", ",".join(alpn) if isinstance(alpn, list) else alpn)
        _q_add(params, "congestion_control", p.get("congestion-controller") or p.get("congestion_control"))
        _q_add(params, "insecure", p.get("skip-cert-verify"))
        query = urllib.parse.urlencode(params)
        return (f"tuic://{urllib.parse.quote(str(uuid))}:{urllib.parse.quote(str(password))}@{hostport}"
                + (f"?{query}" if query else "") + f"#{name}")

    if ptype == "hysteria":
        params = {}
        _q_add(params, "auth", p.get("auth-str") or p.get("auth_str"))
        _q_add(params, "peer", p.get("peer") or p.get("sni"))
        _q_add(params, "upmbps", p.get("up"))
        _q_add(params, "downmbps", p.get("down"))
        _q_add(params, "insecure", p.get("skip-cert-verify", "1"))
        alpn = p.get("alpn")
        _q_add(params, "alpn", ",".join(alpn) if isinstance(alpn, list) else alpn)
        query = urllib.parse.urlencode(params)
        return f"hysteria://{hostport}" + (f"?{query}" if query else "") + f"#{name}"

    return None


def parse_clash_content(text: str) -> List[dict]:
    """解析 Clash YAML 的 proxies 列表，转换为标准节点链接后解析。"""
    if "proxies:" not in text:
        return []
    try:
        data = yaml.safe_load(text)
    except Exception:
        return []
    if not isinstance(data, dict):
        return []
    proxies = data.get("proxies")
    if not isinstance(proxies, list):
        return []

    nodes, seen = [], set()
    for proxy in proxies:
        link = _clash_proxy_to_link(proxy)
        if not link:
            continue
        node = parse_node(link)
        if not node:
            continue
        key = dedup_key(node)
        if key in seen:
            continue
        seen.add(key)
        nodes.append(node)
    return nodes


def parse_content(text: str) -> List[dict]:
    """解析文本中的所有节点，返回去重后的节点列表（支持链接与 Clash YAML）。"""
    nodes, seen = [], set()

    def _add(items):
        for node in items:
            key = dedup_key(node)
            if key in seen:
                continue
            seen.add(key)
            node["node_id"] = node_id(node)
            nodes.append(node)

    links = extract_links(text)
    if links:
        parsed = []
        for link in links:
            node = parse_node(link)
            if node:
                parsed.append(node)
        _add(parsed)
    else:
        _add(parse_clash_content(text))
    return nodes


def summarize(nodes: List[dict]) -> dict:
    """按协议统计节点数量。"""
    stats: dict = {}
    for node in nodes:
        p = node["protocol"]
        stats[p] = stats.get(p, 0) + 1
    return stats
