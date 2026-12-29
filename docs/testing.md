# 开发与离线验证

[返回首页](../README.md)

所有命令在仓库根目录执行。测试使用合成数据、临时回环端口、模拟摄像头和模拟录制客户端。不会调用麦克风、连接真实 NAS，或向扬声器播放音频。不要用 `-O` 禁用断言。

## 基础回归

需要 Python 3.11 或更高版本、libopus、带 libopus 支持的 FFmpeg。Linux 可使用系统安装的 `libopus.so.0`，Windows 可将 `LIBOPUS_PATH` 设置为已知来源的本地动态库绝对路径。确保命令行能找到 `ffmpeg`。除操作系统提供的库和可执行程序外，运行服务和下面的测试都只用 Python 标准库。

```sh
python -B tests/run.py
```

测试覆盖 ONVIF、RTSP 协商、TCP/UDP、会话释放、RTP 序号回绕、断流处理、编码、乱序整理、噪声处理、默认静音和配置校验。用 `-v` 查看各项。部分负向用例会输出模拟的解码或连接错误，以最后的退出状态为准。缺库导致跳过测试时，运行器返回非零状态。

## 经过实际 go2rtc 的回环

从 [go2rtc v1.10.0 官方发行页](https://github.com/AlexxIT/go2rtc/releases/tag/v1.10.0) 获取与你的系统匹配的可执行程序并核对完整性。仓库不附带二进制。默认识别本次验证的 Windows x64 版 `lab/go2rtc.exe`，其 SHA-256 为 `2bd3bbeceb099eb24474e00efdb3f50477eb252295cd30c2ea2ee99709e7af96`。也可以通过 `GO2RTC_BIN` 传入已核对的绝对路径。其他平台或版本需要同时把 `GO2RTC_SHA256` 设为可信来源给出的对应小写摘要。

```sh
python -B lab/station_local.py
python -B lab/loopback.py --pattern burst --udp --packet-ms 140 --seconds 6.16
python -B lab/loopback.py --pattern missing --law PCMA --seconds 5.6
python -B lab/loopback.py --pattern chaotic --udp --seconds 30.8 --timing --seed 581229
```

- `station_local.py` 只为本次测试启动一个独立的 go2rtc 子进程，使用随机本机端口，测试后停止该子进程。模拟上游、HTTP、ONVIF、RTSP/UDP 和 RTSP/TCP，检查六种方案的静音输出、短时间再次开麦、通道释放和并行取流。另测文件触发的只读检查、300 ms 静音检查和开麦状态下拒绝静音检查。结果写到 `eval/station.json`。
- `loopback.py` 将不含真实人声的确定性字节序列送进模拟系统。接收端对照同一版 libopus 按正确顺序编码的参考负载，检查内容、包数、序号和时间戳。`--pattern missing` 故意少发一个包，期望 `exact=false` 且 `expected_gap=true`，表示在指定位置按设计进行了缺口处理。
- `recording_seq_gaps=0` 表示并行取流模拟器收到的 RTP 序号连续。模拟视频仅用于测试传输，不验证摄像头画质或 NAS 落盘。计时数据会随主机调度变化。

## 首次公开版验证记录

环境为 Windows x64、Python 3.12、FFmpeg、libopus 和上面的 go2rtc 1.10.0。以下是这组命令的一次实测结果。

| 用例 | 结果 |
| --- | --- |
| 基础回归 | 116 项通过，无跳过 |
| 六种强制静音方案 | 126 个包与预期的数字静音逐包相同。独立静音检查另计。 |
| 连续两个包迟到 | 154 / 154 帧与顺序参考相同 |
| 人为丢失一个包 | 140 / 140 帧符合带缺口处理的参考 |
| 30.8 秒随机抖动和重复包 | 770 / 770 帧与顺序参考相同，录制方向无序号缺口 |

公开版 Compose 文件通过 [Compose 规范](https://github.com/compose-spec/compose-spec/blob/main/schema/compose-spec.json) 的结构检查。首次发布环境没有 Docker 引擎，未在该环境实建镜像，也未把公开模板覆盖到在用 NAS。原型的实机试听结果只适用于相应设备。请在自己的硬件上完成[预览、静音回传、现场听感和录像检查](install.md)。
