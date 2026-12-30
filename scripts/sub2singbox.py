#!/usr/bin/env python3
"""sub2singbox.py — 把机场订阅转换成 sing-box 客户端配置（singbox-deploy）

支持输入格式（自动识别）：
  * Clash / mihomo YAML  （proxies: ...）
  * base64 编码的节点链接列表 / 纯文本节点链接列表
    vmess:// vless:// trojan:// ss:// hysteria2:// tuic:// anytls://
  * sing-box JSON（含 outbounds；也兼容 --import-config 迁移旧配置）

用法：
  sub2singbox.py --settings ~/.config/sing-box/settings.env \
                 --out      ~/.config/sing-box/config.json \
                 [--sub-url URL | --source-file FILE | --import-config FILE]

settings.env 为 KEY=VALUE 文本，涉及的键（均可缺省）：
  SUB_URL        订阅地址
  SUB_UA         拉订阅时使用的 User-Agent（默认 sing-box 1.14.2）
  AIRPORT_DOH    机场专用 DoH（用于解析机场节点域名，如 example.node）
  CLASH_SECRET   Clash API 密钥
  MIXED_PORT     本地 mixed 入站端口（默认 7890）
  CLASH_API_PORT Clash API 端口（默认 9090）
  UT_URL         urltest 测速地址（默认 https://cp.cloudflare.com/generate_204）
"""

import argparse
import base64
import binascii
import ipaddress
import json
import os
import re
import sys
import urllib.parse
import urllib.request

DEFAULT_UT_URL = "https://cp.cloudflare.com/generate_204"
CONTROL_TYPES = {"selector", "urltest", "direct", "block", "dns", "dyngroup"}


# ----------------------------------------------------------------------------
# settings / io helpers
# ----------------------------------------------------------------------------

def load_settings(path):
    out = {}
    if not path or not os.path.exists(path):
        return out
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            v = v.strip()
            if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
                v = v[1:-1]
            out[k.strip()] = v
    return out


def update_settings_file(path, key, value):
    if not path or not os.path.exists(path):
        return
    lines = []
    replaced = False
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            if line.strip().startswith(key + "="):
                lines.append(f"{key}={value}\n")
                replaced = True
            else:
                lines.append(line)
    if not replaced:
        lines.append(f"{key}={value}\n")
    tmp = path + ".tmp." + str(os.getpid())
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.writelines(lines)
    os.replace(tmp, path)


def fetch(url, ua, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read(), r.geturl()


def b64decode_any(text):
    """尽量宽松地 base64 解码（standard / urlsafe，自动补 padding）。失败返回 None。"""
    if text is None:
        return None
    s = "".join(str(text).split())
    if not s:
        return None
    if re.search(r"[^A-Za-z0-9+/=_-]", s):
        return None
    s += "=" * (-len(s) % 4)
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            return decoder(s)
        except (binascii.Error, ValueError):
            continue
    return None


def is_ip(host):
    try:
        ipaddress.ip_address(str(host))
        return True
    except ValueError:
        return False


def q1(qs, key, default=""):
    v = qs.get(key)
    return v[0] if v else default


def truthy(v):
    return str(v or "").lower() in ("1", "true", "yes", "on")


# ----------------------------------------------------------------------------
# Clash / mihomo YAML
# ----------------------------------------------------------------------------

def make_tls(server_name=None, insecure=False, alpn=None, fingerprint=None,
             reality=None):
    t = {"enabled": True}
    if server_name:
        t["server_name"] = server_name
    if insecure:
        t["insecure"] = True
    if alpn:
        t["alpn"] = [alpn] if isinstance(alpn, str) else list(alpn)
    if fingerprint:
        t["utls"] = {"enabled": True, "fingerprint": fingerprint}
    if reality:
        pk = reality.get("public-key") or reality.get("public_key")
        sid = reality.get("short-id") or reality.get("short_id") or ""
        if pk:
            t["reality"] = {"enabled": True, "public_key": pk, "short_id": str(sid)}
    return t


def clash_transport(network, p):
    network = (network or "").lower()
    if not network or network == "tcp":
        return None
    if network == "ws":
        ws = p.get("ws-opts") or {}
        t = {"type": "ws"}
        if ws.get("path"):
            t["path"] = ws["path"]
        hdr = ws.get("headers") or {}
        host = hdr.get("Host") or hdr.get("host")
        if host:
            t["headers"] = {"Host": host}
        med = ws.get("max-early-data")
        if med:
            t["max_early_data"] = med
            t["early_data_header_name"] = (
                ws.get("early-data-header-name") or "Sec-WebSocket-Protocol"
            )
        return t
    if network == "grpc":
        g = p.get("grpc-opts") or {}
        return {"type": "grpc", "service_name": g.get("grpc-service-name", "")}
    if network == "h2":
        h = p.get("h2-opts") or {}
        t = {"type": "http"}
        if h.get("path"):
            t["path"] = h["path"]
        if h.get("host"):
            host = h["host"]
            t["host"] = [host] if isinstance(host, str) else list(host)
        return t
    if network == "http":
        h = p.get("http-opts") or {}
        t = {"type": "http"}
        if h.get("path"):
            path = h["path"]
            t["path"] = path[0] if isinstance(path, list) and path else path
        if h.get("headers") and h["headers"].get("Host"):
            host = h["headers"]["Host"]
            t["host"] = host if isinstance(host, list) else [host]
        return t
    print(f"[warn] 暂不支持的 Clash network={network!r}，已忽略 transport", file=sys.stderr)
    return None


def clash_proxy_to_outbound(p, idx=0):
    typ = str(p.get("type") or "").lower()
    name = str(p.get("name") or "").strip() or f"node-{idx}"
    server = p.get("server")
    if not server or not p.get("port"):
        print(f"[warn] 跳过缺少 server/port 的节点: {name}", file=sys.stderr)
        return None
    try:
        port = int(p.get("port"))
    except (TypeError, ValueError):
        print(f"[warn] 跳过端口非法的节点: {name}", file=sys.stderr)
        return None
    network = p.get("network") or "tcp"
    transport = clash_transport(network, p)

    if typ == "vmess":
        ob = {
            "type": "vmess",
            "tag": name,
            "server": server,
            "server_port": port,
            "uuid": p.get("uuid"),
            "security": p.get("cipher") or "auto",
            "alter_id": int(p.get("alterId") or p.get("alter-id") or 0),
        }
        if transport:
            ob["transport"] = transport
        if p.get("tls") or p.get("reality-opts"):
            ob["tls"] = make_tls(
                server_name=p.get("servername") or p.get("sni"),
                insecure=bool(p.get("skip-cert-verify")),
                alpn=p.get("alpn"),
                fingerprint=p.get("client-fingerprint"),
                reality=p.get("reality-opts"),
            )
        return ob

    if typ == "vless":
        ob = {
            "type": "vless",
            "tag": name,
            "server": server,
            "server_port": port,
            "uuid": p.get("uuid"),
        }
        if p.get("flow"):
            ob["flow"] = p["flow"]
        if transport:
            ob["transport"] = transport
        if p.get("tls") or p.get("reality-opts"):
            ob["tls"] = make_tls(
                server_name=p.get("servername") or p.get("sni"),
                insecure=bool(p.get("skip-cert-verify")),
                alpn=p.get("alpn"),
                fingerprint=p.get("client-fingerprint"),
                reality=p.get("reality-opts"),
            )
        return ob

    if typ == "trojan":
        ob = {
            "type": "trojan",
            "tag": name,
            "server": server,
            "server_port": port,
            "password": p.get("password"),
            "tls": make_tls(
                server_name=p.get("sni") or p.get("servername"),
                insecure=bool(p.get("skip-cert-verify")),
                alpn=p.get("alpn"),
            ),
        }
        if transport:
            ob["transport"] = transport
        return ob

    if typ in ("ss", "shadowsocks"):
        ob = {
            "type": "shadowsocks",
            "tag": name,
            "server": server,
            "server_port": port,
            "method": p.get("cipher"),
            "password": p.get("password"),
        }
        plugin = p.get("plugin")
        popts = p.get("plugin-opts") or {}
        if plugin:
            pl = str(plugin).lower()
            if pl.startswith("obfs"):
                opts = [f"obfs={popts.get('mode', 'http')}"]
                if popts.get("host"):
                    opts.append(f"obfs-host={popts['host']}")
                ob["plugin"] = "obfs-local"
                ob["plugin_opts"] = ";".join(opts)
            elif pl.startswith("v2ray"):
                opts = []
                if popts.get("mode"):
                    opts.append(f"mode={popts['mode']}")
                if popts.get("tls"):
                    opts.append("tls")
                if popts.get("host"):
                    opts.append(f"host={popts['host']}")
                if popts.get("path"):
                    opts.append(f"path={popts['path']}")
                ob["plugin"] = "v2ray-plugin"
                ob["plugin_opts"] = ";".join(opts) or "mode=websocket"
            else:
                print(f"[warn] 节点 {name}: 未映射的 ss plugin={plugin!r}", file=sys.stderr)
        return ob

    if typ in ("hysteria2", "hy2"):
        ob = {
            "type": "hysteria2",
            "tag": name,
            "server": server,
            "server_port": port,
            "password": p.get("password"),
            "tls": make_tls(
                server_name=p.get("sni"),
                insecure=bool(p.get("skip-cert-verify")),
                alpn=p.get("alpn"),
            ),
        }
        if p.get("obfs"):
            ob["obfs"] = {
                "type": p["obfs"],
                "password": p.get("obfs-password") or p.get("obfs_password") or "",
            }
        return ob

    if typ == "tuic":
        ob = {
            "type": "tuic",
            "tag": name,
            "server": server,
            "server_port": port,
            "uuid": p.get("uuid"),
            "password": p.get("password"),
            "tls": make_tls(
                server_name=p.get("sni"),
                insecure=bool(p.get("skip-cert-verify")),
                alpn=p.get("alpn"),
            ),
        }
        if p.get("congestion-controller"):
            ob["congestion_control"] = p["congestion-controller"]
        if p.get("udp-relay-mode"):
            ob["udp_relay_mode"] = p["udp-relay-mode"]
        return ob

    if typ == "anytls":
        return {
            "type": "anytls",
            "tag": name,
            "server": server,
            "server_port": port,
            "password": p.get("password"),
            "tls": make_tls(
                server_name=p.get("sni"),
                insecure=bool(p.get("skip-cert-verify")),
                alpn=p.get("alpn"),
                fingerprint=p.get("client-fingerprint") or "chrome",
            ),
        }

    print(f"[warn] 暂不支持的节点类型 {typ!r}（{name}），已跳过", file=sys.stderr)
    return None


def clash_list_to_outbounds(proxies):
    outs = []
    for i, p in enumerate(proxies or []):
        if not isinstance(p, dict):
            continue
        ob = clash_proxy_to_outbound(p, i)
        if ob:
            outs.append(ob)
    return outs


def parse_clash_yaml(text):
    try:
        import yaml
    except ImportError:
        raise RuntimeError(
            "解析 Clash YAML 需要 PyYAML；请安装: pip install --user pyyaml"
            "（或 sudo apt install python3-yaml）"
        )
    try:
        doc = yaml.safe_load(text)
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"Clash YAML 解析失败: {e}")
    if not isinstance(doc, dict):
        raise ValueError("Clash YAML 顶层不是映射")
    proxies = doc.get("proxies") or []
    if not isinstance(proxies, list):
        raise ValueError("Clash YAML 的 proxies 不是列表")
    return clash_list_to_outbounds(proxies)


# ----------------------------------------------------------------------------
# URI 链接列表
# ----------------------------------------------------------------------------

def uri_transport(qs, host_default=""):
    net = q1(qs, "type", "tcp").lower()
    if net == "ws":
        t = {"type": "ws", "path": q1(qs, "path") or "/"}
        host = q1(qs, "host") or host_default
        if host:
            t["headers"] = {"Host": host}
        return t
    if net == "grpc":
        return {"type": "grpc", "service_name": q1(qs, "serviceName") or q1(qs, "path") or ""}
    if net in ("http", "h2"):
        t = {"type": "http", "path": q1(qs, "path") or "/"}
        host = q1(qs, "host")
        if host:
            t["host"] = [h.strip() for h in host.split(",") if h.strip()]
        return t
    return None


def parse_vmess_uri(line):
    payload = line[len("vmess://"):].split("#", 1)[0].strip()
    dec = b64decode_any(payload)
    if dec is None:
        raise ValueError("vmess:// 内容不是合法 base64")
    try:
        obj = json.loads(dec.decode("utf-8"))
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"vmess:// JSON 解析失败: {e}")
    server = obj.get("add")
    if not server or not obj.get("port"):
        raise ValueError("vmess:// 缺少 add/port")
    port = int(obj.get("port"))
    tag = obj.get("ps") or obj.get("remarks") or f"{server}:{port}"
    ob = {
        "type": "vmess",
        "tag": str(tag),
        "server": server,
        "server_port": port,
        "uuid": obj.get("id"),
        "security": obj.get("scy") or "auto",
        "alter_id": int(obj.get("aid") or 0),
    }
    net = (obj.get("net") or "tcp").lower()
    host = obj.get("host") or ""
    path = obj.get("path") or ""
    if net == "ws":
        t = {"type": "ws", "path": path or "/"}
        if host:
            t["headers"] = {"Host": host}
        ob["transport"] = t
    elif net == "grpc":
        ob["transport"] = {"type": "grpc", "service_name": path}
    elif net in ("h2", "http"):
        t = {"type": "http", "path": path or "/"}
        if host:
            t["host"] = [h.strip() for h in str(host).split(",") if h.strip()]
        ob["transport"] = t
    tls_mode = str(obj.get("tls") or "").lower()
    if tls_mode in ("tls", "reality"):
        tls = {"enabled": True}
        sni = obj.get("sni") or host
        if sni:
            tls["server_name"] = sni
        if obj.get("fp"):
            tls["utls"] = {"enabled": True, "fingerprint": obj["fp"]}
        if tls_mode == "reality":
            tls["reality"] = {
                "enabled": True,
                "public_key": obj.get("pbk", ""),
                "short_id": str(obj.get("sid", "")),
            }
        if obj.get("alpn"):
            alpn = obj["alpn"]
            tls["alpn"] = (
                [a.strip() for a in alpn.split(",") if a.strip()]
                if isinstance(alpn, str)
                else list(alpn)
            )
        ob["tls"] = tls
    return ob


def parse_ss_uri(line):
    body = line[len("ss://"):]
    frag = ""
    if "#" in body:
        body, frag = body.split("#", 1)
        frag = urllib.parse.unquote(frag)
    query = ""
    if "?" in body:
        body, query = body.split("?", 1)
    qs = urllib.parse.parse_qs(query)
    if "@" not in body:
        # 旧格式 ss://BASE64(method:password@host:port)
        dec = b64decode_any(body)
        if dec is None:
            raise ValueError("ss:// 旧格式不是合法 base64")
        decoded = dec.decode("utf-8")
        if "@" not in decoded:
            raise ValueError("ss:// 旧格式缺少 @")
        userinfo, hostport = decoded.rsplit("@", 1)
        if ":" not in userinfo:
            raise ValueError("ss:// 缺少 method:password")
        method, password = userinfo.split(":", 1)
        if ":" in hostport:
            server, port = hostport.rsplit(":", 1)
        else:
            raise ValueError("ss:// 缺少 host:port")
    else:
        userinfo, hostport = body.rsplit("@", 1)
        if ":" in hostport:
            server, port = hostport.rsplit(":", 1)
        else:
            server, port = hostport, "0"
        if ":" in userinfo or "@" not in body:
            method, password = userinfo.split(":", 1)
        else:
            dec = b64decode_any(userinfo)
            if dec is None or ":" not in dec.decode("utf-8", "replace"):
                raise ValueError("ss:// userinfo 无法解析")
            method, password = dec.decode("utf-8").split(":", 1)
        server = urllib.parse.unquote(server)
        method = urllib.parse.unquote(method)
        password = urllib.parse.unquote(password)
    port = int(port)
    tag = frag or f"{server}:{port}"
    ob = {
        "type": "shadowsocks",
        "tag": tag,
        "server": server,
        "server_port": port,
        "method": method,
        "password": password,
    }
    plugin = q1(qs, "plugin")
    if plugin:
        parts = urllib.parse.unquote(plugin).split(";")
        pname = parts[0]
        opts = ";".join(parts[1:])
        if pname.startswith("obfs"):
            ob["plugin"] = "obfs-local"
            ob["plugin_opts"] = opts or "obfs=http"
        elif pname.startswith("v2ray"):
            ob["plugin"] = "v2ray-plugin"
            ob["plugin_opts"] = opts or "mode=websocket"
        else:
            print(f"[warn] 节点 {tag}: 未映射的 ss plugin={pname!r}", file=sys.stderr)
    return ob


def parse_uri(line):
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    if line.startswith("vmess://"):
        return parse_vmess_uri(line)
    if line.startswith("ss://"):
        return parse_ss_uri(line)
    if "://" not in line:
        return None
    scheme = line.split("://", 1)[0].lower()
    if scheme not in ("vless", "trojan", "hysteria2", "hy2", "tuic", "anytls"):
        return None
    p = urllib.parse.urlsplit(line)
    if not p.hostname or not p.port:
        raise ValueError(f"{scheme}:// 链接缺少 host/port")
    qs = urllib.parse.parse_qs(p.query, keep_blank_values=True)
    user = urllib.parse.unquote(p.username or "")
    pwd = urllib.parse.unquote(p.password or "")
    host, port = p.hostname, p.port
    tag = urllib.parse.unquote(p.fragment) if p.fragment else f"{host}:{port}"

    if scheme == "vless":
        ob = {
            "type": "vless",
            "tag": tag,
            "server": host,
            "server_port": port,
            "uuid": user,
        }
        flow = q1(qs, "flow")
        if flow:
            ob["flow"] = flow
        transport = uri_transport(qs, q1(qs, "host"))
        if transport:
            ob["transport"] = transport
        sec = q1(qs, "security", "none").lower()
        if sec in ("tls", "reality") or truthy(q1(qs, "tls")):
            tls = {
                "enabled": True,
                "server_name": q1(qs, "sni") or q1(qs, "peer") or q1(qs, "host") or "",
            }
            if not tls["server_name"]:
                tls.pop("server_name")
            if truthy(q1(qs, "allowInsecure")):
                tls["insecure"] = True
            fp = q1(qs, "fp")
            if fp:
                tls["utls"] = {"enabled": True, "fingerprint": fp}
            alpn = q1(qs, "alpn")
            if alpn:
                tls["alpn"] = [a.strip() for a in alpn.split(",") if a.strip()]
            if sec == "reality":
                tls["reality"] = {
                    "enabled": True,
                    "public_key": q1(qs, "pbk"),
                    "short_id": q1(qs, "sid"),
                }
            ob["tls"] = tls
        return ob

    if scheme == "trojan":
        ob = {
            "type": "trojan",
            "tag": tag,
            "server": host,
            "server_port": port,
            "password": user,
            "tls": {
                "enabled": True,
                "server_name": q1(qs, "sni") or q1(qs, "peer") or host,
            },
        }
        if truthy(q1(qs, "allowInsecure")):
            ob["tls"]["insecure"] = True
        alpn = q1(qs, "alpn")
        if alpn:
            ob["tls"]["alpn"] = [a.strip() for a in alpn.split(",") if a.strip()]
        transport = uri_transport(qs, q1(qs, "host"))
        if transport:
            ob["transport"] = transport
        return ob

    if scheme in ("hysteria2", "hy2"):
        pw = user if not pwd else f"{user}:{pwd}"
        ob = {
            "type": "hysteria2",
            "tag": tag,
            "server": host,
            "server_port": port,
            "password": pw,
            "tls": {
                "enabled": True,
                "server_name": q1(qs, "sni") or host,
            },
        }
        if truthy(q1(qs, "insecure")):
            ob["tls"]["insecure"] = True
        alpn = q1(qs, "alpn")
        if alpn:
            ob["tls"]["alpn"] = [a.strip() for a in alpn.split(",") if a.strip()]
        obfs = q1(qs, "obfs")
        if obfs:
            ob["obfs"] = {"type": obfs, "password": q1(qs, "obfs-password")}
        return ob

    if scheme == "tuic":
        ob = {
            "type": "tuic",
            "tag": tag,
            "server": host,
            "server_port": port,
            "uuid": user,
            "password": pwd,
            "tls": {
                "enabled": True,
                "server_name": q1(qs, "sni") or host,
            },
        }
        if truthy(q1(qs, "allow_insecure")) or truthy(q1(qs, "insecure")):
            ob["tls"]["insecure"] = True
        alpn = q1(qs, "alpn")
        if alpn:
            ob["tls"]["alpn"] = [a.strip() for a in alpn.split(",") if a.strip()]
        if q1(qs, "congestion_control"):
            ob["congestion_control"] = q1(qs, "congestion_control")
        if q1(qs, "udp_relay_mode"):
            ob["udp_relay_mode"] = q1(qs, "udp_relay_mode")
        return ob

    if scheme == "anytls":
        ob = {
            "type": "anytls",
            "tag": tag,
            "server": host,
            "server_port": port,
            "password": user,
            "tls": {
                "enabled": True,
                "server_name": q1(qs, "sni") or host,
                "utls": {"enabled": True, "fingerprint": q1(qs, "fp") or "chrome"},
            },
        }
        if truthy(q1(qs, "insecure")) or truthy(q1(qs, "allowInsecure")):
            ob["tls"]["insecure"] = True
        alpn = q1(qs, "alpn")
        if alpn:
            ob["tls"]["alpn"] = [a.strip() for a in alpn.split(",") if a.strip()]
        return ob

    return None


def parse_uri_list(lines):
    outs = []
    errors = 0
    for i, line in enumerate(lines):
        try:
            ob = parse_uri(line)
            if ob:
                outs.append(ob)
        except Exception as e:  # noqa: BLE001
            errors += 1
            if errors <= 3:
                print(f"[warn] 跳过无法解析的链接 (行 {i + 1}): {e}", file=sys.stderr)
    return outs


# ----------------------------------------------------------------------------
# sing-box JSON
# ----------------------------------------------------------------------------

def _sanitize_node(o):
    """清理 sing-box 订阅里常见的非标准字段，使节点适配本项目的配置模板。"""
    o = json.loads(json.dumps(o))
    # 部分机场订阅给出 "transport": []（空列表），对 sing-box 无意义，删掉
    if "transport" in o and not isinstance(o["transport"], dict):
        o.pop("transport")
    # 节点级的 domain_resolver 指向机场自己的 DNS tag（如 pdns），
    # 本项目用 route.default_domain_resolver 统一处理，避免 tag 不匹配
    o.pop("domain_resolver", None)
    return o


def extract_outbounds_from_config(cfg):
    outs = []
    for o in cfg.get("outbounds", []) or []:
        if not isinstance(o, dict):
            continue
        if o.get("type") in CONTROL_TYPES:
            continue
        if not o.get("type") or not o.get("server"):
            continue
        outs.append(_sanitize_node(o))
    return outs


def detect_doh(cfg):
    for s in (cfg.get("dns") or {}).get("servers", []) or []:
        if not isinstance(s, dict):
            continue
        if s.get("type") in ("https", "h3") and s.get("server"):
            host = s["server"]
            port = int(s.get("server_port") or 443)
            path = s.get("path") or ""
            base = f"https://{host}" + (f":{port}" if port != 443 else "")
            return base + path
    return ""


def parse_json_sub(obj):
    if isinstance(obj, dict):
        if isinstance(obj.get("outbounds"), list):
            return extract_outbounds_from_config(obj), detect_doh(obj)
        if isinstance(obj.get("proxies"), list):
            return clash_list_to_outbounds(obj["proxies"]), ""
    if isinstance(obj, list) and obj and all(isinstance(x, dict) for x in obj):
        if "type" in obj[0] and "server" in obj[0]:
            if obj[0]["type"] in CONTROL_TYPES:
                return extract_outbounds_from_config({"outbounds": obj}), ""
            return clash_list_to_outbounds(obj), ""
    raise ValueError("JSON 订阅格式无法识别")


# ----------------------------------------------------------------------------
# top-level parse
# ----------------------------------------------------------------------------

def parse_subscription(raw):
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        raise ValueError("订阅响应为空")
    if text[0] in "{[":
        try:
            obj = json.loads(text)
            nodes, doh = parse_json_sub(obj)
            return nodes, doh
        except json.JSONDecodeError:
            pass
    if re.search(r"(?m)^\s*proxies\s*:", text):
        return parse_clash_yaml(text), ""
    dec = b64decode_any(text)
    if dec is not None:
        dtext = dec.decode("utf-8", errors="replace").strip()
        if re.search(r"(?m)^\s*proxies\s*:", dtext):
            return parse_clash_yaml(dtext), ""
        lines = [l.strip() for l in dtext.splitlines() if l.strip()]
        if any("://" in l for l in lines):
            return parse_uri_list(lines), ""
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    if any("://" in l for l in lines):
        return parse_uri_list(lines), ""
    raise ValueError(
        "无法识别订阅格式（不是 Clash YAML / sing-box JSON / 节点链接列表）；"
        f"响应开头: {text[:200]!r}"
    )


def filter_info_nodes(nodes):
    """跳过机场夹带的公告/网站节点（如 "网站: https://example.org"）。"""
    out = []
    for n in nodes:
        tag = str(n.get("tag") or "")
        if "://" in tag:
            print(f"[info] 跳过公告/网址节点: {tag}", file=sys.stderr)
            continue
        out.append(n)
    return out


def dedupe_tags(nodes):
    used = set()
    out = []
    for i, n in enumerate(nodes):
        base = str(n.get("tag") or f"node-{i + 1}").strip() or f"node-{i + 1}"
        tag = base
        k = 2
        while tag in used:
            tag = f"{base} #{k}"
            k += 1
        used.add(tag)
        n["tag"] = tag
        out.append(n)
    return out


# ----------------------------------------------------------------------------
# config builder
# ----------------------------------------------------------------------------

def build_config(nodes, settings, airport_doh, config_dir):
    port = int(str(settings.get("MIXED_PORT") or "7890"))
    api_port = int(str(settings.get("CLASH_API_PORT") or "9090"))
    secret = settings.get("CLASH_SECRET") or ""
    ut_url = settings.get("UT_URL") or DEFAULT_UT_URL

    tags = [n["tag"] for n in nodes]

    server_hosts = []
    for n in nodes:
        s = n.get("server")
        if s and not is_ip(s) and s not in server_hosts:
            server_hosts.append(s)

    dns_servers = []
    dns_rules = []
    if airport_doh:
        u = urllib.parse.urlparse(airport_doh)
        if not u.hostname:
            raise ValueError(f"AIRPORT_DOH 格式不对: {airport_doh!r}")
        srv = {
            "type": "https",
            "tag": "airport-dns",
            "server": u.hostname,
            "tls": {"enabled": True, "insecure": True},
        }
        if u.port and u.port != 443:
            srv["server_port"] = u.port
        if u.path:
            srv["path"] = u.path
        # DoH 服务器本身如果是域名（如 public-dns.example.com），需要用公共 DNS
        # bootstrap 解析它，否则会报 missing domain_resolver（sing-box 1.12+）
        if not is_ip(u.hostname):
            srv["domain_resolver"] = "direct-dns"
            dns_rules.append({"domain": [u.hostname], "server": "direct-dns"})
        dns_servers.append(srv)
        domains = []
        for h in server_hosts:
            domains.extend([h, "*." + h])
        if domains:
            dns_rules.append({"domain": domains, "server": "airport-dns"})
    elif any(not (h.endswith(".com") or h.endswith(".net") or h.endswith(".org") or h.endswith(".cn") or is_ip(h)) for h in server_hosts):
        print(
            "[warn] 节点里存在私有/非公网域名 (如 example.node)，但未配置 AIRPORT_DOH；"
            "若解析失败请设置 AIRPORT_DOH",
            file=sys.stderr,
        )

    dns_servers.append({"type": "udp", "tag": "direct-dns", "server": "223.5.5.5"})
    dns_servers.append({"type": "udp", "tag": "proxy-dns", "server": "8.8.8.8"})
    dns_rules.append({"rule_set": ["geosite-cn"], "server": "direct-dns"})

    rules_dir = os.path.join(config_dir, "rules")
    default_resolver = "airport-dns" if airport_doh else "direct-dns"

    cfg = {
        "log": {"level": "warn", "timestamp": True},
        "dns": {
            "servers": dns_servers,
            "rules": dns_rules,
            "final": "proxy-dns",
            "strategy": "ipv4_only",
        },
        "inbounds": [
            {
                "type": "mixed",
                "tag": "mixed-in",
                "listen": "127.0.0.1",
                "listen_port": port,
            }
        ],
        "outbounds": [
            {
                "type": "selector",
                "tag": "proxy",
                "outbounds": ["auto"] + tags,
                "default": "auto",
            },
            {
                "type": "urltest",
                "tag": "auto",
                "outbounds": tags,
                "url": ut_url,
                "interval": "5m",
            },
            {"type": "direct", "tag": "direct"},
        ]
        + nodes,
        "route": {
            "rules": [
                {"action": "sniff"},
                {"protocol": "dns", "action": "hijack-dns"},
                {"ip_is_private": True, "outbound": "direct"},
                {"rule_set": ["geosite-cn"], "outbound": "direct"},
                {"rule_set": ["geoip-cn"], "outbound": "direct"},
            ],
            "rule_set": [
                {
                    "type": "local",
                    "tag": "geosite-cn",
                    "format": "binary",
                    "path": os.path.join(rules_dir, "geosite-cn.srs"),
                },
                {
                    "type": "local",
                    "tag": "geoip-cn",
                    "format": "binary",
                    "path": os.path.join(rules_dir, "geoip-cn.srs"),
                },
            ],
            "final": "proxy",
            "auto_detect_interface": True,
            "default_domain_resolver": {"server": default_resolver},
        },
        "experimental": {
            "cache_file": {
                "enabled": True,
                "path": os.path.join(config_dir, "cache.db"),
            },
            "clash_api": {
                "external_controller": f"127.0.0.1:{api_port}",
                "default_mode": "rule",
            },
        },
    }
    if secret:
        cfg["experimental"]["clash_api"]["secret"] = secret
    return cfg


def summarize(nodes):
    counts = {}
    for n in nodes:
        counts[n.get("type", "?")] = counts.get(n.get("type", "?"), 0) + 1
    return ", ".join(f"{k}×{v}" for k, v in sorted(counts.items()))


def main():
    ap = argparse.ArgumentParser(
        description="把机场订阅转换成 sing-box 客户端配置（singbox-deploy）"
    )
    ap.add_argument(
        "--settings",
        default=os.path.expanduser("~/.config/sing-box/settings.env"),
        help="settings.env 路径",
    )
    ap.add_argument(
        "--out",
        default=os.path.expanduser("~/.config/sing-box/config.json"),
        help="输出 config.json 路径",
    )
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--sub-url", help="本次使用的订阅 URL（覆盖 settings 中的 SUB_URL）")
    g.add_argument("--source-file", help="从本地文件读取订阅内容（离线/调试用）")
    g.add_argument("--import-config", help="从已有 sing-box config 迁移节点与 DoH 设置")
    args = ap.parse_args()

    settings = load_settings(args.settings)
    airport_doh = settings.get("AIRPORT_DOH", "")
    doh_source = "settings" if airport_doh else ""

    if args.import_config:
        with open(args.import_config, "r", encoding="utf-8") as f:
            old_cfg = json.load(f)
        nodes = extract_outbounds_from_config(old_cfg)
        detected = detect_doh(old_cfg)
        if detected and not airport_doh:
            airport_doh = detected
            doh_source = "import"
            update_settings_file(args.settings, "AIRPORT_DOH", detected)
    else:
        if args.source_file:
            with open(args.source_file, "rb") as f:
                raw = f.read()
        else:
            url = args.sub_url or settings.get("SUB_URL", "")
            if not url:
                sys.exit("错误: 未提供订阅地址（--sub-url 或 settings.env 里的 SUB_URL）")
            ua = settings.get("SUB_UA") or "sing-box 1.14.2"
            try:
                raw, final_url = fetch(url, ua)
            except Exception as e:  # noqa: BLE001
                sys.exit(f"错误: 拉取订阅失败: {e}\n提示: 可先 proxy_on 再重试，或检查 SUB_URL/网络")
        nodes, detected = parse_subscription(raw)
        if detected:
            # 订阅（sing-box 格式）自带的 DoH 比 settings 里的旧值更新，优先使用
            if detected != settings.get("AIRPORT_DOH", ""):
                update_settings_file(args.settings, "AIRPORT_DOH", detected)
            airport_doh = detected
            doh_source = "subscription"

    if not nodes:
        sys.exit("错误: 订阅里没有解析出任何可用节点（查看上面的 [warn] 信息）")

    nodes = dedupe_tags(filter_info_nodes(nodes))
    config_dir = os.path.dirname(os.path.abspath(args.out))
    cfg = build_config(nodes, settings, airport_doh, config_dir)

    os.makedirs(config_dir, exist_ok=True)
    tmp = f"{args.out}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, args.out)

    print(f"已生成 {args.out}")
    print(f"  节点: {len(nodes)} 个 ({summarize(nodes)})")
    print(f"  DoH : {'已配置 (' + doh_source + ')' if airport_doh else '未配置（使用系统/公共 DNS 解析节点域名）'}")
    print(f"  监听: 127.0.0.1:{settings.get('MIXED_PORT') or '7890'}  / Clash API 127.0.0.1:{settings.get('CLASH_API_PORT') or '9090'}")


if __name__ == "__main__":
    main()
