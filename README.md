# singbox-deploy

把一台 Linux 机器变成「有代理」的终端机：一条命令装好 [sing-box](https://sing-box.sagernet.org/)，
用 systemd 用户服务托管，订阅驱动、可一键更新，并附带 `proxy` 管理命令和 `proxy_on` / `proxy_off` shell 开关。

- 支持从 **Clash/mihomo YAML 订阅**、**节点链接列表**（base64 或纯文本：`vmess://` `vless://` `trojan://` `ss://` `hysteria2://` `tuic://` `anytls://`）、
  **sing-box JSON 订阅** 生成配置
- 也支持把**已有的 sing-box `config.json`** 迁移进来（`--import-config`）
- 自动生成随机 Clash API secret；配置文件 600 权限；密钥/订阅 URL 不进 git
- 国内域名/IP 直连、私有网段直连、`urltest` 自动测速 + 可切换节点
- 日志走 journald（`log.level=warn`），不落无限增长的文件
- 所有用户态安装，不需要 sudo（systemd `--user`）

## 目录结构

```
singbox-deploy/
├── install.sh                  # 一键部署/升级（幂等）
├── uninstall.sh                # 卸载（--purge 彻底删除）
├── scripts/
│   ├── proxy                   # 管理 CLI（start/stop/status/nodes/use/update/doctor/env…）
│   └── sub2singbox.py          # 订阅 → sing-box config 转换器
├── shell/proxy_functions.sh    # proxy_on / proxy_off / pstat
├── templates/sing-box.service  # systemd --user 单元模板
└── tests/                      # 离线单元测试（合成 fixture）
```

## 环境要求

- Linux x86_64 / arm64，systemd（用户级 `systemctl --user` 可用）
- `python3`、`curl`、`jq`、`tar`
- 若订阅是 Clash YAML：`PyYAML`（`pip install --user pyyaml` 或 `sudo apt install python3-yaml`）
  - 没有 PyYAML 时只能解析节点链接列表 / sing-box JSON

## 快速部署

```bash
git clone <你的仓库地址> singbox-deploy
cd singbox-deploy
./install.sh --sub-url 'https://机场订阅地址' --doh-url 'https://DoH地址/路径'   # --doh-url 可选
```

装完后：

```bash
source ~/.bashrc        # 或新开终端
proxy_on                # 当前 shell 开启代理
proxy status            # 状态：服务/当前节点/延迟/环境变量
```

### 从已有 sing-box 配置迁移

```bash
./install.sh --import-config /path/to/old/config.json
```

会提取旧配置里的节点（跳过 selector/urltest/direct）和机场 DoH 地址，按本项目的结构重新生成配置，
并自动把检测到的 DoH 写回 `settings.env`（之后可随时用 `proxy update` 切到订阅驱动）。

### install.sh 参数

| 参数 | 说明 |
|---|---|
| `--sub-url URL` | 机场订阅地址（保存到 `settings.env`，600 权限） |
| `--doh-url URL` | 机场专用 DoH，用于解析只有机场 DNS 能解析的节点域名（如 `example.node`）；不传则尝试从订阅内容检测 |
| `--import-config FILE` | 从已有 sing-box `config.json` 迁移节点 |
| `--version VER` | sing-box 版本，默认 `1.14.2` |
| `--bin PATH` | 使用本机已有的 sing-box 二进制，不联网下载 |
| `--mirror URL` | GitHub 下载加速前缀（如 `https://gh-proxy.com/`）；默认直连失败后自动尝试几个镜像 |
| `--force` | 强制重新下载二进制 |

安装脚本是**幂等**的：重复运行会更新脚本、保留已有 `settings.env`（除非显式覆盖 `--sub-url`/`--doh-url`）、重写 systemd 单元并重启服务，
还会自动移除旧版手写在 `~/.bashrc` 里的 `# >>> sing-box proxy >>>` 块（先备份 `~/.bashrc.bak.*`）。

## 日常使用

```bash
proxy start | stop | restart     # 服务控制（systemd --user）
proxy status                     # 运行状态 / 当前节点 / 延迟 / 环境变量
proxy nodes                      # 列出全部节点（带编号）
proxy use 3                      # 按编号切换
proxy use 香港                    # 按关键词切换
proxy use auto                   # 切回自动测速
proxy update                     # 重新拉取订阅、校验、原子替换配置并重启
proxy update 'https://新订阅'     # 同时更新 settings.env 里的 SUB_URL
proxy doctor                     # 自检（二进制/配置/规则/服务/端口/API/连通性/权限）
proxy logs 100                   # 查看 journal 日志
proxy env                        # 输出 export 语句（供 eval）
proxy port                       # 输出本地代理端口
```

Shell 开关（由 `~/.bashrc` 加载）：

```bash
proxy_on     # export http_proxy/https_proxy/all_proxy → 127.0.0.1:7890，并设置内网/校内 no_proxy
proxy_off    # 清除代理环境变量
pstat        # 等价于 proxy status
```

> 环境变量只影响当前 shell 及其子进程。systemd 服务、daemon、已启动的 IDE/Jupyter 等不会自动生效。

## 配置与密钥

所有本地状态都在 `~/.config/sing-box/`（目录 700）：

| 文件 | 权限 | 说明 |
|---|---|---|
| `settings.env` | 600 | `SUB_URL` `SUB_UA` `AIRPORT_DOH` `CLASH_SECRET` `MIXED_PORT` `CLASH_API_PORT` `UT_URL` |
| `config.json` | 600 | 生成的 sing-box 配置（含节点口令）；`proxy update` 会先备份为 `config.json.bak` |
| `rules/*.srs` | 644 | `geosite-cn` / `geoip-cn` 规则集（缺失时安装脚本自动下载） |
| `proxy_functions.sh` | 644 | `proxy_on` / `proxy_off` |
| `cache.db` | — | sing-box 缓存（节点选择/测速结果） |

**仓库里不包含任何订阅地址、节点口令或 Clash API 密钥**；`settings.env`、生成的 `config.json` 都在本机且 600。
请不要把 `~/.config/sing-box/` 提交/同步到仓库或共享目录。

## 订阅更新机制

`proxy update` 的流程：

1. 用 `SUB_UA`（默认 `sing-box 1.14.2`，很多机场按 UA 返回不同格式；sing-box 格式还能自动带出机场 DoH）拉取 `SUB_URL`
2. `sub2singbox.py` 自动识别格式并转换
3. 写入临时文件（600）→ `sing-box check` 校验
4. 备份旧配置 → 原子替换 `config.json`
5. `systemctl --user restart sing-box` → 打印状态

如果订阅地址本身需要翻墙才能拉取，先 `proxy_on` 再执行 `proxy update`（Python `urllib` 会使用标准 `http_proxy` 环境变量）。

### 订阅格式 / 协议支持

- **Clash YAML**：`vmess` `vless` `trojan` `ss` `hysteria2` `tuic` `anytls`
  （`network`: tcp/ws/grpc/h2/http；`reality-opts`、`ws-opts`、`grpc-opts`、`skip-cert-verify`、`client-fingerprint`、`alpn`）
- **节点链接**：`vmess://` `vless://` `trojan://` `ss://`（含 SIP002 / 旧格式 / 常见 plugin）`hysteria2://`/`hy2://` `tuic://` `anytls://`
- **sing-box JSON**：直接复用其 outbounds（跳过 selector/urltest/direct）
- 遇到暂不支持的节点类型会打印 `[warn]` 并跳过，不会让整体失败

## systemd 与日志

- 单元：`~/.config/systemd/user/sing-box.service`
  - `ExecStart=%h/.local/bin/sing-box run -c %h/.config/sing-box/config.json`
  - `Restart=on-failure`，`RestartSec=3`，`LimitNOFILE=65535`
- 日志：`journalctl --user -u sing-box -f`（`log.level=warn`，不会像 nohup 文件一样无限增长）
- 未登录也想保活：需要 `loginctl enable-linger $USER`（可能需要 sudo；install.sh 会尝试并提示）

## 卸载

```bash
./uninstall.sh           # 停服务、移除 unit/CLI/转换器/bashrc 集成，保留二进制和 ~/.config/sing-box
./uninstall.sh --purge   # 连同二进制、配置、密钥、缓存一起删除
```

## 测试

```bash
bash tests/run_tests.sh
```

使用 `tests/fixtures/` 里的合成数据（假节点、假 UUID）离线测试转换器：Clash YAML、纯文本/base64 节点链接、
旧 sing-box 配置导入、字段细节（reality/ws/obfs/去重等）。

## 常见问题

- **`proxy update` 报「找不到匹配节点/配置校验失败」**：旧配置会保留（`config.json` 不变），可看 `config.json.bak` 和命令输出；先跑 `proxy doctor`。
- **节点域名解析不了**（如 `example.node`）：设置 `AIRPORT_DOH`（`--doh-url` 或 `proxy update` 前写入 `settings.env`）。
  机场私有域名只能由机场的 DoH 解析。
- **GitHub 下载失败**：用 `--mirror https://gh-proxy.com/`，或从其它机器拷 sing-box 二进制后 `--bin /path/to/sing-box`。
- **`proxy status` 延迟测试超时但日志显示有流量**：`UT_URL` 可能被当前节点屏蔽，可在 `settings.env` 改 `UT_URL`（默认 `https://cp.cloudflare.com/generate_204`）。
