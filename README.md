# DLSS5 Anything Edge

[![License: MIT](https://img.shields.io/badge/license-MIT-yellow.svg)](LICENSE)

Unofficial Chromium / Microsoft Edge fork of [DLSS Anything](https://github.com/zabusa2007/dlss-anything).
It adds Bilibili support, a master switch, stability fixes for the local bridge, and real-time
quality tuning for DLSS 5 playback.

> This project is not affiliated with or endorsed by NVIDIA, Google/YouTube, Plex, Bilibili,
> or the upstream DLSS Anything project. DLSS is a trademark of NVIDIA Corporation.
>
> This repository does **not** include or redistribute NVIDIA's DLSS 5 model/runtime, the
> DLSS 5 Video Player package, or the official Companion App runtime. Install those from the
> upstream releases first. See [Requirements](#requirements) and [Install](#install).

## English summary

- Source fork for Windows + Edge/Chromium. Based on DLSS Anything v0.1.4; the extension manifest
  reports 0.1.3 and the bridge package reports 0.1.4.
- Keeps YouTube and Plex support and adds Bilibili VOD / bangumi playback, a master switch,
  Bilibili season-page active-episode resolution, and cookie-aware source extraction.
- Includes stability work: wait-to-buffer playback, worker teardown after cancelled jobs,
  a bridge startup mutex, and per-tab isolation so hidden tabs do not render.
- Quality profile: RTX Video Super Resolution, HEVC Main10 at CQ 14, NVENC p7, and adaptive
  neural resolution (1080p for up to 25 fps content, 720p for 30 fps output).
- Contains extension source and the full modified local bridge Python package. It excludes
  NVIDIA binaries/models and the Companion/Player runtimes; the official Companion + the full
  DLSS 5 Video Player 0.28.2 package are required.
- Tested on Windows with Edge and an RTX 5060 Laptop. Other GPUs, browsers, and clean-room
  installations are unverified.

For a non-Chinese reader: install the official Companion and full Player 0.28.2, close Edge and
the standalone player, run `scripts/apply-bridge.ps1`, load `extension/` unpacked in Edge, enable
the master switch, then play a supported video. A detailed English walkthrough is in
[docs/INSTALL.md](docs/INSTALL.md); the main README sections below are in Chinese.

## 这是什么

这是一个基于 **DLSS Anything** 的 Chromium / Microsoft Edge 定制版本，重点放在：

- 在 B站普通视频、分 P 视频和番剧上使用 DLSS 5 神经渲染；
- 让实时播放跟得上视频的播放时间，而不是靠降低帧率换质量；
- 修复本地桥接在多标签页、取消任务和重复启动时的稳定性问题；
- 在 RTX 50 系显卡上提供一套经过验证的画质配置。

仓库只包含可再分发的源码。上游 Companion 安装器、DLSS 5 Video Player 完整包、NVIDIA DLSS 5
模型/神经运行时均需从官方发布页获取，本项目不重新分发它们。

## 特性

- **站点**：YouTube、Plex Web、B站点播（含分 P）与 B站番剧。
  B站直播、稍后再看列表页、DRM 页面和页内广告不在支持范围内。
- **总开关窗口**：随扩展打开，统一控制所有标签页；另附可选的 Windows 置顶辅助脚本。
- **B站适配**：
  - 季页 `/bangumi/play/ss...` 会读取剧集列表的 active 项，转成当前集的 `ep...` URL，
    不再枚举整季或回退到第 1 集。
  - 通过扩展的 `cookies` 权限向**本机**桥接提供登录 Cookie，以获取登录后可见的画质；
    临时 Cookie 文件由桥接在解析完成后删除。
- **实时与稳定**：
  - 默认开启 Wait for DLSS：先缓冲，渲染落后时短暂等待，避免播放头越过尚未生成的帧；
  - 只有当前可见标签页渲染；后台标签页不会创建/保留渲染会话；
  - 任务被取消后重建 resident NeuralWorker，避免连续出现 Feature 18 错误；
  - 本地桥接启动使用命名互斥量，多个标签页同时请求时只启动一个实例。
- **画质**：
  - 默认使用 RTX Video Super Resolution 放大，而不是 DLSS Super Resolution；
  - 按实际渲染帧率自适应神经分辨率：≤25fps 保留 1080p，30fps 输出（含 60fps 源降到 30fps）
    使用 720p；
  - 桥接以 HEVC Main10、CQ 14、NVENC p7 编码。
  - 扩展中的 `Neural resolution` 仍显示 1080p 上限，HUD 显示的是实际使用的神经分辨率。

## 仓库内容

```text
extension/                     Chromium / Edge 扩展源码（直接加载解压缩扩展）
bridge/
  dlss5_bridge/                完整本地桥接 Python 包（含本仓库的修复）
  dlss5-bridge-host.bat        Companion 使用的 native messaging host 启动脚本
scripts/
  apply-bridge.ps1             把自定义桥接源码覆盖到已安装的 Companion
  optional/                    可选 Windows 辅助脚本
docs/
  INSTALL.md                   详细安装、验证与故障排查
  ENGINEERING.md               改动、策略与实测记录
LICENSE                        MIT 许可证（上游）
NOTICE.md                      第三方声明与致谢
```

## Requirements

- Windows 10/11 x64（本项目只在 Windows 上验证过）
- Microsoft Edge 或 Chromium 116+
- NVIDIA GeForce RTX 50 系列 GPU；能够运行上游 DLSS 5 的驱动
- 已安装 [DLSS Anything Companion](https://github.com/zabusa2007/dlss-anything/releases)
- 已下载并解压完整版 **DLSS 5 Video Player 0.28.2**（win64 包）：
  <https://github.com/2600th/dlss5-video-player/releases/tag/dlss5-video-player-v0.28.2>
- 首次使用时建议关闭独立运行的 DLSS 5 Video Player，避免与桥接争用神经运行时锁。

测试环境：Windows、Edge、RTX 5060 Laptop、DLSS Anything Companion v0.1.4、DLSS 5 Video Player
0.28.2。其他显卡、浏览器和系统版本未验证。

## Install

完整步骤和故障排查见 [docs/INSTALL.md](docs/INSTALL.md)。简要流程：

1. 安装官方 **DLSS Anything Companion**（Windows 版），并确认它能找到完整版 DLSS 5 Video Player
   0.28.2。安装完成后关闭独立播放器。
2. 退出 Edge，运行仓库内的桥接覆盖脚本（会先自动备份已安装的桥接）：

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\apply-bridge.ps1
   ```

   也可以手动把 `bridge/dlss5_bridge/*.py` 复制到
   `%LOCALAPPDATA%\DLSS5Stream\bridge\dlss5_bridge\`。不要只复制 `bridge/` 而丢掉 Companion
   提供的 Python、ffmpeg、yt-dlp 和 native messaging 注册。
3. 如果你已经安装了官方 DLSS Anything 扩展，请先禁用或移除它。本扩展使用与上游相同的固定
   扩展 ID，两者不能同时在同一个 Edge 配置中加载。
4. 打开 `edge://extensions/`，开启开发人员模式，点击“加载解压缩的扩展”，选择本仓库的
   `extension/` 文件夹。扩展 ID 应为 `efbbifiaeiclfidgdajgecjnaccfhmja`。
5. 打开扩展的“DLSS 5 总开关”，打开一个支持的视频并播放。首次会经历源解析和首次神经渲染的
   缓冲，之后视频会按正常播放时间推进。

> 官方 Companion 安装器负责安装 runtime、注册 native messaging host，并在扩展的 setup 页面
> 显示 Ready；本仓库只替换它的 `dlss5_bridge` Python 源码，不包含这些 runtime。

## 画质与实时策略

本仓库的默认档位为：

- Source quality：1080p
- Neural Upstream：开启
- Upscaler：RTX Video Super Resolution
- DLSS Super Resolution target：Off
- Render frame rate：30fps
- Wait for DLSS：开启
- 编码：HEVC Main10 / CQ 14 / NVENC p7

桥接会根据实际渲染帧率选择神经档：

| 实际渲染帧率 | 神经分辨率 | 显示放大 |
|---|---|---|
| ≤25fps（如 24fps 番剧） | 1080p | RTX VSR |
| >25fps（30fps 输出；60fps 源会降到 30fps） | 720p | RTX VSR |

在 RTX 5060 Laptop 上，1080p60 的 B站视频以 30fps 渲染时，使用 720p 自适应档可以得到约
**2.0–2.15× realtime** 的 HUD 读数，连续播放时 30s 任务约 18–20s。该数据只代表本机测试，
不同 GPU、驱动和片源会有差异。

**这是为实时播放做的取舍**：60fps 片源不渲染满 60fps；1080p 神经档在 30fps 输出时本机追不上
实时。需要更高分辨率时可在扩展选项里调整，但实时性无法保证。

## B站使用与隐私

- B站适配会请求 `cookies` 权限，读取 `bilibili.com` 的登录 Cookie，并通过扩展与本机桥接之间
  的本地通道交给桥接。桥接把它写入临时 Netscape Cookie 文件交给 yt-dlp 解析视频源，解析后
  删除该临时文件。
- Cookie 只在本机使用；扩展/桥接不向任何第三方服务发送遥测。视频流本身仍通过 yt-dlp 从 B站获取。
- 只在你有权观看的内容上使用。登录画质、平台条款和地区限制由你自行确认。
- 如果不需要 B站登录画质，可以在 Edge 扩展管理页移除该权限；B站适配可能因此只能拿到较低画质。
- B站接口和 yt-dlp 提取器可能变化。适配器失效时，以 `%LOCALAPPDATA%\DLSS5Stream\bridge.log`
  和扩展“设置/诊断”页面的提示为准。

## 已知限制

- 不是 NVIDIA 官方产品，也不是 Edge 商店扩展；需要开发人员模式并长期保留 `extension/` 文件夹。
- 仓库不包含 NVIDIA 模型、完整播放器包或 Companion 安装器。缺少它们时只能得到 “Companion
  app not installed” 或模拟模式。
- B站只支持点播和番剧页，不支持直播、DRM 或需要站点客户端保护的内容。
- 打开新视频、跳转或切回后需要一次 Wait for DLSS 缓冲；不存在的“零延迟”不能保证。
- 本机测试通过后未在其他 GPU / 浏览器 / 系统版本上做完整回归。
- 上游 companion/player 更新可能改变协议；本仓库基于 0.1.4 / 0.28.2 的接口编写。

## 许可证与致谢

本仓库及其派生的扩展/桥接源码沿用上游的 **MIT License**，见 [LICENSE](LICENSE)。原始版权归
DLSS 5 Stream contributors 所有。本仓库的改动同样按 MIT 许可发布，第三方声明见
[NOTICE.md](NOTICE.md)。

- 上游扩展与 Companion：[zabusa2007/dlss-anything](https://github.com/zabusa2007/dlss-anything)
- 独立播放器（模型与 runtime 不随本仓库分发）：
  [2600th/dlss5-video-player](https://github.com/2600th/dlss5-video-player)

本项目与上述上游作者、NVIDIA、Google/YouTube、Plex、Bilibili 均无关联。
