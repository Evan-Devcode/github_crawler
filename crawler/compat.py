"""Shadowrocket（小火箭）兼容性校验与链接规范化。

严格模式规则（宁缺毋滥）：
- 节点证书必须能通过默认 CA 校验（拒绝 raw 中要求跳过校验的节点；测速侧同样不使用 insecure）；
- 拒绝 Cloudflare IP / Workers / Pages 等 CDN 前置域名；
- 拒绝 server 域名与 SNI/Host 不匹配的域名前置节点；
- 拒绝 <nil>、空/非法 SNI、垃圾 Host/Path、未知 transport、fp=random 等异常字段；
- 拒绝 Shadowrocket 兼容性不确定的组合（如 REALITY+WS、REALITY 非 tcp）。
"""

import ipaddress
import json
import re
import urllib.parse
from typing import Optional

from .nodes import b64_decode, b64_encode, parse_node

# Cloudflare 公开 IPv4 段
_CLOUDFLARE_NETWORKS = [
    ipaddress.ip_network(cidr) for cidr in (
        "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22",
        "141.101.64.0/18", "108.162.192.0/18", "190.93.240.0/20", "188.114.96.0/20",
        "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
        "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22",
    )
]

_CDN_SUFFIXES = (
    ".workers.dev", ".pages.dev", ".vercel.app", ".netlify.app",
    ".trycloudflare.com", ".github.io",
)

_BAD_TOKENS = {"<nil>", "nil", "none", "null", "undefined", "0.0.0.0"}
_BAD_CHARS = re.compile(r"[\s/\\]")
_BAD_PATH_CHARS = re.compile(r"[\s\\]")
_ALLOWED_NETS = {"tcp", "raw", "ws", "grpc", "http", "h2"}
_ALLOWED_FP = {"chrome", "firefox", "safari", "ios", "android", "edge", "360", "qq"}
_ALLOWED_SS_METHODS = {
    "aes-128-gcm", "aes-192-gcm", "aes-256-gcm",
    "chacha20-ietf-poly1305", "xchacha20-ietf-poly1305",
    "2022-blake3-aes-128-gcm", "2022-blake3-aes-256-gcm",
    "2022-blake3-chacha20-poly1305",
}
_INSECURE_PARAMS = ("allowInsecure", "allowinsecure", "insecure", "skip-cert-verify", "skip_cert_verify")


def _is_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value.strip("[]"))
        return True
    except ValueError:
        return False


def _is_cf_ip(value: str) -> bool:
    try:
        ip = ipaddress.ip_address(value.strip("[]"))
    except ValueError:
        return False
    return any(ip in net for net in _CLOUDFLARE_NETWORKS)


def _is_cdn_domain(host: str) -> bool:
    h = host.lower().rstrip(".")
    return any(h.endswith(suffix) for suffix in _CDN_SUFFIXES)


def _valid_token(value) -> bool:
    if value is None:
        return False
    s = str(value).strip()
    return bool(s) and s.lower() not in _BAD_TOKENS and not _BAD_CHARS.search(s)


def _valid_path(value) -> bool:
    s = str(value or "")
    return s.startswith("/") and not _BAD_PATH_CHARS.search(s) and "<nil>" not in s.lower()


def _related_domain(a: str, b: str) -> bool:
    a, b = a.lower().rstrip("."), b.lower().rstrip(".")
    return a == b or a.endswith("." + b) or b.endswith("." + a)


def _truthy(value) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _q(query: dict, key: str, default: str = "") -> str:
    values = query.get(key)
    return values[0] if values else default


def _check_server(server: str) -> str:
    if not server or not _valid_token(server):
        return "invalid server"
    if _is_cf_ip(server):
        return "server is Cloudflare IP"
    if _is_cdn_domain(server):
        return "server is CDN/Worker domain"
    return ""


def _check_insecure_query(query: dict, protocol: str) -> str:
    if protocol in ("ss", "vmess"):
        return ""
    for key in _INSECURE_PARAMS:
        if key in query and _truthy(_q(query, key)):
            return "requires insecure certificate verification"
    return ""


def _check_fronting(server: str, sni: str, host: str) -> str:
    for value in (sni, host):
        if value and _is_cdn_domain(value):
            return f"CDN domain in sni/host: {value}"
    if _is_ip(server):
        return ""
    if not sni and not host:
        return ""
    candidates = [x for x in (sni, host) if x]
    if any(_related_domain(server, x) for x in candidates):
        return ""
    return f"domain fronting: server={server} sni/host={','.join(candidates)}"


def _check_fp(fp: str) -> str:
    if fp and fp.lower() not in _ALLOWED_FP:
        return f"unsupported fingerprint: {fp}"
    return ""


def _fail(reason: str, raw: str = "") -> dict:
    return {"ok": False, "reason": reason, "normalized_raw": None}


# ---------------------------------------------------------------------- 各协议
def _check_ss(raw: str) -> dict:
    node = parse_node(raw)
    if not node:
        return _fail("invalid ss link", raw)
    err = _check_server(node.get("server", ""))
    if err:
        return _fail(err, raw)
    method = (node.get("method") or "").lower()
    if method not in _ALLOWED_SS_METHODS:
        return _fail(f"unsupported ss cipher: {method}", raw)
    if node.get("plugin"):
        return _fail("ss plugin not supported in strict mode", raw)
    return {"ok": True, "reason": "", "normalized_raw": raw}


def _parse_vmess_obj(raw: str) -> Optional[dict]:
    body = raw[len("vmess://"):].split("#", 1)[0]
    try:
        obj = json.loads(b64_decode(body))
        return obj if isinstance(obj, dict) else None
    except (ValueError, TypeError):
        return None


def _check_vmess(raw: str) -> dict:
    obj = _parse_vmess_obj(raw)
    if not obj:
        return _fail("invalid vmess json", raw)
    server = str(obj.get("add") or "").strip()
    if not server or not obj.get("id"):
        return _fail("vmess missing server/id", raw)
    err = _check_server(server)
    if err:
        return _fail(err, raw)
    if _truthy(obj.get("allowInsecure")) or _truthy(obj.get("skip-cert-verify")):
        return _fail("requires insecure certificate verification", raw)

    net = str(obj.get("net") or "tcp").lower()
    if net not in _ALLOWED_NETS:
        return _fail(f"unsupported transport: {net}", raw)
    norm_net = "tcp" if net == "raw" else net
    host = str(obj.get("host") or "")
    if host and not _valid_token(host):
        return _fail(f"invalid host: {host[:30]}", raw)
    path = str(obj.get("path") or "")
    if path:
        if norm_net in ("ws", "http", "h2") and not _valid_path(path):
            return _fail(f"invalid path: {path[:30]}", raw)
        if norm_net == "grpc" and not _valid_token(path):
            return _fail(f"invalid grpc service: {path[:30]}", raw)
    fp = str(obj.get("fp") or "")
    err = _check_fp(fp)
    if err:
        return _fail(err, raw)

    tls_on = str(obj.get("tls") or "").lower() in ("tls", "true", "1")
    sni = str(obj.get("sni") or "")
    if sni and not _valid_token(sni):
        return _fail(f"invalid sni: {sni[:30]}", raw)
    norm = dict(obj)
    norm["net"] = norm_net
    if tls_on:
        if not sni:
            if _valid_token(host):
                sni = host
            else:
                return _fail("tls missing sni", raw)
        norm["sni"] = sni
        err = _check_fronting(server, sni, host)
        if err:
            return _fail(err, raw)
    if norm_net == "ws" and not path:
        norm["path"] = "/"
    normalized = "vmess://" + b64_encode(json.dumps(norm, ensure_ascii=False))
    return {"ok": True, "reason": "", "normalized_raw": normalized}


def _rebuild_uri(scheme: str, userinfo: str, server: str, port: int,
                 query: dict, name: str) -> str:
    hostport = f"[{server}]:{port}" if ":" in server and not server.startswith("[") else f"{server}:{port}"
    query_str = urllib.parse.urlencode(query)
    return f"{scheme}://{urllib.parse.quote(userinfo)}@{hostport}" + (f"?{query_str}" if query_str else "") + f"#{urllib.parse.quote(name)}"


def _check_vless(raw: str) -> dict:
    try:
        parsed = urllib.parse.urlsplit(raw)
        server, port = parsed.hostname, parsed.port or 443
    except ValueError:
        return _fail("invalid vless URI", raw)
    uuid = urllib.parse.unquote(parsed.username or "")
    if not server or not uuid:
        return _fail("vless missing server/uuid", raw)
    err = _check_server(server)
    if err:
        return _fail(err, raw)
    q = urllib.parse.parse_qs(parsed.query)
    flat = {k: _q(q, k) for k in q}
    err = _check_insecure_query(flat, "vless")
    if err:
        return _fail(err, raw)

    security = _q(q, "security", "none").lower()
    net = _q(q, "type", "tcp").lower()
    if net not in _ALLOWED_NETS:
        return _fail(f"unsupported transport: {net}", raw)
    norm_net = "tcp" if net == "raw" else net
    host = _q(q, "host")
    sni = _q(q, "sni")
    if host and not _valid_token(host):
        return _fail(f"invalid host: {host[:30]}", raw)
    if sni and not _valid_token(sni):
        return _fail(f"invalid sni: {sni[:30]}", raw)
    path = _q(q, "path")
    if path and norm_net in ("ws", "http", "h2") and not _valid_path(path):
        return _fail(f"invalid path: {path[:30]}", raw)
    fp = _q(q, "fp")
    err = _check_fp(fp)
    if err:
        return _fail(err, raw)
    flow = _q(q, "flow")
    if flow and flow != "xtls-rprx-vision":
        return _fail(f"unsupported flow: {flow}", raw)

    if security == "reality":
        pbk = _q(q, "pbk")
        if not _valid_token(pbk):
            return _fail("reality missing public key", raw)
        if norm_net not in ("tcp",):
            return _fail(f"reality with transport {norm_net} not supported by Shadowrocket", raw)
        if not sni:
            if _valid_token(host):
                sni = host
            else:
                return _fail("reality missing sni", raw)
        err = _check_fronting(server, sni, host)
        if err:
            return _fail(err, raw)
    elif security in ("tls", "xtls"):
        if not sni:
            if _valid_token(host):
                sni = host
            else:
                return _fail("tls missing sni", raw)
        err = _check_fronting(server, sni, host)
        if err:
            return _fail(err, raw)
    elif security not in ("none", ""):
        return _fail(f"unsupported security: {security}", raw)

    # 规范化 query
    new_q = {}
    for key, values in q.items():
        new_q[key] = values[0] if values else ""
    new_q["type"] = norm_net
    if sni:
        new_q["sni"] = sni
    name = urllib.parse.unquote(parsed.fragment or "")
    normalized = _rebuild_uri("vless", uuid, server, port, new_q, name)
    return {"ok": True, "reason": "", "normalized_raw": normalized}


def _check_trojan(raw: str) -> dict:
    try:
        parsed = urllib.parse.urlsplit(raw)
        server, port = parsed.hostname, parsed.port or 443
    except ValueError:
        return _fail("invalid trojan URI", raw)
    password = urllib.parse.unquote(parsed.username or "")
    if not server or not password:
        return _fail("trojan missing server/password", raw)
    err = _check_server(server)
    if err:
        return _fail(err, raw)
    q = urllib.parse.parse_qs(parsed.query)
    flat = {k: _q(q, k) for k in q}
    err = _check_insecure_query(flat, "trojan")
    if err:
        return _fail(err, raw)
    net = _q(q, "type", "tcp").lower()
    if net not in _ALLOWED_NETS:
        return _fail(f"unsupported transport: {net}", raw)
    norm_net = "tcp" if net == "raw" else net
    host = _q(q, "host")
    sni = _q(q, "sni")
    if host and not _valid_token(host):
        return _fail(f"invalid host: {host[:30]}", raw)
    if sni and not _valid_token(sni):
        return _fail(f"invalid sni: {sni[:30]}", raw)
    path = _q(q, "path")
    if path and norm_net in ("ws", "http", "h2") and not _valid_path(path):
        return _fail(f"invalid path: {path[:30]}", raw)
    fp = _q(q, "fp")
    err = _check_fp(fp)
    if err:
        return _fail(err, raw)
    if not sni:
        sni = host if _valid_token(host) else server
    err = _check_fronting(server, sni, host)
    if err:
        return _fail(err, raw)
    new_q = {key: (values[0] if values else "") for key, values in q.items()}
    new_q["type"] = norm_net
    new_q["sni"] = sni
    name = urllib.parse.unquote(parsed.fragment or "")
    normalized = _rebuild_uri("trojan", password, server, port, new_q, name)
    return {"ok": True, "reason": "", "normalized_raw": normalized}


def _check_uri_generic(raw: str, protocol: str) -> dict:
    try:
        parsed = urllib.parse.urlsplit(raw)
        server, port = parsed.hostname, parsed.port or 443
    except ValueError:
        return _fail(f"invalid {protocol} URI", raw)
    if not server:
        return _fail(f"{protocol} missing server", raw)
    err = _check_server(server)
    if err:
        return _fail(err, raw)
    q = urllib.parse.parse_qs(parsed.query)
    flat = {k: _q(q, k) for k in q}
    err = _check_insecure_query(flat, protocol)
    if err:
        return _fail(err, raw)
    sni = _q(q, "sni") or _q(q, "peer")
    host = _q(q, "host")
    if sni and not _valid_token(sni):
        return _fail(f"invalid sni: {sni[:30]}", raw)
    if host and not _valid_token(host):
        return _fail(f"invalid host: {host[:30]}", raw)
    if sni:
        err = _check_fronting(server, sni, host)
        if err:
            return _fail(err, raw)
    # 规范化（保留原链接，不改变协议特定字段）
    return {"ok": True, "reason": "", "normalized_raw": raw}


def check_shadowrocket(node: dict) -> dict:
    """严格检查节点是否适合 Shadowrocket 默认配置使用。

    返回 {"ok": bool, "reason": str, "normalized_raw": str|None}
    """
    raw = (node.get("raw") or "").strip()
    if not raw:
        return _fail("empty link")
    low = raw.lower()
    try:
        if low.startswith("ss://"):
            return _check_ss(raw)
        if low.startswith("vmess://"):
            return _check_vmess(raw)
        if low.startswith("vless://"):
            return _check_vless(raw)
        if low.startswith("trojan://"):
            return _check_trojan(raw)
        if low.startswith("hysteria2://") or low.startswith("hy2://"):
            return _check_uri_generic(raw, "hysteria2")
        if low.startswith("hysteria://"):
            return _check_uri_generic(raw, "hysteria")
        if low.startswith("tuic://"):
            return _check_uri_generic(raw, "tuic")
    except Exception as e:
        return _fail(f"compat parse error: {e}", raw)
    return _fail("unsupported protocol for Shadowrocket", raw)


def normalize_shadowrocket(node: dict) -> Optional[str]:
    res = check_shadowrocket(node)
    return res["normalized_raw"] if res["ok"] else None
