#!/usr/bin/env bash
# install.sh — singbox-deploy 一键部署（x86_64 / arm64 Linux + systemd --user）
#
# 用法:
#   ./install.sh --sub-url <订阅地址> [--doh-url <机场DoH>]
#   ./install.sh --import-config ~/.config/sing-box/config.json   # 从已有 sing-box 配置迁移
#
# 可选参数:
#   --doh-url URL        机场专用 DoH（如 https://47.103.23.157:843/dns-query/xxxx），
#                        用于解析只有机场 DNS 才能解析的节点域名（如 example.node）
#   --version VER        sing-box 版本（默认 1.14.2）
#   --bin PATH           使用本地已有的 sing-box 二进制，不下载
#   --mirror URL         GitHub 加速前缀（如 https://gh-proxy.com/），默认自动回退
#   --force              强制重新下载二进制
#   -h, --help           显示帮助
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VERSION="1.14.2"
SUB_URL=""
DOH_URL=""
IMPORT_CONFIG=""
BIN_SRC=""
MIRROR=""
FORCE=0

log()  { printf '==> %s\n' "$*"; }
warn() { printf '[warn] %s\n' "$*" >&2; }
die()  { printf '[error] %s\n' "$*" >&2; exit 1; }

usage() { sed -n '2,20p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; }

while [[ $# -gt 0 ]]; do
    case "$1" in
        --sub-url)       SUB_URL="${2:?}"; shift 2 ;;
        --doh-url)       DOH_URL="${2:?}"; shift 2 ;;
        --import-config) IMPORT_CONFIG="${2:?}"; shift 2 ;;
        --version)       VERSION="${2:?}"; shift 2 ;;
        --bin)           BIN_SRC="${2:?}"; shift 2 ;;
        --mirror)        MIRROR="${2:?}"; shift 2 ;;
        --force)         FORCE=1; shift ;;
        -h|--help)       usage; exit 0 ;;
        *) die "未知参数: $1（--help 查看用法）" ;;
    esac
done

# ----------------------------------------------------------------------------
# 路径
# ----------------------------------------------------------------------------
CONF_DIR="$HOME/.config/sing-box"
RULES_DIR="$CONF_DIR/rules"
SETTINGS="$CONF_DIR/settings.env"
CONF="$CONF_DIR/config.json"
BIN="$HOME/.local/bin/sing-box"
PROXY_CLI="$HOME/.local/bin/proxy"
LIB_DIR="$HOME/.local/lib/singbox-deploy"
UNIT_DIR="$HOME/.config/systemd/user"
UNIT="sing-box"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

# ----------------------------------------------------------------------------
# 辅助
# ----------------------------------------------------------------------------
need_cmd() { command -v "$1" >/dev/null 2>&1 || die "缺少依赖命令: $1"; }

get_setting() {
    local key="$1" default="${2:-}" v=""
    if [[ -f "$SETTINGS" ]]; then
        v="$(grep -E "^${key}=" "$SETTINGS" 2>/dev/null | tail -n 1 | cut -d= -f2- || true)"
        v="${v%$'\r'}"
        if [[ ${#v} -ge 2 && ( ( "${v:0:1}" == '"' && "${v: -1}" == '"' ) || ( "${v:0:1}" == "'" && "${v: -1}" == "'" ) ) ]]; then
            v="${v:1:${#v}-2}"
        fi
    fi
    if [[ -n "$v" ]]; then printf '%s' "$v"; else printf '%s' "$default"; fi
}

set_setting_file() { # KEY VALUE
    python3 - "$SETTINGS" "$1" "$2" <<'PY'
import os, sys
path, key, val = sys.argv[1], sys.argv[2], sys.argv[3]
lines, replaced = [], False
if os.path.exists(path):
    with open(path, encoding="utf-8") as f:
        for line in f:
            if line.strip().startswith(key + "="):
                lines.append(f"{key}={val}\n")
                replaced = True
            else:
                lines.append(line)
if not replaced:
    lines.append(f"{key}={val}\n")
tmp = path + ".tmp." + str(os.getpid())
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as f:
    f.writelines(lines)
os.replace(tmp, path)
PY
}

download() { # url dest
    curl -fL --retry 2 --retry-delay 1 --connect-timeout 10 --max-time 180 \
        --speed-limit 1024 --speed-time 12 -o "$2" "$1" 2>/dev/null
}

download_with_fallback() { # dest url [url...]
    local dest="$1"; shift
    local u tmp="${dest}.tmp.$$"
    for u in "$@"; do
        if download "$u" "$tmp"; then
            mv -f "$tmp" "$dest"
            return 0
        fi
        rm -f "$tmp"
    done
    return 1
}

# ----------------------------------------------------------------------------
# 0. 环境检查
# ----------------------------------------------------------------------------
log "检查环境"
need_cmd curl
need_cmd python3
need_cmd jq
need_cmd systemctl
need_cmd tar
systemctl --user show-environment >/dev/null 2>&1 || \
    die "systemd --user 不可用（本脚本依赖 systemd 用户服务）"
if ! python3 -c 'import yaml' >/dev/null 2>&1; then
    warn "未安装 PyYAML：若订阅是 Clash YAML 格式会解析失败。可执行: pip install --user pyyaml"
fi
if [[ -n "$IMPORT_CONFIG" && ! -f "$IMPORT_CONFIG" ]]; then
    die "--import-config 指定的文件不存在: $IMPORT_CONFIG"
fi

# ----------------------------------------------------------------------------
# 1. 安装 sing-box 二进制
# ----------------------------------------------------------------------------
install_binary() {
    mkdir -p "$(dirname "$BIN")"
    if [[ -n "$BIN_SRC" ]]; then
        [[ -f "$BIN_SRC" ]] || die "--bin 指定的文件不存在: $BIN_SRC"
        if [[ "$(readlink -f "$BIN_SRC")" == "$(readlink -f "$BIN" 2>/dev/null || printf '%s' "$BIN")" ]]; then
            chmod 755 "$BIN" 2>/dev/null || true
            log "sing-box 已位于 $BIN"
        else
            install -m 755 "$BIN_SRC" "$BIN"
            log "已安装 sing-box（来自 $BIN_SRC）"
        fi
        return 0
    fi
    if [[ -x "$BIN" && $FORCE -eq 0 ]]; then
        local cur
        cur="$("$BIN" version 2>/dev/null | head -n 1 || true)"
        if [[ -n "$cur" ]]; then
            log "已有 sing-box: $cur（跳过下载，--force 可重装）"
            return 0
        fi
    fi

    local arch filename url ok=0
    case "$(uname -m)" in
        x86_64)        arch=amd64 ;;
        aarch64|arm64) arch=arm64 ;;
        *) die "不支持的 CPU 架构: $(uname -m)" ;;
    esac
    filename="sing-box-${VERSION}-linux-${arch}.tar.gz"
    url="https://github.com/SagerNet/sing-box/releases/download/v${VERSION}/${filename}"
    log "下载 sing-box v${VERSION} (${arch})"
    if [[ -n "$MIRROR" ]]; then
        if download "${MIRROR%/}/${url}" "$TMP_DIR/$filename"; then ok=1; fi
    else
        if download "$url" "$TMP_DIR/$filename"; then
            ok=1
        else
            warn "直连 GitHub 下载失败，尝试镜像..."
            for m in https://gh-proxy.com/ https://ghproxy.net/ https://gh-proxy.org/; do
                if download "${m}${url}" "$TMP_DIR/$filename"; then ok=1; break; fi
            done
        fi
    fi
    [[ $ok -eq 1 ]] || die "sing-box 下载失败。可手动下载后运行: ./install.sh --bin /path/to/sing-box"
    tar -xzf "$TMP_DIR/$filename" -C "$TMP_DIR"
    local src_bin
    src_bin="$(find "$TMP_DIR" -type f -name sing-box -perm -u+x | head -n 1 || true)"
    [[ -n "$src_bin" ]] || die "压缩包中未找到 sing-box 可执行文件"
    install -m 755 "$src_bin" "$BIN"
    log "已安装 $("$BIN" version 2>/dev/null | head -n 1 || echo sing-box)"
}

# ----------------------------------------------------------------------------
# 2. 下载规则集
# ----------------------------------------------------------------------------
fetch_rules() {
    mkdir -p "$RULES_DIR"
    if [[ ! -s "$RULES_DIR/geosite-cn.srs" ]]; then
        log "下载 geosite-cn.srs"
        download_with_fallback "$RULES_DIR/geosite-cn.srs" \
            "https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set/geosite-cn.srs" \
            "https://gh-proxy.com/https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set/geosite-cn.srs" \
            "https://ghproxy.net/https://raw.githubusercontent.com/SagerNet/sing-geosite/rule-set/geosite-cn.srs" \
            || warn "geosite-cn.srs 下载失败，可手动放到 $RULES_DIR/"
    fi
    if [[ ! -s "$RULES_DIR/geoip-cn.srs" ]]; then
        log "下载 geoip-cn.srs"
        download_with_fallback "$RULES_DIR/geoip-cn.srs" \
            "https://raw.githubusercontent.com/SagerNet/sing-geoip/rule-set/geoip-cn.srs" \
            "https://gh-proxy.com/https://raw.githubusercontent.com/SagerNet/sing-geoip/rule-set/geoip-cn.srs" \
            "https://ghproxy.net/https://raw.githubusercontent.com/SagerNet/sing-geoip/rule-set/geoip-cn.srs" \
            || warn "geoip-cn.srs 下载失败，可手动放到 $RULES_DIR/"
    fi
}

# ----------------------------------------------------------------------------
# 3. 安装脚本文件
# ----------------------------------------------------------------------------
install_files() {
    mkdir -p "$(dirname "$PROXY_CLI")" "$LIB_DIR" "$CONF_DIR"
    chmod 700 "$CONF_DIR" 2>/dev/null || true
    if [[ -f "$PROXY_CLI" && ! -L "$PROXY_CLI" ]]; then
        cp -a "$PROXY_CLI" "$PROXY_CLI.bak.$(date +%Y%m%d%H%M%S)"
    fi
    install -m 755 "$REPO_DIR/scripts/proxy" "$PROXY_CLI"
    install -m 644 "$REPO_DIR/scripts/sub2singbox.py" "$LIB_DIR/sub2singbox.py"
    install -m 644 "$REPO_DIR/shell/proxy_functions.sh" "$CONF_DIR/proxy_functions.sh"
    log "已安装 proxy CLI 与订阅转换器"
}

# ----------------------------------------------------------------------------
# 4. settings.env
# ----------------------------------------------------------------------------
ensure_settings() {
    if [[ ! -f "$SETTINGS" ]]; then
        local secret
        secret="$(python3 -c 'import secrets; print(secrets.token_urlsafe(18))')"
        cat > "$SETTINGS" <<EOF
# singbox-deploy settings —— chmod 600，含密钥，不要提交到 git / 共享目录
SUB_URL=${SUB_URL}
SUB_UA=sing-box 1.14.2
AIRPORT_DOH=${DOH_URL}
CLASH_SECRET=${secret}
MIXED_PORT=7890
CLASH_API_PORT=9090
UT_URL=https://cp.cloudflare.com/generate_204
EOF
        chmod 600 "$SETTINGS"
        log "已生成 $SETTINGS（含随机 Clash API secret）"
    else
        chmod 600 "$SETTINGS" 2>/dev/null || true
        [[ -n "$SUB_URL" ]] && set_setting_file SUB_URL "$SUB_URL"
        [[ -n "$DOH_URL" ]] && set_setting_file AIRPORT_DOH "$DOH_URL"
        log "复用已有 $SETTINGS"
    fi
}

# ----------------------------------------------------------------------------
# 5. 生成 config.json
# ----------------------------------------------------------------------------
generate_config() {
    local -a args=(--settings "$SETTINGS" --out "$CONF")
    if [[ -n "$IMPORT_CONFIG" && -f "$CONF" ]]; then
        local imp_real conf_real
        imp_real="$(readlink -f "$IMPORT_CONFIG")"
        conf_real="$(readlink -f "$CONF")"
        if [[ "$imp_real" == "$conf_real" ]]; then
            local bak="${CONF}.pre-import.$(date +%Y%m%d%H%M%S)"
            cp -a "$CONF" "$bak"
            log "已备份原配置: $bak"
        fi
    fi
    if [[ -n "$IMPORT_CONFIG" ]]; then
        args+=(--import-config "$IMPORT_CONFIG")
    elif [[ -n "$SUB_URL" ]]; then
        args+=(--sub-url "$SUB_URL")
    else
        local su
        su="$(get_setting SUB_URL)"
        if [[ -z "$su" ]]; then
            die "没有订阅源：请传 --sub-url URL，或用 --import-config FILE 迁移已有配置"
        fi
        args+=(--sub-url "$su")
    fi
    python3 "$LIB_DIR/sub2singbox.py" "${args[@]}"
    log "校验生成的配置"
    "$BIN" check -c "$CONF" || die "sing-box check 失败"
    chmod 600 "$CONF"
}

# ----------------------------------------------------------------------------
# 6. systemd --user 服务
# ----------------------------------------------------------------------------
install_service() {
    mkdir -p "$UNIT_DIR"
    install -m 644 "$REPO_DIR/templates/sing-box.service" "$UNIT_DIR/${UNIT}.service"
    systemctl --user daemon-reload
    systemctl --user enable "${UNIT}.service" >/dev/null 2>&1 || true

    if pgrep -x sing-box >/dev/null 2>&1 && ! systemctl --user is-active --quiet "${UNIT}.service"; then
        log "停止旧的手动 sing-box 进程 (pid $(pgrep -x sing-box | tr '\n' ' '))，交给 systemd 托管"
        pkill -x sing-box || true
        sleep 1
        if pgrep -x sing-box >/dev/null 2>&1; then
            sleep 2
            pkill -9 -x sing-box || true
        fi
    fi

    systemctl --user restart "${UNIT}.service"
    sleep 2
    if ! systemctl --user is-active --quiet "${UNIT}.service"; then
        journalctl --user -u "$UNIT" -n 30 --no-pager 2>/dev/null || true
        die "sing-box 服务启动失败"
    fi
    log "systemd 用户服务 ${UNIT}.service 已启动 (pid $(pgrep -x sing-box | head -n 1 || echo '?'))"

    if ! loginctl show-user "$USER" 2>/dev/null | grep -q "Linger=yes"; then
        if loginctl enable-linger "$USER" >/dev/null 2>&1; then
            log "已开启 linger（未登录也会运行）"
        else
            warn "无法自动开启 linger；如希望退出登录后仍运行，请执行: sudo loginctl enable-linger $USER"
        fi
    fi
}

# ----------------------------------------------------------------------------
# 7. shell 集成（~/.bashrc）
# ----------------------------------------------------------------------------
inject_shell() {
    local rc="$HOME/.bashrc"
    touch "$rc"
    cp -a "$rc" "$rc.bak.singbox-deploy.$(date +%Y%m%d%H%M%S)"
    python3 - "$rc" <<'PY'
import sys
path = sys.argv[1]
OLD = ("# >>> sing-box proxy >>>", "# <<< sing-box proxy <<<")
NEW = ("# >>> singbox-deploy >>>", "# <<< singbox-deploy <<<")
with open(path, encoding="utf-8") as f:
    lines = f.readlines()
out, skipping = [], None
removed_old = False
for line in lines:
    s = line.strip()
    if skipping is None:
        if s == OLD[0]:
            skipping = OLD; removed_old = True
            continue
        if s == NEW[0]:
            skipping = NEW
            continue
        out.append(line)
    else:
        if s == skipping[1]:
            skipping = None
        continue
block = [
    "# >>> singbox-deploy >>>\n",
    '[ -f "$HOME/.config/sing-box/proxy_functions.sh" ] && . "$HOME/.config/sing-box/proxy_functions.sh"\n',
    "# <<< singbox-deploy <<<\n",
]
if out and not out[-1].endswith("\n"):
    out[-1] += "\n"
if out and out[-1].strip():
    out.append("\n")
out.extend(block)
with open(path, "w", encoding="utf-8") as f:
    f.writelines(out)
if removed_old:
    print("已移除旧的 sing-box proxy 块")
PY
    log "已写入 shell 集成到 $rc（重新 source 或新开终端生效）"
}

# ----------------------------------------------------------------------------
# main
# ----------------------------------------------------------------------------
log "singbox-deploy 安装开始 (目录 $REPO_DIR)"
install_binary
fetch_rules
install_files
ensure_settings
generate_config
install_service
inject_shell

echo
log "安装完成。"
"$PROXY_CLI" status || true
echo
echo "下一步: source ~/.bashrc   然后 proxy_on / proxy status / proxy nodes"
