# 本机网页 · M1

1. 双击项目根目录的 `Start-Console.cmd`。它使用现有 `.venv`，复用已就绪的内核，或在当前窗口运行 `main.py` 并等待就绪，再打开默认浏览器。若由此窗口启动内核，请保留窗口，退出时关闭浮窗。
2. 已经运行浮窗时，点击「控制台」。
3. 也可在浏览器访问 [本机控制台](http://127.0.0.1:18765/control/)，根路径会跳转到这里。更改端口后按 `config.json` 的 `server.port` 替换 18765。

直接打开 `index.html` 可离线预览。`file:` 下两个通道均显示离线，连接层不联网。网页只控制内核，收音来自 Windows 默认播放设备。网页与浮窗共用一个会话，任一客户端停止都会影响所有人。关闭或刷新网页不会停止收音。

## 连接层

用 `<script defer src="./kernel.js"></script>` 在页面逻辑之前加载，无需构建。调用 `window.createKernel({onStatus, onHealth, onConnection, onCaption})` 创建客户端。

- `connect()` 启动同源轮询和订阅，`disconnect()` 断开，`retry()` 立即请求刷新并恢复断开的通道。切回标签页也会刷新。每个接口的轮询不重入，失败后独立退避，最长 15 秒。
- `onConnection({api, ws})` 分别报告状态接口和字幕流的 `connecting`、`online` 或 `offline`。API 在线不能保证模型可用。
- `start()` 和 `stop()` 分别向 `/v1/live/start` 和 `/v1/live/stop` 发送空体 POST，仅在用户明确操作时调用。成功触发 `onStatus(live)` 并兑现 `Promise<live>`，失败或被新命令取代时拒绝并返回 Error。预热期间可直接停止。超时或断开时服务器可能仍在执行，请以新状态为准。写请求不会自动重试。

## 原始回调数据

- `onStatus(live)` 来自 `GET /v1/live/status` 或启停结果。按 `starting`、`running` 判断预热与运行，停止后 `device_name` 可能保留。平滑电平 `level` 为 0–1。积压看 `queue_size`、`queue_maxsize`、`backlog_warning`，丢段和原始缓冲溢出分别看 `dropped_segments`、`raw_overflow_count`。另有 `last_asr_ms`、`last_translate_ms`、`last_translate_fallback`、`degraded_cpu`、`degraded_reason`、`captions_count`、`error`。
- `onHealth(health)` 来自 `GET /health`，包含 `status`、`asr`、`translator` 和较低频的 `live` 快照。模型状态可查看 `asr.loaded`、`translator.ollama_reachable`、`translator.active_model`、`translator.vram_status`。实时显示以 `onStatus` 为准。
- `onCaption(msg)` 来自只读 `WS /v1/captions`。仅接受 `state="final"`、正整数 `id`、有效的毫秒区间 `start_ms` 至 `end_ms` 和非空文本 `ja`、`zh_tw`。保留重复台词，翻译失败时译文可能回退至原文。时间轴按本次收音累计，ID 和字幕总数跨启停延续，内核重启会重置。慢订阅者可能漏句，断线期间无回放。

## 界面与接入约定

网页按本机影音工具设计。常驻操作是开始、停止、查看电平和读字幕，模型、队列与错误详情收进右上角的系统诊断。预览照片只在空闲示例里显示，真实字幕用深色底。只有用户主动操作才会启停收音，刷新、重连和关闭分页都不改变收音状态。

字幕仅保存在分页内存。回看和搜索期间新字幕继续到达，列表避免强制滚动。没有场次 ID 时，按观察到的启停、时间码回退和串流中断分场，断线前后可能拆成两场。若客户端错过完整启停且时间码未回退，仍可能合并。后端今后可在状态与字幕中同时提供稳定的场次 ID。

页面布局参考 [OBS 的音量表](https://obsproject.com/kb/audio-mixer-guide)、[Windows 即时字幕](https://support.microsoft.com/en-us/accessibility/windows/use-live-captions-to-better-understand-audio) 和 [YouTube Studio 的字幕时间码](https://support.google.com/youtube/answer/2734705)。本地文件 `coast.jpg` 来自くろふね的[鎌倉高校前駅](https://commons.wikimedia.org/wiki/File:鎌倉高校前駅20190626-P1030485.jpg)，按 [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) 使用，页面以 CSS 裁切并加暗底。

## 后续规划（尚未接入）

- M2 预留 `POST /v1/translate` 和 `POST /v1/chat/completions`。兼容接口计划仅支持 `messages`、`model`（live 或 quality）和 `stream=false`。术语、上下文格式及忙碌错误响应待定。
- M3 预留 `POST /v1/jobs` 和 `GET /v1/jobs/{id}`。文件提交方式、进度字段和下载协议待定。
