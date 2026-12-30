# singbox-deploy: 当前 shell 的代理开关（由 ~/.bashrc source）
# 由 install.sh 安装到 ~/.config/sing-box/proxy_functions.sh，勿手改

proxy_on() {
    local _env
    _env="$("$HOME/.local/bin/proxy" env 2>/dev/null)" || {
        echo "proxy_on: 无法获取代理环境变量（确认已运行 install.sh）" >&2
        return 1
    }
    eval "$_env"
    echo "proxy ON  (http://127.0.0.1:$("$HOME/.local/bin/proxy" port 2>/dev/null || echo 7890))"
}

proxy_off() {
    unset http_proxy https_proxy all_proxy HTTP_PROXY HTTPS_PROXY ALL_PROXY no_proxy NO_PROXY
    echo "proxy OFF"
}

alias pstat='proxy status'
