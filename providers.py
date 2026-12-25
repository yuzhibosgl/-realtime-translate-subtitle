"""各服务商的接口预设。

翻译一律走 OpenAI 兼容的 /chat/completions，所以只有 base/model 不同。
识别分两类：
  · dashscope  → paraformer 流式 WebSocket（唯一能实时的）
  · http        → OpenAI 兼容的 /audio/transcriptions（分段上传）
服务商若没有识别，就需要单独再填一个百炼 Key 用于识别。
"""

PROVIDERS = [
    {
        "id": "dashscope",
        "vision_model": "qwen3-vl-plus",
        "name": "阿里云百炼",
        "short": "百炼",
        # 兼容模式地址
        "base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-flash",
        # 识别
        "asr": "dashscope",
        "asr_model": "paraformer-realtime-v2",
        "asr_base": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "asr_ws": "wss://dashscope.aliyuncs.com/api-ws/v1/inference",
        "asr_path": None,
        "asr_send_model": False,
        # 给用户看的获取说明
        "where": "bailian.console.aliyun.com → API-KEY",
        "note": "识别（流式）+ 翻译，一个 Key 够用",
    },
    {
        "id": "openai",
        "vision_model": "gpt-4o-mini",
        "name": "OpenAI",
        "short": "OpenAI",
        "base": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "asr": "http",
        "asr_model": "whisper-1",
        "asr_base": "https://api.openai.com/v1",
        "asr_ws": None,
        "asr_path": "/audio/transcriptions",
        "asr_send_model": True,
        "where": "platform.openai.com/api-keys",
        "note": "识别 + 翻译，一个 Key 够用（国内网络可能连不上）",
    },
    {
        "id": "siliconflow",
        "vision_model": "Qwen/Qwen3-VL-32B-Instruct",
        "name": "硅基流动",
        "short": "硅基流动",
        "base": "https://api.siliconflow.cn/v1",
        "model": "Qwen/Qwen2.5-7B-Instruct",
        "asr": "http",
        "asr_model": "FunAudioLLM/SenseVoiceSmall",
        "asr_base": "https://api.siliconflow.cn/v1",
        "asr_ws": None,
        "asr_path": "/audio/transcriptions",
        "asr_send_model": True,
        "where": "cloud.siliconflow.cn → API 密钥",
        "note": "识别（SenseVoice）+ 翻译，一个 Key 够用",
    },
    {
        "id": "deepseek",
        "vision_model": None,
        "name": "DeepSeek",
        "short": "DeepSeek",
        "base": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "asr": "http",
        "asr_model": None,
        "asr_base": "https://api.deepseek.com/v1",
        "asr_ws": None,
        "asr_path": "/tools/asr",
        "asr_send_model": False,
        "where": "platform.deepseek.com → API keys",
        "note": "识别 + 翻译，一个 Key 够用（识别为整段，延迟略高）",
    },
]

BY_ID = {p["id"]: p for p in PROVIDERS}
DEFAULT_ID = "dashscope"

DASHSCOPE_ASR = BY_ID["dashscope"]


def screen_name(p):
    """界面显示用的服务商名：没有视觉模型的服务商标注「不支持屏幕翻译」。"""
    return p["name"] + ("" if p.get("vision_model") else "（不支持屏幕翻译）")


def get(pid):
    return BY_ID.get(pid or DEFAULT_ID, BY_ID[DEFAULT_ID])


def needs_asr_key(pid):
    """这个服务商是否要额外填百炼 Key 来做识别。"""
    p = get(pid)
    return p["asr"] is None