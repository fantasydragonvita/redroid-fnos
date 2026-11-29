#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""redroid-fnos 控制台。

跑在飞牛统一网关后面（unix socket），只依赖 Python 标准库：
  GET  /                      控制台页面
  GET  /api/status            容器 / 镜像 / 资源 / 数据盘 / 驱动状态
  GET  /api/log               日志尾部（app / panel / install / docker）
  GET  /api/log/download      下载日志
  GET  /api/health            控制台存活探测
  POST /api/action            {action: start|stop|restart}
  POST /api/game/install      {game: azurlane|arknights, url?: APK 直链}
  POST /api/config            保存参数并重建容器
  POST /api/clear-error       清除应用中心里的错误提示

所有启停动作都委托给 cmd/main 执行 —— 起停逻辑只有一份，避免面板和生命周期
脚本各自实现一套、改了一处忘另一处。
"""

import argparse
import json
import os
import re
import shlex
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler

APPNAME = os.environ.get("REDROID_APPNAME", "redroid-fnos")
MAIN = os.environ.get("REDROID_MAIN", "")
VERSION = os.environ.get("REDROID_VERSION", "1.1.1")

CONF_KEYS = ("IMAGE_TAG", "IMAGE_PREFIX", "GPU_MODE", "ADB_PORT",
             "WIDTH", "HEIGHT", "DPI", "FPS", "EXTRA_PROPS", "MEM_LIMIT",
             "ABI_ARM64_ONLY", "PANEL_ENABLE", "DATA_SIZE_GB", "DATA_IMG_ENABLE")

DEFAULTS = {
    "IMAGE_TAG": "13.0.0_ndk_ChromeOS",
    "IMAGE_PREFIX": "",
    "GPU_MODE": "auto",
    "ADB_PORT": "5555",
    "WIDTH": "1280",
    "HEIGHT": "720",
    "DPI": "",
    "FPS": "",
    "EXTRA_PROPS": "",
    "MEM_LIMIT": "",
    "ABI_ARM64_ONLY": "0",
    "PANEL_ENABLE": "1",
    "DATA_SIZE_GB": "16",
    "DATA_IMG_ENABLE": "1",
}

ROUTES = ("/app/" + APPNAME,)
START_TS = time.time()

# 最近一次由面板发起的启停操作，用于前端显示"正在重启"。
_OP_LOCK = threading.Lock()
_LAST_OP = {}


# ---------------------------------------------------------------- 基础工具
def run(cmd, timeout=20):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout or "").strip(), (p.stderr or "").strip()
    except FileNotFoundError:
        return 127, "", "not found"
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)


def read_conf(path):
    conf = dict(DEFAULTS)
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                m = re.match(r'^\s*([A-Z0-9_]+)\s*=\s*"(.*)"\s*$', line)
                if m and m.group(1) in CONF_KEYS:
                    conf[m.group(1)] = m.group(2)
    except FileNotFoundError:
        pass
    except Exception:  # noqa: BLE001
        pass
    return conf


def image_ref(conf):
    tag = conf.get("IMAGE_TAG") or DEFAULTS["IMAGE_TAG"]
    prefix = (conf.get("IMAGE_PREFIX") or "").rstrip("/")
    return f"{prefix}/erstt/redroid:{tag}" if prefix else f"erstt/redroid:{tag}"


def host_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.4)
        s.connect(("223.5.5.5", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:  # noqa: BLE001
        return ""


def port_open(port, host="127.0.0.1"):
    try:
        n = int(port)
    except (TypeError, ValueError):
        return False
    try:
        s = socket.create_connection((host, n), timeout=0.35)
        s.close()
        return True
    except Exception:  # noqa: BLE001
        return False


def human_seconds(secs):
    try:
        secs = int(secs)
    except (TypeError, ValueError):
        return ""
    if secs < 0:
        return ""
    if secs < 60:
        return f"{secs} 秒"
    if secs < 3600:
        return f"{secs // 60} 分钟"
    if secs < 86400:
        return f"{secs // 3600} 小时 {secs % 3600 // 60} 分钟"
    return f"{secs // 86400} 天 {secs % 86400 // 3600} 小时"


def human_uptime(iso):
    """docker 的 StartedAt（2026-11-28T05:37:57.123456789Z）→ 中文时长。"""
    if not iso:
        return ""
    try:
        clean = re.sub(r"\.\d+", "", iso).replace("Z", "")
        started = datetime.strptime(clean, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        return human_seconds((datetime.now(timezone.utc) - started).total_seconds())
    except Exception:  # noqa: BLE001
        return ""


def human_bytes(num):
    try:
        num = float(num)
    except (TypeError, ValueError):
        return ""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(num) < 1024.0 or unit == "TB":
            return ("%.0f %s" if unit in ("B", "KB") else "%.1f %s") % (num, unit)
        num /= 1024.0
    return ""


def read_small(path, limit=4096):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read(limit).strip()
    except Exception:  # noqa: BLE001
        return ""


def tail_file(path, lines, keyword=""):
    """从文件尾部读，避免日志变大后整份载入内存。"""
    meta = {"bytes": 0, "truncated": False, "matched": 0}
    try:
        size = os.path.getsize(path)
    except OSError:
        return "", None
    max_bytes = 768 * 1024
    try:
        with open(path, "rb") as fh:
            if size > max_bytes:
                fh.seek(size - max_bytes)
                meta["truncated"] = True
            data = fh.read().decode("utf-8", "replace")
    except OSError as exc:
        return f"(读取失败: {exc})", meta
    meta["bytes"] = size
    rows = data.splitlines()
    if meta["truncated"] and rows:
        rows = rows[1:]  # 丢掉被截断的半行
    if keyword:
        kw = keyword.lower()
        rows = [r for r in rows if kw in r.lower()]
    meta["matched"] = len(rows)
    return "\n".join(rows[-lines:]), meta


def docker_logs(container, lines, keyword=""):
    rc, out, err = run(["docker", "logs", "--tail", str(lines), container], timeout=20)
    text = "\n".join(x for x in (out, err) if x)
    rows = text.splitlines()
    if keyword:
        kw = keyword.lower()
        rows = [r for r in rows if kw in r.lower()]
    if rc != 0 and not rows:
        rows = [err or "容器不存在或尚未创建。"]
    return "\n".join(rows[-lines:]), {"bytes": len(text.encode("utf-8")),
                                      "truncated": False, "matched": len(rows)}


def get_operation():
    with _OP_LOCK:
        op = dict(_LAST_OP)
    if not op:
        return None
    end = op.get("finished") or time.time()
    op["elapsed"] = max(0, int(end - op.get("started", end)))
    op["elapsed_h"] = human_seconds(op["elapsed"])
    return op


# ---------------------------------------------------------------- 游戏一键安装
# 说明：redroid 里没有应用商店，游戏只能侧载 APK。这里做两件事：
#   1. 优先用 ${PKGVAR}/apk 下已有的 APK（用户自己放进去的，或上次下载留下的）；
#   2. 没有就按内置地址下载（明日方舟官网是 302 到 APK 直链；碧蓝航线页面不给直链，
#      解析不到就明确提示用户填直链或放本地 APK），然后 docker cp + pm install。
GAMES = {
    "azurlane": {
        "name": "碧蓝航线",
        "pkg": "com.bilibili.azurlane",
        "file": "azurlane.apk",
        "urls": [
            "https://game.bilibili.com/blhx/",
            "https://www.biligame.com/detail/?id=97",
        ],
        "aliases": ("azur", "blhx", "碧蓝"),
    },
    "arknights": {
        "name": "明日方舟",
        "pkg": "com.hypergryph.arknights",
        "file": "arknights.apk",
        "urls": [
            "https://ak.hypergryph.com/downloads/android_lastest",
        ],
        "aliases": ("arknights", "ark", "明日方舟"),
    },
}

CUSTOM_KEY = "custom"


def _game_name(key):
    if key in GAMES:
        return GAMES[key]["name"]
    return "APK"


def apk_files(var):
    """列出 apk 目录下的安装包，供「安装任意 APK」下拉使用。"""
    d = apk_dir(var)
    out = []
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for n in names:
        if not n.lower().endswith(".apk"):
            continue
        try:
            size = os.path.getsize(os.path.join(d, n))
        except OSError:
            continue
        if size > 0:
            out.append({"name": n, "size": size, "size_text": human_bytes(size)})
    return sorted(out, key=lambda x: x["name"].lower())


def _safe_apk_name(url):
    base = os.path.basename(urllib.parse.urlparse(url).path) or ""
    base = re.sub(r"[^0-9A-Za-z._\-\u4e00-\u9fff]+", "_", base).strip("_")
    base = base[:120]
    if not base.lower().endswith(".apk"):
        base = (base or "custom") + ".apk"
    return base


def _custom_apk(var, url, file_name):
    """任意 APK：优先用 apk 目录里选中的文件，否则按直链下载。"""
    d = apk_dir(var)
    os.makedirs(d, exist_ok=True)
    file_name = (file_name or "").strip()
    if file_name:
        base = os.path.basename(file_name)
        if not base.lower().endswith(".apk"):
            raise RuntimeError("只能安装 .apk 文件")
        p = os.path.join(d, base)
        if not os.path.isfile(p) or os.path.getsize(p) == 0:
            raise RuntimeError("APK 目录里找不到 %s，请先放进去再刷新列表" % base)
        return p
    if not url:
        raise RuntimeError("请选择 apk 目录里的文件，或填写 APK 直链")
    p = os.path.join(d, _safe_apk_name(url))
    download_apk(url, p, CUSTOM_KEY)
    return p


_INSTALL_LOCK = threading.Lock()
_INSTALL = {
    "game": "", "state": "idle", "message": "", "percent": 0,
    "received": 0, "total": 0, "updated": 0,
}
_GAME_CACHE = {"ts": 0.0, "data": {}}
_UA = ("Mozilla/5.0 (Linux; Android 13; redroid) AppleWebKit/537.36 "
       "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36")


def apk_dir(var):
    return os.path.join(var, "apk")


def install_snapshot():
    with _INSTALL_LOCK:
        return dict(_INSTALL)


def _install_update(**kw):
    with _INSTALL_LOCK:
        _INSTALL.update(kw)
        _INSTALL["updated"] = time.time()


def _log_panel(var, msg):
    try:
        with open(os.path.join(var, "panel.log"), "a", encoding="utf-8") as fh:
            fh.write("%s [game] %s\n" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), msg))
    except OSError:
        pass


def _container_running(container):
    rc, out, _ = run(["docker", "ps", "--filter", "name=^%s$" % container,
                      "--format", "{{.Names}}"], timeout=8)
    return rc == 0 and container in out.split()


def game_packages(container, running=None, var=""):
    """返回 {game: {"installed": bool}}，结果缓存 15 秒（状态页会频繁轮询）。"""
    if running is None:
        running = _container_running(container)
    if not running:
        return {k: {"installed": None} for k in GAMES}
    now = time.time()
    if now - _GAME_CACHE["ts"] < 15 and _GAME_CACHE["data"]:
        return _GAME_CACHE["data"]
    data = {}
    for key, spec in GAMES.items():
        rc, out, _ = run(["docker", "exec", container, "pm", "list", "packages", spec["pkg"]],
                         timeout=15)
        data[key] = {"installed": rc == 0 and ("package:" + spec["pkg"]) in out}
    _GAME_CACHE["ts"] = now
    _GAME_CACHE["data"] = data
    return data


def local_apk(var, key):
    """找本地已备好的 APK：先看约定文件名，再按别名扫 apk 目录。"""
    spec = GAMES[key]
    d = apk_dir(var)
    p = os.path.join(d, spec["file"])
    if os.path.isfile(p) and os.path.getsize(p) > 0:
        return p
    try:
        names = os.listdir(d)
    except OSError:
        return ""
    hits = []
    for n in names:
        low = n.lower()
        if not low.endswith(".apk"):
            continue
        if any(a in low for a in spec["aliases"]):
            fp = os.path.join(d, n)
            try:
                if os.path.getsize(fp) > 0:
                    hits.append(fp)
            except OSError:
                pass
    return max(hits, key=os.path.getsize) if hits else ""


def _is_zip(path):
    try:
        with open(path, "rb") as fh:
            return fh.read(4)[:2] == b"PK"
    except OSError:
        return False


def _find_apk_link(html, base):
    """从下载页里挑一个 .apk 链接；挑不到返回空串。"""
    pat = r"[^\s\"'()<>]+\.apk[^\s\"'()<>]*"
    for m in re.finditer(pat, html, re.I):
        link = m.group(0)
        if link.startswith(("http://", "https://", "//", "/")):
            return urllib.parse.urljoin(base, link)
    return ""


def download_apk(url, dest, game_key, depth=0):
    """下载 APK 到 dest。返回实际写入的字节数。"""
    if depth > 2:
        raise RuntimeError("下载地址重定向层数过多，请改用直链")
    import urllib.request

    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=45) as resp:
        ctype = (resp.headers.get("Content-Type") or "").lower()
        final_url = resp.geturl()
        if "html" in ctype:
            body = resp.read(600000).decode("utf-8", "ignore")
            link = _find_apk_link(body, final_url)
            if not link:
                raise RuntimeError("该下载页没有直接给出 APK 链接（页面是网页而不是安装包），"
                                   "请把 APK 直链填到下方输入框，或把文件放到 APK 目录后再点安装")
            return download_apk(link, dest, game_key, depth + 1)

        total = int(resp.headers.get("Content-Length") or 0)
        _install_update(state="downloading", total=total, received=0, percent=0,
                        message="正在下载 %s" % _game_name(game_key))
        tmp = dest + ".part"
        got = 0
        last = 0.0
        with open(tmp, "wb") as fh:
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                got += len(chunk)
                now = time.time()
                if now - last > 0.4 or (total and got >= total):
                    last = now
                    pct = int(got * 100 / total) if total else 0
                    _install_update(received=got, percent=pct,
                                    message="正在下载 %s（%s%s）" % (
                                        _game_name(game_key), human_bytes(got),
                                        (" / " + human_bytes(total)) if total else ""))
        if not _is_zip(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise RuntimeError("下载到的文件不是 APK（可能被拦截或需要登录），"
                               "请改用 APK 直链或本地文件")
        os.replace(tmp, dest)
        return got


def _push_apk(var, container, path):
    """把 APK 推进容器，返回容器内的完整路径。

    redroid 刚启动时 /data 还没挂上、/data/local/tmp 也还没建，
    直接 docker cp 会报 "Could not find the file /data/local/tmp"。
    做法：先等 /data/local/tmp 出现（最多 60 秒），再 mkdir -p 兜底，
    仍不行就依次退到 /data、/sdcard/Download、/tmp。
    """
    name = "redroid-install.apk"
    _install_update(message="等待安卓系统就绪…")
    for _ in range(12):
        rc, _out, _err = run(["docker", "exec", container, "test", "-d", "/data/local/tmp"], timeout=20)
        if rc in (0, 127):  # 127：镜像里没有 test，别再干等
            break
        time.sleep(5)
    last = ""
    for d in ("/data/local/tmp", "/data", "/sdcard/Download", "/tmp"):
        run(["docker", "exec", container, "mkdir", "-p", d], timeout=30)
        remote = "%s/%s" % (d, name)
        rc, out, err = run(["docker", "cp", path, "%s:%s" % (container, remote)], timeout=1800)
        if rc == 0:
            # docker cp 会保留宿主机权限/属主，容器内 shell、installd 可能读不到，统一放宽
            run(["docker", "exec", container, "chmod", "644", remote], timeout=30)
            run(["docker", "exec", container, "chown", "shell:shell", remote], timeout=30)
            return remote
        last = (err or out or "").strip()
        _log_panel(var, "push apk 到 %s 失败：%s" % (d, last[-200:]))
    raise RuntimeError("复制 APK 到容器失败（容器内 /data 可能没挂载，"
                       "请在控制台看下安卓状态与容器日志）：%s" % last[-300:])


_INSTALL_HINTS = (
    ("INSUFFICIENT_STORAGE", "安卓数据盘空间不足：控制台把「安卓数据盘」改大后保存并重建，再装"),
    ("NO_MATCHING_ABIS", "应用不含当前 ABI：x86_64 镜像装不了只带 arm64 的原生库，换带 NDK 转译的镜像或换包"),
    ("INSTALL_FAILED_TEST_ONLY", "这是开发者测试包，已带 -t，若仍失败请在设备上允许未知来源/测试包"),
    ("INCOMPATIBLE_WITH", "安装包与已装版本签名或降级不兼容：先在安卓里卸载旧版本再装"),
    ("INSTALL_PARSE_FAILED", "安装包本身不可解析：可能是 .apks 分包、APK+OBB 合集或文件损坏，换单 APK"),
    ("Permission Denial", "权限被拒：已自动改用 session 方式重试，仍失败请检查数据盘是否可写"),
    ("SecurityException", "系统拒绝了这次安装：已自动改用 session 方式重试"),
)


def _install_failure_text(attempts):
    """从多次尝试的输出里挑出最有用的错误行。"""
    lines = []
    for label, out in attempts:
        for ln in (out or "").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            if ("Failure" in ln or "Exception" in ln or "Error" in ln or
                    "INSTALL_" in ln or "denied" in ln.lower()):
                if ln not in lines:
                    lines.append(ln)
    if not lines:
        tail = (attempts[-1][1] if attempts else "").strip().splitlines()
        lines = [l.strip() for l in tail[-3:] if l.strip()]
    msg = "；".join(lines[:3]) or "无输出"
    for key, hint in _INSTALL_HINTS:
        if key.lower() in msg.lower():
            msg += "。" + hint
            break
    return msg[:600]


def _pm_install(var, container, remote, size):
    """安装 APK：直接装 → session 流式装 → 换 shell 用户装，任一步成功即返回。"""
    attempts = []
    size = str(int(size))
    cmds = [
        ("pm install", ["pm", "install", "-r", "-d", "-t", "-g", "--user", "0", remote]),
    ]
    for label, argv in cmds:
        _rc, out, err = run(["docker", "exec", container] + argv, timeout=1800)
        text = (out or "") + (err or "")
        attempts.append((label, text))
        _log_panel(var, "%s 输出：%s" % (label, text.strip()[-800:]))
        if "Success" in text:
            return True, attempts

    # 以 shell 用户（uid 2000）再试一次，等价于 adb shell pm install（root 被拒时常见解法）
    _rc, out, err = run(["docker", "exec", "-u", "2000", container, "pm", "install",
                         "-r", "-d", "-t", "-g", "--user", "0", remote], timeout=1800)
    text = (out or "") + (err or "")
    attempts.append(("pm install (shell)", text))
    _log_panel(var, "pm install (shell) 输出：%s" % text.strip()[-800:])
    if "Success" in text:
        return True, attempts

    # session 安装：绕过路径权限与部分 SELinux 拒绝，大包也更稳
    _rc, out, err = run(["docker", "exec", container, "pm", "install-create",
                         "-r", "-d", "-t", "-g", "--user", "0"], timeout=120)
    text = (out or "") + (err or "")
    attempts.append(("install-create", text))
    _log_panel(var, "install-create 输出：%s" % text.strip()[-400:])
    m = re.search(r"\[(\d+)\]", text)
    if "Success" in text and m:
        sid = m.group(1)
        _rc, out, err = run(["docker", "exec", container, "pm", "install-write",
                             "-S", size, sid, "base", remote], timeout=1800)
        text = (out or "") + (err or "")
        attempts.append(("install-write", text))
        _log_panel(var, "install-write 输出：%s" % text.strip()[-400:])
        if "Success" in text:
            _rc, out, err = run(["docker", "exec", container, "pm", "install-commit", sid], timeout=1800)
            text = (out or "") + (err or "")
            attempts.append(("install-commit", text))
            _log_panel(var, "install-commit 输出：%s" % text.strip()[-800:])
            if "Success" in text:
                return True, attempts
        run(["docker", "exec", container, "pm", "install-abandon", sid], timeout=60)
    return False, attempts


def _install_worker(var, dest, container, key, url, file_name=""):
    name = _game_name(key)
    remote = ""
    try:
        _install_update(game=key, state="installing", percent=0, received=0, total=0,
                        message="准备安装 %s" % name)
        if key == CUSTOM_KEY:
            path = _custom_apk(var, url.strip(), file_name)
            name = os.path.basename(path)
            _install_update(message="使用安装包 %s" % name)
        else:
            spec = GAMES[key]
            path = local_apk(var, key)
            if path:
                _install_update(message="使用本地安装包 %s" % os.path.basename(path))
            else:
                d = apk_dir(var)
                os.makedirs(d, exist_ok=True)
                path = os.path.join(d, spec["file"])
                srcs = [url] if url else list(spec["urls"])
                last_err = None
                for src in srcs:
                    try:
                        download_apk(src, path, key)
                        last_err = None
                        break
                    except Exception as exc:  # noqa: BLE001
                        last_err = exc
                        _install_update(message="%s 失败：%s" % (src, exc))
                if last_err is not None:
                    raise RuntimeError(str(last_err))
        size = os.path.getsize(path)
        _install_update(state="installing", percent=0, message="正在推送到安卓（%s）" % human_bytes(size))
        if not _container_running(container):
            raise RuntimeError("容器已停止，请先在控制台启动安卓再安装")
        remote = _push_apk(var, container, path)
        _install_update(message="正在安装 %s，大包要几分钟" % name)
        ok, attempts = _pm_install(var, container, remote, size)
        if not ok:
            raise RuntimeError("安装失败：%s" % _install_failure_text(attempts))
        _GAME_CACHE["ts"] = 0
        _install_update(state="done", percent=100, message="%s 安装完成" % name)
        _log_panel(var, "%s 安装完成（%s）" % (name, os.path.basename(path)))
    except Exception as exc:  # noqa: BLE001
        _install_update(state="error", message=str(exc)[-600:])
        _log_panel(var, "%s 安装失败：%s" % (name, exc))
    finally:
        if remote:
            run(["docker", "exec", container, "rm", "-f", remote], timeout=30)


def start_install(var, dest, container, key, url="", file_name=""):
    if key != CUSTOM_KEY and key not in GAMES:
        return False, "未知的游戏"
    if not _container_running(container):
        return False, "容器未运行，请先启动安卓"
    snap = install_snapshot()
    if snap["state"] in ("downloading", "installing"):
        return False, "已有安装任务在进行（%s），请等它结束" % _game_name(snap.get("game", ""))
    label = _game_name(key)
    if key == CUSTOM_KEY:
        label = os.path.basename(file_name.strip()) if file_name.strip() else _safe_apk_name(url)
    _install_update(game=key, state="downloading", percent=0, received=0, total=0,
                    message="准备安装 %s" % label)
    t = threading.Thread(target=_install_worker,
                         args=(var, dest, container, key, url.strip(), file_name), daemon=True)
    t.start()
    return True, "已开始安装 %s" % label


# ---------------------------------------------------------------- 状态
class State:
    def __init__(self, args):
        self.args = args

    def _docker_state(self):
        rc, out, err = run(["docker", "ps", "-a", "--filter",
                            f"name=^{self.args.container}$",
                            "--format", "{{.State}}|{{.Status}}"], timeout=8)
        if rc != 0:
            return False, "", "", err
        first = out.strip().splitlines()[0] if out.strip() else ""
        if "|" in first:
            state, status = first.split("|", 1)
        else:
            state, status = first, ""
        return True, state.strip(), status.strip(), ""

    def status(self):
        conf = read_conf(self.args.conf)
        port = conf.get("ADB_PORT") or "5555"
        docker_ok, docker_state, docker_status, docker_err = self._docker_state()

        marker = ""
        try:
            with open(os.path.join(self.args.var, "state"), "r", encoding="utf-8") as fh:
                marker = fh.read().strip()
        except Exception:  # noqa: BLE001
            pass

        if not docker_ok:
            state = "nodocker"
        elif docker_state == "running":
            state = "running"
        elif marker in ("pulling", "loading"):
            state = marker
        elif marker == "error":
            state = "error"
        elif docker_state == "restarting":
            state = "starting"
        elif docker_state == "paused":
            state = "paused"
        elif docker_state in ("created", "exited", "dead"):
            state = "stopped"
        else:
            state = "absent"

        image_present = False
        inspect = {}
        stats = ""
        docker_version = ""
        if docker_ok:
            rc2, _, _ = run(["docker", "image", "inspect", image_ref(conf)], timeout=8)
            image_present = rc2 == 0
            if docker_state:
                rc3, out3, _ = run(["docker", "inspect", "--format", "{{json .State}}",
                                    self.args.container], timeout=8)
                if rc3 == 0:
                    try:
                        inspect = json.loads(out3)
                    except ValueError:
                        inspect = {}
            if docker_state == "running":
                rc4, out4, _ = run(["docker", "stats", "--no-stream", "--format",
                                    "{{.CPUPerc}}|{{.MemUsage}}|{{.MemPerc}}",
                                    self.args.container], timeout=10)
                if rc4 == 0:
                    stats = out4.strip().splitlines()[0] if out4.strip() else ""
            rc5, out5, _ = run(["docker", "version", "--format", "{{.Server.Version}}"], timeout=5)
            if rc5 == 0:
                docker_version = out5.strip()
            else:
                rc6, out6, _ = run(["docker", "-v"], timeout=5)
                docker_version = out6.strip() if rc6 == 0 else ""

        cpu = mem = mem_perc = ""
        if stats and "|" in stats:
            parts = stats.split("|")
            cpu = parts[0].strip()
            mem = parts[1].strip() if len(parts) > 1 else ""
            mem_perc = parts[2].strip() if len(parts) > 2 else ""

        uptime = human_uptime(inspect.get("StartedAt", "")) if inspect else ""
        restart_count = inspect.get("RestartCount", 0) if inspect else 0
        exit_code = inspect.get("ExitCode", 0) if inspect else 0
        pid = inspect.get("Pid", 0) if inspect else 0

        data_img = os.path.join(self.args.var, "android", "data.img")
        data_exists = os.path.isfile(data_img) and os.path.getsize(data_img) > 0
        data_size = data_alloc = 0
        if data_exists:
            try:
                st = os.stat(data_img)
                data_size = st.st_size
                data_alloc = st.st_blocks * 512
            except OSError:
                pass
        try:
            du = shutil.disk_usage(self.args.var)
            disk_free, disk_total = du.free, du.total
        except OSError:
            disk_free = disk_total = 0

        ip = host_ip()
        width, height = conf.get("WIDTH", ""), conf.get("HEIGHT", "")
        gpu_conf = conf.get("GPU_MODE") or "auto"
        has_dri = os.path.exists("/dev/dri/renderD128")
        if gpu_conf == "auto":
            gpu_effective = "host" if has_dri else "guest"
        elif gpu_conf == "host" and not has_dri:
            gpu_effective = "guest（无渲染节点，已降级）"
        else:
            gpu_effective = gpu_conf

        last_error = read_small(os.path.join(self.args.var, "last-error.txt"))
        panel_pid = read_small(os.path.join(self.args.var, "panel.pid"), 32)
        panel_enabled = conf.get("PANEL_ENABLE", "1") == "1"

        return {
            "version": VERSION,
            "state": state,
            "detail": docker_status or docker_err,
            "container": self.args.container,
            "container_pid": pid,
            "restart_count": restart_count,
            "exit_code": exit_code,
            "image": image_ref(conf),
            "image_present": image_present,
            "adb_port": port,
            "adb_target": f"{ip}:{port}" if ip else f"<飞牛IP>:{port}",
            "adb_listening": port_open(port),
            "gpu_mode": gpu_conf,
            "gpu_effective": gpu_effective,
            "resolution": (f"{width}x{height}" if width and height else "1280x720"),
            "dpi": conf.get("DPI") or "镜像默认",
            "fps": conf.get("FPS") or "镜像默认",
            "abi_arm64_only": False,
            "mem_limit": conf.get("MEM_LIMIT") or "不限制",
            "uptime": uptime,
            "cpu": cpu,
            "mem": mem,
            "mem_perc": mem_perc,
            "binder": os.path.exists("/dev/binder"),
            "dri": has_dri,
            "docker": docker_ok,
            "docker_version": docker_version,
            "host_ip": ip,
            "data": {
                "exists": data_exists,
                "enabled": conf.get("DATA_IMG_ENABLE", "1") == "1",
                "bind_dir": os.path.join(self.args.var, "data"),
                "size_gb": conf.get("DATA_SIZE_GB", "16"),
                "image_size": human_bytes(data_size),
                "image_alloc": human_bytes(data_alloc),
                "disk_free": human_bytes(disk_free),
                "disk_total": human_bytes(disk_total),
            },
            "panel": {
                "enabled": panel_enabled,
                "pid": panel_pid,
                "uptime": human_seconds(time.time() - START_TS),
            },
            "last_error": last_error,
            "operation": get_operation(),
            "apk_dir": apk_dir(self.args.var),
            "apk_files": apk_files(self.args.var),
            "games": game_packages(self.args.container, running=(state == "running")),
            "install": install_snapshot(),
            "python": sys.version.split()[0],
            "conf": conf,
        }


# ---------------------------------------------------------------- 配置校验
def _clean_str(value, limit=512):
    return str(value if value is not None else "").strip()[:limit]


def validate_config(payload):
    """只校验本次提交的字段；返回 (cleaned, errors)。"""
    cleaned, errors = {}, {}

    if "image_tag" in payload:
        v = _clean_str(payload.get("image_tag"), 80)
        if not re.match(r"^[A-Za-z0-9._-]{1,80}$", v):
            errors["image_tag"] = "镜像版本只能包含字母、数字、点、下划线和短横线。"
        else:
            cleaned["image_tag"] = v

    if "image_prefix" in payload:
        v = _clean_str(payload.get("image_prefix"), 160).rstrip("/")
        if v and not re.match(r"^[A-Za-z0-9._:/-]+$", v):
            errors["image_prefix"] = "加速前缀只能包含字母、数字和 . _ : / -"
        else:
            cleaned["image_prefix"] = v

    if "gpu_mode" in payload:
        v = _clean_str(payload.get("gpu_mode"), 16)
        if v not in ("auto", "host", "guest"):
            errors["gpu_mode"] = "GPU 模式只能是 auto / host / guest。"
        else:
            cleaned["gpu_mode"] = v

    if "adb_port" in payload:
        v = _clean_str(payload.get("adb_port"), 8)
        if not v.isdigit() or not (1024 <= int(v) <= 65535):
            errors["adb_port"] = "ADB 端口必须是 1024–65535 之间的数字。"
        else:
            cleaned["adb_port"] = v

    if "resolution" in payload:
        v = _clean_str(payload.get("resolution"), 24)
        if v == "default":
            cleaned["resolution"] = "1280x720"
        elif re.match(r"^(\d{2,5})x(\d{2,5})$", v):
            w, h = [int(x) for x in v.split("x")]
            if 240 <= w <= 7680 and 240 <= h <= 7680:
                cleaned["resolution"] = v
            else:
                errors["resolution"] = "分辨率范围必须在 240–7680 之间。"
        else:
            errors["resolution"] = "分辨率格式应为 宽x高，例如 1080x1920。"

    if "dpi" in payload:
        v = _clean_str(payload.get("dpi"), 8)
        if v and (not v.isdigit() or not (120 <= int(v) <= 640)):
            errors["dpi"] = "DPI 留空或填 120–640 之间的数字。"
        else:
            cleaned["dpi"] = v

    if "fps" in payload:
        v = _clean_str(payload.get("fps"), 8)
        if v and (not v.isdigit() or not (1 <= int(v) <= 240)):
            errors["fps"] = "帧率留空或填 1–240 之间的数字。"
        else:
            cleaned["fps"] = v

    if "abi_arm64_only" in payload:
        v = _clean_str(payload.get("abi_arm64_only"), 8)
        if v not in ("0", "1"):
            errors["abi_arm64_only"] = "ABI 选项只能是 0 或 1。"
        else:
            cleaned["abi_arm64_only"] = v

    if "mem_limit" in payload:
        v = _clean_str(payload.get("mem_limit"), 16).lower()
        if v and not re.match(r"^[1-9]\d{0,3}[mg]$", v):
            errors["mem_limit"] = "内存限制格式如 2048m 或 4g，留空表示不限制。"
        else:
            cleaned["mem_limit"] = v

    if "extra_props" in payload:
        v = _clean_str(payload.get("extra_props"), 512)
        if v and not re.match(r"^[A-Za-z0-9._:=\- ]+$", v):
            errors["extra_props"] = "额外参数只能包含字母、数字和 . _ : = - 空格。"
        else:
            cleaned["extra_props"] = v

    if "data_size_gb" in payload:
        v = _clean_str(payload.get("data_size_gb"), 8)
        if not v.isdigit() or not (4 <= int(v) <= 256):
            errors["data_size_gb"] = "数据盘大小必须是 4–256 GB。"
        else:
            cleaned["data_size_gb"] = v

    if "data_img_enable" in payload:
        v = _clean_str(payload.get("data_img_enable"), 8)
        if v not in ("0", "1"):
            errors["data_img_enable"] = "数据盘模式开关只能是 0 或 1。"
        else:
            cleaned["data_img_enable"] = v

    if "panel_enable" in payload:
        v = _clean_str(payload.get("panel_enable"), 8)
        if v not in ("0", "1"):
            errors["panel_enable"] = "控制台开关只能是 0 或 1。"
        else:
            cleaned["panel_enable"] = v

    return cleaned, errors


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "redroid-fnos-panel"

    # ---- 内部 ----
    @property
    def state(self):
        return self.server.app_state  # type: ignore[attr-defined]

    @property
    def args(self):
        return self.server.app_state.args  # type: ignore[attr-defined]

    def norm(self, path):
        path = urllib.parse.urlsplit(path).path
        for prefix in ROUTES:
            if path == prefix:
                return "/"
            if path.startswith(prefix + "/"):
                path = path[len(prefix):]
        return path or "/"

    def base_prefix(self):
        raw = urllib.parse.urlsplit(self.path).path
        for prefix in ROUTES:
            if raw == prefix or raw.startswith(prefix + "/"):
                return prefix
        return ""

    def send_payload(self, code, body, ctype="application/json; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            # 重启时控制台会被自己杀掉，浏览器连接可能已经断了，属正常现象
            pass

    def send_json(self, obj, code=200):
        self.send_payload(code, json.dumps(obj, ensure_ascii=False))

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0 or length > 65536:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except Exception:  # noqa: BLE001
            return {}

    def log_message(self, fmt, *args):  # noqa: A003
        sys.stderr.write("%s - %s\n" % (datetime.now().strftime("%H:%M:%S"), fmt % args))

    # ---- 日志 ----
    def log_payload(self):
        qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        source = (qs.get("source") or ["app"])[0]
        keyword = (qs.get("grep") or [""])[0][:80]
        try:
            lines = max(10, min(2000, int((qs.get("lines") or ["200"])[0])))
        except ValueError:
            lines = 200

        if source == "docker":
            text, meta = docker_logs(self.args.container, lines, keyword)
            label = "容器日志"
        else:
            names = {
                "app": ("info.log", "应用日志"),
                "panel": ("panel.log", "控制台日志"),
                "install": ("install.log", "安装日志"),
            }
            fname, label = names.get(source, names["app"])
            text, meta = tail_file(os.path.join(self.args.var, fname), lines, keyword)
            if meta is None:
                text, meta = "(暂无日志)", {"bytes": 0, "truncated": False, "matched": 0}
        return {"source": source, "label": label, "log": text,
                "lines": lines, "meta": meta}

    # ---- 路由 ----
    def do_GET(self):  # noqa: N802
        path = self.norm(self.path)
        if path in ("/", "/index.html"):
            return self.send_payload(200, PAGE.replace("__BASE__", self.base_prefix()),
                                     "text/html; charset=utf-8")
        if path == "/api/health":
            return self.send_json({"ok": True, "version": VERSION})
        if path == "/api/status":
            try:
                return self.send_json(self.state.status())
            except Exception:  # noqa: BLE001
                return self.send_json({"state": "error",
                                       "detail": traceback.format_exc()[-800:]}, 500)
        if path == "/api/log":
            try:
                return self.send_json(self.log_payload())
            except Exception:  # noqa: BLE001
                return self.send_json({"log": "(读取失败: %s)" % traceback.format_exc()[-400:]}, 500)
        if path == "/api/log/download":
            data = self.log_payload()
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            name = f"redroid-fnos-{data['source']}-{stamp}.log"
            return self.send_payload(
                200, data["log"] + "\n", "text/plain; charset=utf-8",
                {"Content-Disposition": f'attachment; filename="{name}"'})
        return self.send_json({"error": "not found", "path": path}, 404)

    def do_POST(self):  # noqa: N802
        path = self.norm(self.path)
        if path == "/api/action":
            payload = self.read_json()
            action = str(payload.get("action") or "").strip()
            if action not in ("start", "stop", "restart"):
                return self.send_json({"ok": False, "error": "unknown action"}, 400)
            ok, msg = launch_main(action)
            return self.send_json({"ok": ok, "action": action, "detail": msg,
                                   "operation": get_operation()}, 200 if ok else 500)

        if path == "/api/game/install":
            payload = self.read_json()
            if not isinstance(payload, dict):
                return self.send_json({"ok": False, "error": "bad payload"}, 400)
            game = str(payload.get("game") or "").strip()
            url = str(payload.get("url") or "").strip()
            file_name = str(payload.get("file") or "").strip()
            if url and not re.match(r"^https?://", url, re.I):
                return self.send_json({"ok": False, "error": "APK 直链必须是 http(s) 地址"}, 400)
            if game == CUSTOM_KEY and not url and not file_name:
                return self.send_json({"ok": False, "error": "请填 APK 直链，或选一个 apk 目录里的文件"}, 400)
            ok, msg = start_install(self.args.var, self.args.dest, self.args.container,
                                    game, url, file_name)
            return self.send_json({"ok": ok, "detail": msg, "install": install_snapshot()},
                                  200 if ok else 400)

        if path == "/api/clear-error":
            try:
                os.remove(os.path.join(self.args.var, "last-error.txt"))
            except FileNotFoundError:
                pass
            except OSError as exc:
                return self.send_json({"ok": False, "error": str(exc)}, 500)
            return self.send_json({"ok": True})

        if path == "/api/config":
            payload = self.read_json()
            if not isinstance(payload, dict):
                return self.send_json({"ok": False, "error": "bad payload"}, 400)

            cleaned, errors = validate_config(payload)
            if cleaned.get("abi_arm64_only") == "1":
                cleaned["abi_arm64_only"] = "0"
            if errors:
                return self.send_json({"ok": False, "errors": errors,
                                       "error": next(iter(errors.values()))}, 400)

            old_conf = read_conf(self.args.conf)
            warnings = []
            if cleaned.get("data_size_gb") and str(cleaned["data_size_gb"]) != str(old_conf.get("DATA_SIZE_GB")):
                data_img = os.path.join(self.args.var, "android", "data.img")
                try:
                    cur_bytes = os.path.getsize(data_img) if os.path.isfile(data_img) else 0
                except OSError:
                    cur_bytes = 0
                try:
                    want_bytes = int(cleaned["data_size_gb"]) * 1024 ** 3
                    want_gb = int(cleaned["data_size_gb"])
                except (TypeError, ValueError):
                    want_bytes, want_gb = 0, 0
                cur_gb = int(round(cur_bytes / 1024 ** 3))
                if cur_bytes > 0 and want_bytes > cur_bytes:
                    warnings.append("数据盘重建时将自动从 %d GB 扩容到 %d GB，原有数据保留。" % (cur_gb, want_gb))
                elif cur_bytes > 0 and want_bytes < cur_bytes:
                    warnings.append("数据盘不支持缩小，仍保持 %d GB（ext4 只能扩容）。" % cur_gb)
            if "data_img_enable" in cleaned and str(cleaned["data_img_enable"]) != str(old_conf.get("DATA_IMG_ENABLE", "1")):
                if str(cleaned["data_img_enable"]) == "0":
                    warnings.append("已关闭「ZFS 兼容（ext4 数据镜像）」，重启后安卓数据将直接落在应用目录的 data 下；"
                                    "若该目录在 ZFS 上，安卓会起不来。原 data.img 中的数据不会自动迁移。")
                else:
                    warnings.append("已启用「ZFS 兼容（ext4 数据镜像）」，重启后会重新创建/挂载 data.img；"
                                    "之前直连目录里的数据不会自动迁移。")
            if cleaned.get("panel_enable") == "0" and old_conf.get("PANEL_ENABLE") != "0":
                warnings.append("控制台已设为禁用，重启后将无法从桌面打开；需要手动编辑 redroid.conf 恢复。")
            if cleaned.get("abi_arm64_only") == "1" or old_conf.get("ABI_ARM64_ONLY") == "1":
                warnings.append("「仅保留 arm64-v8a」自 1.0.7 起已禁用（会导致预置应用崩溃、adb 失联），已自动回落到镜像原生 ABI。")

            env = dict(os.environ)
            mapping = {
                "image_tag": "wizard_image_tag",
                "image_prefix": "wizard_image_prefix",
                "gpu_mode": "wizard_gpu_mode",
                "adb_port": "wizard_adb_port",
                "resolution": "wizard_resolution",
                "dpi": "wizard_dpi",
                "fps": "wizard_fps",
                "mem_limit": "wizard_mem_limit",
                "extra_props": "wizard_extra_props",
                "abi_arm64_only": "wizard_abi_arm64_only",
                "data_size_gb": "wizard_data_size_gb",
                "data_img_enable": "wizard_data_img_enable",
                "panel_enable": "wizard_panel_enable",
            }
            for src, dst in mapping.items():
                if src in cleaned:
                    env[dst] = str(cleaned[src])

            conf_dir = os.path.dirname(self.args.conf) or "."
            try:
                os.makedirs(conf_dir, exist_ok=True)
                if os.path.isfile(self.args.conf):
                    shutil.copy2(self.args.conf, self.args.conf + ".bak")
            except OSError:
                pass

            mkconf = os.path.join(self.args.dest, "server", "mkconf.sh")
            try:
                p = subprocess.run(["sh", mkconf, self.args.conf], env=env,
                                   capture_output=True, text=True, timeout=20)
                if p.returncode != 0:
                    return self.send_json({"ok": False,
                                           "error": (p.stderr or p.stdout).strip()}, 500)
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"ok": False, "error": str(exc)}, 500)

            ok, msg = launch_main("restart")
            return self.send_json({"ok": ok, "detail": msg, "warnings": warnings,
                                   "status": self.state.status(),
                                   "operation": get_operation()},
                                  200 if ok else 500)

        return self.send_json({"error": "not found", "path": path}, 404)


def launch_main(action):
    """在后台跑 cmd/main —— 拉镜像/重建容器可能几分钟，不能卡住 HTTP 请求。

    stop/restart 会由 cmd/main 反过来杀掉本进程，必须留出时间先把 HTTP
    响应写回浏览器，否则前端只会看到连接被重置。
    """
    global _LAST_OP
    if not MAIN or not os.path.isfile(MAIN):
        return False, f"找不到 {MAIN or 'cmd/main'}"
    delay = 1.0 if action in ("stop", "restart") else 0
    if delay:
        cmd = ["bash", "-c", "sleep %s; exec bash %s %s" %
               (delay, shlex.quote(MAIN), shlex.quote(action))]
    else:
        cmd = ["bash", MAIN, action]
    try:
        p = subprocess.Popen(cmd,
                             stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             start_new_session=True)
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)

    with _OP_LOCK:
        _LAST_OP = {"action": action, "pid": p.pid,
                    "started": time.time(),
                    "started_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "finished": None, "returncode": None}

    def _wait():
        rc = p.wait()
        with _OP_LOCK:
            if _LAST_OP.get("pid") == p.pid:
                _LAST_OP["finished"] = time.time()
                _LAST_OP["returncode"] = rc

    threading.Thread(target=_wait, daemon=True).start()
    return True, f"已提交 {action}"


_UnixBase = getattr(socketserver, "UnixStreamServer", None)

if _UnixBase is not None:
    class UnixServer(socketserver.ThreadingMixIn, _UnixBase):
        daemon_threads = True

        def get_request(self):
            req, _ = super().get_request()
            # BaseHTTPRequestHandler 需要 client_address[0]，unix socket 没有，补一个
            return req, ("unix", 0)
else:  # 极少数没有 AF_UNIX 的平台（例如旧版 Windows），只能走 TCP 调试模式
    UnixServer = None


class TcpServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


# ---------------------------------------------------------------- 页面
PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Redroid</title>
<style>
  :root{
    --bg:#f3f5f8; --bg2:#eef7f2; --card:#ffffff; --text:#161a1f; --muted:#6b7280;
    --line:#e4e8ed; --line-strong:#d6dbe3;
    --accent:#16a34a; --accent-2:#0d9488; --accent-weak:#e9f8ef; --accent-ink:#15803d;
    --warn:#b45309; --warn-weak:#fdf4e5; --danger:#dc2626; --danger-weak:#fdeceb;
    --shadow:0 1px 2px rgba(16,24,40,.04),0 8px 24px -18px rgba(16,24,40,.28);
    --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;
  }
  *{box-sizing:border-box}
  html{-webkit-text-size-adjust:100%}
  body{margin:0;color:var(--text);min-height:100vh;
       background:
         radial-gradient(1200px 420px at 12% -10%,rgba(22,163,74,.10),transparent 60%),
         radial-gradient(900px 380px at 100% 0%,rgba(13,148,136,.08),transparent 55%),
         var(--bg);
       font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;}
  .wrap{max-width:980px;margin:0 auto;padding:22px 18px 56px}

  header{display:flex;align-items:center;gap:12px;flex-wrap:wrap;
         background:linear-gradient(135deg,rgba(255,255,255,.96),rgba(255,255,255,.82));
         border:1px solid var(--line);border-radius:16px;padding:14px 16px;margin-bottom:14px;
         box-shadow:var(--shadow);backdrop-filter:blur(8px)}
  .brand{display:flex;align-items:center;gap:11px;min-width:0}
  .logo{width:38px;height:38px;border-radius:12px;display:flex;align-items:center;justify-content:center;
        background:linear-gradient(145deg,var(--accent),var(--accent-2));color:#fff;
        font-weight:700;font-size:18px;letter-spacing:.5px;
        box-shadow:0 6px 16px -8px rgba(22,163,74,.75)}
  h1{font-size:19px;margin:0;font-weight:700;letter-spacing:.2px;line-height:1.2}
  .tagline{font-size:11px;color:var(--muted);letter-spacing:.5px;text-transform:uppercase;margin-top:2px}
  .ver{font-size:11px;color:var(--muted);font-family:var(--mono)}
  .pill{font-size:12px;padding:4px 11px;border-radius:999px;background:#eef1f5;color:var(--muted);
        border:1px solid transparent;white-space:nowrap}
  .pill.ok{background:var(--accent-weak);color:var(--accent-ink);border-color:#c9ecd7}
  .pill.warn{background:var(--warn-weak);color:var(--warn);border-color:#f3dfbe}
  .pill.err{background:var(--danger-weak);color:var(--danger);border-color:#f6cfcc}
  .grow{flex:1}

  .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:10px;margin-bottom:14px}
  .card{position:relative;background:var(--card);border:1px solid var(--line);border-radius:14px;
        padding:14px 15px 13px;min-height:82px;box-shadow:var(--shadow);overflow:hidden;
        transition:transform .16s ease,border-color .16s ease}
  .card::before{content:"";position:absolute;left:0;top:0;bottom:0;width:3px;
                background:linear-gradient(180deg,var(--accent),var(--accent-2));opacity:.55}
  .card:hover{transform:translateY(-1px);border-color:var(--line-strong)}
  .card .k{font-size:11.5px;color:var(--muted);margin-bottom:5px;letter-spacing:.2px}
  .card .v{font-size:15px;font-weight:650;word-break:break-all;letter-spacing:.1px}
  .card .v.small{font-size:13px;font-weight:550;font-family:var(--mono);overflow-wrap:anywhere}
  .card .sub{font-size:11px;color:var(--muted);font-family:var(--mono);margin-top:5px;overflow-wrap:anywhere}

  section{background:var(--card);border:1px solid var(--line);border-radius:14px;
          padding:16px 17px;margin-bottom:14px;box-shadow:var(--shadow)}
  section h2{font-size:12.5px;margin:0 0 13px;color:#414b57;font-weight:650;letter-spacing:.4px;
             display:flex;align-items:center;gap:8px}
  section h2::before{content:"";width:6px;height:6px;border-radius:2px;
                     background:linear-gradient(145deg,var(--accent),var(--accent-2))}
  .row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}

  button{font:inherit;border:1px solid var(--line-strong);background:#fff;color:var(--text);
         padding:8px 15px;border-radius:10px;cursor:pointer;font-weight:550;
         transition:background .15s,border-color .15s,transform .1s,box-shadow .15s}
  button:hover{border-color:#c3cad3;background:#fafbfc}
  button:active{transform:translateY(1px)}
  button.primary{background:linear-gradient(145deg,var(--accent),#128a44);border-color:transparent;color:#fff;
                 box-shadow:0 8px 18px -12px rgba(22,163,74,.9)}
  button.primary:hover{background:linear-gradient(145deg,#17ad50,#0f7d3e)}
  button.danger{color:var(--danger);border-color:#f2c7c4;background:#fff}
  button.danger:hover{background:#fdf2f1}
  button:disabled{opacity:.45;cursor:not-allowed;box-shadow:none;transform:none}
  button:focus-visible,input:focus-visible,select:focus-visible{outline:2px solid rgba(22,163,74,.35);outline-offset:2px}

  label{display:block;font-size:12px;color:var(--muted);margin-bottom:5px;font-weight:500}
  .fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:13px 14px}
  input,select{width:100%;font:inherit;padding:8px 11px;border:1px solid var(--line-strong);
                border-radius:9px;background:#fff;color:var(--text);transition:border-color .15s,box-shadow .15s}
  input:hover,select:hover{border-color:#c3cad3}
  input:focus,select:focus{outline:none;border-color:var(--accent);box-shadow:0 0 0 3px rgba(22,163,74,.13)}
  input.bad{border-color:var(--danger);box-shadow:0 0 0 3px rgba(220,38,38,.10)}
  .hint{font-size:12px;color:var(--muted);margin-top:7px;line-height:1.5}
  .hint.warn{color:var(--warn)}

  pre{background:#0e1218;color:#d7e0ea;border-radius:12px;padding:13px 15px;overflow:auto;
      font-family:var(--mono);font-size:12px;line-height:1.65;max-height:420px;margin:0;
      white-space:pre-wrap;word-break:break-all;border:1px solid #1d2530;
      box-shadow:inset 0 1px 0 rgba(255,255,255,.04)}
  code{font-family:var(--mono);background:#f0f3f7;padding:2px 6px;border-radius:6px;font-size:12px}
  .cmd{display:flex;gap:8px;align-items:center;margin-top:7px}
  .cmd code{flex:1;overflow:auto;white-space:nowrap;padding:9px 11px;border:1px solid var(--line);border-radius:9px}
  .cmd button{padding:7px 13px;font-size:12.5px;flex:none}

  .msg{font-size:12.5px;margin-top:11px;color:var(--muted);min-height:0}
  .msg.err{color:var(--danger)}
  .msg.ok{color:var(--accent-ink)}
  .alert{display:none;background:var(--danger-weak);border:1px solid #f3c9c6;color:#8f1d18;
         border-radius:12px;padding:12px 14px;margin-bottom:14px;font-size:13px}
  .alert .t{font-weight:650;margin-bottom:3px}
  .alert .d{font-family:var(--mono);font-size:12px;white-space:pre-wrap;word-break:break-all}
  .alert .row{margin-top:9px}

  .tabs{display:flex;gap:5px;flex-wrap:wrap;background:#f3f5f8;padding:4px;border-radius:11px;border:1px solid var(--line)}
  .tabs button{padding:5px 12px;font-size:12px;border:1px solid transparent;background:transparent;
               border-radius:8px;color:var(--muted);font-weight:550}
  .tabs button:hover{background:#fff;color:var(--text);border-color:transparent}
  .tabs button.on{background:#fff;color:var(--accent-ink);border-color:var(--line);
                  box-shadow:0 1px 2px rgba(16,24,40,.06);font-weight:650}
  .logbar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:11px}
  .logbar select{width:auto}
  .logbar input{width:auto;flex:1;min-width:130px}
  .logbar button{padding:7px 12px;font-size:12.5px}
  .logmeta{font-size:11px;color:var(--muted);font-family:var(--mono);margin-top:8px}
  .switch{display:flex;align-items:center;gap:7px;font-size:12px;color:var(--muted);margin:0}
  .switch input{width:auto;accent-color:var(--accent);margin:0}

  a{color:var(--accent)}
  .foot{text-align:center;font-size:11px;color:#9aa3af;margin-top:6px}

  @media (prefers-color-scheme:dark){
    :root{--bg:#0d1117;--card:#151b23;--text:#e7edf5;--muted:#8b98a9;--line:#232c38;
          --line-strong:#2d3947;--accent-weak:#11301f;--accent-ink:#6ee7a0;
          --warn-weak:#33240f;--danger-weak:#3a1919;--shadow:0 1px 2px rgba(0,0,0,.25),0 10px 30px -22px #000}
    body{background:
      radial-gradient(1100px 420px at 10% -10%,rgba(22,163,74,.16),transparent 60%),
      radial-gradient(900px 380px at 100% 0%,rgba(13,148,136,.12),transparent 55%),var(--bg)}
    header{background:linear-gradient(135deg,rgba(21,27,35,.96),rgba(21,27,35,.86))}
    button{background:#1a222c}
    button:hover{background:#202a36}
    input,select{background:#0f151d;color:var(--text)}
    .card .k,.tagline{color:var(--muted)}
    .tabs{background:#101720}
    .tabs button.on{background:#1d2733}
    .pill{background:#1d2530}
    button.danger{background:#1a222c}
    button.danger:hover{background:#2a1b1b}
    code{background:#1a222c}
    .alert{color:#ffb4ae}
  }
  @media (max-width:520px){
    .wrap{padding:14px 12px 40px}
    header{padding:12px 13px}
    .card{min-height:0;padding:12px 13px}
    .grid{grid-template-columns:1fr 1fr}
    section{padding:14px 13px}
    .cmd{flex-wrap:wrap}
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div class="brand">
      <span class="logo">R</span>
      <div>
        <h1>Redroid <span class="ver" id="ver"></span></h1>
        <div class="tagline">Android in Docker · fnOS</div>
      </div>
    </div>
    <span class="grow"></span>
    <span id="state" class="pill">读取中…</span>
    <span id="uptime" class="pill" style="display:none"></span>
    <span class="pill" id="updated">—</span>
  </header>

  <div class="alert" id="alert">
    <div class="t">应用中心有错误提示</div>
    <div class="d" id="alertText"></div>
    <div class="row">
      <button id="errLog">看日志</button>
      <button id="errClear">清除提示</button>
    </div>
  </div>

  <div class="grid">
    <div class="card"><div class="k">ADB 地址</div><div class="v small" id="adb">—</div><div class="sub" id="adbState">—</div></div>
    <div class="card"><div class="k">镜像</div><div class="v small" id="image">—</div><div class="sub" id="imagerepo"></div></div>
    <div class="card"><div class="k">GPU / 分辨率</div><div class="v small" id="gpu">—</div><div class="sub" id="dpi"></div></div>
    <div class="card"><div class="k">CPU / 内存</div><div class="v small" id="load">—</div><div class="sub" id="mem"></div></div>
    <div class="card"><div class="k">binder / 渲染</div><div class="v" id="binder">—</div><div class="sub" id="dri">—</div></div>
    <div class="card"><div class="k">安卓数据盘</div><div class="v small" id="data">—</div><div class="sub" id="dataSub">—</div></div>
    <div class="card"><div class="k">Docker</div><div class="v small" id="docker">—</div><div class="sub" id="dockerSub"></div></div>
    <div class="card"><div class="k">控制台</div><div class="v small" id="panel">—</div><div class="sub" id="panelSub"></div></div>
  </div>

  <section>
    <h2>控制</h2>
    <div class="row">
      <button class="primary" data-act="start">启动</button>
      <button data-act="restart">重启</button>
      <button class="danger" data-act="stop">停止</button>
    </div>
    <div class="msg" id="msg"></div>
  </section>

  <section>
    <h2>连接这台安卓</h2>
    <div class="hint" style="margin-top:0">电脑上先 <code>adb connect &lt;地址&gt;</code>，投屏用 scrcpy（Windows / macOS 都能装）。</div>
    <div class="cmd"><code id="adbcmd">adb connect —</code><button data-copy="adbcmd">复制</button></div>
    <div class="cmd"><code id="scrcpy">scrcpy --tcpip=— --no-audio</code><button data-copy="scrcpy">复制</button></div>
    <div class="hint">第一次连接要在盒子上点「允许 USB 调试」。MAA 这类工具直接在设置里填上面的 ADB 地址即可。</div>
  </section>

  <section>
    <h2>参数（保存即重建容器，安卓数据保留）</h2>
    <div class="fields">
      <div>
        <label>镜像版本</label>
        <select id="f_image_tag">
          <option value="13.0.0_ndk_ChromeOS">13.0.0 NDK（ChromeOS · 推荐）</option>
          <option value="12.0.0_ndk_ChromeOS">12.0.0 NDK（ChromeOS）</option>
          <option value="15.0.0_ndk_AVD">15.0.0 NDK（AVD）</option>
          <option value="12.0.0_houdini_WSA">12.0.0 Houdini（WSA）</option>
          <option value="13.0.0_houdini_ChromeOS">13.0.0 Houdini（ChromeOS）</option>
          <option value="custom">自定义…</option>
        </select>
      </div>
      <div id="customTag" style="display:none">
        <label>自定义镜像版本</label>
        <input id="f_image_tag_custom" placeholder="13.0.0_ndk_ChromeOS">
        <div class="hint">只能包含字母、数字、点、下划线和短横线。</div>
      </div>
      <div><label>加速前缀（留空用 docker.io）</label><input id="f_image_prefix" placeholder="docker.1ms.run"></div>
      <div>
        <label>GPU 模式</label>
        <select id="f_gpu_mode">
          <option value="auto">自动</option>
          <option value="host">host（核显直通）</option>
          <option value="guest">guest（软件渲染）</option>
        </select>
      </div>
      <div><label>ADB 端口</label><input id="f_adb_port" inputmode="numeric" placeholder="5555"></div>
      <div>
        <label>分辨率</label>
        <select id="f_resolution">
          <option value="1280x720">1280x720（默认·横屏）</option>
          <option value="720x1280">720x1280</option>
          <option value="1080x1920">1080x1920</option>
          <option value="1920x1080">1920x1080</option>
          <option value="custom">自定义…</option>
        </select>
      </div>
      <div id="customRes" style="display:none">
        <label>自定义分辨率</label>
        <div class="row" style="flex-wrap:nowrap">
          <input id="f_width" inputmode="numeric" placeholder="宽">
          <span style="color:var(--muted)">x</span>
          <input id="f_height" inputmode="numeric" placeholder="高">
        </div>
      </div>
      <div><label>DPI（留空用镜像默认）</label><input id="f_dpi" inputmode="numeric" placeholder="例如 320"></div>
      <div><label>显示帧率 FPS（留空自动）</label><input id="f_fps" inputmode="numeric" placeholder="例如 60"></div>
      <div><label>内存限制（留空不限制）</label><input id="f_mem_limit" placeholder="例如 4g 或 2048m"></div>
      <div><label>额外启动参数</label><input id="f_extra_props" placeholder="ro.xxx=1 ..."></div>
      <div>
        <label>应用 ABI</label>
        <div class="hint">固定使用镜像原生 ABI（x86_64 / arm64-v8a / x86 / armeabi-v7a）。1.0.7 起不再提供「仅保留 arm64-v8a」：该模式下系统预置应用会请求 x86_64 进程，而 zygote 没有对应 socket，会引发崩溃循环并让 adb 失联。</div>
      </div>
      <div>
        <label>ZFS 兼容（ext4 数据镜像）</label>
        <label class="switch"><input type="checkbox" id="f_data_img_enable"> 启用（数据落在 android/data.img）</label>
        <div class="hint">飞牛数据盘多为 ZFS，直接 bind 目录会让安卓起不来，故默认开启：先做 ext4 稀疏镜像，容器内 loop 挂到 /data。关闭后直接把应用目录的 data bind 成 /data，只适合 ext4/btrfs/xfs 等普通文件系统。切换模式不会自动迁移已有数据。</div>
      </div>
      <div>
        <label>安卓数据盘（GB）</label>
        <input id="f_data_size_gb" inputmode="numeric" placeholder="16">
        <div class="hint" id="dataHint"></div>
      </div>
      <div>
        <label>桌面控制台</label>
        <label class="switch"><input type="checkbox" id="f_panel_enable"> 启用（关闭后需手改配置恢复）</label>
      </div>
    </div>
    <div class="row" style="margin-top:12px">
      <button class="primary" id="save">保存并重建</button>
      <span class="hint" style="margin:0">保存会写配置并重启容器，通常需要十几秒。</span>
    </div>
    <div class="msg" id="cmsg"></div>
  </section>

  <section>
    <h2>游戏 / 应用一键安装</h2>
    <div class="hint" style="margin-top:0">安装包下载到 <code id="apkdir">—</code>，也可以自己把 APK 放进去（文件名含 <code>碧蓝 / blhx / azur</code> 或 <code>明日方舟 / arknights</code>）再点安装。装完会出现在安卓桌面。</div>
    <div class="cmd"><code>碧蓝航线 <span class="hint" style="margin:0">com.bilibili.azurlane</span></code><button data-game="azurlane">安装</button></div>
    <div class="cmd"><code>明日方舟 <span class="hint" style="margin:0">com.hypergryph.arknights</span></code><button data-game="arknights">安装</button></div>
    <div style="margin-top:10px">
      <label>APK 直链（可选，留空用内置来源）</label>
      <input id="f_apk_url" placeholder="https://…/game.apk">
      <div class="hint">碧蓝航线官网没有固定直链，内置来源多半解析不到 APK，建议从可信渠道拿到直链填这里，或把文件放进上面的目录。</div>
    </div>
    <div style="margin-top:12px;border-top:1px dashed var(--line-strong);padding-top:10px">
      <label>安装任意 APK</label>
      <div class="cmd" style="margin-top:6px">
        <select id="f_apk_file"><option value="">（apk 目录里的安装包）</option></select>
        <button data-custom="file">安装选中</button>
      </div>
      <div class="cmd" style="margin-top:6px">
        <input id="f_apk_custom_url" placeholder="任意 APK 直链 https://…/app.apk">
        <button data-custom="url">安装直链</button>
      </div>
      <div class="hint" id="apkhint">把 APK 放进上面的目录，点「刷新列表」后选中即可安装。</div>
      <button class="ghost" id="b_apk_refresh" style="margin-top:6px">刷新列表</button>
    </div>
    <div class="msg" id="gmsg"></div>
  </section>

  <section>
    <h2>日志</h2>
    <div class="logbar">
      <div class="tabs" id="logTabs">
        <button data-src="app" class="on">应用</button>
        <button data-src="panel">控制台</button>
        <button data-src="docker">容器</button>
        <button data-src="install">安装</button>
      </div>
      <span class="grow"></span>
      <select id="logLines">
        <option value="100">100 行</option>
        <option value="200" selected>200 行</option>
        <option value="500">500 行</option>
        <option value="1000">1000 行</option>
        <option value="2000">2000 行</option>
      </select>
      <input id="logGrep" placeholder="过滤关键词">
      <label class="switch"><input type="checkbox" id="logAuto" checked> 自动刷新</label>
      <button id="logReload">刷新</button>
      <button id="logDownload">下载</button>
    </div>
    <pre id="log">加载中…</pre>
    <div class="logmeta" id="logMeta"></div>
  </section>
</div>

<script>
(function () {
  var BASE = "__BASE__";
  var S = { lastData: {} };
  var dirty = false;
  var logSource = "app";
  var pollTimer = null;
  var logTimer = null;
  var STATE_TEXT = {
    running: ["运行中", "ok"], starting: ["启动中…", "warn"],
    stopped: ["已停止", "warn"], absent: ["未创建", ""],
    pulling: ["正在拉取镜像…", "warn"], loading: ["正在导入镜像…", "warn"],
    paused: ["已暂停", "warn"], error: ["启动失败", "err"],
    nodocker: ["Docker 不可用", "err"]
  };

  function api(p) { return BASE + p; }
  function $(id) { return document.getElementById(id); }
  function text(el, v) { if (el && el.textContent !== String(v)) el.textContent = String(v); }

  function postJSON(path, body) {
    return fetch(api(path), {
      method: "POST", cache: "no-store",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {})
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (j) {
        if (!r.ok) { j._http = r.status; throw j; }
        return j;
      });
    });
  }

  function render(d) {
    S = d;
    text($("ver"), "v" + (d.version || ""));
    var st = STATE_TEXT[d.state] || [d.state, ""];
    $("state").textContent = st[0];
    $("state").className = "pill " + st[1];
    text($("updated"), "更新于 " + new Date().toLocaleTimeString());

    if (d.uptime) {
      $("uptime").style.display = "";
      text($("uptime"), "已运行 " + d.uptime);
    } else {
      $("uptime").style.display = "none";
    }

    text($("adb"), d.adb_target || "—");
    text($("adbState"), d.adb_listening ? "端口已监听" : "端口未监听");
    $("adbState").style.color = d.adb_listening ? "var(--accent)" : "var(--muted)";

    var img = d.image || "";
    var cut = img.lastIndexOf(":");
    var repo = cut > 0 ? img.slice(0, cut) : "";
    var tag = cut > 0 ? img.slice(cut + 1) : img;
    text($("image"), tag + (d.image_present ? "" : "（未下载）"));
    text($("imagerepo"), repo);

    text($("gpu"), (d.gpu_effective || "auto") + " · " + (d.resolution || ""));
    renderGames(d);
    var fpsText = (d.fps && d.fps !== "镜像默认") ? (d.fps + " FPS") : "FPS 自动";
    text($("dpi"), "DPI " + (d.dpi || "—") + " · " + fpsText +
      " · 内存 " + (d.mem_limit || "—") + (d.abi_arm64_only ? " · ABI arm64" : ""));

    if (d.state === "running") {
      text($("load"), (d.cpu || "—") + " CPU");
      text($("mem"), (d.mem || "—") + (d.mem_perc ? " · " + d.mem_perc : ""));
    } else {
      text($("load"), "—");
      text($("mem"), "容器未运行");
    }

    text($("binder"), d.binder ? "正常" : "缺失");
    $("binder").style.color = d.binder ? "" : "var(--danger)";
    text($("dri"), d.dri ? "renderD128 正常" : "renderD128 缺失");

    var data = d.data || {};
    if (data.enabled === false) {
      text($("data"), "直连目录");
      text($("dataSub"), "ext4 镜像已关闭 · 磁盘剩余 " + (data.disk_free || "—"));
    } else {
      text($("data"), data.exists ? (data.size_gb + " GB") : "尚未创建");
      text($("dataSub"), data.exists
        ? ("ext4 镜像 · 占用 " + (data.image_alloc || "—") + " · 磁盘剩余 " + (data.disk_free || "—"))
        : ("首次启动创建 · 磁盘剩余 " + (data.disk_free || "—")));
    }

    text($("docker"), d.docker ? (d.docker_version || "可用") : "不可用");
    text($("dockerSub"), d.detail || "");

    var panel = d.panel || {};
    text($("panel"), panel.enabled ? "运行中" : "已禁用");
    text($("panelSub"), panel.enabled ? ("PID " + (panel.pid || "—") + " · " + (panel.uptime || "")) : "");

    text($("adbcmd"), "adb connect " + (d.adb_target || "—"));
    text($("scrcpy"), "scrcpy --tcpip=" + (d.adb_target || "—") + " --no-audio --max-size 1080");

    if (d.last_error) {
      $("alert").style.display = "block";
      text($("alertText"), d.last_error);
    } else {
      $("alert").style.display = "none";
    }

    if (d.operation && d.operation.finished === null) {
      text($("msg"), "正在" + opLabel(d.operation.action) + "（" + (d.operation.elapsed_h || "") + "）…");
    }

    if (!dirty) fillConfig(d.conf || {}, data);
    renderButtons(d);
  }

  function opLabel(a) {
    return a === "start" ? "启动" : a === "stop" ? "停止" : "重启";
  }

  function renderGames(d) {
    var g = d.games || {};
    var ins = d.install || {};
    var running = d.state === "running";
    var busy = ins.state === "downloading" || ins.state === "installing";
    text($("apkdir"), d.apk_dir || "—");
    document.querySelectorAll("button[data-game]").forEach(function (b) {
      var k = b.getAttribute("data-game");
      var info = g[k] || {};
      var done = info.installed === true;
      b.disabled = !running || busy;
      b.textContent = done ? "重新安装" : "安装";
      b.title = done ? "已安装，点此用新包覆盖安装" : "";
    });
    var sel = $("f_apk_file");
    if (sel) {
      var keep = sel.value;
      var files = d.apk_files || [];
      sel.innerHTML = "";
      var opt0 = document.createElement("option");
      opt0.value = ""; opt0.textContent = files.length ? "（选一个安装包）" : "（apk 目录里还没有 .apk）";
      sel.appendChild(opt0);
      files.forEach(function (f) {
        var o = document.createElement("option");
        o.value = f.name;
        o.textContent = f.name + " · " + (f.size_text || "");
        if (f.name === keep) o.selected = true;
        sel.appendChild(o);
      });
      text($("apkhint"), files.length ? "目录里 " + files.length + " 个安装包，选一个点「安装选中」。" :
        "apk 目录里还没有 .apk，放进文件后点「刷新列表」。");
    }
    document.querySelectorAll("button[data-custom]").forEach(function (b) {
      b.disabled = !running || busy;
    });
    var gm = $("gmsg");
    if (busy) {
      gm.className = "msg";
      var pct = ins.percent ? " · " + ins.percent + "%" : "";
      text(gm, (ins.message || "安装中") + pct);
    } else if (ins.state === "done") {
      gm.className = "msg ok";
      text(gm, ins.message || "安装完成");
    } else if (ins.state === "error") {
      gm.className = "msg err";
      text(gm, ins.message || "安装失败");
    } else {
      gm.className = "msg";
      text(gm, running ? "选一个游戏点安装。首次要下 1–2GB，慢一点。" : "安卓未运行，启动后才能安装。");
    }
  }

  function renderButtons(d) {
    var running = d.state === "running";
    var busy = d.state === "starting" || d.state === "pulling" || d.state === "loading" ||
               (d.operation && d.operation.finished === null);
    document.querySelectorAll("button[data-act]").forEach(function (b) {
      var a = b.getAttribute("data-act");
      b.disabled = busy || (a === "start" && running) || (a === "stop" && !running);
    });
  }

  function fillConfig(c, data) {
    var tag = c.IMAGE_TAG || "13.0.0_ndk_ChromeOS";
    var tagSel = $("f_image_tag");
    var tagFound = false;
    for (var t = 0; t < tagSel.options.length; t++) {
      if (tagSel.options[t].value === tag) { tagFound = true; break; }
    }
    if (tagFound) {
      tagSel.value = tag;
      $("customTag").style.display = "none";
      $("f_image_tag_custom").value = "";
    } else {
      tagSel.value = "custom";
      $("customTag").style.display = "";
      $("f_image_tag_custom").value = tag;
    }
    $("f_image_prefix").value = c.IMAGE_PREFIX || "";
    $("f_gpu_mode").value = c.GPU_MODE || "auto";
    $("f_adb_port").value = c.ADB_PORT || "5555";
    $("f_dpi").value = c.DPI || "";
    $("f_fps").value = c.FPS || "";
    $("f_mem_limit").value = c.MEM_LIMIT || "";
    $("f_extra_props").value = c.EXTRA_PROPS || "";
    $("f_data_size_gb").value = c.DATA_SIZE_GB || (data && data.size_gb) || "16";
    $("f_data_img_enable").checked = String(c.DATA_IMG_ENABLE == null ? "1" : c.DATA_IMG_ENABLE) === "1";
    $("f_panel_enable").checked = (c.PANEL_ENABLE || "1") === "1";

    var res = (c.WIDTH && c.HEIGHT) ? c.WIDTH + "x" + c.HEIGHT : "1280x720";
    var sel = $("f_resolution");
    var found = false;
    for (var i = 0; i < sel.options.length; i++) {
      if (sel.options[i].value === res) { found = true; break; }
    }
    if (found) {
      sel.value = res;
      $("customRes").style.display = "none";
    } else {
      sel.value = "custom";
      $("customRes").style.display = "";
      $("f_width").value = c.WIDTH || "";
      $("f_height").value = c.HEIGHT || "";
    }

    S.lastData = data || {};
    refreshDataHint();
    dirty = false;
  }

  function refreshDataHint() {
    var data = S.lastData || {};
    if (!$("f_data_img_enable").checked) {
      text($("dataHint"), "当前为直连目录模式，容量由所在文件系统决定，此项在重新开启 ext4 镜像后生效");
      $("dataHint").className = "hint warn";
    } else if (data && data.exists) {
      text($("dataHint"), "已创建 " + (data.size_gb ? data.size_gb + "GB" : "") + "，改大后重建会自动扩容（保留数据），不支持缩小");
      $("dataHint").className = "hint warn";
    } else {
      text($("dataHint"), "首次创建时生效，默认 16GB");
      $("dataHint").className = "hint";
    }
  }

  function poll() {
    fetch(api("/api/status"), { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(render)
      .catch(function () {
        $("state").textContent = "控制台无响应";
        $("state").className = "pill err";
      })
      .then(function () {
        clearTimeout(pollTimer);
        var inst = S && S.install;
        var fast = S && (S.state === "starting" || S.state === "pulling" ||
                         S.state === "loading" || (S.operation && S.operation.finished === null) ||
                         (inst && (inst.state === "downloading" || inst.state === "installing")));
        pollTimer = setTimeout(poll, fast ? 1500 : 4000);
      });
  }

  function act(name) {
    if (name === "stop" && !confirm("停止会关掉安卓容器（数据保留）。继续？")) return;
    $("msg").className = "msg";
    text($("msg"), "正在" + opLabel(name) + "…");
    document.querySelectorAll("button[data-act]").forEach(function (b) { b.disabled = true; });
    postJSON("/api/action", { action: name })
      .then(function (j) {
        $("msg").className = "msg ok";
        text($("msg"), j.detail || "已提交");
      })
      .catch(function (j) {
        if (j && j._http) {
          $("msg").className = "msg err";
          text($("msg"), "失败：" + (j.error || j.detail || j._http));
        } else {
          $("msg").className = "msg";
          text($("msg"), "控制台正在重启，稍后自动刷新…");
        }
      })
      .then(function () { setTimeout(poll, 900); });
  }

  function imageTagValue() {
    var v = $("f_image_tag").value;
    if (v !== "custom") return v;
    return $("f_image_tag_custom").value.trim();
  }

  function resolutionValue() {
    var v = $("f_resolution").value;
    if (v !== "custom") return v;
    var w = $("f_width").value.trim();
    var h = $("f_height").value.trim();
    if (!/^\d{2,5}$/.test(w) || !/^\d{2,5}$/.test(h)) return "";
    return w + "x" + h;
  }

  function validate(body) {
    var bad = null;
    document.querySelectorAll(".bad").forEach(function (e) { e.classList.remove("bad"); });
    function fail(id, msg) {
      $(id).classList.add("bad");
      if (!bad) bad = msg;
    }
    if (!/^[A-Za-z0-9._-]{1,80}$/.test(body.image_tag)) fail($("f_image_tag").value === "custom" ? "f_image_tag_custom" : "f_image_tag", "镜像版本格式不正确。");
    if (!/^\d{2,5}$/.test(body.adb_port) || +body.adb_port < 1024 || +body.adb_port > 65535) fail("f_adb_port", "ADB 端口必须是 1024–65535。");
    if (!body.resolution) fail("f_resolution", "自定义分辨率需填宽和高。");
    if (body.dpi && (!/^\d{2,3}$/.test(body.dpi) || +body.dpi < 120 || +body.dpi > 640)) fail("f_dpi", "DPI 需在 120–640 之间。");
    if (body.fps && (!/^\d{1,3}$/.test(body.fps) || +body.fps < 1 || +body.fps > 240)) fail("f_fps", "帧率需在 1–240 之间。");
    if (body.mem_limit && !/^[1-9]\d{0,3}[mg]$/.test(body.mem_limit)) fail("f_mem_limit", "内存限制格式如 4g 或 2048m。");
    if (body.data_img_enable !== "0" &&
        (!/^\d{1,3}$/.test(body.data_size_gb) || +body.data_size_gb < 4 || +body.data_size_gb > 256)) fail("f_data_size_gb", "数据盘大小需在 4–256 GB。");
    return bad;
  }

  $("save").addEventListener("click", function () {
    var body = {
      image_tag: imageTagValue(),
      image_prefix: $("f_image_prefix").value.trim(),
      gpu_mode: $("f_gpu_mode").value,
      adb_port: $("f_adb_port").value.trim(),
      resolution: resolutionValue(),
      dpi: $("f_dpi").value.trim(),
      fps: $("f_fps").value.trim(),
      mem_limit: $("f_mem_limit").value.trim().toLowerCase(),
      extra_props: $("f_extra_props").value.trim(),
      abi_arm64_only: "0",
      data_size_gb: $("f_data_size_gb").value.trim(),
      data_img_enable: $("f_data_img_enable").checked ? "1" : "0",
      panel_enable: $("f_panel_enable").checked ? "1" : "0"
    };
    var bad = validate(body);
    if (bad) {
      $("cmsg").className = "msg err";
      text($("cmsg"), bad);
      return;
    }
    var wasImg = !S.conf || String(S.conf.DATA_IMG_ENABLE == null ? "1" : S.conf.DATA_IMG_ENABLE) === "1";
    if (wasImg && body.data_img_enable === "0" &&
        !confirm("关闭 ext4 数据镜像后，安卓数据会直接落在应用目录的 data 下；若该目录在 ZFS 上，安卓将无法启动，且原 data.img 中的数据不会自动迁移。继续？")) {
      $("f_data_img_enable").checked = true;
      refreshDataHint();
      return;
    }
    var wasPanel = S.conf && (S.conf.PANEL_ENABLE || "1") === "1";
    if (wasPanel && body.panel_enable === "0" &&
        !confirm("关闭控制台后，桌面图标将无法打开；需要手动编辑 redroid.conf 才能恢复。继续？")) {
      $("f_panel_enable").checked = true;
      return;
    }
    $("save").disabled = true;
    $("cmsg").className = "msg";
    text($("cmsg"), "保存中，容器会按新参数重建…");
    postJSON("/api/config", body)
      .then(function (j) {
        $("cmsg").className = "msg ok";
        var msg = "已保存，正在按新参数重建容器。";
        if (j.warnings && j.warnings.length) msg += " 注意：" + j.warnings.join(" ");
        text($("cmsg"), msg);
        dirty = false;
      })
      .catch(function (j) {
        $("cmsg").className = "msg err";
        var msg = (j && (j.error || j.detail)) || "保存失败";
        if (j && j.errors) {
          Object.keys(j.errors).forEach(function (k) {
            var el = $("f_" + k);
            if (el) el.classList.add("bad");
          });
        }
        text($("cmsg"), "保存失败：" + msg);
      })
      .then(function () {
        $("save").disabled = false;
        setTimeout(poll, 900);
      });
  });

  $("f_image_tag").addEventListener("change", function () {
    var custom = this.value === "custom";
    $("customTag").style.display = custom ? "" : "none";
    if (custom) $("f_image_tag_custom").value = this.getAttribute("data-last") || "";
    else this.setAttribute("data-last", $("f_image_tag_custom").value.trim());
    dirty = true;
  });

  $("f_resolution").addEventListener("change", function () {
    var custom = this.value === "custom";
    $("customRes").style.display = custom ? "" : "none";
    dirty = true;
  });

  ["f_image_tag_custom", "f_image_prefix", "f_adb_port", "f_dpi", "f_fps", "f_mem_limit",
   "f_extra_props", "f_data_size_gb", "f_width", "f_height"].forEach(function (id) {
    $(id).addEventListener("input", function () { dirty = true; this.classList.remove("bad"); });
  });
  ["f_gpu_mode", "f_panel_enable", "f_data_img_enable"].forEach(function (id) {
    $(id).addEventListener("change", function () {
      dirty = true;
      if (id === "f_data_img_enable") refreshDataHint();
    });
  });

  document.querySelectorAll("button[data-act]").forEach(function (b) {
    b.addEventListener("click", function () { act(b.getAttribute("data-act")); });
  });

  function submitInstall(btn, payload) {
    btn.disabled = true;
    $("gmsg").className = "msg";
    text($("gmsg"), "正在提交安装…");
    postJSON("/api/game/install", payload)
      .then(function (j) {
        $("gmsg").className = "msg ok";
        text($("gmsg"), j.detail || "已开始安装");
        poll();
      })
      .catch(function (j) {
        $("gmsg").className = "msg err";
        text($("gmsg"), (j && (j.detail || j.error)) || "提交失败");
        btn.disabled = false;
      });
  }

  document.querySelectorAll("button[data-game]").forEach(function (b) {
    b.addEventListener("click", function () {
      var k = b.getAttribute("data-game");
      var url = ($("f_apk_url") && $("f_apk_url").value.trim()) || "";
      submitInstall(b, { game: k, url: url });
    });
  });

  document.querySelectorAll("button[data-custom]").forEach(function (b) {
    b.addEventListener("click", function () {
      if (b.getAttribute("data-custom") === "file") {
        var f = ($("f_apk_file") && $("f_apk_file").value) || "";
        if (!f) {
          $("gmsg").className = "msg err";
          text($("gmsg"), "先在列表里选一个 APK，或把文件放进 apk 目录后点刷新");
          return;
        }
        submitInstall(b, { game: "custom", file: f });
      } else {
        var u = ($("f_apk_custom_url") && $("f_apk_custom_url").value.trim()) || "";
        if (!u) {
          $("gmsg").className = "msg err";
          text($("gmsg"), "请填写 APK 直链");
          return;
        }
        submitInstall(b, { game: "custom", url: u });
      }
    });
  });

  var bref = $("b_apk_refresh");
  if (bref) bref.addEventListener("click", function () { poll(); });

  document.querySelectorAll("button[data-copy]").forEach(function (b) {
    b.addEventListener("click", function () {
      var t = $(b.getAttribute("data-copy")).textContent;
      if (navigator.clipboard) navigator.clipboard.writeText(t);
      var old = b.textContent;
      b.textContent = "已复制";
      setTimeout(function () { b.textContent = old; }, 1200);
    });
  });

  $("errClear").addEventListener("click", function () {
    postJSON("/api/clear-error").then(function () {
      $("alert").style.display = "none";
      poll();
    }).catch(function () {});
  });
  $("errLog").addEventListener("click", function () {
    logSource = "app";
    syncTabs();
    $("log").scrollIntoView({ behavior: "smooth", block: "center" });
    loadLog();
  });

  function syncTabs() {
    document.querySelectorAll("#logTabs button").forEach(function (b) {
      b.classList.toggle("on", b.getAttribute("data-src") === logSource);
    });
  }

  function loadLog() {
    var lines = $("logLines").value;
    var grep = $("logGrep").value.trim();
    var url = "/api/log?source=" + encodeURIComponent(logSource) +
              "&lines=" + encodeURIComponent(lines) +
              "&grep=" + encodeURIComponent(grep);
    fetch(api(url), { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        $("log").textContent = j.log || "(空)";
        var m = j.meta || {};
        var size = m.bytes ? (m.bytes > 1048576 ? (m.bytes / 1048576).toFixed(1) + " MB" : Math.ceil(m.bytes / 1024) + " KB") : "0";
        var bits = [j.label || j.source, "最近 " + (j.lines || lines) + " 行", "文件 " + size];
        if (m.matched !== undefined && grep) bits.push("匹配 " + m.matched + " 行");
        if (m.truncated) bits.push("仅扫描尾部 768KB");
        text($("logMeta"), bits.join(" · "));
      })
      .catch(function () {
        $("log").textContent = "(日志读取失败，控制台可能正在重启)";
        text($("logMeta"), "");
      });
  }

  document.querySelectorAll("#logTabs button").forEach(function (b) {
    b.addEventListener("click", function () {
      logSource = b.getAttribute("data-src");
      syncTabs();
      loadLog();
    });
  });
  ["logLines", "logGrep"].forEach(function (id) {
    $(id).addEventListener("change", loadLog);
    $(id).addEventListener("keydown", function (e) { if (e.key === "Enter") loadLog(); });
  });
  $("logReload").addEventListener("click", loadLog);
  $("logDownload").addEventListener("click", function () {
    var lines = $("logLines").value;
    var grep = $("logGrep").value.trim();
    window.location.href = api("/api/log/download?source=" + encodeURIComponent(logSource) +
                               "&lines=" + encodeURIComponent(lines) +
                               "&grep=" + encodeURIComponent(grep));
  });

  function logTick() {
    clearTimeout(logTimer);
    if ($("logAuto").checked && document.visibilityState === "visible") loadLog();
    logTimer = setTimeout(logTick, 5000);
  }

  poll();
  loadLog();
  logTick();
})();
</script>
</body>
</html>
"""


def main(argv=None):
    global VERSION
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", default="")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--conf", required=True)
    ap.add_argument("--var", required=True)
    ap.add_argument("--dest", required=True)
    ap.add_argument("--container", default="redroid-fnos")
    ap.add_argument("--version", default=VERSION)
    args = ap.parse_args(argv)

    VERSION = args.version or VERSION

    state = State(args)

    if args.socket:
        if UnixServer is None:
            print("this platform has no unix stream socket support", file=sys.stderr)
            return 2
        sock_dir = os.path.dirname(args.socket)
        os.makedirs(sock_dir, exist_ok=True)
        try:
            os.unlink(args.socket)
        except FileNotFoundError:
            pass
        srv = UnixServer(args.socket, Handler)
        try:
            os.chmod(args.socket, 0o666)
        except OSError:
            pass
        where = args.socket
    elif args.port:
        srv = TcpServer(("127.0.0.1", args.port), Handler)
        where = f"127.0.0.1:{args.port}"
    else:
        print("need --socket or --port", file=sys.stderr)
        return 2

    srv.app_state = state  # type: ignore[attr-defined]
    print(f"panel listening on {where} (conf={args.conf})", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
