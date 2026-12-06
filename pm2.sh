#!/usr/bin/env bash
# CreatorHub 的 PM2 管理入口：把 ./start.sh 交给 PM2 托管。
set -euo pipefail
cd "$(dirname "$0")"

APP_NAME="creatorhub"
ECOSYSTEM="ecosystem.config.cjs"

die() {
    echo "[CreatorHub] $*" >&2
    exit 1
}

need_pm2() {
    command -v pm2 >/dev/null 2>&1 || die "未检测到 pm2，请先执行：npm install -g pm2"
}

# 从 config.yaml 读取监听端口（与 creatorhub.py 的解析规则保持一致）
server_port() {
    local port=""
    if [ -f config.yaml ]; then
        port="$(awk '
            /^[^[:space:]#]/ { in_server = ($0 ~ /^server:[[:space:]]*/) ; next }
            in_server && /^[[:space:]]+port[[:space:]]*:/ {
                sub(/^[^:]*:[[:space:]]*/, "", $0); gsub(/["'\''#]/, "", $0); print $0; exit
            }
        ' config.yaml)"
    fi
    echo "${port:-8000}"
}

health_check() {
    local timeout="${1:-3}" port url attempt
    port="$(server_port)"
    url="http://127.0.0.1:${port}/health"
    command -v curl >/dev/null 2>&1 || {
        echo "未检测到 curl，跳过健康检查（${url}）"
        return 0
    }
    attempt=1
    while [ "$attempt" -le "$timeout" ]; do
        if curl -fsS --max-time 2 "$url" >/dev/null 2>&1; then
            echo "健康检查通过：${url}"
            return 0
        fi
        sleep 1
        attempt=$((attempt + 1))
    done
    echo "健康检查未通过（${url}），请查看日志：pm2 logs ${APP_NAME}"
    return 1
}

case "${1:-status}" in
    start)
        need_pm2
        pm2 start "$ECOSYSTEM" --only "$APP_NAME"
        pm2 save
        health_check 60 || echo "[CreatorHub] 若为首次启动且正在安装依赖，可用 ./pm2.sh status 复查"
        ;;
    stop)
        need_pm2
        pm2 stop "$APP_NAME"
        ;;
    restart)
        need_pm2
        pm2 restart "$APP_NAME" --update-env
        health_check 60 || true
        ;;
    status)
        need_pm2
        pm2 status "$APP_NAME"
        health_check 3 || true
        ;;
    logs)
        need_pm2
        pm2 logs "$APP_NAME" --lines 100
        ;;
    save)
        need_pm2
        pm2 save
        ;;
    startup)
        need_pm2
        echo "[CreatorHub] 按提示完成开机自启设置，之后执行 ./pm2.sh save 固化进程列表"
        pm2 startup
        ;;
    delete)
        need_pm2
        pm2 delete "$APP_NAME"
        pm2 save
        ;;
    *)
        echo "用法：./pm2.sh {start|stop|restart|status|logs|save|startup|delete}"
        exit 1
        ;;
esac
