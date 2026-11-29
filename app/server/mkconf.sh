#!/bin/sh
# 把向导收集到的值落成 redroid.conf —— 应用唯一的配置来源，cmd/main 启动时读它。
# 用法：mkconf.sh <配置文件路径>
# 设计要点：未提供的字段保留旧值（config 向导只改一项时不会把别的清空），
# 但允许故意清空 prefix / extra_props；所有值落盘前做字符白名单校验。
set -u

CONF="${1:-}"
[ -n "${CONF}" ] || { echo "usage: mkconf.sh <conf-path>" >&2; exit 1; }
mkdir -p "$(dirname "${CONF}")" 2>/dev/null || true

IMAGE_TAG="13.0.0_ndk_ChromeOS"
IMAGE_PREFIX=""
GPU_MODE="auto"
ADB_PORT="5555"
WIDTH="1280"
HEIGHT="720"
DPI=""
FPS=""
EXTRA_PROPS=""
MEM_LIMIT=""
ABI_ARM64_ONLY="0"
PANEL_ENABLE="1"
DATA_SIZE_GB="16"
DATA_IMG_ENABLE="1"

# 先吃旧值
[ -f "${CONF}" ] && . "${CONF}"

# 去掉引号与控制字符，只留安全字符集
clean() {
    printf '%s' "${1:-}" | tr -d '\r\n"' | tr -cd 'A-Za-z0-9._:,=+/@ -'
}

# 旧配置里可能残留 ro.zygote=zygote64，写盘前先剔除
if [ -n "${EXTRA_PROPS}" ]; then
    _keep=""
    for _p in ${EXTRA_PROPS}; do
        case "${_p}" in
            ro.zygote=*) ;;
            *) _keep="${_keep} ${_p}" ;;
        esac
    done
    EXTRA_PROPS="${_keep# }"
fi

# 覆盖：只有向导确实提供了这个字段才动
if [ -n "${wizard_image_tag:-}" ]; then
    v="$(clean "${wizard_image_tag}")"
    [ -n "${v}" ] && IMAGE_TAG="${v}"
fi
if [ -n "${wizard_image_prefix+x}" ]; then
    IMAGE_PREFIX="$(clean "${wizard_image_prefix}")"
    IMAGE_PREFIX="${IMAGE_PREFIX%/}"
fi
if [ -n "${wizard_gpu_mode:-}" ]; then
    case "$(clean "${wizard_gpu_mode}")" in
        auto|host|guest) GPU_MODE="$(clean "${wizard_gpu_mode}")" ;;
        *) GPU_MODE="auto" ;;
    esac
fi
if [ -n "${wizard_adb_port:-}" ]; then
    v="$(clean "${wizard_adb_port}")"
    case "${v}" in
        ''|*[!0-9]*) : ;;
        *)
            if [ "${v}" -ge 1024 ] && [ "${v}" -le 65535 ]; then
                ADB_PORT="${v}"
            fi
            ;;
    esac
fi
if [ -n "${wizard_resolution+x}" ]; then
    res="$(clean "${wizard_resolution}")"
    case "${res}" in
        default|'')
            WIDTH="1280"; HEIGHT="720"
            ;;
        *[xX]*)
            WIDTH="${res%%[xX]*}"
            HEIGHT="${res##*[xX]}"
            # 任意一半不是纯数字就当没填，退回默认 1280x720
            case "${WIDTH}${HEIGHT}" in
                ''|*[!0-9]*) WIDTH="1280"; HEIGHT="720" ;;
            esac
            ;;
        *) : ;;
    esac
fi
if [ -n "${wizard_dpi+x}" ]; then
    v="$(clean "${wizard_dpi}")"
    case "${v}" in
        '') DPI="" ;;
        *[!0-9]*) : ;;
        *)
            if [ "${v}" -ge 120 ] && [ "${v}" -le 640 ]; then
                DPI="${v}"
            fi
            ;;
    esac
fi
if [ -n "${wizard_fps+x}" ]; then
    v="$(clean "${wizard_fps}")"
    case "${v}" in
        '') FPS="" ;;
        *[!0-9]*) : ;;
        *)
            if [ "${v}" -ge 1 ] && [ "${v}" -le 240 ]; then
                FPS="${v}"
            fi
            ;;
    esac
fi
if [ -n "${wizard_extra_props+x}" ]; then
    # 剔除 ro.zygote=*：旧配置里残留的 zygote64 会削掉 32 位 zygote，让安卓起不来
    _ep=""
    for _p in $(clean "${wizard_extra_props}"); do
        case "${_p}" in
            ro.zygote=*) echo "warn: 忽略 ro.zygote 覆盖（由镜像固定）" >&2 ;;
            *) _ep="${_ep} ${_p}" ;;
        esac
    done
    EXTRA_PROPS="${_ep# }"
fi
if [ -n "${wizard_abi_arm64_only+x}" ]; then
    # 1.0.7 起禁用：x86_64 镜像下会破坏预置应用与 adb
    case "$(clean "${wizard_abi_arm64_only}")" in
        1) echo "warn: abi_arm64_only 已禁用，按原生 ABI 启动" >&2 ;;
        *) : ;;
    esac
fi
ABI_ARM64_ONLY="0"
if [ -n "${wizard_mem_limit+x}" ]; then
    v="$(clean "${wizard_mem_limit}" | tr 'A-Z' 'a-z')"
    case "${v}" in
        '') MEM_LIMIT="" ;;
        *[!0-9mg]*) : ;;
        *)
            # docker 只认 <数字><m|g>，拒绝 "0g" 这类无意义值
            case "${v}" in
                0*|*[!0-9]*[!mg]) : ;;
                *) MEM_LIMIT="${v}" ;;
            esac
            ;;
    esac
fi
if [ -n "${wizard_panel_enable+x}" ]; then
    case "$(clean "${wizard_panel_enable}")" in
        0) PANEL_ENABLE="0" ;;
        1) PANEL_ENABLE="1" ;;
        *) : ;;
    esac
fi
if [ -n "${wizard_data_img_enable+x}" ]; then
    case "$(clean "${wizard_data_img_enable}")" in
        0) DATA_IMG_ENABLE="0" ;;
        1) DATA_IMG_ENABLE="1" ;;
        *) : ;;
    esac
fi
if [ -n "${wizard_data_size_gb:-}" ]; then
    v="$(clean "${wizard_data_size_gb}")"
    case "${v}" in
        ''|*[!0-9]*) : ;;
        *)
            if [ "${v}" -ge 4 ] && [ "${v}" -le 256 ]; then
                DATA_SIZE_GB="${v}"
            fi
            ;;
    esac
fi

# 写成 shell 可 source 的形式；值已限定字符集，不含引号和换行
{
    echo "# redroid-fnos 配置（由 cmd/mkconf.sh 生成，可手改，改完重启应用生效）"
    echo "IMAGE_TAG=\"${IMAGE_TAG}\""
    echo "IMAGE_PREFIX=\"${IMAGE_PREFIX}\""
    echo "GPU_MODE=\"${GPU_MODE}\""
    echo "ADB_PORT=\"${ADB_PORT}\""
    echo "WIDTH=\"${WIDTH}\""
    echo "HEIGHT=\"${HEIGHT}\""
    echo "DPI=\"${DPI}\""
    echo "FPS=\"${FPS}\""
    echo "EXTRA_PROPS=\"${EXTRA_PROPS}\""
    echo "MEM_LIMIT=\"${MEM_LIMIT}\""
    echo "ABI_ARM64_ONLY=\"${ABI_ARM64_ONLY}\""
    echo "PANEL_ENABLE=\"${PANEL_ENABLE}\""
    echo "DATA_SIZE_GB=\"${DATA_SIZE_GB}\""
    echo "DATA_IMG_ENABLE=\"${DATA_IMG_ENABLE}\""
} > "${CONF}.tmp" && mv -f "${CONF}.tmp" "${CONF}"

echo "conf written: ${CONF} (image=${IMAGE_TAG:+erstt/redroid:${IMAGE_TAG}} gpu=${GPU_MODE} adb=${ADB_PORT} res=${WIDTH:-default}x${HEIGHT:-default} fps=${FPS:-auto} abi_arm64_only=${ABI_ARM64_ONLY})"
