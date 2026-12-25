# 第三方组件与来源

本项目的**原始代码**采用 MIT 协议（见 [LICENSE](LICENSE)）。
下面列出全部第三方依赖、模型、云服务和参考项目。**不同组件协议不同，请按各自的协议使用。**

---

## 一、语音识别（ASR）相关

| 名称 | 作者 / 组织 | 协议 | 用途 | 链接 |
|---|---|---|---|---|
| Whisper | OpenAI | MIT | 本地版语音识别、语种探测 | https://github.com/openai/whisper |
| faster-whisper | SYSTRAN | MIT | Whisper 的 CTranslate2 加速实现 | https://github.com/SYSTRAN/faster-whisper |
| CTranslate2 | OpenNMT | MIT | 推理引擎，负责量化与加速 | https://github.com/OpenNMT/CTranslate2 |
| Silero VAD | snakers4 (Silero Team) | MIT | 语音活动检测（切句） | https://github.com/snakers4/silero-vad |
| SenseVoice | 阿里通义实验室 | 模型协议见上游 | 备选识别后端（经硅基流动调用） | https://github.com/FunAudioLLM/SenseVoice |

## 二、机器翻译（MT）相关

| 名称 | 作者 / 组织 | 协议 | 用途 | 链接 |
|---|---|---|---|---|
| NLLB-200 | Meta AI | **CC-BY-NC-4.0（非商用）** | 本地版翻译 | https://huggingface.co/facebook/nllb-200-distilled-600M |
| opus-mt / Marian NMT | 赫尔辛基大学 NLP 组 | CC-BY-4.0 | 早期版本的翻译 | https://github.com/Helsinki-NLP/Opus-MT |
| Hugging Face Transformers | Hugging Face | Apache-2.0 | 加载上述模型的框架 | https://github.com/huggingface/transformers |
| PyTorch | Meta / Linux 基金会 | BSD-3-Clause | 深度学习运行时 | https://pytorch.org |

> ⚠️ **NLLB-200 是非商用协议。** 如果要把本项目用于商业用途，必须替换掉 NLLB，或只使用纯 API 版（翻译走云服务，遵守对应云厂商的服务条款）。

## 三、云服务（按各自服务条款使用）

| 服务 | 提供方 | 用到的能力 | 条款 |
|---|---|---|---|
| 阿里云百炼 · Paraformer | 阿里云 | 流式语音识别 | 阿里云服务协议 |
| 阿里云百炼 · 通义千问 | 阿里云 | 机器翻译 | 阿里云服务协议 |
| DeepSeek API | 深度求索 | 语音识别 `/v1/tools/asr` + 翻译 | DeepSeek 开放平台条款 |
| 硅基流动 | SiliconFlow | 语音识别 + 翻译 + 屏幕翻译（Qwen3-VL） | SiliconFlow 服务条款 |
| OpenAI API | OpenAI | whisper-1 + gpt-4o-mini（含屏幕翻译视觉） | OpenAI 使用条款 |
| 阿里云百炼 · qwen3-vl-plus | 阿里云 | 屏幕翻译：视觉理解 + 翻译（截图会发送到该服务） | 阿里云服务协议 |

**本仓库不包含任何 API Key**，使用者需自行申请并遵守对应平台条款。

**屏幕翻译**（v3.0）会把屏幕截图发送到阿里云百炼；请勿在含敏感信息的画面上使用。

## 四、Python 运行时与打包

| 名称 | 作者 / 组织 | 协议 | 用途 |
|---|---|---|---|
| Python | Python Software Foundation | PSF-2.0 | 运行时 |
| PyInstaller | PyInstaller 开发组 | GPL-2.0 + 打包例外条款 | 打包成 exe |
| Pillow | Python Pillow 团队（源自 PIL） | HPND | 图像合成与字体渲染 |
| NumPy | NumPy 开发者 | BSD-3-Clause | 数值运算 |
| sounddevice | Matthias Geier | MIT | 麦克风采集（PortAudio 封装） |
| SoundCard | Bastian Bechtold | BSD-3-Clause | 系统声音回环采集 |
| websockets | Aymeric Augustin 等 | BSD-3-Clause | 与云端的 WebSocket 通信 |
| Inno Setup | Jordan Russell / Martijn Laan | Inno Setup License（允许自由分发） | 生成 Windows 安装包 |
| OpenCV（opencv-contrib-python） | OpenCV 社区 | Apache-2.0 | 屏幕翻译的玻璃合成（cv2.remap / resize） |
| PortAudio | PortAudio 社区 | MIT | 底层音频 I/O（经 sounddevice） |

## 五、视觉参考（**只参考了风格，未使用其代码或素材**）

| 项目 | 作者 | 参考了什么 | 链接 |
|---|---|---|---|
| Liquid-Glass | 见仓库 | 液态玻璃的视觉风格与分层窗口思路 | https://github.com/rdev/liquid-glass-react （同类参考实现之一，具体引用见仓库历史） |
| grok-icon-study | 见仓库 | 角色表情的画法与形态 | 参考项目 |

> 说明：本项目里的角色与玻璃效果都是**自己用 Pillow 重新绘制**的，没有复制上述项目的代码或图片资源。
> `grok_geo.json` 是渲染角色用的几何参数文件；如果你判断它与上游项目的协议存在冲突，可以删除该文件并把 `icon.py` 换成你自己的图形。
>
> ⚠️ **免责声明**：Grok bot 形象版权归 **xAI** 所有，**禁止商用及分发**；本项目仅将其作为**占位符**供学习参考，与 xAI 无任何关联。Grok 是 xAI 的商标。

## 六、字体

界面文字使用系统自带的 **Microsoft YaHei（微软雅黑）** 与 **Consolas**，不随本项目分发字体文件，仅在本机调用。

---

如果发现有遗漏或标注错误的来源，欢迎提 Issue 指正。
