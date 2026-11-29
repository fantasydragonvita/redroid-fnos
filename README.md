# Redroid for 飞牛 fnOS

把 [ERSTT/redroid](https://github.com/ERSTT/redroid) 打包成飞牛 fnOS 原生应用（fpk）。
装完在应用中心点启动，飞牛上就有一个能被 `adb` / `scrcpy` / MAA 连上的安卓环境，
桌面图标是控制台：看状态、改参数、拉日志。



## 下载

**[redroid-fnos_1.0.8.fpk](https://github.com/fantasydragonvita/redroid-fnos/releases/latest/download/redroid-fnos_1.0.8.fpk)** · 733.1 KB

应用中心 → 手动安装即可。装之前先装 `binder_linux`（提供 `/dev/binder`），否则启动会被前置检查拦下。
包本身不含镜像，首次启动在线拉取（约 2GB，可配加速前缀）；需要离线包见第 5 节。

> 1.0.8 起，控制台「安卓数据盘」可扩容：把容量改大后点「保存并重建」，启动时自动 `truncate` 镜像并 `resize2fs` 扩到目标值，安卓数据保留；缩小请求会被忽略（ext4 只能扩不能缩），界面与保存提示会显示实际容量。
>
> 1.0.7 起，屏蔽 extra_props 里的 `ro.zygote=*`（旧配置残留会让 32 位 zygote 消失、adb 与投屏失联），并停用「仅保留 arm64-v8a」开关——该模式在 x86_64 镜像上会让预置应用请求 x86_64 而 zygote 无法提供，导致崩溃循环。
>
> 1.0.6：修复「仅保留 arm64-v8a」时 abilist32 置空导致的 32 位 zygote 崩溃。
> 1.0.5 起，安卓数据盘默认 16GB（仅新建生效）；控制台界面重做，支持深色模式。
> 1.0.3 起，控制台参数页可改显示帧率（FPS），并可勾选「仅保留 arm64-v8a」，保存后自动重建容器。

> 1.0.2 起，桌面控制台可在网页里看运行状态、改参数并重建容器、分源查看/过滤/下载日志。

> 1.0.1 起，安卓 `/data` 不再直接 bind 到飞牛存储，而是放在应用数据目录下的 ext4 镜像里。
> 这是为了避开 ZFS：redroid 的 init 在 ZFS 上读不到 ART classpath，zygote 会循环重启、`sys.boot_completed` 永远为 0。

---

## 1. 与 MAA-FnOS 的 redroid 设置对照

| 项 | MAA-FnOS | 本项目 | 说明 |
| --- | --- | --- | --- |
| 镜像 | `erstt/redroid:13.0.0_ndk_ChromeOS` | 同（可在向导/控制台换） | 带 NDK 转译层，x86_64 上能跑 ARM 应用 |
| GPU | `androidboot.redroid_gpu_mode=host` | `auto` 探测，默认有核显走 host | 无 `/dev/dri/renderD128` 时自动降 guest，不会黑屏 |
| memfd | `androidboot.use_memfd=1` | 同 | 新内核没有 ashmem，必须走 memfd |
| 权限 | `privileged: true` | `--privileged` | 安卓需要 |
| 设备 | `/dev/dri`、`/dev/binder` | 同（`/dev/ashmem` 存在才加） | binder 由应用中心的 `binder_linux` 提供 |
| 端口 | `5555:5555` | 同（默认 5555，可改） | 就是 MAA 里要填的 ADB 端口 |
| 帧率 | 未设置 | 可选 `androidboot.redroid_fps` | 控制台可改，留空用镜像默认 |
| ABI | 全量 | 可只保留 `arm64-v8a` | 控制台开关，依赖 NDK 转译层 |
| 网络 | 不挂自定义网络 | 同（默认 bridge） | 自定义网络会让飞牛网页端传文件/手动安装异常，MAA 实测踩过 |
| 数据 | `/path/to/data:/data` | `${TRIM_PKGVAR}/android/data.img` → loop 挂 `/data` | 卸载重装不丢，除非勾选删除数据；ext4 镜像避开 ZFS 坑 |

MAA-FnOS 里没有、这里补的：

1. **binder 前置检查**：没有 `/dev/binder` 时容器会起来又立刻退出，日志只有一堆内核报错。
   现在 `cmd/main` 在启动前就拦下，应用中心直接显示「请先装 binder_linux」。
2. **两种镜像来源**：普通包首次启动在线拉（约 2GB，可配加速前缀）；
   离线包把镜像塞进 fpk，装完不联网也能起（做法同 MAA-FnOS 的内置镜像）。
3. **控制台**：MAA-FnOS 的界面是 MAA 自己的；redroid 没有界面，所以配了一个状态/参数/日志页，
   走飞牛统一网关（unix socket，不占端口、带登录态）。状态页含容器/镜像/ADB/GPU/分辨率/CPU 内存/
   binder 与渲染节点/数据盘/Docker 版本；参数保存后自动重建容器，安卓数据保留。
4. **配置落盘**：镜像/GPU/端口/分辨率/DPI/帧率/ABI 写进 `redroid.conf`，重启、重装后仍在。
5. **ZFS 数据盘**：飞牛 `/vol1` 多为 ZFS，redroid 的 `/data` 直接 bind 上去会让 init 读不到 ART classpath，
   zygote 循环重启、`sys.boot_completed` 永远为 0。1.0.1 改为先在应用数据目录创建 ext4 稀疏镜像，
   容器启动时用内置 busybox 做 `losetup` + `mount` 到 `/data`，停止时释放 loop。数据仍在应用数据目录，
   卸载不勾删除数据就保留；数据盘大小在安装向导里选（默认 16GB）；1.0.8 起可在控制台改大，重建时自动扩容，不能缩小。

---

## 2. 前置条件

| 依赖 | 说明 |
| --- | --- |
| fnOS ≥ 1.1.3100，x86_64 | redroid 只有 x86_64 镜像，ARM 机器装不上（manifest 已声明 `platform=x86`，`install_init` 还会再拦一道） |
| Docker | 应用中心装好并启动 |
| **binder_linux 驱动** | 应用中心搜索 `binder_linux` 安装，它提供 `/dev/binder`。**没有它安卓起不来** |
| 磁盘 | 镜像约 2GB + 安卓数据（视装的 App 而定），建议留 4GB 以上 |

---

## 3. 安装

1. 应用中心 → 左下角 **手动安装** → 选存储空间 → **从电脑上传** `redroid-fnos_1.0.8.fpk`（从 [Release](https://github.com/fantasydragonvita/redroid-fnos/releases) 下载，或本地 `dist/` 里构建出来的）
2. 向导里选镜像版本、GPU 模式、ADB 端口、**Android 数据盘大小**、分辨率（都有默认值，直接下一步也行；数据盘默认 16GB）
3. 装完点 **启动**。首次要拉镜像，进度写在 `/vol1/@appdata/redroid-fnos/info.log`，界面会显示「正在拉取镜像」
4. 点桌面 **Redroid** 图标进控制台

没装 binder_linux 也能装完，但启动会被拒绝并提示 —— 装完驱动再点启动即可。

---

## 4. 用起来

**投屏**（电脑上装 `adb` + `scrcpy`）：

```bash
adb connect <飞牛IP>:5555
scrcpy --tcpip=<飞牛IP>:5555 --no-audio --max-size 1080
```

这个 redroid 镜像只有 opus 解码器、没有 opus 编码器，scrcpy 默认走 opus 音频会初始化失败并拖垮 server，
表现是视频刚握手就 EOF。所以先加 `--no-audio`；要声音改用 AAC：`--audio-codec=aac`。

**接 MAA**：设置 → 连接，ADB 地址填 `<飞牛IP>:5555`，触摸方式选 MaaTouch。
容器名固定含 `redroid`，MAA-FnOS 那套按名字找容器的逻辑能直接认出它。

**改参数**：控制台里改完点「保存并重建容器」—— 镜像/GPU/端口/分辨率/DPI/帧率/ABI 都写在容器启动参数里，
必须重建才生效；`/data` 里的安卓数据保留（跨大版本可能不兼容）。

勾选「仅保留 arm64-v8a」后，系统只向 PackageManager 暴露 `arm64-v8a`，x86_64 和 32 位应用会装不上；
ARM 应用依赖镜像自带的 NDK 转译层，默认的 `13.0.0_ndk_ChromeOS` 已包含。

---

## 5. 构建

只依赖 Python 3（标准库），**不需要 fnpack**：`tools/pack_fpk.py` 按 fnpack 1.2.3 的字节形态复刻了打包
（USTAR、目录项不带斜杠、`devmajor/devminor` 写 `0000000\0`、只写两个零块、gzip `FLG=0/MTIME=0/XFL=0/OS=255`、
manifest CRLF + `checksum = md5(app.tgz)`）。

```bash
# 普通包：首次启动在线拉镜像，fpk 只有几十 KB
python tools/build.py

# 离线包：先把镜像导出，再塞进 fpk（成品约 1GB+）
./tools/save-image.sh erstt/redroid:13.0.0_ndk_ChromeOS dist/redroid-image.tar.gz
python tools/build.py --with-image dist/redroid-image.tar.gz
```

构建会自动审计产物：外层成员与顺序、`checksum` 与 `app.tgz` 的 md5、`app.tgz` 内必需文件、
`cmd/` 行尾（CRLF 会让 fnOS 上的 bash 直接报错）、入口图标尺寸。审计不通过会返回非零。

在飞牛本机上打也可以：`./tools/build.sh`（需要 python3；`/usr/bin/python3` 一般在）。

想用官方工具链复核：把 `build/stage/` 当成工程根，`fnpack build --directory build/stage` 也能出包。

### 发布到 GitHub

`github.com:443` 在部分网络下不通（直连超时、代理也不通），所以不用 `git push`，
改走 Git Data API：

```bash
export GITHUB_TOKEN=ghp_xxx        # classic 勾 repo；fine-grained 要 Administration + Contents 写权限
python tools/publish.py --owner <你的用户名> --repo redroid-fnos --dry-run   # 先看会传哪些文件
python tools/publish.py --owner <你的用户名> --repo redroid-fnos
```

脚本会建仓库、只上传有变化的 blob（按 git 对象哈希比对，重复发布很快）、建 commit 并移动分支。

---

## 6. 包结构

```
redroid-fnos/
├── manifest                    # 应用元信息（appname/version/入口/依赖 python312）
├── ICON.PNG  ICON_256.PNG      # 64 / 256 图标
├── config/
│   ├── privilege               # run-as package + join-groups docker
│   └── resource                # 不额外要共享目录
├── wizard/{install,config,uninstall,upgrade}
├── cmd/                        # 生命周期脚本
│   ├── main                    # 起停/状态/重建（核心）
│   ├── install_init            # 架构/磁盘预检
│   ├── install_callback        # 写 conf、建数据目录
│   ├── uninstall_init          # 停服务（容器不删会占着 5555）
│   ├── uninstall_callback      # 可选删镜像
│   ├── config_init             # 空操作（变更后一次性重建，避免「改了又取消」留下停掉的应用）
│   └── config_callback         # 写 conf + 重建
├── app/
│   ├── ui/config               # 桌面入口：gateway socket，/app/redroid-fnos/
│   ├── ui/images/              # 入口图标 64/256
│   └── server/
│       ├── panel.py            # 控制台（标准库 HTTP over unix socket）
│       └── mkconf.sh           # 向导值 → redroid.conf（唯一配置来源）
└── tools/
    ├── pack_fpk.py             # fpk 打包器（复刻 fnpack 字节形态）
    ├── build.py                # 组装 + 打包 + 自审计
    ├── make_icons.py           # 图标生成（纯标准库 4x 超采样）
    └── save-image.sh           # 导出离线镜像
```

运行期路径：

| 内容 | 路径 |
| --- | --- |
| 配置 | `/vol1/@appconf/redroid-fnos/redroid.conf` |
| 安卓数据 | `/vol1/@appdata/redroid-fnos/android/data.img`（ext4 镜像，loop 挂到容器 `/data`） |
| 日志 | `info.log`（启停/容器）、`panel.log`（控制台）、`install.log`（安装） |
| 网关 socket | `/var/apps/redroid-fnos/app.sock` → `@appdata/redroid-fnos/gateway/app.sock` |

---

## 7. 排错

| 现象 | 原因 / 处理 |
| --- | --- |
| 启动失败，提示缺 `/dev/binder` | 应用中心装 `binder_linux` 并启用，再点启动 |
| 界面一直「正在拉取镜像」 | 2GB 首次拉取正常；拉不动就填加速前缀（如 `docker.1ms.run`），或先在 Docker 里手动 pull |
| 提示端口被占用 | ADB 端口换一个（控制台可改），或停掉占用 5555 的容器 |
| GPU 模式选 host 但黑屏 | 没有 `/dev/dri/renderD128` 会自动降 guest；若仍异常，把 GPU 改成 guest |
| 安卓里应用花屏 / 起不来 | 只保留 arm64-v8a：额外参数填 `ro.product.cpu.abilist=x86_64,x86,arm64-v8a ro.product.cpu.abilist32=x86 ro.product.cpu.abilist64=x86_64,arm64-v8a` |
| 桌面图标打开空白 | 控制台没起来。`python312` 运行时是否在？看 `@appdata/redroid-fnos/panel.log`。容器本身不受影响 |
| ADB 能连，但 `getprop` 超时、`sys.boot_completed` 一直是 0 | 旧版把 `/data` 直接放在 ZFS 上，zygote 循环重启。升级到 1.0.1（ext4 镜像 + loop） |
| ScrcpyNas 刚连上就断 / 视频握手 EOF | 镜像没有 opus 编码器，scrcpy 默认 opus 音频失败拖垮 server。ScrcpyNas 设置里勾「禁用音频」，或在额外命令填 `audio_codec=aac` |
| 安卓存储满了 | 控制台把「安卓数据盘」改大 → 保存并重建，会自动 resize2fs 扩容（不丢数据）；改小无效，ext4 只能扩不能缩 |
| 卸载重装后数据还在吗 | `/data` 在 `@appdata/redroid-fnos/android/data.img`，卸载时不勾「删除数据」就保留；勾了会连镜像一起清空 |
| 镜像占空间大 | 卸载向导里勾「同时删除镜像」，或 `docker rmi erstt/redroid:<tag>` |

---

## 8. 验证状态（重要，请先读）

- **已在本机验证**：fpk 字节形态（gzip 头、USTAR、成员顺序、`checksum`）、
  `app.tgz` 内容、脚本 `bash -n` 语法、`mkconf.sh` 的取值/校验、`cmd/main` 的
  start/stop/status 流程（用假 docker 跑通）、控制台路由与 JSON（假 docker + TCP 直连，覆盖状态、四类日志、过滤/下载、参数校验与落盘、启停提交、错误清除）。
- **已在飞牛 ZFS 主机用真实 Docker 验证**：ext4 数据镜像 + 容器内 loop 挂载后，
  `sys.boot_completed=1`、zygote running、`screencap` 正常、`scrcpy-server` 能启动。
- **已在全新飞牛机器验证**：完整安装向导、网关 socket 代理、`python312` 依赖解析均正常，
  安装后启动与投屏连接可用。首次安装仍建议留意 `info.log` 和 `panel.log`。
- **1.0.5 说明**：安卓数据盘默认容量改为 16GB（仅新建数据盘生效，已有数据盘容量不变）；控制台界面重做（卡片、状态徽标、参数区、日志区与深色模式），本轮未在真机复测视觉与容器重建。
- **1.0.3 说明**：新增 FPS 与「仅保留 arm64-v8a」两个参数，已做离线校验（面板读写配置、`mkconf.sh` 落盘、`cmd/main` 参数拼装）；
  未在真机复测「仅 arm64」下各类应用的兼容性，首次开启建议保留旧配置备份（保存时自动生成 `redroid.conf.bak`）。
- **1.0.2 说明**：控制台改版本轮只做了离线测试（假 docker + 直连 HTTP），未在真实飞牛机器复测容器启动与投屏；
  上面的真机验证基于 1.0.1 生命周期与相同启动参数。

如果 `python312` 在你那台设备上不可用（表现是安装时报依赖无法解析），
把 `manifest` 里的 `install_dep_apps = python312` 删掉重打包 —— 安卓容器照常工作，
只是桌面控制台不可用（`cmd/main` 找不到 python 会记一条 WARN 并继续起容器）。

---

## 9. 参考

- [MAA-FnOS](https://github.com/mydanyi/MAA-FnOS) —— redroid 参数与「不挂自定义网络」等实测结论来源
- [ERSTT/redroid](https://github.com/ERSTT/redroid) —— 带 ARM 转译层的 redroid 镜像
- [飞牛开发者文档](https://developer.fnnas.com/docs/) —— manifest / privilege / wizard / 统一网关
