#!/usr/bin/env sh
set -eu
cd "$(dirname "$0")"

# 有头发布：用用户桌面 DISPLAY=:0，发布时浏览器可见
export DISPLAY=:0
# mutter/Xwayland 鉴权（会话重启后文件名会变，取最新）
_auth=$(ls -t /run/user/1000/.mutter-Xwaylandauth.* 2>/dev/null | head -1 || true)
if [ -n "${_auth:-}" ]; then
    export XAUTHORITY="$_auth"
else
    unset XAUTHORITY || true
fi

if command -v python3 >/dev/null 2>&1; then
    exec python3 creatorhub.py "$@"
fi

if command -v python >/dev/null 2>&1; then
    exec python creatorhub.py "$@"
fi

if [ -x ".venv/bin/python" ]; then
    exec .venv/bin/python creatorhub.py "$@"
fi

echo "[CreatorHub] 需要先安装 Python 3.10+。" >&2
exit 1
