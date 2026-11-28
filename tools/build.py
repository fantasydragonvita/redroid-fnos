#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""组装并打包 redroid-fnos 的 fpk。

    python tools/build.py                     # 普通包（首次启动时在线拉镜像，约 2GB）
    python tools/build.py --with-image x.tar.gz   # 离线包（镜像塞进 fpk，不联网也能装）

产物：dist/redroid-fnos_<version>.fpk（附 .sha256）。构建完会反向审计一遍：
外层成员与顺序、manifest/checksum、app.tgz 内容、cmd 行尾、图标尺寸。
"""

import argparse
import gzip
import hashlib
import io
import os
import re
import shutil
import struct
import sys
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)

import pack_fpk  # noqa: E402
import make_icons  # noqa: E402


def read_manifest(path):
    with open(path, "r", encoding="utf-8") as fh:
        return dict(re.findall(r"^(\w+)\s*=\s*(.*)$", fh.read(), re.M))


def stage(work, with_image=None):
    if os.path.isdir(work):
        shutil.rmtree(work)
    os.makedirs(work)

    for name in ("manifest", "ICON.PNG", "ICON_256.PNG"):
        shutil.copy2(os.path.join(ROOT, name), os.path.join(work, name))
    for name in ("app", "cmd", "config", "wizard"):
        shutil.copytree(os.path.join(ROOT, name), os.path.join(work, name))

    # 清掉不该进包的东西
    for dirpath, dirnames, filenames in os.walk(work):
        for d in list(dirnames):
            if d in ("__pycache__", ".git"):
                shutil.rmtree(os.path.join(dirpath, d))
                dirnames.remove(d)
        for f in filenames:
            if f == ".DS_Store" or f.endswith(".pyc"):
                os.remove(os.path.join(dirpath, f))

    if with_image:
        img_dir = os.path.join(work, "app", "image")
        os.makedirs(img_dir, exist_ok=True)
        dst = os.path.join(img_dir, "redroid.tar.gz")
        print("[stage] 内置离线镜像 %s -> app/image/redroid.tar.gz" % with_image)
        shutil.copy2(with_image, dst)
        print("[stage] 镜像 %.2f GB" % (os.path.getsize(dst) / 1073741824.0))

    return work


def png_size(path):
    with open(path, "rb") as fh:
        head = fh.read(33)
    if head[:8] != b"\x89PNG\r\n\x1a\n":
        return None
    return struct.unpack(">II", head[16:24])


def audit(fpk_path, expect_icon=(64, 256)):
    errors, warnings, info = [], [], []

    with open(fpk_path, "rb") as fh:
        blob = fh.read()

    try:
        outer_raw = gzip.decompress(blob)
    except Exception as exc:  # noqa: BLE001
        return ["不是合法 gzip: %s" % exc], warnings, info

    try:
        tar = tarfile.open(fileobj=io.BytesIO(outer_raw), mode="r:")
        members = tar.getmembers()
    except Exception as exc:  # noqa: BLE001
        return ["外层不是合法 tar: %s" % exc], warnings, info

    names = [m.name for m in members]
    info.append("外层成员: " + ", ".join(names))

    expected_order = ["app.tgz", "cmd", "config", "ICON.PNG", "ICON_256.PNG", "manifest"]
    for need in expected_order:
        if need not in names:
            errors.append("缺少外层成员 " + need)
    for meta in members:
        if meta.isdir() and meta.name.endswith("/"):
            errors.append("目录项带了结尾斜杠: " + meta.name)
        if not meta.isdir() and meta.mode != 0o666:
            warnings.append("%s 权限是 %o（fnpack 写 0666）" % (meta.name, meta.mode))
        if meta.isdir() and meta.mode != 0o777:
            warnings.append("%s 目录权限 %o（fnpack 写 0777）" % (meta.name, meta.mode))

    app_bytes = tar.extractfile("app.tgz").read()
    app_md5 = hashlib.md5(app_bytes).hexdigest()

    manifest_bytes = tar.extractfile("manifest").read()
    if b"\r\n" not in manifest_bytes:
        errors.append("manifest 不是 CRLF 行尾")
    m = re.search(rb"checksum\s*=\s*([0-9a-f]{32})", manifest_bytes)
    if not m:
        errors.append("manifest 里没有 checksum 字段")
    elif m.group(1).decode() != app_md5:
        errors.append("checksum 与 app.tgz 的 md5 不一致（%s vs %s）"
                      % (m.group(1).decode(), app_md5))
    else:
        info.append("checksum 校验通过: " + app_md5)

    # app.tgz
    app_tar = tarfile.open(fileobj=io.BytesIO(gzip.decompress(app_bytes)), mode="r:")
    app_names = [n.name for n in app_tar.getmembers()]
    for need in ("ui/config", "server/panel.py", "server/mkconf.sh",
                 "config/privilege", "wizard/install"):
        if need not in app_names:
            errors.append("app.tgz 缺少 " + need)

    fields = dict((k.decode(), v.decode().strip())
                  for k, v in re.findall(rb"^(\w+)\s*=\s*(.*)$", manifest_bytes, re.M))
    uidir = fields.get("desktop_uidir", "ui")
    for size, suffix in (("images/icon_64.png", "64"), ("images/icon_256.png", "256")):
        rel = "%s/%s" % (uidir, size)
        if rel in app_names:
            data = app_tar.extractfile(rel).read()
            got = struct.unpack(">II", data[16:24]) if data[:8] == b"\x89PNG\r\n\x1a\n" else None
            if not got:
                errors.append(rel + " 不是 PNG")
            elif got[0] != int(suffix):
                errors.append("%s 尺寸是 %dx%d，应为 %s" % (rel, got[0], got[1], suffix))
        else:
            errors.append("app.tgz 缺少入口图标 " + rel)

    # cmd 脚本必须是 LF，且要能被执行（fnOS 会自己加 x 位，这里查行尾）
    for meta in members:
        if meta.name.startswith("cmd/") and meta.isfile():
            data = tar.extractfile(meta).read()
            if b"\r\n" in data:
                errors.append(meta.name + " 含 CRLF")
            if not data.startswith(b"#!"):
                warnings.append(meta.name + " 缺少 shebang")

    info.append("app.tgz 成员数: %d" % len(app_names))
    info.append("版本: %s  应用: %s" % (fields.get("version", "?"), fields.get("appname", "?")))
    return errors, warnings, info


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--with-image", default="", help="离线镜像 tar.gz，塞进 fpk")
    ap.add_argument("--out", default="")
    ap.add_argument("--no-audit", action="store_true")
    args = ap.parse_args()

    fields = read_manifest(os.path.join(ROOT, "manifest"))
    version = fields.get("version", "0.0.0")
    appname = fields.get("appname", "redroid-fnos")

    # 图标：缺了或不是标准尺寸就重画
    need_icons = False
    for name, size in (("ICON.PNG", 64), ("ICON_256.PNG", 256)):
        p = os.path.join(ROOT, name)
        if not os.path.exists(p) or png_size(p) != (size, size):
            need_icons = True
    if need_icons:
        print("[icons] 生成图标")
        make_icons.main()

    work = os.path.join(ROOT, "build", "stage")
    stage(work, args.with_image or None)

    out = args.out or os.path.join(ROOT, "dist", "%s_%s.fpk" % (appname, version))
    os.makedirs(os.path.dirname(out), exist_ok=True)
    pack_fpk.pack(work, out)

    sha = hashlib.sha256(open(out, "rb").read()).hexdigest()
    with open(out + ".sha256", "w", encoding="utf-8") as fh:
        fh.write("%s  %s\n" % (sha, os.path.basename(out)))
    print("[pack] SHA-256: %s" % sha)

    if not args.no_audit:
        errors, warnings, info = audit(out)
        print("\n=== 审计 ===")
        for line in info:
            print("  · " + line)
        for w in warnings:
            print("  ! " + w)
        for e in errors:
            print("  ✗ " + e)
        if errors:
            print("\n审计失败，共 %d 个错误。" % len(errors))
            return 1
        print("\n审计通过。产物: %s (%.1f KB)" % (out, os.path.getsize(out) / 1024.0))
    return 0


if __name__ == "__main__":
    sys.exit(main())
