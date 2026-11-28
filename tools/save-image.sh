#!/bin/bash
# 在装了 docker 的机器上导出离线镜像（给 tools/build.py --with-image 用）。
#   ./tools/save-image.sh [镜像:tag] [输出路径]
set -euo pipefail

IMAGE="${1:-erstt/redroid:13.0.0_ndk_ChromeOS}"
HERE="$(cd "$(dirname "$0")" && pwd)"
OUT="${2:-$(dirname "${HERE}")/dist/redroid-image.tar.gz}"

mkdir -p "$(dirname "${OUT}")"

echo "==> pull ${IMAGE}"
docker pull "${IMAGE}"

echo "==> save -> ${OUT}（gzip -6，2GB 大约压到 1GB，耗时几分钟）"
docker save "${IMAGE}" | gzip -6 > "${OUT}"

ls -lh "${OUT}"
echo
echo "下一步：python tools/build.py --with-image ${OUT}"
