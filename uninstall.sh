#!/usr/bin/env bash
# uninstall.sh — 卸载 singbox-deploy
# 默认: 停止并移除 systemd 服务、CLI、转换器、shell 集成；保留二进制和 ~/.config/sing-box（配置/密钥）
# --purge: 连同二进制、配置、密钥、缓存一起删除
set -euo pipefail

PURGE=0
[[ "${1:-}" == "--purge" ]] && PURGE=1
[[ "${1:-}" == "-h" || "${1:-}" == "--help" ]] && { sed -n '2,5p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'; exit 0; }

CONF_DIR="$HOME/.config/sing-box"
SETTINGS="$CONF_DIR/settings.env"
BIN="$HOME/.local/bin/sing-box"
PROXY_CLI="$HOME/.local/bin/proxy"
LIB_DIR="$HOME/.local/lib/singbox-deploy"
UNIT_FILE="$HOME/.config/systemd/user/sing-box.service"

log() { printf '==> %s\n' "$*"; }

log "停止并禁用 systemd 用户服务"
if systemctl --user list-unit-files 2>/dev/null | grep -q '^sing-box.service'; then
    systemctl --user disable --now sing-box.service >/dev/null 2>&1 || true
fi
rm -f "$UNIT_FILE"
systemctl --user daemon-reload 2>/dev/null || true
pgrep -x sing-box >/dev/null 2>&1 && { pkill -x sing-box || true; sleep 1; }
log "服务已移除"

log "移除 CLI / 转换器 / shell 集成"
rm -f "$PROXY_CLI"
rm -rf "$LIB_DIR"
rm -f "$CONF_DIR/proxy_functions.sh"

if [[ -f "$HOME/.bashrc" ]]; then
    python3 - "$HOME/.bashrc" <<'PY'
import sys
path = sys.argv[1]
NEW = ("# >>> singbox-deploy >>>", "# <<< singbox-deploy <<<")
with open(path, encoding="utf-8") as f:
    lines = f.readlines()
out, skipping = [], False
for line in lines:
    s = line.strip()
    if skipping:
        if s == NEW[1]:
            skipping = False
        continue
    if s == NEW[0]:
        skipping = True
        continue
    out.append(line)
with open(path, "w", encoding="utf-8") as f:
    f.writelines(out)
PY
    log "已从 ~/.bashrc 移除 singbox-deploy 块"
fi

if [[ $PURGE -eq 1 ]]; then
    log "删除二进制与配置 (--purge)"
    rm -f "$BIN"
    rm -rf "$CONF_DIR"
    rm -f "${XDG_STATE_HOME:-$HOME/.local/state}/sing-box/singbox.log" 2>/dev/null || true
    log "已彻底卸载"
else
    log "已卸载服务与脚本；保留 $CONF_DIR（含 settings.env/口令）和 $BIN。如需彻底删除: ./uninstall.sh --purge"
fi
