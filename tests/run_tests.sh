#!/usr/bin/env bash
# tests/run_tests.sh — sub2singbox.py 单元测试（无需网络，使用合成 fixture）
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CONV="$REPO_DIR/scripts/sub2singbox.py"
FIX="$REPO_DIR/tests/fixtures"
TMP="$REPO_DIR/tests/tmp"
rm -rf "$TMP"
mkdir -p "$TMP/rules"
touch "$TMP/rules/geosite-cn.srs" "$TMP/rules/geoip-cn.srs"

cat > "$TMP/settings.env" <<'EOF'
SUB_URL=
SUB_UA=clash.meta
AIRPORT_DOH=https://192.0.2.10:843/dns-query/testtoken
CLASH_SECRET=test-secret-123
MIXED_PORT=17890
CLASH_API_PORT=19090
UT_URL=https://cp.cloudflare.com/generate_204
EOF
chmod 600 "$TMP/settings.env"

# base64 版本的 URI 列表
base64 -w0 "$FIX/uris_sample.txt" > "$TMP/uris_sample.b64"

check_config() { # name out expected_nodes expected_types...
    local name="$1" out="$2" expected_n="$3"
    shift 3
    python3 - "$name" "$out" "$expected_n" "$@" <<'PY'
import json, os, sys
name, path, expected_n = sys.argv[1], sys.argv[2], int(sys.argv[3])
expected_types = sorted(sys.argv[4:])
assert os.stat(path).st_mode & 0o777 == 0o600, f"{name}: 权限不是 600"
cfg = json.load(open(path, encoding="utf-8"))
outs = cfg["outbounds"]
sel = [o for o in outs if o["type"] == "selector"][0]
ut = [o for o in outs if o["type"] == "urltest"][0]
nodes = [o for o in outs if o["type"] not in ("selector", "urltest", "direct")]
assert len(nodes) == expected_n, f"{name}: 节点数 {len(nodes)} != {expected_n}"
got_types = sorted(o["type"] for o in nodes)
assert got_types == expected_types, f"{name}: 类型 {got_types} != {expected_types}"
tags = [o["tag"] for o in nodes]
assert len(tags) == len(set(tags)), f"{name}: tag 未去重"
assert sel["outbounds"] == ["auto"] + tags, f"{name}: selector 成员不对"
assert ut["outbounds"] == tags, f"{name}: urltest 成员不对"
assert sel["default"] == "auto"
assert cfg["inbounds"][0]["listen_port"] == 17890
api = cfg["experimental"]["clash_api"]
assert api["external_controller"] == "127.0.0.1:19090"
assert api["secret"] == "test-secret-123"
assert cfg["log"]["level"] == "warn"
# DNS / DoH
dns = cfg["dns"]
airport = [s for s in dns["servers"] if s["tag"] == "airport-dns"][0]
if name in ("clash", "uris-plain", "uris-b64", "import"):
    assert airport["server"] == "192.0.2.10" and airport["server_port"] == 843
    assert airport["path"] == "/dns-query/testtoken"
airport_rule = [r for r in dns["rules"] if r.get("server") == "airport-dns" and r.get("domain")]
assert airport_rule, "缺少指向 airport-dns 的节点域名解析规则"
assert "*.example.node" in airport_rule[0]["domain"]
if not airport["server"].replace(".", "").isdigit():
    assert airport.get("domain_resolver") == "direct-dns"
# route
route = cfg["route"]
assert route["final"] == "proxy"
assert route["default_domain_resolver"] == {"server": "airport-dns"}
rs = {r["tag"]: r["path"] for r in route["rule_set"]}
assert rs["geosite-cn"].endswith("/rules/geosite-cn.srs")
assert rs["geoip-cn"].endswith("/rules/geoip-cn.srs")
assert os.path.isabs(cfg["experimental"]["cache_file"]["path"])
print(f"  OK {name}: {len(nodes)} 节点, tags={tags}")
PY
}

echo "== 1. Clash YAML 订阅（含重名去重、reality/ws/ss/hy2/tuic）"
python3 "$CONV" --settings "$TMP/settings.env" --out "$TMP/clash.json" --source-file "$FIX/clash_sample.yaml"
check_config "clash" "$TMP/clash.json" 8 "shadowsocks" "shadowsocks" "trojan" "tuic" "hysteria2" "vless" "vmess" "vmess"

echo "== 2. 纯文本 URI 列表"
python3 "$CONV" --settings "$TMP/settings.env" --out "$TMP/uris.json" --source-file "$FIX/uris_sample.txt"
check_config "uris-plain" "$TMP/uris.json" 7 "anytls" "shadowsocks" "trojan" "tuic" "hysteria2" "vless" "vmess"

echo "== 3. base64 URI 列表"
python3 "$CONV" --settings "$TMP/settings.env" --out "$TMP/uris-b64.json" --source-file "$TMP/uris_sample.b64"
check_config "uris-b64" "$TMP/uris-b64.json" 7 "anytls" "shadowsocks" "trojan" "tuic" "hysteria2" "vless" "vmess"

echo "== 4. 旧 sing-box config 导入 (--import-config)"
cat > "$TMP/settings-import.env" <<'EOF'
CLASH_SECRET=test-secret-123
MIXED_PORT=17890
CLASH_API_PORT=19090
EOF
chmod 600 "$TMP/settings-import.env"
python3 "$CONV" --settings "$TMP/settings-import.env" --out "$TMP/import.json" --import-config "$FIX/singbox_legacy.json"
check_config "import" "$TMP/import.json" 1 "vmess"
grep -q '^AIRPORT_DOH=https://192.0.2.10:843/dns-query/testtoken$' "$TMP/settings-import.env" || {
    echo "FAIL: 未把检测到的 DoH 写回 settings.env"; exit 1;
}

echo "== 5. 字段细节抽查"
python3 - "$TMP/clash.json" "$TMP/uris.json" <<'PY'
import json, sys
clash = json.load(open(sys.argv[1]))
by_tag = {o["tag"]: o for o in clash["outbounds"]}
ws = by_tag["东京 WS"]
assert ws["transport"]["type"] == "ws"
assert ws["transport"]["path"] == "?ed=2048"
assert ws["transport"]["headers"]["Host"] == "upos-sz-mirrorali.bilivideo.com"
real = by_tag["美国 Reality"]
assert real["flow"] == "xtls-rprx-vision"
assert real["tls"]["reality"]["public_key"].startswith("abcdefgh")
assert real["tls"]["reality"]["short_id"] == "a1b2"
assert real["tls"]["utls"]["fingerprint"] == "chrome"
tro = by_tag["英国 Trojan"]
assert tro["tls"]["server_name"] == "www.example.com"
assert tro["transport"]["path"] == "/trojan"
hy2 = by_tag["韩国 Hysteria2"]
assert hy2["obfs"] == {"type": "salamander", "password": "obfspw"}
tuic = by_tag["新加坡 TUIC"]
assert tuic["congestion_control"] == "bbr"
assert by_tag["香港 1x #2"]["type"] == "shadowsocks"

uris = json.load(open(sys.argv[2]))
u = {o["tag"]: o for o in uris["outbounds"]}
assert u["英国 Trojan"]["password"] == "p@ssw0rd"
assert u["英国 Trojan"]["transport"]["type"] == "ws"
assert u["美国 Reality"]["tls"]["reality"]["short_id"] == "a1b2"
assert u["韩国 Hysteria2"]["tls"]["insecure"] is True
assert u["新加坡 TUIC"]["tls"]["alpn"] == ["h3"]
print("  OK 字段细节")
PY

echo "== 6. sing-box JSON 订阅（机场怪癖：空 transport / 节点级 domain_resolver / 网址节点 / 重名 / 域名 DoH）"
cat > "$TMP/settings-sub.env" <<'EOF'
CLASH_SECRET=test-secret-123
MIXED_PORT=17890
CLASH_API_PORT=19090
UT_URL=https://cp.cloudflare.com/generate_204
EOF
chmod 600 "$TMP/settings-sub.env"
python3 "$CONV" --settings "$TMP/settings-sub.env" --out "$TMP/sub.json" --source-file "$FIX/singbox_sub_sample.json"
check_config "singbox-sub" "$TMP/sub.json" 4 "vless" "vless" "vmess" "vmess"
python3 - "$TMP/sub.json" "$TMP/settings-sub.env" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1]))
outs = cfg["outbounds"]
tags = [o["tag"] for o in outs if o["type"] not in ("selector", "urltest", "direct")]
assert "网站: https://example.org" not in tags, "网址节点未被过滤"
assert "美国 1x #2" in tags, f"重名未去重: {tags}"
nodes = [o for o in outs if o["type"] not in ("selector", "urltest", "direct")]
for n in nodes:
    if n["tag"] == "香港 1x":
        assert "transport" not in n, "空 transport 未清理"
    assert "domain_resolver" not in n, f"{n['tag']}: 节点级 domain_resolver 未清理"
    assert isinstance(n.get("transport", {}), dict)
dns = cfg["dns"]
airport = [s for s in dns["servers"] if s["tag"] == "airport-dns"][0]
assert airport["server"] == "public-dns.example.uk" and airport["server_port"] == 8443
assert airport["path"] == "/dns-query/tok"
assert airport["domain_resolver"] == "direct-dns", "域名 DoH 缺少 bootstrap domain_resolver"
assert dns["rules"][0] == {"domain": ["public-dns.example.uk"], "server": "direct-dns"}
assert any(r.get("domain") and "example.node" in r["domain"] for r in dns["rules"])
assert cfg["route"]["default_domain_resolver"] == {"server": "airport-dns"}
settings = open(sys.argv[2]).read()
assert "AIRPORT_DOH=https://public-dns.example.uk:8443/dns-query/tok" in settings, "未从订阅写回 AIRPORT_DOH"
print("  OK sing-box 订阅怪癖与 DoH bootstrap")
PY

echo
echo "全部测试通过 ✓"
