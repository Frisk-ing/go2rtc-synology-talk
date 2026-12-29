# 在群晖上部署

[返回首页](../README.md) · [排查问题](troubleshooting.md)

以下示例用 **一个桥接实例、一条原始流、一个手动添加的群晖摄像机**。Docker 只运行桥接服务。摄像机登录、连接和双向音频能力仍由你现有的 go2rtc 提供。

## 1. 找到能对讲的原始流

在本机 go2rtc 的流信息中确认以下三项。不要把完整的配置、接口响应或摄像机网址贴到公开 Issue。

- 视频为 H.265 / HEVC。
- 摄像头传回的音频为 Opus，RTP 时钟为 48 kHz。
- 同一个流名能协商一条发回摄像头的 Opus 轨道。桥接服务会向本机 go2rtc 请求 `?audio=all&backchannel=1`，选择其 RTSP 响应中标成 `a=sendonly` 的 Opus 轨。只有单向录像流、没有扬声器的相机或只支持其他回传格式的设备无法凭空增加这条轨。

例如，已有 go2rtc 配置的 `streams:` 下有 `hallway:` 和 `hallway_record:`。前者是有回传能力的原流，后者经过转码只供录像。此时在桥接项目的 `.env` 中写 `GO2RTC_STREAM=hallway`。不用改原来的 go2rtc 配置。若尚未接入摄像头，先按 [go2rtc 原项目](https://github.com/AlexxIT/go2rtc) 中对应设备的文档完成接入。

本服务只能使用 NAS 本机回环地址上的 RTSP 和 HTTP 接口，目前不发送用户名、密码或令牌。若 go2rtc 只允许带认证的访问，不要直接取消认证或把端口开放给局域网。先确认现有环境能安全提供本机接口。go2rtc 在独立容器内时，其容器内部的 `127.0.0.1` 与 NAS 本机回环地址可能不同。

## 2. 准备项目目录

1. 从 [GitHub 下载 ZIP](https://github.com/Frisk-ing/go2rtc-synology-talk/archive/refs/heads/main.zip)，解压到 NAS 上一个新的专用项目目录。定位到同时包含 `Dockerfile`、`docker-compose.yml`、`app/`、`config/` 和 `checks/` 的那一级。保留隐藏文件，尤其是 `.dockerignore`。不使用原 go2rtc 目录或监控录像目录。
2. 新建 `.env` 或复制 `.env.example` 后改名。用 UTF-8 纯文本保存。已经有 `.env` 时先备份，不要覆盖。DSM 若不能直接编辑隐藏文件，可以先在电脑上编辑再上传，或在项目的 Compose 编辑器中把对应的 `${变量:-默认值}` 整段替换成带引号的实际值。
3. 选择普通非 root UID/GID。容器用户必须能进入并读取 `config/`，且能在 `checks/` 创建、改名和写文件。使用已有权限即可，不需要特权模式、宿主机 Docker 套接字或整卷写权限。默认编号没有写权限时，仍可在容器日志中查看 `selftest` 结果。

| 设置 | 默认值 | 用途 |
| --- | --- | --- |
| `GO2RTC_STREAM` | `camera` | 只填原流名称。最长 96 个字符，使用英文字母、数字、下划线、点和短横线，首字符不能是点或短横线。 |
| `GO2RTC_RTSP_PORT` | `8554` | 已在 NAS 本机提供服务的 go2rtc RTSP 端口。 |
| `GO2RTC_API_PORT` | `1984` | 获取按需快照、检查单条流的收发计数。预检不依赖这个接口。 |
| `ONVIF_PORT` | `18089` | 在群晖添加摄像机时填写的 HTTP 端口。 |
| `RTSP_PORT` | `18554` | 群晖根据 ONVIF 返回的地址取流，默认路径 `/camera01`。 |
| `VIDEO_WIDTH` / `VIDEO_HEIGHT` / `VIDEO_FPS` | `1920` / `1080` / `20` | 与原流匹配的正整数。只影响 ONVIF 描述，不能改变视频分辨率或帧率。 |
| `PUID` / `PGID` | `65534` / `65534` | 运行程序的数字用户和组编号。按本机权限调整。 |

四个端口各不相同。桥接端口须大于等于 1024。本机多个实例请分别使用独立目录、不同项目名和不同桥接端口。一个实例一次只负责一台摄像头。

## 3. 通过 Container Manager 启动

进入 **Container Manager → 项目 → 新增**，选上面的专用目录及其中的 `docker-compose.yml`，按项目向导构建并启动。不要创建 Web Station 门户。首次构建需要获取 Python 基础镜像、FFmpeg 和 libopus。若界面版本不支持本地 Dockerfile 构建，可以在支持 Docker Compose 的 Linux NAS 上按[首页命令](../README.md)启动。

Compose 使用 [Docker 主机网络](https://docs.docker.com/engine/network/drivers/host/)。桥接程序只监听 `127.0.0.1`，只接收本机连接。这个限制不能隔离同机的不受信任进程。请勿添加 `ports:`、反向代理、端口转发或对外隧道。环境变量的读取规则见 [Docker Compose 文档](https://docs.docker.com/compose/how-tos/environment-variables/variable-interpolation/)。

在容器日志中确认有 `started NAS-only 127.0.0.1`、`silent=True` 和 `profile=clean40`。如果首次启动就显示 `silent=False`，停止操作并检查是否误用了旧的 `config/mode.txt`。

## 4. 只用 File Station 做检查

服务已启动后，在项目的 `config/` 目录新建纯文本文件 `test.request`。每次只写一行，保存后查看 `checks/` 下的结果，或在容器日志中查找 `selftest`。结果中的 `request` 必须与本次填写的值相同。

| 何时用 | 文件内容示例 | 结果文件 | 检查范围 |
| --- | --- | --- | --- |
| 添加摄像机之前 | `preview-1` | `preview.json` | 验证 ONVIF 音频输出、视频和现场声、TCP/UDP 对讲协商。没有发送语音，也没有验证物理扬声器。无需录像订阅。 |
| 录像已开始 | `read-2` | `read.json` | 额外检查已有桥接取流连接的发送字节是否增长。没有发送语音。 |
| 确认现场知情、无人正在讲话、仍处于静音保护 | `silent-3` | `silent.json` | 短暂占用回传通道，发送 300 ms 数字静音，检查发送计数、通道释放和原取流连接。某些相机会自行发出提示音。 |
| 需要排查音画延迟时 | `timing-4` | `timing.json` | 同时收取原流和桥接流约 20 秒，估算本机额外音画传输差。不会保存媒体。 |

等待上一次检查结束再发下一次。后缀为 1 至 10 位数字，重做同一项时换一个数字，例如 `preview-5`。启动时已存在的请求、未发生变化的请求和不符合格式的内容会被忽略。不要额外加 `.txt` 后缀。每类结果只保留最新版。

命令行对应为 `docker compose exec bridge python -B verify.py preview`。将最后一个参数换为 `health`、`read`、`silent` 或 `timing` 即可。命令行结果直接打印，不写检查文件。`health` 只检查程序与依赖能否使用，不证明取流成功。

## 5. 接入 Surveillance Station

1. `preview` 的 `ok` 应为 `true`。此时 `recording_advanced` 为 `false` 符合预期，预检不要求已经开始录像。
2. 使用可用授权手动添加摄像机。品牌选 **[ONVIF]**，型号选 **所有功能**，地址为 `127.0.0.1`，HTTP 端口为 `18089` 或实际配置值。桥接端没有账号认证，不要填写 NAS、米家或摄像机密码。此地址仅供同机群晖使用。
3. 测试连接并加载能力。确认 H.265 和 G.711、录音开关、录像计划和保存位置。需要选择传输方式时，预览和录像使用 RTSP/TCP。初次建议使用独立测试设备，保留原录像路径与设置。无空闲授权时，先导出配置和重要录像，再安排维护窗口。直接更换原有型号可能造成设置重置或短暂停录。
4. 确认群晖录制列表中的新录像时长增长。运行 `read`，之后在现场同意时运行 `silent`。后者成功应同时有 `ok=true`、`silent_frames=15`、`silent_bytes_sent>0`、`released=true`、`udp_released=true` 和 `recording_advanced=true`。这些属于传输层证据。
5. 新建 `config/mode.txt`，内容仅为一行 `talk-enabled`。在下一次 `read` 的结果中确认 `silent_only=false`。仅在发起新对讲时读取开关。手机和电脑用原有群晖账户连接，确认该用户具备对讲权限，客户端可以访问麦克风。
6. 先用一个客户端说一句话，停一秒再数数，稍等再松开。请摄像头旁的人确认字头、连贯性和音量。随后再试另一端，并在群晖确认新录像继续写入。没有现场反馈时不能只凭日志判断扬声器效果。

## 6. 停用与回退

先结束正在进行的通话，再把 `config/mode.txt` 改为 `muted`，确认下一次只读检查显示 `silent_only=true`。仅停用语音无需重启。需要完全移除转接时，先让群晖恢复原来的取流方式，核对原摄像机配置、历史录像和新录像写入，再停桥接项目。不要删除录像目录。升级或重建前备份 `.env`、`config/` 和当前可用版本，在维护窗口操作，启动后重新验收。
