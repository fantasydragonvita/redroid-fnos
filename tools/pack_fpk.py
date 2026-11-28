#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 fnOS 应用目录打成 .fpk（纯标准库，复刻 fnpack 1.2.3 的字节形态）。

.fpk = gzip(tar, USTAR)
    ├── app.tgz          gzip(tar)：app/ 的内容（不带 app/ 前缀）+ config/ + wizard/
    ├── cmd/             生命周期脚本（强制 LF）
    ├── config/          privilege / resource
    ├── ICON.PNG         64x64
    ├── ICON_256.PNG     256x256
    └── manifest         统一 CRLF，末尾追加 checksum = md5(app.tgz)

与 Python 默认行为的差异（fnOS 会校验这些细节，必须逐一修正）：
  * tar 用 USTAR，不是 GNU；目录项不带结尾斜杠，权限 0777、文件 0666；
  * devmajor/devminor 写 "0000000\\0"（tarfile 默认写全 NUL）；
  * 结尾只写两个零块，不补 10240 字节记录对齐；
  * gzip 头固定 FLG=0 / MTIME=0 / XFL=0(level 6) / OS=255。

用法：
    python tools/pack_fpk.py <app-dir> [-o out.fpk]
"""

import gzip
import hashlib
import io
import os
import re
import sys
import tarfile

MODE_DIR = 0o777
MODE_FILE = 0o666
DEFAULT_MTIME = 1700000000


def log(msg):
    print("[pack] " + msg, flush=True)


def _sorted_entries(root):
    # 按 UTF-8 字节序，跟 fnpack（Go 的 sorted dir 遍历）保持一致
    return sorted(os.listdir(root), key=lambda s: s.encode("utf-8"))


def _walk(root, prefix=""):
    for name in _sorted_entries(root):
        full = os.path.join(root, name)
        rel = prefix + name
        if os.path.isdir(full):
            yield rel, full, True
            for item in _walk(full, rel + "/"):
                yield item
        else:
            yield rel, full, False


class _DirInfo(tarfile.TarInfo):
    """目录项不带结尾斜杠。"""

    def get_info(self):
        info = tarfile.TarInfo.get_info(self)
        name = info.get("name")
        if self.isdir() and name and name.endswith("/"):
            info["name"] = name[:-1]
        return info


def _tarinfo(name, mode, size, mtime, isdir):
    ti = _DirInfo(name) if isdir else tarfile.TarInfo(name)
    ti.type = tarfile.DIRTYPE if isdir else tarfile.REGTYPE
    ti.mode = mode
    ti.uid = ti.gid = 0
    ti.uname = ti.gname = ""
    ti.mtime = mtime
    ti.size = 0 if isdir else size
    return ti


def _fix_headers(data):
    buf = bytearray(data)
    i = 0
    while (i + 1) * 512 <= len(buf):
        off = i * 512
        head = bytes(buf[off:off + 512])
        if head == b"\x00" * 512:
            break
        size = int(head[124:136].split(b"\x00")[0].strip() or b"0", 8)
        if head[329:337] != b"0000000\x00" or head[337:345] != b"0000000\x00":
            buf[off + 329:off + 337] = b"0000000\x00"
            buf[off + 337:off + 345] = b"0000000\x00"
        # 重算头校验和
        buf[off + 148:off + 156] = b" " * 8
        chksum = sum(buf[off:off + 512])
        buf[off + 148:off + 156] = ("%06o" % chksum).encode() + b"\x00 "
        i += 1 + (size + 511) // 512
    return bytes(buf)


def _write_archive(out_path, add_members, mtime):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        add_members(tar)
        end = buf.tell()          # 关闭前取位置：后面只补两个零块
    data = _fix_headers(buf.getvalue()[:end + 1024])
    with open(out_path, "wb") as raw:
        with gzip.GzipFile(filename="", mode="wb", fileobj=raw,
                           compresslevel=6, mtime=0) as gz:
            gz.write(data)
    return out_path


def _add_file(tar, rel, path, mtime):
    with open(path, "rb") as fh:
        data = fh.read()
    tar.addfile(_tarinfo(rel, MODE_FILE, len(data), mtime, False), io.BytesIO(data))


def build_app_tgz(app_dir, out_path, mtime):
    def add(tar):
        src = os.path.join(app_dir, "app")
        if os.path.isdir(src):
            for rel, full, isdir in _walk(src):
                if isdir:
                    tar.addfile(_tarinfo(rel, MODE_DIR, 0, mtime, True))
                else:
                    _add_file(tar, rel, full, mtime)
        for sub in ("config", "wizard"):
            d = os.path.join(app_dir, sub)
            if not os.path.isdir(d):
                continue
            tar.addfile(_tarinfo(sub, MODE_DIR, 0, mtime, True))
            for rel, full, isdir in _walk(d, sub + "/"):
                if isdir:
                    tar.addfile(_tarinfo(rel, MODE_DIR, 0, mtime, True))
                else:
                    _add_file(tar, rel, full, mtime)

    _write_archive(out_path, add, mtime)
    log("app.tgz -> %s (%.1f KB)" % (out_path, os.path.getsize(out_path) / 1024.0))
    return out_path


def rewrite_manifest(text, app_md5):
    """CRLF 化、拆 platform 多值、末尾追 checksum —— 与 fnpack 的改写一致。"""
    body = text.replace(b"\r\n", b"\n").decode("utf-8").rstrip("\n")
    out = []
    for line in body.split("\n"):
        m = re.match(r"^(\s*platform\s*=\s*)(.*?)\s*$", line)
        if m:
            parts = [p.strip() for p in m.group(2).split(";") if p.strip()]
            for extra in parts[1:]:
                out.append("; " + extra)
            if parts:
                out.append(m.group(1) + parts[0])
                continue
        out.append(line)
    out.append("checksum              = " + app_md5)
    return ("\r\n".join(out) + "\r\n").encode("utf-8")


def _check_scripts(app_dir):
    cmd_dir = os.path.join(app_dir, "cmd")
    bad = []
    for name in _sorted_entries(cmd_dir):
        p = os.path.join(cmd_dir, name)
        if os.path.isfile(p) and b"\r\n" in open(p, "rb").read():
            bad.append(name)
    if bad:
        raise SystemExit("cmd/ 下有 CRLF 文件（fnOS 上 bash 会直接报错）: " + ", ".join(bad))


def pack(app_dir, out_path, mtime=None):
    app_dir = os.path.abspath(app_dir)
    for req in ("manifest", "cmd", "config", "app", "ICON.PNG", "ICON_256.PNG"):
        if not os.path.exists(os.path.join(app_dir, req)):
            raise SystemExit("缺少必需条目: " + req)

    manifest_path = os.path.join(app_dir, "manifest")
    with open(manifest_path, "r", encoding="utf-8", errors="replace") as fh:
        fields = dict(re.findall(r"^(\w+)\s*=\s*(.*)$", fh.read(), re.M))
    uidir = (fields.get("desktop_uidir") or "ui").strip()
    if not os.path.isdir(os.path.join(app_dir, "app", uidir)):
        raise SystemExit("manifest 声明了 desktop_uidir=%s，但 app/%s 不存在" % (uidir, uidir))

    _check_scripts(app_dir)
    if mtime is None:
        mtime = int(os.environ.get("SOURCE_DATE_EPOCH") or 0) or DEFAULT_MTIME

    tmp_app = os.path.join(os.path.dirname(os.path.abspath(out_path)), "_app.tgz")
    build_app_tgz(app_dir, tmp_app, mtime)
    with open(tmp_app, "rb") as fh:
        app_md5 = hashlib.md5(fh.read()).hexdigest()
    log("checksum (md5 app.tgz) = " + app_md5)

    with open(manifest_path, "rb") as fh:
        manifest = rewrite_manifest(fh.read(), app_md5)

    def add(tar):
        _add_file(tar, "app.tgz", tmp_app, mtime)
        for sub in ("cmd", "config"):
            d = os.path.join(app_dir, sub)
            tar.addfile(_tarinfo(sub, MODE_DIR, 0, mtime, True))
            for rel, full, isdir in _walk(d, sub + "/"):
                if isdir:
                    tar.addfile(_tarinfo(rel, MODE_DIR, 0, mtime, True))
                else:
                    _add_file(tar, rel, full, mtime)
        for icon in ("ICON.PNG", "ICON_256.PNG"):
            _add_file(tar, icon, os.path.join(app_dir, icon), mtime)
        tar.addfile(_tarinfo("manifest", MODE_FILE, len(manifest), mtime, False),
                    io.BytesIO(manifest))

    _write_archive(out_path, add, mtime)
    os.remove(tmp_app)
    log("FPK -> %s (%.1f KB)" % (out_path, os.path.getsize(out_path) / 1024.0))
    return out_path


def main(argv):
    if len(argv) < 2:
        raise SystemExit(__doc__)
    app_dir = argv[1]
    out = None
    if "-o" in argv:
        out = argv[argv.index("-o") + 1]
    if not out:
        ver = "0.0.0"
        with open(os.path.join(app_dir, "manifest"), encoding="utf-8") as fh:
            for line in fh:
                if re.match(r"^\s*version\s*=", line):
                    ver = line.split("=", 1)[1].strip()
        out = os.path.join(os.getcwd(), "redroid-fnos_%s.fpk" % ver)
    pack(app_dir, out)


if __name__ == "__main__":
    main(sys.argv)
