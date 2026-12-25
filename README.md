# 实时语音翻译字幕 · Live Translate Subtitle

[![Release](https://img.shields.io/github/v/release/yuzhibosgl/-realtime-translate-subtitle?color=2f81f7&label=release)](https://github.com/yuzhibosgl/-realtime-translate-subtitle/releases/latest)
[![License](https://img.shields.io/badge/license-MIT-3fb950.svg)](LICENSE)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%20%7C%2011%20x64-0078d6.svg)](#系统要求)
[![Size](https://img.shields.io/badge/installer-47.8%20MB-d29922.svg)](https://github.com/yuzhibosgl/-realtime-translate-subtitle/releases/latest)

**[⬇️ 下载最新版](https://github.com/yuzhibosgl/-realtime-translate-subtitle/releases/latest)**　·　
[安装包](https://github.com/yuzhibosgl/-realtime-translate-subtitle/releases/latest/download/live-translate-subtitle-v3.1.0-setup.exe)　·　
[便携版](https://github.com/yuzhibosgl/-realtime-translate-subtitle/releases/latest/download/live-translate-subtitle-v3.1.0-portable.zip)

把正在说的话，实时翻成字幕，浮在屏幕最上层。

课上老师讲英文、网课没有字幕、线上会议跟不上——这个工具会一边听，一边把话变成双语字幕。**外语一律译成中文，中文译成英文**。

v3.0 还多了**屏幕翻译**：按 `Ctrl+Alt+T`，把屏幕上的外文直接「果冻拉伸」成一张玻璃译文页。

v3.1 起屏幕翻译按当前服务商家里的视觉模型（百炼 / OpenAI / 硅基流动），一个 Key 就行；DeepSeek 官方 API 没有视觉模型，它的选项后面标了「（不支持屏幕翻译）」。

> ⚠️ **免责声明**：界面里的 **Grok bot 形象**，版权归 **xAI** 所有，**禁止商用及分发**。本项目仅将其作为**占位符**供学习参考，与 xAI 无任何关联。

![字幕条](screenshots/01-overlay.png)

<sub>玻璃质感的字幕条，右上角两个独立开关：麦克风和系统声音，可以同时开。</sub>

---

## 特性

- **实时双语字幕**：流式识别，话音未落字就出来；每条都保留原文，方便对照
- **屏幕翻译（v3.0 新增，v3.1 支持多家）**：`Ctrl+Alt+T` 或托盘菜单 → 截图交给当前服务商的视觉模型（百炼 qwen3-vl-plus / OpenAI gpt-4o-mini / 硅基流动 Qwen3-VL；DeepSeek 无视觉模型）→ 逐行「原文 → 译文」的玻璃结果页；不用另装 OCR 模型
- **果冻拉伸 + 30fps**：结果页从字幕条原地弹簧拉伸出来；拖动流畅；屏幕翻译期间语音识别自动暂停
- **两个音源独立开关**：麦克风（听现场说话）和系统声音（听电脑在放什么），互不影响，可同时开
- **4 家服务商任选，一个 Key 就能跑**：阿里云百炼 / DeepSeek / 硅基流动 / OpenAI，选错服务商时程序会自动认出 Key 属于哪家
- **纯 API 版安装包约 48 MB**：不需要显卡、不需要下载模型，拷到任何 Windows 电脑就能用
- **也可以完全本地跑**：Whisper + NLLB + Silero VAD，断网可用，音频不出本机
- **玻璃质感界面**：纯 Win32 分层窗口逐像素合成，无边框、置顶、点击不抢焦点；点角色头像可收成一个可拖动的小球，不挡板书
- **零依赖安装**：提供 Inno Setup 安装包，装到用户目录，不需要管理员权限

| 设置窗口 | API Key 窗口 |
|---|---|
| ![设置](screenshots/02-settings.png) | ![Key](screenshots/03-api-key-dialog.png) |

| 屏幕翻译 · loading 页 | 屏幕翻译 · 结果页 |
|---|---|
| ![屏幕翻译 loading](screenshots/05-screen-loading.png) | ![屏幕翻译结果](screenshots/06-screen-result.png) |

---

## 屏幕翻译（v3.0 新增）

按 **Ctrl+Alt+T**，或右键托盘图标 →「屏幕翻译（视觉大模型）」：

1. 字幕条先隐身截屏（约 0.1 秒）→ 从原位「果冻拉伸」成玻璃 loading 页（约 1 秒）；
2. 截图交给**当前服务商的视觉模型**（阿里云百炼 qwen3-vl-plus / OpenAI gpt-4o-mini / 硅基流动 Qwen/Qwen3-VL-32B-Instruct），一次返回每行「原文 → 译文」；DeepSeek 的 Key 没有视觉模型，服务商列表里标了「不支持屏幕翻译」；
3. 模型回来（通常几秒，满屏文字十几秒）后正文换成译文；滚轮翻页；点「✕ 返回」/ 右键 / 再按一次热键回到字幕条。

- 结果页可以按住拖动，松手重抓玻璃背景。
- 屏幕翻译期间语音识别自动暂停，返回后自动恢复。
- 和实时字幕用同一个阿里云百炼 Key，不需要新增设置。
- 动画 30fps：宽高按欠阻尼弹簧从字幕条矩形插值到结果页矩形（过冲约 8% 再回弹）。

---

## 它是怎么工作的

两条链路，同一套界面：

```
纯 API 版
  音频 ─► VAD 切句 ─► Paraformer 流式识别（云端）─► 文本 ─► 通义千问 / DeepSeek（云端）─► 字幕

本地版
  音频 ─► Silero VAD 切句 ─► Whisper 识别（本地）─► 文本 ─► NLLB-200 翻译（本地）─► 字幕

屏幕翻译（v3.0 新增）
  屏幕截图 ─► 当前服务商的视觉模型（qwen3-vl-plus / gpt-4o-mini / Qwen3-VL）─► 逐行「原文 → 译文」─► 玻璃结果页
```

四个环节里，**前三个是 AI**，第四个是纯工程：

| 环节 | 做什么 | 谁来干 |
|---|---|---|
| 切句 | 判断哪一段真的有人在说话，在静音处切开 | VAD（模型）或能量阈值（纯算法） |
| 识别 ASR | 音频 → 文字 | Paraformer / Whisper（云端或本地模型） |
| 翻译 MT | 文字 → 另一种文字 | 大语言模型或专用翻译模型 |
| 呈现 | 逐像素合成玻璃窗口 | 自己写的 Win32 渲染 |

---

## 用到的模型

| 模型 | 来源 | 类型 | 结构 | 在链路上的作用 |
|---|---|---|---|---|
| **Paraformer**（paraformer-realtime-v2） | 阿里云百炼 | 语音识别 ASR | 非自回归，一次预测整句；「可预测对齐」拿时间戳 | API 版的主力识别，流式返回 |
| **Whisper** | OpenAI | 语音识别 ASR | 编码器—解码器 Transformer，80 维梅尔频谱输入，30 秒窗口，自回归解码 | 本地版识别；也能做语种探测 |
| **SenseVoice** | 阿里云 / 硅基流动 | 语音识别 ASR | 非自回归轻量模型 | 备选识别后端 |
| **Silero VAD** | snakers4 | 语音活动检测 | 很小的逐帧二分类网络 | 本地版切句 |
| **NLLB-200** | Meta | 机器翻译 MT | 编码器—解码器 Transformer，靠目标语种标记决定输出语言 | 本地版翻译（**非商用协议**） |
| **opus-mt** | 赫尔辛基大学 NLP | 机器翻译 MT | 编码器—解码器 Transformer | 早期版本用过 |
| **通义千问 / DeepSeek / GPT-4o-mini** | 各自的云服务 | 机器翻译 MT | decoder-only 大语言模型，按指令翻译 | API 版主力翻译 |
| **qwen3-vl-plus** | 阿里云百炼 | 视觉语言模型 VLM（多模态） | 视觉编码器 + 大语言模型，直接「看图」输出文字 | 屏幕翻译（百炼） |
| **gpt-4o-mini（视觉）** | OpenAI | 视觉语言模型 VLM | 多模态大语言模型 | 屏幕翻译（OpenAI） |
| **Qwen3-VL-32B-Instruct** | 硅基流动 | 视觉语言模型 VLM | 视觉编码器 + 大语言模型 | 屏幕翻译（硅基流动） |

完整来源、协议、链接见 **[THIRD_PARTY.md](THIRD_PARTY.md)**。

---

## 快速开始

### 方式一：装安装包（推荐给使用者）

从 **[Releases](https://github.com/yuzhibosgl/-realtime-translate-subtitle/releases/latest)** 下载 `live-translate-subtitle-v3.1.0-setup.exe`，双击安装，选安装位置即可。首次启动会让你选服务商、填 API Key，验证通过就会自动记住。

不需要管理员权限，装到 `%LOCALAPPDATA%\Programs\实时翻译API版`。

### 方式二：从源码跑

```bash
git clone https://github.com/yuzhibosgl/-realtime-translate-subtitle.git
cd -realtime-translate-subtitle

# 纯 API 版（轻量）
pip install -r requirements-api.txt
python live_translate_api.py

# 本地版（要先下载模型，建议有 NVIDIA 显卡）
pip install -r requirements-api.txt -r requirements-local.txt
python live_translate.py
```

环境要求：Windows 10/11 x64、Python 3.10+。

常用参数：

```bash
python live_translate_api.py --source mic      # 只开麦克风
python live_translate_api.py --source system   # 只开系统声音
python live_translate_api.py --source both     # 两个都开
python live_translate_api.py --console         # 只在终端输出，不开窗口
```

---

## 配置服务商

| 服务商 | 识别 | 翻译模型 | 一个 Key 够吗 | 去哪拿 |
|---|---|---|---|---|
| 阿里云百炼 | 流式 paraformer | qwen-flash | ✅ | bailian.console.aliyun.com |
| DeepSeek | 整段 `/v1/tools/asr` | deepseek-chat | ✅ | platform.deepseek.com |
| 硅基流动 | 整段 SenseVoice | Qwen2.5-7B | ✅ | cloud.siliconflow.cn |
| OpenAI | 整段 whisper-1 | gpt-4o-mini | ✅ | platform.openai.com |

配置写在程序目录的 `api_config.json`（已在 `.gitignore` 里，不会被提交）：

```json
{
  "provider": "dashscope",
  "key": "sk-你的key",
  "asr_key": "",
  "mic": true,
  "system": false
}
```

`provider` 可选：`dashscope` / `deepseek` / `siliconflow` / `openai`。

---

## 项目结构

```
live_translate.py       本地版主程序（Whisper + NLLB）
live_translate_api.py   纯 API 版主程序（Paraformer + 大模型）
overlay.py              字幕窗口：玻璃渲染、动画、托盘、收成小球
glass_dialog.py         玻璃质感的 Key 设置窗口（自绘 + 自处理键盘）
providers.py            服务商表（base / model / 识别方式）
screen_vlm.py           屏幕翻译：截图 → 各家的视觉模型 → 译文
icon.py                 表情球渲染
grok_geo.json           表情球的几何数据
packaging/              打包脚本（PyInstaller + Inno Setup）
docs/使用说明.txt        面向使用者的中文说明书
screenshots/            截图
```

打包：

```powershell
powershell -File packaging/build_api.ps1
```

> 打包有三个坑记录在脚本注释里：`_ctypes.pyd` 需要 `ffi.dll`；缺 `libssl-3-x64.dll` / `libcrypto-3-x64.dll` 会让 HTTPS 失效；`tkinter` 已经不需要了。

---

## 实测数据

同一台机器（RTX 5060 Laptop 显卡 + 2560×1600 屏）实测，取中位数：

| 指标 | 数值 |
|---|---|
| 流式识别首字延迟 | < 0.5 s |
| 整段识别（2.4 s 音频） | 0.9 – 1.2 s |
| 云端翻译 | 0.3 – 1.0 s |
| 界面帧率 | 稳定 30 fps（含果冻动画与拖动） |
| 安装包体积 | 47.8 MB |
| 屏幕翻译：按键 → loading 页出现 | ≈ 1.0 s |
| 屏幕翻译：视觉模型返回 | 4.4 s（幻灯片）/ 15–23 s（满屏文字） |

---

## 已知限制

- **纯 API 版必须联网**。断网就停，这是它的设计取舍。
- **识别质量受环境影响**：安静环境下中英文都很稳，有口音、有背景噪音时会掉字；放音乐时可能出现重复输出的“幻觉”。
- **只支持 Windows**（重度依赖 Win32 分层窗口）。
- **界面只有中文**。
- 本地版用到的 NLLB-200 是**非商用协议**，商用请换掉它。
- **屏幕翻译要发截图**给阿里云百炼（同一把 Key），画面文字越密越慢（满屏 15–22 秒）；OCR/翻译可能漏字或看错，花哨背景效果一般；屏幕翻译期间语音识别暂停。

---

## 协议与致谢

本项目代码采用 [MIT 协议](LICENSE)。

第三方库、模型、云服务、视觉参考项目的作者与协议，全部列在 **[THIRD_PARTY.md](THIRD_PARTY.md)**，请务必一并阅读 —— 其中有**非商用限制**的组件（NLLB-200）。

这个项目站在很多人的肩膀上，尤其是：OpenAI 的 Whisper、Meta 的 NLLB、阿里云的 Paraformer 与通义千问、snakers4 的 Silero VAD、以及所有把权重和代码公开出来的人。

**关于界面形象**：界面中的 Grok bot 形象版权归 **xAI** 所有，**禁止商用及分发**；此处仅将其作为占位符供学习参考。本项目与 xAI 无任何关联。如需商用，请自行替换 `icon.py` 与 `grok_geo.json` 中的角色素材。

---

## English

A real-time speech translation subtitle overlay for Windows. It listens to your microphone or to the audio your computer is playing, streams the speech into cloud (or local) ASR, translates it, and renders a translucent always-on-top subtitle bar.

- Foreign languages → Chinese; Chinese → English
- 4 providers (Alibaba DashScope, DeepSeek, SiliconFlow, OpenAI), one API key each
- Pure-API build is ~20 MB and needs no GPU; a local build (Whisper + NLLB + Silero VAD) works offline
- UI is a hand-written Win32 layered window — no UI framework
- Screen translation (v3.0, multi-provider in v3.1): press Ctrl+Alt+T — the bar jelly-stretches into a glass result page showing line-by-line original → translation, powered by the current provider's vision model (qwen3-vl-plus / gpt-4o-mini / Qwen3-VL; DeepSeek has no vision model); speech recognition pauses while it is open

Code is MIT licensed. See [THIRD_PARTY.md](THIRD_PARTY.md) for third-party components — note that NLLB-200 is **non-commercial**.

**Disclaimer:** the Grok bot character shown in the UI is the property of **xAI**. It is used only as a placeholder for study and reference; **commercial use and redistribution are prohibited**. This project is not affiliated with xAI.
