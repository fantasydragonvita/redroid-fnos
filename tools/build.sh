#!/bin/bash
# 在 Linux / 飞牛本机（或 macOS）上打包。Windows 下直接用 python tools/build.py。
#
#   ./tools/build.sh                      普通包（首次启动在线拉镜像）
#   ./tools/build.sh --with-image x.tar.gz 离线包（镜像塞进 fpk）
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "${HERE}")"

PY="${PYTHON:-}"
if [ -z "${PY}" ]; then
    if command -v python3 >/dev/null 2>&1; then PY=python3
    elif command -v python >/dev/null 2>&1; then PY=python
    else echo "需要 python3" >&2; exit 1; fi
fi

cd "${ROOT}"
exec "${PY}" tools/build.py "$@"
