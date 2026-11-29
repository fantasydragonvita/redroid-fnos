#!/busybox sh
# 容器入口：把 ZFS 上的 ext4 镜像通过 loop 挂成 /data，再交给 Android init。
# Android init 直接面对 ZFS 时读不到 ART classpath，zygote 会循环重启。
set -eu

DATA_IMG="${DATA_IMG:-/hostdata/data.img}"
LOOP_FILE="${LOOP_FILE:-/hostdata/loopdev}"
BB=/busybox

log() {
    echo "[redroid-init] $*"
}

fail() {
    echo "[redroid-init] ERROR: $*" >&2
    exit 1
}

[ -f "${DATA_IMG}" ] || fail "data image not found: ${DATA_IMG}"

# Docker 默认不会为 privileged 容器创建设备节点，这里补 loop 节点
for i in 0 1 2 3 4 5 6 7; do
    if [ ! -e "/dev/loop${i}" ]; then
        ${BB} mknod "/dev/loop${i}" b 7 "${i}" 2>/dev/null || true
    fi
    [ -e "/dev/loop${i}" ] && ${BB} chmod 660 "/dev/loop${i}" 2>/dev/null || true
done
if [ ! -e /dev/loop-control ]; then
    ${BB} mknod /dev/loop-control c 10 237 2>/dev/null || true
fi

LOOP=""
for i in 0 1 2 3 4 5 6 7; do
    [ -e "/dev/loop${i}" ] || continue
    if ${BB} losetup "/dev/loop${i}" "${DATA_IMG}" 2>/dev/null; then
        LOOP="/dev/loop${i}"
        break
    fi
done
[ -n "${LOOP}" ] || fail "no free loop device for ${DATA_IMG}"

echo "${LOOP}" > "${LOOP_FILE}"
if ! ${BB} mount -t ext4 -o rw,noatime "${LOOP}" /data; then
    ${BB} losetup -d "${LOOP}" 2>/dev/null || true
    fail "failed to mount ${LOOP} on /data"
fi
log "mounted ${LOOP} -> /data"

[ -x /init ] || fail "/init not found in image"
log "starting Android init"
exec /init "$@"
