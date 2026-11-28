#!/usr/bin/env python3
"""把当前目录的 git 工作树发布到 GitHub（只依赖标准库）。

为什么不用 `git push`：本机到 github.com:443 不通（直连超时、代理也不通），
但 api.github.com 直连可用。所以走 Git Data API 建 blobs/tree/commit/ref，
效果等价于推一次提交。

用法：
    set GITHUB_TOKEN=ghp_xxx        # 或 export
    python tools/publish.py --owner <你的用户名> --repo redroid-fnos
    python tools/publish.py --owner <用户名> --repo redroid-fnos --private
    python tools/publish.py ... --dry-run          # 只看会传哪些文件

token 权限：
    classic        -> 勾 `repo`（建 public 仓库用 `public_repo` 够）
    fine-grained   -> Account: Administration=Read and write
                      Repository: Contents=Read and write
"""

import argparse
import base64
import json
import os
import subprocess
import sys
import tempfile
import time

API = "https://api.github.com"
UA = "redroid-fnos-publisher"


def token():
    for key in ("GITHUB_TOKEN", "GH_TOKEN"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    sys.exit("缺少环境变量 GITHUB_TOKEN")


def call(method, path, body=None, expect=(200, 201), allow=()):
    """用 curl 发请求。

    为什么不用 urllib：本机对 api.github.com 的 POST 会被中断
    （SSL: UNEXPECTED_EOF_WHILE_READING），curl 稳定。同时 --noproxy 绕开
    环境里的 http(s)_proxy —— 那个代理到 GitHub 不通。
    """
    url = path if path.startswith("http") else API + path
    payload = json.dumps(body, ensure_ascii=False).encode() if body is not None else None

    cmd = [
        "curl", "-sS", "--noproxy", "*", "--max-time", "120",
        "-X", method,
        "-H", "User-Agent: " + UA,
        "-H", "Accept: application/vnd.github+json",
        "-H", "Authorization: Bearer " + token(),
    ]
    tmp = None
    if payload is not None:
        fd, tmp = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
        cmd += ["-H", "Content-Type: application/json", "--data-binary", "@" + tmp]
    cmd += ["-w", "\n%{http_code}", url]

    last_err = None
    for attempt in range(4):
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        out = proc.stdout or ""
        raw, _, code_txt = out.rstrip("\n").rpartition("\n")
        try:
            code = int(code_txt.strip())
        except ValueError:
            code, raw = 0, out

        if code in allow or code in expect:
            if tmp:
                os.unlink(tmp)
            try:
                return code, json.loads(raw or "{}")
            except json.JSONDecodeError:
                return code, {"message": raw}
        if code == 0:
            # 网络层失败，重试
            last_err = (proc.stderr or out).strip()[:300]
            time.sleep(1.5 * (attempt + 1))
            continue
        if tmp:
            os.unlink(tmp)
        sys.exit("HTTP %d %s %s\n%s" % (code, method, path, (raw or "")[:600]))

    if tmp:
        os.unlink(tmp)
    sys.exit("网络失败 %s %s：%s" % (method, path, last_err))


def tracked_files():
    """用 git 索引拿文件列表和权限位，跳过 .git 与忽略项。"""
    try:
        out = subprocess.run(
            ["git", "ls-files", "-s"], capture_output=True, text=True, check=True
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        out = ""
    files = []
    for line in out.splitlines():
        meta, path = line.split("\t", 1)
        mode = meta.split()[0]
        # 100755 -> 100755, 100644 -> 100644；符号链接跳过
        if mode not in ("100644", "100755"):
            continue
        if os.path.isfile(path):
            files.append((path, mode))
    if not files:
        for root, dirs, names in os.walk("."):
            dirs[:] = [d for d in dirs if d not in (".git", "build", "__pycache__")]
            for name in names:
                p = os.path.relpath(os.path.join(root, name), ".")
                files.append((p.replace("\\", "/"), "100644"))
    return files


def git_blob_sha(path):
    """本地内容对应的 git 对象哈希；和远端 tree 里的 sha 直接可比，用于跳过未变化的文件。"""
    try:
        out = subprocess.run(
            ["git", "hash-object", path], capture_output=True, text=True, check=True
        ).stdout.strip()
        return out or None
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--owner", required=True, help="GitHub 用户名或组织")
    ap.add_argument("--repo", default="redroid-fnos")
    ap.add_argument("--private", action="store_true")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--message", default=None)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    files = tracked_files()
    total = sum(os.path.getsize(p) for p, _ in files)
    print("待发布 %d 个文件，共 %.1f KB" % (len(files), total / 1024))
    if args.dry_run:
        for p, m in files:
            print("  %s  %s" % (m, p))
        return

    # 1) 确认身份
    status, me = call("GET", "/user")
    login = me.get("login")
    print("认证身份：%s" % login)
    if login.lower() != args.owner.lower():
        print("注意：token 属于 %s，但目标 owner 是 %s（组织仓库需该 token 有权限）" % (login, args.owner))

    # 2) 建仓库（已存在则沿用）
    status, repo = call(
        "POST",
        "/user/repos" if login.lower() == args.owner.lower() else "/orgs/%s/repos" % args.owner,
        {
            "name": args.repo,
            "description": "把 erstt/redroid 打包成飞牛 fnOS 应用（fpk）：一键在飞牛上跑可被 adb/scrcpy 连接的安卓容器。启动参数沿用 MAA-FnOS 实测配置。",
            "private": bool(args.private),
            "has_issues": True,
            "has_wiki": False,
            "auto_init": False,
        },
        expect=(201,),
        allow=(422,),
    )
    if status == 422:
        status, repo = call("GET", "/repos/%s/%s" % (args.owner, args.repo))
    html_url = repo.get("html_url")
    full = repo.get("full_name") or "%s/%s" % (args.owner, args.repo)
    print("仓库：%s" % html_url)

    # 3) 分支现状。空仓库的 Git 数据 API 会拒绝 create blob（409 Git Repository is empty），
    #    所以先造一个空提交激活仓库；它随后会成为孤儿提交，不在最终历史里。
    parent = None
    status, ref = call("GET", "/repos/%s/git/ref/heads/%s" % (full, args.branch), allow=(404, 409))
    if status == 200:
        parent = ref["object"]["sha"]
        print("已有分支 %s，在其之上提交" % args.branch)
    else:
        print("仓库为空，先用 Contents API 落一个占位提交激活 Git 数据 API")
        # 空仓库里 blobs/trees 全部返回 409，只有 Contents API 能创建第一个文件。
        # 这个占位提交随后会被孤儿化顶掉，不会出现在最终历史里。
        call(
            "PUT", "/repos/%s/contents/.gitkeep" % full,
            {"message": "chore: bootstrap", "content": "Cg==", "branch": args.branch},
            expect=(201,),
        )

    # 4) 上传 blobs（内容没变的直接复用远端 sha，重复发布时只传改动的几个）
    remote = {}
    if parent:
        status, tr = call("GET", "/repos/%s/git/trees/%s?recursive=1" % (full, parent))
        remote = {e["path"]: e["sha"] for e in tr.get("tree", []) if e["type"] == "blob"}

    entries = []
    reused = 0
    for i, (path, mode) in enumerate(files, 1):
        sha = git_blob_sha(path)
        if sha and remote.get(path) == sha:
            entries.append({"path": path, "mode": mode, "type": "blob", "sha": sha})
            reused += 1
            print("  [%2d/%d] %s（未变化，复用）" % (i, len(files), path))
            continue
        with open(path, "rb") as fh:
            blob = base64.b64encode(fh.read()).decode()
        status, res = call("POST", "/repos/%s/git/blobs" % full, {"content": blob, "encoding": "base64"})
        entries.append({"path": path, "mode": mode, "type": "blob", "sha": res["sha"]})
        print("  [%2d/%d] %s" % (i, len(files), path))
    if reused:
        print("复用 %d 个未变化文件，新上传 %d 个" % (reused, len(files) - reused))

    # 5) tree（已有历史则挂 base_tree 保留未修改的文件）
    tree_body = {"tree": entries}
    if parent:
        status, commit = call("GET", "/repos/%s/git/commits/%s" % (full, parent))
        status, root = call("GET", "/repos/%s/contents/" % full)
        names = [x["name"] for x in root] if isinstance(root, list) else []
        if names in ([], [".gitkeep"]):
            print("仓库只含占位提交，本次不挂 base_tree（清掉 .gitkeep）")
        else:
            tree_body["base_tree"] = commit["tree"]["sha"]
    status, tree = call("POST", "/repos/%s/git/trees" % full, tree_body)

    # 6) commit
    msg = args.message or subprocess.run(
        ["git", "log", "-1", "--pretty=%B"], capture_output=True, text=True
    ).stdout.strip() or "chore: 首次发布"
    commit_body = {
        "message": msg,
        "tree": tree["sha"],
        "author": {"name": args.owner, "email": "%s@users.noreply.github.com" % args.owner},
    }
    if parent:
        commit_body["parents"] = [parent]
    status, new_commit = call("POST", "/repos/%s/git/commits" % full, commit_body)

    # 7) 指向分支（空仓库时第一次 PATCH 会 404，退化为创建 ref）
    status, _ = call("PATCH", "/repos/%s/git/refs/heads/%s" % (full, args.branch),
                     {"sha": new_commit["sha"], "force": True}, expect=(200,), allow=(404, 422))
    if status != 200:
        call("POST", "/repos/%s/git/refs" % full,
             {"ref": "refs/heads/" + args.branch, "sha": new_commit["sha"]}, expect=(201,))

    print("\n完成：%s/tree/%s" % (html_url, args.branch))
    print("提交：%s/commit/%s" % (html_url, new_commit["sha"]))
    print("包直链：%s/raw/%s/dist/redroid-fnos_1.0.0.fpk" % (html_url, args.branch))


if __name__ == "__main__":
    main()
