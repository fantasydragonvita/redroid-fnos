#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""redroid-fnos 控制台。

跑在飞牛统一网关后面（unix socket），只依赖 Python 标准库：
  GET  /            控制台页面
  GET  /api/status  容器/镜像/驱动状态
  GET  /api/log     应用日志尾部
  POST /api/action  {action: start|stop|restart}
  POST /api/config  保存参数并重建容器

所有动作都委托给 cmd/main 执行 —— 起停逻辑只有一份，避免面板和生命周期脚本
各自实现一套、改了一处忘另一处。
"""

import argparse
import json
import os
import re
import socket
import socketserver
import subprocess
import sys
import threading
import traceback
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler

APPNAME = os.environ.get("REDROID_APPNAME", "redroid-fnos")
MAIN = os.environ.get("REDROID_MAIN", "")

CONF_KEYS = ("IMAGE_TAG", "IMAGE_PREFIX", "GPU_MODE", "ADB_PORT",
             "WIDTH", "HEIGHT", "DPI", "EXTRA_PROPS", "MEM_LIMIT", "PANEL_ENABLE")

DEFAULTS = {
    "IMAGE_TAG": "13.0.0_ndk_ChromeOS",
    "IMAGE_PREFIX": "",
    "GPU_MODE": "auto",
    "ADB_PORT": "5555",
    "WIDTH": "",
    "HEIGHT": "",
    "DPI": "",
    "EXTRA_PROPS": "",
    "MEM_LIMIT": "",
    "PANEL_ENABLE": "1",
}

ROUTES = ("/app/" + APPNAME,)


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
                m = re.match(r'^\s*([A-Z_]+)\s*=\s*"(.*)"\s*$', line)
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


def human_uptime(iso):
    """docker 的 StartedAt（2026-11-28T05:37:57.123456789Z）→ 中文时长。"""
    if not iso:
        return ""
    try:
        clean = re.sub(r"\.\d+", "", iso).replace("Z", "")
        started = datetime.strptime(clean, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        secs = int((datetime.now(timezone.utc) - started).total_seconds())
    except Exception:  # noqa: BLE001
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


# ---------------------------------------------------------------- 状态
class State:
    def __init__(self, args):
        self.args = args

    def status(self):
        conf = read_conf(self.args.conf)
        port = conf.get("ADB_PORT") or "5555"

        rc, out, _ = run(["docker", "ps", "-a", "--filter",
                          f"name=^{self.args.container}$", "--format", "{{.State}}"])
        docker_ok = rc == 0
        docker_state = out.strip().splitlines()[0] if out.strip() else ""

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
        elif docker_state:
            state = "stopped"
        elif marker in ("pulling", "loading"):
            state = marker
        elif marker == "error":
            state = "error"
        else:
            state = "absent"

        image_present = False
        if docker_ok:
            rc2, _, _ = run(["docker", "image", "inspect", image_ref(conf)])
            image_present = rc2 == 0

        uptime = ""
        if docker_state == "running":
            _, started, _ = run(["docker", "inspect", "--format",
                                 "{{.State.StartedAt}}", self.args.container])
            uptime = human_uptime(started)

        ip = host_ip()
        return {
            "state": state,
            "container": self.args.container,
            "image": image_ref(conf),
            "image_present": image_present,
            "adb_port": port,
            "adb_target": f"{ip}:{port}" if ip else f"<飞牛IP>:{port}",
            "gpu_mode": conf.get("GPU_MODE") or "auto",
            "resolution": (f"{conf['WIDTH']}x{conf['HEIGHT']}"
                           if conf.get("WIDTH") and conf.get("HEIGHT") else "镜像默认"),
            "uptime": uptime,
            "binder": os.path.exists("/dev/binder"),
            "dri": os.path.exists("/dev/dri/renderD128"),
            "docker": docker_ok,
            "python": sys.version.split()[0],
            "conf": conf,
        }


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

    def send_payload(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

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

    # ---- 路由 ----
    def do_GET(self):  # noqa: N802
        path = self.norm(self.path)
        if path in ("/", "/index.html"):
            return self.send_payload(200, PAGE, "text/html; charset=utf-8")
        if path == "/api/status":
            try:
                return self.send_json(self.state.status())
            except Exception:  # noqa: BLE001
                return self.send_json({"state": "error", "detail": traceback.format_exc()[-800:]}, 500)
        if path == "/api/log":
            lines = 120
            qs = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            if qs.get("lines"):
                try:
                    lines = max(10, min(500, int(qs["lines"][0])))
                except ValueError:
                    pass
            return self.send_json({"log": tail(os.path.join(self.args.var, "info.log"), lines)})
        return self.send_json({"error": "not found", "path": path}, 404)

    def do_POST(self):  # noqa: N802
        path = self.norm(self.path)
        if path == "/api/action":
            payload = self.read_json()
            action = str(payload.get("action") or "").strip()
            if action not in ("start", "stop", "restart"):
                return self.send_json({"ok": False, "error": "unknown action"}, 400)
            ok, msg = launch_main(action)
            return self.send_json({"ok": ok, "action": action, "detail": msg}, 200 if ok else 500)

        if path == "/api/config":
            payload = self.read_json()
            if not isinstance(payload, dict):
                return self.send_json({"ok": False, "error": "bad payload"}, 400)

            env = dict(os.environ)
            mapping = {
                "image_tag": "wizard_image_tag",
                "image_prefix": "wizard_image_prefix",
                "gpu_mode": "wizard_gpu_mode",
                "adb_port": "wizard_adb_port",
                "resolution": "wizard_resolution",
                "extra_props": "wizard_extra_props",
            }
            for src, dst in mapping.items():
                if src in payload:
                    env[dst] = str(payload.get(src) or "")

            mkconf = os.path.join(self.args.dest, "server", "mkconf.sh")
            try:
                p = subprocess.run(["sh", mkconf, self.args.conf], env=env,
                                   capture_output=True, text=True, timeout=20)
                if p.returncode != 0:
                    return self.send_json({"ok": False, "error": (p.stderr or p.stdout).strip()}, 500)
            except Exception as exc:  # noqa: BLE001
                return self.send_json({"ok": False, "error": str(exc)}, 500)

            ok, msg = launch_main("restart")
            return self.send_json({"ok": ok, "detail": msg, "status": self.state.status()})

        return self.send_json({"error": "not found", "path": path}, 404)


def tail(path, lines):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            data = fh.readlines()
        return "".join(data[-lines:])
    except FileNotFoundError:
        return "(暂无日志)"
    except Exception as exc:  # noqa: BLE001
        return f"(读取失败: {exc})"


def launch_main(action):
    """在后台跑 cmd/main —— 拉镜像/重建容器可能几分钟，不能卡住 HTTP 请求。"""
    if not MAIN or not os.path.isfile(MAIN):
        return False, f"找不到 {MAIN or 'cmd/main'}"
    try:
        subprocess.Popen(["bash", MAIN, action],
                         stdin=subprocess.DEVNULL,
                         stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL,
                         start_new_session=True)
        return True, f"已提交 {action}"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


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
    --bg:#f5f6f8; --card:#ffffff; --text:#1c1f23; --muted:#6b7280;
    --line:#e6e8eb; --accent:#16a34a; --accent-weak:#e8f6ee;
    --warn:#b45309; --warn-weak:#fdf3e3; --danger:#dc2626;
    --mono:ui-monospace,SFMono-Regular,Menlo,Consolas,"Liberation Mono",monospace;
  }
  *{box-sizing:border-box}
  body{margin:0;background:var(--bg);color:var(--text);
       font:14px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;}
  .wrap{max-width:880px;margin:0 auto;padding:20px 18px 48px}
  header{display:flex;align-items:center;gap:12px;margin-bottom:18px;flex-wrap:wrap}
  h1{font-size:18px;margin:0;font-weight:600;letter-spacing:.2px}
  .pill{font-size:12px;padding:3px 10px;border-radius:999px;background:#eceff2;color:var(--muted)}
  .pill.ok{background:var(--accent-weak);color:#15803d}
  .pill.warn{background:var(--warn-weak);color:var(--warn)}
  .pill.err{background:#fdeceb;color:var(--danger)}
  .grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:10px;margin-bottom:14px}
  .card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:13px 15px}
  .card .k{font-size:12px;color:var(--muted);margin-bottom:4px}
  .card .v{font-size:15px;font-weight:600;word-break:break-all}
  .card .v.small{font-size:13px;font-weight:500;font-family:var(--mono);word-break:normal;overflow-wrap:anywhere}
  .card .sub{font-size:11px;color:var(--muted);font-family:var(--mono);margin-top:3px;overflow-wrap:anywhere}
  section{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:15px 16px;margin-bottom:14px}
  section h2{font-size:13px;margin:0 0 12px;color:var(--muted);font-weight:600;letter-spacing:.3px}
  .row{display:flex;gap:8px;flex-wrap:wrap}
  button{font:inherit;border:1px solid var(--line);background:#fff;color:var(--text);
         padding:7px 14px;border-radius:9px;cursor:pointer;transition:.15s}
  button:hover{border-color:#cfd4d9;background:#fafbfc}
  button.primary{background:var(--accent);border-color:var(--accent);color:#fff}
  button.primary:hover{background:#148a44}
  button.danger{color:var(--danger);border-color:#f3c9c6}
  button.danger:hover{background:#fdf2f1}
  button:disabled{opacity:.5;cursor:not-allowed}
  label{display:block;font-size:12px;color:var(--muted);margin-bottom:4px}
  .fields{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px}
  input,select{width:100%;font:inherit;padding:7px 10px;border:1px solid var(--line);
                border-radius:8px;background:#fff;color:var(--text)}
  input:focus,select:focus{outline:none;border-color:var(--accent)}
  .hint{font-size:12px;color:var(--muted);margin-top:8px}
  pre{background:#0f1115;color:#d6dee8;border-radius:10px;padding:12px 14px;overflow:auto;
      font-family:var(--mono);font-size:12px;line-height:1.6;max-height:320px;margin:0}
  code{font-family:var(--mono);background:#f0f2f5;padding:1px 6px;border-radius:5px;font-size:12px}
  .cmd{display:flex;gap:8px;align-items:center;margin-top:6px}
  .cmd code{flex:1;overflow:auto;white-space:nowrap;padding:8px 10px}
  .msg{font-size:12px;margin-top:10px;color:var(--muted)}
  .msg.err{color:var(--danger)}
  a{color:var(--accent)}
</style>
</head>
<body>
<div class="wrap">
  <header>
    <h1>Redroid</h1>
    <span id="state" class="pill">读取中…</span>
    <span id="uptime" class="pill" style="display:none"></span>
  </header>

  <div class="grid">
    <div class="card"><div class="k">ADB 地址</div><div class="v small" id="adb">—</div></div>
    <div class="card"><div class="k">镜像</div><div class="v small" id="image">—</div><div class="sub" id="imagerepo"></div></div>
    <div class="card"><div class="k">GPU / 分辨率</div><div class="v small" id="gpu">—</div></div>
    <div class="card"><div class="k">binder 驱动</div><div class="v" id="binder">—</div></div>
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
          <option value="13.0.0_ndk_ChromeOS">13.0.0 NDK ChromeOS</option>
          <option value="12.0.0_ndk_ChromeOS">12.0.0 NDK ChromeOS</option>
          <option value="15.0.0_ndk_AVD">15.0.0 NDK AVD</option>
          <option value="12.0.0_houdini_WSA">12.0.0 Houdini WSA</option>
          <option value="13.0.0_houdini_ChromeOS">13.0.0 Houdini ChromeOS</option>
        </select>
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
          <option value="default">镜像默认</option>
          <option value="720x1280">720x1280</option>
          <option value="1080x1920">1080x1920</option>
          <option value="1280x720">1280x720</option>
          <option value="1920x1080">1920x1080</option>
        </select>
      </div>
      <div><label>额外启动参数</label><input id="f_extra_props" placeholder="ro.xxx=1 ..."></div>
    </div>
    <div class="row" style="margin-top:12px">
      <button class="primary" id="save">保存并重建</button>
    </div>
    <div class="msg" id="cmsg"></div>
  </section>

  <section>
    <h2>日志（最后 120 行）</h2>
    <pre id="log">加载中…</pre>
    <div class="row" style="margin-top:10px"><button id="reload">刷新日志</button></div>
  </section>
</div>

<script>
(function () {
  var S = {};
  var STATE_TEXT = {
    running: ["运行中", "ok"], stopped: ["已停止", "warn"], absent: ["未创建", ""],
    pulling: ["正在拉取镜像…", "warn"], loading: ["正在导入镜像…", "warn"],
    error: ["启动失败", "err"], nodocker: ["Docker 不可用", "err"]
  };

  function $(id) { return document.getElementById(id); }

  function text(el, v) { if (el && el.textContent !== v) el.textContent = v; }

  function render(d) {
    S = d;
    var st = STATE_TEXT[d.state] || [d.state, ""];
    $("state").textContent = st[0];
    $("state").className = "pill " + st[1];
    if (d.uptime) { $("uptime").style.display = ""; text($("uptime"), "已运行 " + d.uptime); }
    else { $("uptime").style.display = "none"; }

    text($("adb"), d.adb_target || "—");
    var img = d.image || "";
    var cut = img.lastIndexOf(":");
    var repo = cut > 0 ? img.slice(0, cut) : "";
    var tag = cut > 0 ? img.slice(cut + 1) : img;
    text($("image"), tag + (d.image_present ? "" : "（未下载）"));
    text($("imagerepo"), repo);
    text($("gpu"), (d.gpu_mode || "auto") + " · " + (d.resolution || ""));
    var b = $("binder");
    b.textContent = d.binder ? "正常" : "缺失";
    b.style.color = d.binder ? "" : "var(--danger)";

    text($("adbcmd"), "adb connect " + (d.adb_target || "—"));
    text($("scrcpy"), "scrcpy --tcpip=" + (d.adb_target || "—") + " --no-audio --max-size 1080");

    if (d.conf) {
      if (!document.activeElement || document.activeElement.tagName === "BODY") {
        $("f_image_tag").value = d.conf.IMAGE_TAG || "13.0.0_ndk_ChromeOS";
        $("f_image_prefix").value = d.conf.IMAGE_PREFIX || "";
        $("f_gpu_mode").value = d.conf.GPU_MODE || "auto";
        $("f_adb_port").value = d.conf.ADB_PORT || "5555";
        $("f_extra_props").value = d.conf.EXTRA_PROPS || "";
        var r = (d.conf.WIDTH && d.conf.HEIGHT) ? d.conf.WIDTH + "x" + d.conf.HEIGHT : "default";
        $("f_resolution").value = r;
      }
    }
  }

  function poll() {
    fetch("api/status", { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(render)
      .catch(function () { $("state").textContent = "控制台无响应"; $("state").className = "pill err"; });
  }

  function act(name) {
    if (name === "stop" && !confirm("停止会关掉安卓容器（数据保留）。继续？")) return;
    $("msg").className = "msg"; $("msg").textContent = "正在执行 " + name + " …";
    fetch("api/action", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ action: name })
    }).then(function (r) { return r.json(); })
      .then(function (j) {
        $("msg").className = j.ok ? "msg" : "msg err";
        $("msg").textContent = j.ok ? (j.detail || "已提交") : ("失败：" + (j.detail || j.error || ""));
        setTimeout(poll, 800);
      })
      .catch(function (e) { $("msg").className = "msg err"; $("msg").textContent = "请求失败：" + e; });
  }

  document.querySelectorAll("button[data-act]").forEach(function (b) {
    b.addEventListener("click", function () { act(b.getAttribute("data-act")); });
  });

  document.querySelectorAll("button[data-copy]").forEach(function (b) {
    b.addEventListener("click", function () {
      var t = $(b.getAttribute("data-copy")).textContent;
      navigator.clipboard && navigator.clipboard.writeText(t);
      var old = b.textContent; b.textContent = "已复制";
      setTimeout(function () { b.textContent = old; }, 1200);
    });
  });

  $("save").addEventListener("click", function () {
    var body = {
      image_tag: $("f_image_tag").value,
      image_prefix: $("f_image_prefix").value.trim(),
      gpu_mode: $("f_gpu_mode").value,
      adb_port: $("f_adb_port").value.trim(),
      resolution: $("f_resolution").value,
      extra_props: $("f_extra_props").value.trim()
    };
    if (!/^[0-9]{2,5}$/.test(body.adb_port)) {
      $("cmsg").className = "msg err"; $("cmsg").textContent = "ADB 端口必须是数字。"; return;
    }
    $("cmsg").className = "msg"; $("cmsg").textContent = "保存中，容器会重建…";
    fetch("api/config", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body)
    }).then(function (r) { return r.json(); })
      .then(function (j) {
        $("cmsg").className = j.ok ? "msg" : "msg err";
        $("cmsg").textContent = j.ok ? "已保存，正在按新参数重建容器。" : ("保存失败：" + (j.error || j.detail || ""));
        setTimeout(poll, 800);
      })
      .catch(function (e) { $("cmsg").className = "msg err"; $("cmsg").textContent = "请求失败：" + e; });
  });

  function loadLog() {
    fetch("api/log?lines=120", { cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (j) { $("log").textContent = j.log || "(空)"; })
      .catch(function () { $("log").textContent = "(日志读取失败)"; });
  }
  $("reload").addEventListener("click", loadLog);

  poll(); loadLog();
  setInterval(poll, 4000);
})();
</script>
</body>
</html>
"""


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--socket", default="")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--conf", required=True)
    ap.add_argument("--var", required=True)
    ap.add_argument("--dest", required=True)
    ap.add_argument("--container", default="redroid-fnos")
    args = ap.parse_args(argv)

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
            os.chmod(args.socket, 0o660)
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
