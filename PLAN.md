# PrivateTranslator — Final Engineering Plan v1.0

> **冻结日期**：2026-12-19  
> **联合裁决**：Antigravity × Codex（GPT-6.3-Astra）双主脑共同策划与双审把关  
> **执行方式**：Orchestrator 模式（双主脑定方案与验货，轻量快速子代理执行编码与测试）  
> **项目路径**：`D:\PrivateTranslator`  
> **目标平台**：Windows 11（i9-12900H / 64 GB RAM / RTX 3050 Ti Laptop 4 GB VRAM）  
> **核心语言**：日文 → 台湾繁体中文（主力：日文 YouTube、轻声/耳语音声、影音字幕与歌词）

---

## 一、核心架构决议（薄自研统一本机内核）

彻底放弃 `LiveCaptions-Translator`（Windows 黑盒字幕）与多开源整包并行的评测路线，采用**单一统一本机内核**，从第 1 天起同时支撑桌面浮窗、本机网页与第三方软件 API：

```text
Windows 系统播放声音（任意播放器 / YouTube / 音声）
            │
     PyAudioWPatch (WASAPI Loopback)
            │
      PCM 16kHz Mono (soxr)
            │
     Silero VAD (ONNX 断句)
            │
影音文件 ─ PyAV ─→ core/asr.py (CPU INT8, faster-whisper)
            │
字幕/歌词/文字 ──→ 原文与时间轴
            │
     core/translator.py (Ollama GPU 优先 + 滑动上下文 + 术语表)
            │
    术语占位符保护 → OpenCC s2twp → 还原受保护译名
            │
         FastAPI (127.0.0.1)
    ┌───────┼────────┐
    │       │        │
 PySide6  本机网页  第三方软件
 置顶浮窗  HTML/JS  /v1/translate & /v1/chat/completions
```

三条架构铁律：
1. **收音只有一份**：全局单一 Live 会话，捕获 Windows 默认输出设备混音（换设备后允许重新点击开始，不做自动切设备与浏览器插件）。
2. **推理只有一份**：桌面浮窗、本机网页、外部 API 全部调用同一个 `core/translator.py` 与单把异步推理锁。
3. **客户端不碰模型**：浮窗与网页只做交互、展示与导出；收音线程永不阻塞等待推理。

---

## 二、硬件与模型冻结配置（零额外下载起跑）

依托本机已有缓存与 Ollama 模型，**ASR 跑 CPU INT8（吃 i9 多核 + 64 GB RAM），翻译 LLM 独享 4 GB GPU**：

| 维度 | 即时字幕（Live） | 完整精翻（Quality） |
|---|---|---|
| ASR 模型 | `kotoba-whisper-v2.0-faster`（日文）；其他语言可配 `faster-whisper-large-v3-turbo-ct2` | 同左（共用单一 `faster-whisper` 适配器） |
| ASR 设备 | CPU INT8（8 线程） | CPU INT8（8 线程） |
| ASR 解码 | `beam_size=1` | `beam_size=5` |
| 翻译模型 | `sakura-1.5b`（1.3 GB，GPU 余量足） | `hf.co/SakuraLLM/GalTransl-v4-4B-2601:Q5_K_S`（2.8 GB，GPU 优先，允许部分 CPU 卸载） |
| 翻译上下文 | 2048 ctx，最近 2 句已定稿历史 | 4096 ctx，最近 6 句已定稿历史 |
| 台湾繁中 | 术语占位符保护 → OpenCC `s2twp` → 还原（重叠时优先保护长词） | 同左 |
| 忠实翻译 | 无额外审查层；保留口语、称谓、情绪与亲密语气；失败保留原文可重译 | 同左 |

### 关键工程护栏
1. **ASR 单一契约与替换阈值**：
   - `core/asr.py` 对外只暴露 `transcribe_pcm(pcm_16k, language, beam_size)`。
   - **唯一换 ASR 触发条件**：M1 子代理实测预热后普通短句 CPU 推理持续 **> 1.2 秒且出现队列积压**，才在 `core/asr.py` 内部替换为本机 SenseVoice ONNX（不改其他任何文件）。
   - **幻觉抑制**：强制 `condition_on_previous_text=False`；仅在「典型幻觉短句完整匹配 + 低语音置信度 / 近静音 / 异常重复」同时满足时过滤，不盲杀正常片尾台词。
2. **4 GB 显存调度与唯一回退**：
   - 废除旧代码硬编码的 `num_gpu=0`，默认交由 Ollama 加载 GPU，启动后记录实际显存卸载情况。
   - Live 与 Quality **互斥**：同一时间只保留 1 个翻译模型常驻，切换时先释放上一个模型；实时字幕运行期间精翻请求返回忙碌状态。
   - **唯一运行时回退**：明确发生 OOM / CUDA 加载失败且释放重试 1 次仍失败时，同模型切 CPU 并在 UI 显示降级提示（不因普通超时或格式错降级）。
3. **日语句尾否定防抖与反积压**：
   - **不对 ASR 中间片段做中文翻译**（防止「好きじゃない」先出「喜歡」再变「不喜歡」）。
   - M1 先仅出 **Final** 固定繁中字幕；如需中间反馈再开淡灰日文 Draft。
   - VAD 初始参数：静音断句 500 ms、前置 300 ms、后置 200 ms、单段最长 8 秒、偏宽松语音阈值兼顾轻声耳语，UI 提供收音电平指示。
   - 实时音频使用**有界队列**：积压超限时明确提示并丢弃最旧未处理实时片段；文件精翻不得丢弃任何片段。

---

## 三、技术栈与 API 协议

### 技术栈
- **运行环境**：`Python 3.12`（使用本机 `uv` 创建项目独立 `.venv`）
- **核心库**：`PyAudioWPatch`、`soxr`、`onnxruntime`（Silero VAD）、`faster-whisper`、`httpx`（Ollama API）、`opencc`、`PyAV`、`FastAPI` + `Uvicorn`、`PySide6`
- **前端与状态**：原生 HTML / CSS / JS（由 FastAPI 同源提供）；配置与术语用 JSON；任务状态用内存 + 输出文件

### 本机 API 协议（监听 `127.0.0.1`）

| 方法 | 路径 | 阶段 | 职责与约束 |
|---|---|---|---|
| `GET` | `/health` | M1 | 返回后端、ASR 与 Ollama 模型/GPU 状态 |
| `POST` | `/v1/live/start` | M1 | 幂等启动系统收音（控制锁串行） |
| `POST` | `/v1/live/stop` | M1 | 幂等停止系统收音（控制锁串行） |
| `GET` | `/v1/live/status` | M1 | 查询当前收音状态、电平、队列积压与降级标志 |
| `WS` | `/v1/captions` | M1 | **纯只读广播流**（字段：`id, state, start_ms, end_ms, ja, zh_tw`）；订阅/断开不影响收音；慢订阅者不得阻塞主流程 |
| `POST` | `/v1/translate` | M2 | 原生文字精翻接口（含语言、模式、上下文、术语） |
| `POST` | `/v1/chat/completions` | M2 | 约 30 行极简 OpenAI 兼容壳（供沉浸式翻译、PotPlayer、LunaTranslator 等第三方软件直连）；仅支持 `messages`、`model`（仅映射到 `live`/`quality`）、`stream=false`，不做 SSE/工具调用 |
| `POST` | `/v1/jobs` | M3 | 提交影音/字幕/歌词文件精翻任务 |
| `GET` | `/v1/jobs/{id}` | M3 | 查询任务进度与输出下载 |

*注：未来接入 **Modal** 线上精翻时，只需在 `core/translator.py` 下新增同接口远端 Provider，本版不写远端适配也不装 Modal SDK。*

---

## 四、精简目录结构（13 个核心源码文件）

```text
D:\PrivateTranslator\
├─ PLAN.md                 # 本规划文档（Final Plan v1.0）
├─ README.md               # 启动说明
├─ requirements.txt        # 精简依赖清单
├─ config.json             # 模型路径、设备、断句参数
├─ glossary.json           # 用户自定义人名与术语表
├─ main.py                 # (1) 唯一启动入口：Qt 主线程 + 后台 Uvicorn 线程
├─ api.py                  # (2) FastAPI 路由与只读 WS 广播
├─ core\
│  ├─ audio.py             # (3) WASAPI Loopback 收音、soxr 重采样、电平与缓冲
│  ├─ vad.py               # (4) Silero VAD ONNX 断句与有界队列
│  ├─ asr.py               # (5) faster-whisper 封装（单一契约 + 幻觉抑制）
│  ├─ translator.py        # (6) Ollama 调用、单锁互斥、上下文、术语保护、OpenCC
│  ├─ live.py              # (7) 实时流水线调度
│  ├─ media.py             # (8) PyAV 影音音轨提取
│  ├─ subtitles.py         # (9) SRT/VTT/LRC/TXT 解析导出（M3 复用旧版纯净实现）
│  └─ jobs.py              # (10) 内存文件任务与进度
├─ ui\
│  ├─ overlay.py           # (11) PySide6 置顶无边框半透明字幕浮窗
│  └─ web\
│     ├─ index.html        # (12) 单页本机网页（含内嵌 CSS）
│     └─ app.js            # (13) 网页交互逻辑
└─ output\                 # 翻译成品输出目录
```

---

## 五、三个里程碑与真人 3 分钟验货标准

### M1 — 今天就能看 YouTube 与听音声（核心优先级 60%）
- **交付**：`main.py` 一键启动 + WASAPI Loopback + Silero VAD + Kotoba CPU ASR + Sakura GPU 翻译 + OpenCC + FastAPI 控制/只读 WS + PySide6 置顶浮窗（开始/停止、拖动、半透明、字号、最近两行、收音电平与状态）。
- **真人 3 分钟验货**：第 1 分钟看日文 YouTube；第 2 分钟切轻声/音声；第 3 分钟暂停恢复、切 PotPlayer、停止重开。
- **停止条件**：免插件持续出字幕、预热后普通短句约 ≤ 2 秒出译文、连续播放不积压延迟、静音不刷幻觉、启停不卡死。**M1 未过，禁止开 M2。**

### M2 — 本机网页文字精翻 + 第三方兼容 API
- **交付**：本机网页文字翻译页 + GalTransl-4B 精翻 + 滑动上下文 + `glossary.json` 术语表 + `/v1/translate` + 极简 `/v1/chat/completions` + Live/Quality 安全互斥切换。
- **真人 3 分钟验货**：贴入含人名/称谓/否定句/亲密对白的日文检查忠实度；加术语重翻确认一致性；用外部请求测两个 API 端点；切回实时字幕确认 Sakura 正常恢复不崩显存。

### M3 — 拖入影音、字幕与歌词导出成品
- **交付**：拖入 MP3/WAV/MP4/MKV 与 TXT/SRT/VTT/LRC；转录 + 上下文精翻 + 简单进度条；导出繁中 SRT、双语 SRT、TXT、LRC（原字幕/歌词时间轴完整保留）。M3 复用 `New project 3/backend/subtitles.py` 独立解析导出逻辑。
- **真人 3 分钟验货**：拖入日文 SRT 导出并在 PotPlayer 核对时间轴；拖入 ~30 秒影音验证全流程；拖入 LRC 确认时间标签保留。**M3 通过即冻结 v1，进入真实日用期。**

---

## 六、Orchestrator 分工规范（双总监审查 + 快速子代理执行）

| 角色 | 职责范围 |
|---|---|
| **总监 A：Antigravity（主脑）** | 拆解明确施工单、派发给底下快速子代理执行、第一轮验收代码与运行结果、汇总给用户拍板 |
| **总监 B：Codex（Astra）** | 架构顾问 + 独立代码审查员（Code Reviewer），专门给子代理写出的代码挑毛病、查逻辑漏洞，不亲自写大段代码也不乱跑实验 |
| **执行小弟：轻量快速子代理** | 按施工单负责**搭建环境、编写代码、执行冒烟测试与耗时采样**（省 token、跑得快），完成后交回双总监审查 |

### 闭环流程（每个里程碑都照这个跑）
1. **双总监定施工单**：我按本计划拆成具体小任务，写清要改哪几个文件、做到什么样。
2. **快速子代理干活**：派轻量快速子代理写代码 + 跑基本检查，把结果和报错原样报回来。
3. **双总监一起验货**：我先看一遍，再让 Codex（Astra）独立审一遍挑毛病；有问题就打回给子代理修，直到两边都点头。
4. **交给你 3 分钟实测**：你亲自打开看日文 YouTube / 听音声，觉得好用再进下一步。

### 各阶段子代理交付与验收清单（报告严格限定 5 项：**操作、预期、实际、耗时、异常原文**）
- **M1 子代理**：建好 `uv` Python 3.12 环境、按计划写出 M1 代码、确认本机模型与系统声音能正常抓取、测出识别与翻译耗时及显存占用，连跑 3 次开关不卡死。
- **M2 子代理**：写出本机网页文字精翻与两个 API 接口、测通 `Sakura → GalTransl → Sakura` 切换不崩显存。
- **M3 子代理**：写出影音/字幕/歌词导入导出、核对导出字幕时间轴与编码完整。
