# go2rtc-synology-talk

让接入 go2rtc 的摄像头在群晖 **Surveillance Station** 里提供对讲按钮。手机仍用 **DS cam**，电脑仍用 **Surveillance Station Client**。两端都通过群晖操作，不需要在手机上打开 go2rtc。

[English](docs/README.en.md) · [群晖图形界面部署](docs/install.md) · [常见问题](docs/troubleshooting.md) · [复现测试](docs/testing.md) · [MIT](LICENSE)

> **先确认相机支持的格式。** 当前版本需要同一台 NAS 上的 go2rtc 提供 **H.265 视频、Opus 现场声和 Opus 对讲回传轨**。只看到 RTSP 画面还不够。仅提供 H.264、AAC 或 G.711 回传的设备不能直接套用。

## 工作方式

```text
手机 DS cam / 电脑 Surveillance Station Client
                     ↕  使用原有群晖账号
             Surveillance Station
                     ↕  ONVIF + RTSP
            本机桥接服务  127.0.0.1
                     ↕  RTSP
                  go2rtc
                     ↕
                   摄像头
```

| 方向 | 处理方式 |
| --- | --- |
| 摄像头到群晖 | H.265 视频直接转发。现场声由 Opus 转为 8 kHz 单声道 G.711 A 律，音视频使用同一个单调时钟基准。 |
| 群晖到摄像头 | 接收 TCP 或本机 UDP 的 G.711 μ 律或 A 律，整理乱序和重复包，处理短缺口，再按固定节奏发送 Opus。 |
| 默认音质 | `clean40` 使用 16 kHz 单声道编码、40 ms 分包、80 kb/s 目标码率和轻度降噪。可以单独关闭降噪做对比。 |

这套处理最初用于改善手机讲话后，摄像头扬声器出现的沙沙声和断字。原型在一套小米摄像头、go2rtc 1.10.0、Surveillance Station 9.3 和 Device Pack 6.3.1 环境中完成过安卓 DS cam 真人试听。公开版将流名、端口和视频参数改成可配置项，另做了模拟设备测试。其他型号、固件和电脑客户端的实际听感请分别验证。

## 快速开始

只在可信的同一台 Linux NAS 上运行。已有录像时，先备份摄像机配置和重要片段。更换群晖摄像机型号可能重置设置并中断录像。优先在空闲授权上验证，保留原设备和录像。

1. 确认 go2rtc 已经能访问这台摄像头，记下 `streams:` 下的**流名**。不要把原始摄像头地址或密码放进本仓库。
2. 在 NAS 上解压 [源码 ZIP](https://github.com/Frisk-ing/go2rtc-synology-talk/archive/refs/heads/main.zip)，进入包含 `docker-compose.yml` 的目录。使用 DSM 的读者可直接看[无 SSH 步骤](docs/install.md)。
3. 首次安装时复制配置模板。将 `GO2RTC_STREAM` 改成实际流名，按真实视频参数填写分辨率和帧率。容器的非 root 用户需要读取 `config/` 和写入 `checks/`。

```sh
cp -n .env.example .env
# 先编辑 .env，再运行下面的命令
docker compose up -d --build
docker compose exec bridge python -B verify.py health
docker compose exec bridge python -B verify.py preview
```

4. 确认健康检查显示 `silent_only: true`，预检显示 `ok: true`。在 Surveillance Station 手动添加 **[ONVIF] → 所有功能**，地址填 `127.0.0.1`，HTTP 端口默认 `18089`。不要在手机里添加这个本机地址。确认能预览、听声，并在群晖录制列表中看到录像时长增长。
5. 现场知情且无人对讲时，依次运行以下检查。第二条会短暂打开回传通道，只发送 300 ms 数字静音。部分设备可能自行播放开麦提示音。

```sh
docker compose exec bridge python -B verify.py read
docker compose exec bridge python -B verify.py silent
```

6. 两项均为 `ok: true`，且静音结果包含 `released: true`、`recording_advanced: true` 后，才在**宿主机项目目录**显式开启新通话的语音回传。

```sh
printf '%s\n' talk-enabled > config/mode.txt
docker compose exec bridge python -B verify.py health
```

确认 `silent_only: false`，再用 DS cam 说一句短话，请现场人员确认字头、句尾和连贯性。要恢复保护，先结束通话，再把 `config/mode.txt` 的内容改为 `muted`。模式和音质方案在下一次通话生效，无需重启容器。

## 使用边界

- 本服务只实现这条链路用到的 ONVIF 操作。手动添加一个视频源，不支持局域网自动发现、云台控制或远程修改相机参数。
- 本机接口没有单独的账号验证。共享主机网络的进程也能访问。**不要映射、反代或转发这两个端口**，不要为此关闭原有的 go2rtc 安全设置。详细前提见[部署说明](docs/install.md)。
- 转接程序不保存麦克风录音，不将手机说话混入历史录像。开麦时能否同时听到现场声，还取决于客户端和相机。每次只用一个客户端讲话。
- 容器健康、成功发包和录制列表是三种不同的证据。请分别核实服务、现场听感和录像写入。
- 项目不包含摄像机凭据、录像、测试音频、第三方二进制或 NAS 管理脚本。不会操作录像目录、重启 go2rtc 或更改群晖授权。

基于 [go2rtc](https://github.com/AlexxIT/go2rtc) 的本机接口工作。桥接代码采用 [MIT 许可证](LICENSE)，依赖组件由各自项目提供。
