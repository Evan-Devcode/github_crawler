"""将节点分享链接转换为 sing-box 出站（outbound）配置，用于测速。

支持的协议：ss / vmess / vless / trojan / hysteria / hysteria2 / tuic。
ssr 无 sing-box 原生支持；未知传输方式等显式标记为 excluded。
"""

import json
import urllib.parse
from typing import Optional, Tuple

from .nodes import b64_decode


class UnsupportedNode(Exception):
    """节点协议/插件/传输方式不受支持（应记为 excluded，而非测速失败）。"""


def _q(query: dict, key: str, default: str = "") -> str:
    values = query.get(key)
    return values[0] if values else default


def _csv(value: str):
    return [x.strip() for x in value.split(",") if x.strip()]


def _build_transport(net: str, path: str = "", host: str = "",
                     service_name: str = "") -> Optional[dict]:
    """构造 sing-box transport；tcp/raw 返回 None，未知类型抛 UnsupportedNode。"""
    net = (net or "").lower()
    if net in ("", "tcp", "raw"):
        return None
    if net == "ws":
        t = {"type": "ws", "path": path or "/"}
        if host:
            t["headers"] = {"Host": host}
        return t
    if net == "grpc":
        return {"type": "grpc", "service_name": service_name or path or ""}
    if net in ("http", "h2"):
        t = {"type": "http", "path": path or "/"}
        if host:
            t["host"] = host.split(",")
        return t
    if net == "httpupgrade":
        t = {"type": "httpupgrade", "path": path or "/"}
        if host:
            t["host"] = host
        return t
    raise UnsupportedNode(f"unsupported transport: {net}")


def _build_tls(server_name: str, insecure: bool = True, alpn: str = "",
               fingerprint: str = "", reality_pbk: str = "",
               reality_sid: str = "") -> dict:
    """构造 TLS 配置。"""
    tls = {"enabled": True, "server_name": server_name, "insecure": insecure}
    alpn_list = _csv(alpn)
    if alpn_list:
        tls["alpn"] = alpn_list
    if reality_pbk:
        tls["utls"] = {"enabled": True, "fingerprint": fingerprint or "chrome"}
        tls["reality"] = {"enabled": True, "public_key": reality_pbk, "short_id": reality_sid}
    elif fingerprint:
        tls["utls"] = {"enabled": True, "fingerprint": fingerprint}
    return tls


_SS_PLUGIN_NAMES = ("obfs-local", "v2ray-plugin")


def _ss_outbound(link: str) -> Tuple[Optional[dict], bool]:
    from .nodes import parse_ss
    node = parse_ss(link)
    if not node or not node.get("method") or not node.get("password"):
        return None, False
    outbound = {
        "type": "shadowsocks",
        "tag": "proxy",
        "server": node["server"],
        "server_port": node["port"],
        "method": node["method"],
        "password": node["password"],
    }
    plugin = (node.get("plugin") or "").strip()
    if plugin:
        parts = plugin.split(";")
        name = parts[0].strip()
        if name not in _SS_PLUGIN_NAMES:
            raise UnsupportedNode(f"unsupported ss plugin: {name}")
        outbound["plugin"] = name
        opts = ";".join(parts[1:]).strip()
        if opts:
            outbound["plugin_opts"] = opts
    return outbound, False


def _vmess_outbound(link: str) -> Tuple[Optional[dict], bool]:
    body = link[len("vmess://"):].split("#", 1)[0]
    try:
        obj = json.loads(b64_decode(body))
    except (ValueError, TypeError):
        return None, False
    server = str(obj.get("add") or "").strip()
    try:
        port = int(obj.get("port"))
    except (TypeError, ValueError):
        return None, False
    if not server or not port:
        return None, False

    outbound = {
        "type": "vmess",
        "tag": "proxy",
        "server": server,
        "server_port": port,
        "uuid": str(obj.get("id") or ""),
        "security": str(obj.get("scy") or "auto"),
        "alter_id": int(obj.get("aid") or 0),
    }
    host = str(obj.get("host") or "")
    tls_insecure = False
    tls_flag = str(obj.get("tls") or "").lower()
    if tls_flag in ("tls", "true", "1"):
        outbound["tls"] = _build_tls(
            server_name=str(obj.get("sni") or host or server),
            fingerprint=str(obj.get("fp") or ""),
            alpn=str(obj.get("alpn") or ""),
        )
        tls_insecure = True
    transport = _build_transport(
        str(obj.get("net") or ""),
        path=str(obj.get("path") or ""),
        host=host,
        service_name=str(obj.get("path") or ""),
    )
    if transport:
        outbound["transport"] = transport
    return outbound, tls_insecure


def _vless_outbound(link: str) -> Tuple[Optional[dict], bool]:
    parsed = urllib.parse.urlsplit(link)
    server, port = parsed.hostname, parsed.port or 443
    uuid = urllib.parse.unquote(parsed.username or "")
    if not server or not uuid:
        return None, False
    q = urllib.parse.parse_qs(parsed.query)

    outbound = {
        "type": "vless",
        "tag": "proxy",
        "server": server,
        "server_port": port,
        "uuid": uuid,
    }
    flow = _q(q, "flow")
    if flow:
        outbound["flow"] = flow

    security = _q(q, "security", "none").lower()
    host = _q(q, "host")
    tls_insecure = False
    if security in ("tls", "reality", "xtls"):
        outbound["tls"] = _build_tls(
            server_name=_q(q, "sni") or host or server,
            alpn=_q(q, "alpn"),
            fingerprint=_q(q, "fp"),
            reality_pbk=_q(q, "pbk") if security == "reality" else "",
            reality_sid=_q(q, "sid"),
        )
        tls_insecure = True
    transport = _build_transport(
        _q(q, "type", "tcp"),
        path=_q(q, "path"),
        host=host,
        service_name=_q(q, "serviceName"),
    )
    if transport:
        outbound["transport"] = transport
    return outbound, tls_insecure


def _trojan_outbound(link: str) -> Tuple[Optional[dict], bool]:
    parsed = urllib.parse.urlsplit(link)
    server, port = parsed.hostname, parsed.port or 443
    password = urllib.parse.unquote(parsed.username or "")
    if not server or not password:
        return None, False
    q = urllib.parse.parse_qs(parsed.query)
    host = _q(q, "host") or _q(q, "sni")
    outbound = {
        "type": "trojan",
        "tag": "proxy",
        "server": server,
        "server_port": port,
        "password": password,
        "tls": _build_tls(
            server_name=host or server,
            alpn=_q(q, "alpn"),
            fingerprint=_q(q, "fp"),
        ),
    }
    transport = _build_transport(
        _q(q, "type", "tcp"),
        path=_q(q, "path"),
        host=_q(q, "host"),
        service_name=_q(q, "serviceName"),
    )
    if transport:
        outbound["transport"] = transport
    return outbound, True


def _hysteria2_outbound(link: str) -> Tuple[Optional[dict], bool]:
    parsed = urllib.parse.urlsplit(link)
    server, port = parsed.hostname, parsed.port or 443
    password = urllib.parse.unquote(parsed.username or "") or urllib.parse.unquote(parsed.password or "")
    if not server:
        return None, False
    q = urllib.parse.parse_qs(parsed.query)
    obfs = _q(q, "obfs")
    insecure = _q(q, "insecure", "1").lower() not in ("0", "false")
    outbound = {
        "type": "hysteria2",
        "tag": "proxy",
        "server": server,
        "server_port": port,
        "password": password,
        "tls": _build_tls(
            server_name=_q(q, "sni") or server,
            insecure=insecure,
            alpn=_q(q, "alpn"),
        ),
    }
    if obfs and obfs.lower() != "none":
        outbound["obfs"] = {"type": obfs, "password": _q(q, "obfs-password")}
    return outbound, insecure


def _hysteria_outbound(link: str) -> Tuple[Optional[dict], bool]:
    parsed = urllib.parse.urlsplit(link)
    server, port = parsed.hostname, parsed.port or 443
    if not server:
        return None, False
    q = urllib.parse.parse_qs(parsed.query)
    auth = _q(q, "auth") or urllib.parse.unquote(parsed.username or "")
    try:
        up = int(float(_q(q, "upmbps", "10")))
        down = int(float(_q(q, "downmbps", "50")))
    except ValueError:
        up, down = 10, 50
    insecure = _q(q, "insecure", "1").lower() not in ("0", "false")
    outbound = {
        "type": "hysteria",
        "tag": "proxy",
        "server": server,
        "server_port": port,
        "up_mbps": max(1, up),
        "down_mbps": max(1, down),
        "auth_str": auth,
        "tls": _build_tls(
            server_name=_q(q, "peer") or _q(q, "sni") or server,
            insecure=insecure,
            alpn=_q(q, "alpn"),
        ),
    }
    protocol = _q(q, "protocol")
    if protocol:
        outbound["protocol"] = protocol
    return outbound, insecure


def _tuic_outbound(link: str) -> Tuple[Optional[dict], bool]:
    parsed = urllib.parse.urlsplit(link)
    server, port = parsed.hostname, parsed.port or 443
    uuid = urllib.parse.unquote(parsed.username or "")
    password = urllib.parse.unquote(parsed.password or "")
    if not server or not uuid:
        return None, False
    q = urllib.parse.parse_qs(parsed.query)
    alpn = _csv(_q(q, "alpn")) or ["h3"]
    outbound = {
        "type": "tuic",
        "tag": "proxy",
        "server": server,
        "server_port": port,
        "uuid": uuid,
        "password": password,
        "congestion_control": _q(q, "congestion_control") or "bbr",
        "tls": _build_tls(
            server_name=_q(q, "sni") or server,
            alpn=",".join(alpn),
        ),
    }
    return outbound, True


_BUILDERS = {
    "ss://": _ss_outbound,
    "vmess://": _vmess_outbound,
    "vless://": _vless_outbound,
    "trojan://": _trojan_outbound,
    "hysteria2://": _hysteria2_outbound,
    "hy2://": _hysteria2_outbound,
    "hysteria://": _hysteria_outbound,
    "tuic://": _tuic_outbound,
}


def build_outbound_ex(link: str) -> dict:
    """构造出站配置并返回分类结果。

    返回 dict: {"status": "ok"|"excluded"|"invalid", "outbound": dict|None,
               "reason": str, "tls_insecure": bool}
    """
    if not link:
        return {"status": "excluded", "outbound": None, "reason": "empty link", "tls_insecure": False}
    low = link.lower()
    builder = None
    for prefix, fn in _BUILDERS.items():
        if low.startswith(prefix):
            builder = fn
            break
    if builder is None:
        return {
            "status": "excluded", "outbound": None,
            "reason": f"unsupported protocol: {low.split('://', 1)[0]}",
            "tls_insecure": False,
        }
    try:
        outbound, tls_insecure = builder(link)
    except UnsupportedNode as e:
        return {"status": "excluded", "outbound": None, "reason": str(e), "tls_insecure": False}
    except Exception as e:
        return {"status": "invalid", "outbound": None, "reason": f"parse error: {e}", "tls_insecure": False}
    if outbound is None:
        return {"status": "invalid", "outbound": None, "reason": "invalid node config", "tls_insecure": False}
    return {"status": "ok", "outbound": outbound, "reason": "", "tls_insecure": tls_insecure}


def build_outbound(link: str) -> Optional[dict]:
    """兼容接口：返回可测速的出站配置，不支持或非法返回 None。"""
    res = build_outbound_ex(link)
    return res["outbound"] if res["status"] == "ok" else None


def is_supported(link: str) -> bool:
    """判断协议是否受支持（不校验具体参数是否合法）。"""
    low = (link or "").lower()
    return any(low.startswith(p) for p in _BUILDERS)
