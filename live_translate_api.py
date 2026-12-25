"""实时语音翻译字幕 · API 版 v3.0.0

识别：阿里云 paraformer-realtime-v2（WebSocket 流式）
翻译：通义千问 qwen-flash（OpenAI 兼容 HTTP）
屏幕翻译：qwen3-vl-plus（截图 → 视觉大模型，Ctrl+Alt+T）

全程不需要本地模型，只要有网络和 key 就能跑。
界面与本地版完全一致（overlay.py / icon.py 原样复用）。
"""
import argparse
import asyncio
import json
import logging
import os
import queue
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path

import numpy as np

import providers

SAMPLE_RATE = 16000
BLOCK = 1600                 # 100ms，音源与识别都按这个切
APP_VERSION = "3.1.0"


def app_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


LOG = app_dir() / "live_translate_api.log"
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(LOG, encoding="utf-8"), logging.StreamHandler()],
)
log = logging.getLogger("api")

# ---------------- 配置 ----------------
MT_MODE = os.environ.get("LIVE_MT_MODE", "auto").lower()
CLOUD_KEY_FILE = Path(os.environ.get("LIVE_MT_KEY_FILE", r"D:\API Key.txt"))
CLOUD_BASE = os.environ.get("LIVE_MT_BASE_URL",
                            "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/")
CLOUD_MODEL = os.environ.get("LIVE_MT_MODEL", "qwen-flash")
CLOUD_TIMEOUT = float(os.environ.get("LIVE_MT_TIMEOUT", "4.0"))
CLOUD_CTX_TURNS = 4
ASR_MODEL = os.environ.get("LIVE_ASR_MODEL", "paraformer-realtime-v2")
ASR_WS_URL = "wss://dashscope.aliyuncs.com/api-ws/v1/inference"

# 用户选的服务商与两把 key（识别可能来自另一个服务商）
PROVIDER_ID = os.environ.get("LIVE_PROVIDER", providers.DEFAULT_ID)
API_KEY = ""            # 翻译用 key
ASR_KEY = ""            # 识别用 key（百炼不支持识别时由用户另填）
VISION_MODEL = ""       # 屏幕翻译用的视觉模型（按当前服务商；DeepSeek 没有）
ASR_KIND = "dashscope"  # dashscope / http
ASR_BASE = ""           # http 识别用的 base
ASR_PATH = "/audio/transcriptions"   # http 识别的路径（各家不同）
ASR_SEND_MODEL = True                # 上传时是否带 model 字段
MIC_ON = True                        # 麦克风开关（记住上次的选择）
SYS_ON = False                       # 系统声音开关


def config_path():
    return app_dir() / "api_config.json"


def load_app_config():
    """读 api_config.json：服务商 + key。环境变量优先，方便调试。"""
    global PROVIDER_ID, API_KEY, ASR_KEY, CLOUD_BASE, CLOUD_MODEL, VISION_MODEL
    global ASR_KIND, ASR_MODEL, ASR_WS_URL, ASR_BASE, ASR_PATH, ASR_SEND_MODEL
    global MIC_ON, SYS_ON

    cfg = {}
    p = config_path()
    try:
        if p.exists():
            cfg = json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        log.exception("api_config.json 解析失败，忽略")

    PROVIDER_ID = os.environ.get("LIVE_PROVIDER") or str(cfg.get("provider") or PROVIDER_ID)
    cur = providers.get(PROVIDER_ID)
    PROVIDER_ID = cur["id"]

    API_KEY = (os.environ.get("LIVE_MT_API_KEY") or str(cfg.get("key") or "")).strip()
    ASR_KEY = (os.environ.get("LIVE_ASR_API_KEY") or str(cfg.get("asr_key") or "")).strip()

    CLOUD_BASE = str(cfg.get("base_url") or cur["base"]).rstrip("/")
    CLOUD_MODEL = str(cfg.get("model") or cur["model"])
    # 屏幕翻译：按服务商出自己的视觉模型；api_config.json 里 vision_model 可手动覆盖
    VISION_MODEL = str(os.environ.get("LIVE_VISION_MODEL")
                       or cfg.get("vision_model")
                       or cur.get("vision_model") or "")

    ASR_KIND = cur["asr"] or "none"
    ASR_MODEL = cur["asr_model"] or ""
    ASR_BASE = (cur["asr_base"] or "").rstrip("/")
    ASR_WS_URL = cur["asr_ws"] or ASR_WS_URL
    ASR_PATH = cur.get("asr_path") or "/audio/transcriptions"
    ASR_SEND_MODEL = bool(cur.get("asr_send_model", True))
    MIC_ON = bool(cfg.get("mic", True))
    SYS_ON = bool(cfg.get("system", False))
    if ASR_KIND == "none":
        # 服务商不支持识别：识别固定走百炼
        d = providers.DASHSCOPE_ASR
        ASR_KIND, ASR_MODEL, ASR_BASE = "dashscope", d["asr_model"], d["asr_base"]
        ASR_WS_URL = d["asr_ws"]
        if not ASR_KEY:
            ASR_KEY = ""

    log.info("服务商=%s 翻译=%s 识别=%s(%s) 屏幕翻译=%s", cur["name"], CLOUD_MODEL,
             ASR_MODEL, ASR_KIND, VISION_MODEL or "不可用")


def save_app_config(provider_id, key, asr_key=""):
    # 保留文件里已有的其它字段（音源开关、自定义模型等），只更新 key 相关
    data = {}
    try:
        p = config_path()
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8-sig")) or {}
    except Exception:
        data = {}
    data.update({
        "provider": provider_id,
        "key": key,
        "asr_key": asr_key,
    })
    try:
        config_path().write_text(json.dumps(data, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
        log.info("配置已保存到 %s", config_path())
        return config_path()
    except Exception:
        log.exception("保存配置失败")
        return None


def save_sources(mic, sys_):
    """记住音源开关，下次启动沿用。"""
    global MIC_ON, SYS_ON
    MIC_ON, SYS_ON = bool(mic), bool(sys_)
    data = {}
    try:
        p = config_path()
        if p.exists():
            data = json.loads(p.read_text(encoding="utf-8-sig")) or {}
        data["mic"] = MIC_ON
        data["system"] = SYS_ON
        p.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        log.exception("保存音源开关失败")


def _load_config():
    """读取程序目录的 mt_config.json。"""
    global CLOUD_BASE, CLOUD_MODEL, CLOUD_KEY_FILE, MT_MODE, ASR_MODEL
    p = app_dir() / "mt_config.json"
    if not p.exists():
        return
    try:
        cfg = json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        log.exception("mt_config.json 解析失败，使用默认配置")
        return
    CLOUD_BASE = str(cfg.get("base_url") or CLOUD_BASE).rstrip("/")
    CLOUD_MODEL = str(cfg.get("model") or CLOUD_MODEL)
    CLOUD_KEY_FILE = Path(cfg.get("key_file") or CLOUD_KEY_FILE)
    MT_MODE = str(cfg.get("mode") or MT_MODE).lower()
    ASR_MODEL = str(cfg.get("asr_model") or ASR_MODEL)


def read_key():
    """当前配置里的翻译 key。"""
    return API_KEY


def probe_key(key, base=None, model=None, timeout=8.0):
    """验证 key。返回 (状态, 说明)，状态是 ok / auth / net。"""
    import http.client
    from urllib.parse import urlparse

    base = (base or CLOUD_BASE).rstrip("/")
    model = model or CLOUD_MODEL
    up = urlparse(base)
    base_path = up.path.rstrip("/")
    if not base_path.endswith("/v1") and "/api/paas" not in base_path:
        base_path += "/v1"
    body = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 1, "stream": False})
    conn = None
    try:
        conn = http.client.HTTPSConnection(up.hostname, up.port or 443, timeout=timeout)
        conn.request("POST", base_path + "/chat/completions", body, {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "Content-Length": str(len(body.encode()))})
        resp = conn.getresponse()
        status = resp.status
        raw = resp.read()
        if status in (401, 403):
            return "auth", f"Key 无效或已过期（HTTP {status}）"
        if 200 <= status < 300:
            return "ok", "连接正常"
        if status == 404:
            return "net", f"接口地址可能不对（HTTP 404）"
        detail = ""
        try:
            detail = json.loads(raw).get("error", {}).get("message", "")[:60]
        except Exception:
            pass
        return "net", f"服务返回 HTTP {status} {detail}".strip()
    except Exception as exc:
        return "net", f"无法连接：{exc}"
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def ask_api_key(reason="", provider_id=None, key="", asr_key=""):
    """弹出玻璃风格的设置窗口；返回 dict 或 None（用户取消）。"""
    try:
        import glass_dialog
        return glass_dialog.ask(reason=reason, provider_id=provider_id or PROVIDER_ID,
                                key=key or API_KEY, asr_key=asr_key or ASR_KEY)
    except Exception:
        log.exception("设置窗口打开失败，退回命令行提示")
        return None


def ensure_key(reason=""):
    """确保有可用配置：没有或失效就弹窗，返回 key（取消返回空串）。"""
    load_app_config()
    if API_KEY:
        state, msg = probe_key(API_KEY)
        if state == "ok":
            if providers.needs_asr_key(PROVIDER_ID) and not ASR_KEY:
                pass
            else:
                return API_KEY
        elif state == "net":
            log.warning("启动时无法连接云端（%s），先按已保存配置运行", msg)
            return API_KEY
        else:
            log.warning("已保存的 key 无效：%s", msg)
            reason = reason or f"已保存的 Key 失效：{msg}"
    else:
        reason = reason or "首次使用：选择服务商并填入 API Key"
    got = ask_api_key(reason)
    if not got:
        return ""
    save_app_config(got["provider"], got["key"], got.get("asr_key", ""))
    load_app_config()
    return API_KEY


# ---------------- 文本清理 ----------------
def _clean_tail(text):
    """清掉识别结果结尾的标点碎片，如 `.." .` 或 `,,`。"""
    import re as _re

    if not text:
        return text
    t = text.rstrip()
    for _ in range(4):
        before = t
        t = _re.sub(r"([.。!！?？,，;；:：])\1+", r"\1", t)
        t = _re.sub(r'[\.。,，;；:：\s]*["\'”’)\]]\s*$', "", t)
        t = _re.sub(r"(?:[\.。,，;；:：]\s*){2,}$", lambda m: m.group(0).strip()[:1], t)
        if t == before:
            break
    return t.strip()


def _collapse_repeats(text):
    """折叠模型复读，如 标签标签标签 → 标签。"""
    import re as _re

    # 连续重复 3 次以上的同一片段压成 1 次（英文保留 2 次更自然）
    text = _re.sub(r"([\u4e00-\u9fa5]{1,6})\1{2,}", r"\1", text)
    text = _re.sub(r"\b(\w+)(?:\s+\1\b){2,}", r"\1", text, flags=_re.I)
    return text


# ---------------- 云端翻译 ----------------
class CloudMT:
    """通义千问翻译（带上下文与滚动摘要）。"""

    SYSTEM = ("你是实时字幕翻译引擎。把用户给的句子翻译成{lang}，"
              "先结合上下文修掉语音识别可能的同音词、专名错误，再翻译；"
              "术语准确、语句自然，只输出译文，不加解释。")

    def __init__(self):
        self.key = read_key()
        self.dead = not self.key
        self.fail = 0
        self.auth_failed = False        # key 被服务端拒绝（401/403）
        self._http = None
        self._warm = False
        self._probe_failed = False
        self._summary = ""
        self._turns = 0
        from urllib.parse import urlparse

        u = urlparse(CLOUD_BASE)
        base_path = u.path.rstrip("/")
        if not base_path.endswith("/v1"):
            base_path += "/v1"
        self._host = u.hostname
        self._port = u.port or 443
        self._path = base_path + "/chat/completions"
        log.info("云端翻译 %s：模型=%s 地址=%s",
                 "已启用" if self.key else "缺少 key", CLOUD_MODEL, CLOUD_BASE)

    # --- 连接 ---
    def _conn(self):
        import http.client

        if self._http is None:
            self._http = http.client.HTTPSConnection(self._host, self._port,
                                                     timeout=CLOUD_TIMEOUT)
        return self._http

    def _drop(self):
        try:
            if self._http:
                self._http.close()
        except Exception:
            pass
        self._http = None

    def _post(self, body, timeout=None):
        import http.client

        if timeout:
            conn = http.client.HTTPSConnection(self._host, self._port, timeout=timeout)
            own = True
        else:
            conn = self._conn()
            own = False
        try:
            conn.request("POST", self._path, body, {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.key}",
                "Content-Length": str(len(body.encode()))})
            resp = conn.getresponse()
            status = resp.status
            raw = resp.read()
            try:
                data = json.loads(raw)
            except Exception:
                data = {}
            return status, data
        finally:
            if own:
                conn.close()

    # --- 状态 ---
    def status(self):
        if self.dead:
            return False
        if self._warm:
            return True
        return False if self._probe_failed else None

    def probe(self):
        if self.dead:
            return
        t0 = time.time()
        out = self.translate("Hello.", "zh", [])
        if out:
            log.info("云端探活成功 %.0fms（%s）", (time.time() - t0) * 1000, out)
        else:
            self._probe_failed = True
            log.warning("云端探活失败，界面标记为「未接入」")

    def _system(self, lang):
        s = self.SYSTEM.format(lang=lang)
        if self._summary:
            s += "\n前文提要：" + self._summary
        return s

    def _refresh_summary(self, pairs):
        try:
            convo = "\n".join(s for s, _t in pairs[-8:])
            body = json.dumps({
                "model": CLOUD_MODEL,
                "messages": [
                    {"role": "system", "content": "用一句中文概括这段讲话的主题，"
                                                  "并列出出现过的专有名词，40 字以内。"},
                    {"role": "user", "content": convo}],
                "temperature": 0.0, "max_tokens": 80})
            _status, data = self._post(body, timeout=CLOUD_TIMEOUT * 2)
            s = data["choices"][0]["message"]["content"].strip()
            if s:
                self._summary = s
                log.info("前情提要：%s", s)
        except Exception:
            log.debug("前情提要更新失败", exc_info=True)

    def translate(self, text, dst, context):
        """dst: zh / en。失败返回 None。"""
        if self.dead or not text.strip():
            return None
        lang = "中文" if dst == "zh" else "English"
        msgs = [{"role": "system", "content": self._system(lang)}]
        for s, t in context:
            msgs.append({"role": "user", "content": s})
            msgs.append({"role": "assistant", "content": t})
        msgs.append({"role": "user", "content": text})
        body = json.dumps({
            "model": CLOUD_MODEL, "messages": msgs, "temperature": 0.0,
            "max_tokens": min(400, 40 + len(text) * 3), "stream": False})

        for attempt in (0, 1):
            try:
                status, data = self._post(body)
                if status in (401, 403):
                    # key 失效：停用云端并标记，让界面提示重新输入
                    self.auth_failed = True
                    self.dead = True
                    log.error("API key 被拒绝（HTTP %d），需要重新输入", status)
                    return None
                out = data["choices"][0]["message"]["content"].strip()
                self.fail = 0
                self._warm = True
                self._probe_failed = False
                self._turns += 1
                if self._turns % 10 == 0 and context:
                    threading.Thread(target=self._refresh_summary,
                                     args=(list(context),), daemon=True).start()
                return out or None
            except Exception as exc:
                self._drop()
                if attempt == 0:
                    continue
                self.fail += 1
                log.warning("翻译失败(%d)：%s", self.fail, exc)
                if self.fail >= 3:
                    self.dead = True
                    log.warning("翻译连续失败，本次运行停用云端")
                return None
        return None


# ---------------- 云端识别（流式 WebSocket） ----------------
class CloudASR:
    """paraformer-realtime-v2：音频流式发送，云端返回分句结果。"""

    def __init__(self, key, on_final, stats):
        self.key = key
        self.on_final = on_final          # (text) -> None
        self.stats = stats
        self.q = queue.Queue(maxsize=400)
        self.stop = threading.Event()
        self._last_audio = time.time()
        self.task_id = None
        self.connected = False

    def push(self, pcm_bytes):
        self._last_audio = time.time()
        try:
            self.q.put_nowait(pcm_bytes)
        except queue.Full:
            pass

    def set_key(self, key):
        """换了 key：更新并让连接在下一轮重建。"""
        self.key = key
        self._last_audio = 0        # 触发重连
        log.info("识别连接将使用新的 API key 重建")

    def start(self):
        threading.Thread(target=self._thread, daemon=True).start()

    def _thread(self):
        asyncio.run(self._run())

    async def _run(self):
        backoff = 1.0
        while not self.stop.is_set():
            # 长时间没声音就不维持连接，省流量也避免服务端超时
            if self.q.empty() and time.time() - self._last_audio > 4.0:
                await asyncio.sleep(0.2)
                continue
            try:
                await self._session()
                backoff = 1.0
            except Exception as exc:
                self.connected = False
                log.warning("识别连接异常：%s，%.0f 秒后重连", exc, backoff)
                self.stats["asr_error"] = str(exc)[:40]
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 8.0)

    async def _session(self):
        import websockets

        self.task_id = uuid.uuid4().hex
        async with websockets.connect(
                ASR_WS_URL,
                additional_headers={"Authorization": f"bearer {self.key}",
                                    "X-DashScope-DataInspection": "enable"},
                max_size=None, ping_interval=20) as ws:
            await ws.send(json.dumps({
                "header": {"action": "run-task", "task_id": self.task_id,
                           "streaming": "duplex"},
                "payload": {"task_group": "audio", "task": "asr",
                            "function": "recognition", "model": ASR_MODEL,
                            "parameters": {"format": "pcm", "sample_rate": SAMPLE_RATE},
                            "input": {}},
            }, ensure_ascii=False))
            sender = asyncio.create_task(self._send(ws))
            try:
                async for raw in ws:
                    if isinstance(raw, bytes):
                        continue
                    ev = json.loads(raw)
                    name = ev["header"].get("event")
                    if name == "task-started":
                        self.connected = True
                        self.stats.pop("asr_error", None)
                        log.info("识别会话已建立（%s）", ASR_MODEL)
                    elif name == "result-generated":
                        sent = (ev["payload"].get("output") or {}).get("sentence") or {}
                        txt = (sent.get("text") or "").strip()
                        if txt and sent.get("sentence_end"):
                            self.stats["speech"] = True
                            self.on_final(txt)
                    elif name == "task-failed":
                        raise RuntimeError(ev["header"].get("error_message", "task-failed"))
                    elif name == "task-finished":
                        break
            finally:
                sender.cancel()
                self.connected = False

    async def _send(self, ws):
        idle = time.time()
        while not self.stop.is_set():
            try:
                chunk = self.q.get_nowait()
                idle = time.time()
            except queue.Empty:
                if time.time() - idle > 4.0:
                    try:
                        await ws.send(json.dumps({
                            "header": {"action": "finish-task", "task_id": self.task_id},
                            "payload": {"input": {}}}))
                    except Exception:
                        pass
                    await ws.close()
                    return
                await asyncio.sleep(0.03)
                continue
            try:
                await ws.send(chunk)
            except Exception:
                return


class HttpASR:
    """OpenAI 兼容的分段识别（/audio/transcriptions）。

    这些服务商没有流式接口，所以自己做能量分段：静音够久就把整段上传，
    一次拿回一句结果。延迟比百炼的流式高一点，但能跟着任意服务商走。
    """

    MIN_SPEECH = 0.45
    SILENCE_END = 0.75
    MAX_SEGMENT = 12.0
    RMS_GATE = 0.010

    def __init__(self, on_final, stats):
        self.on_final = on_final
        self.stats = stats
        # 服务商自带识别时（DeepSeek / OpenAI / 硅基流动）用同一把 key；
        # 只有"翻译用别家、识别借百炼"的情况才用 asr_key
        self.key = ASR_KEY or API_KEY
        self.base = ASR_BASE
        self.model = ASR_MODEL
        self.path = ASR_PATH
        self.send_model = ASR_SEND_MODEL
        self.auth_failed = False
        self.stop = threading.Event()
        self.q = queue.Queue()
        self.buf = np.zeros(0, dtype=np.float32)
        self.silence = 0.0

    def push(self, pcm_bytes):
        self._last_audio = time.time()
        try:
            self.q.put_nowait(pcm_bytes)
        except queue.Full:
            pass

    def set_key(self, key):
        self.key = key

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        log.info("分段识别已启动：%s%s", self.base, self.path)
        while not self.stop.is_set():
            if self.auth_failed:
                time.sleep(0.5)
                continue          # key 被拒后不再反复上传，等用户改配置
            try:
                pcm = self.q.get(timeout=0.2)
            except queue.Empty:
                pcm = None
            if pcm:
                block = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
                self.buf = (np.concatenate([self.buf, block]) if len(self.buf) else block)
                rms = float(np.sqrt(np.mean(block ** 2))) if len(block) else 0.0
                self.stats["rms"] = rms
                self.silence = (0.0 if rms > self.RMS_GATE
                                else self.silence + len(block) / SAMPLE_RATE)
            if len(self.buf) and (self.silence >= self.SILENCE_END
                                  or len(self.buf) / SAMPLE_RATE >= self.MAX_SEGMENT):
                seg = self.buf.copy()
                self.buf = np.zeros(0, dtype=np.float32)
                self.silence = 0.0
                if len(seg) / SAMPLE_RATE >= self.MIN_SPEECH:
                    self.stats["speech"] = True
                    self.stats["speech_until"] = time.time() + 1.5
                    try:
                        self._upload(seg)
                    except Exception:
                        log.exception("分段识别失败")
                else:
                    self.stats["speech"] = False

    def _upload(self, seg):
        import http.client
        import io
        import wave
        from urllib.parse import urlparse

        pcm16 = (np.clip(seg, -1.0, 1.0) * 32767).astype("<i2").tobytes()
        bio = io.BytesIO()
        with wave.open(bio, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(pcm16)
        wav = bio.getvalue()

        boundary = "----lt" + uuid.uuid4().hex
        parts = [("--" + boundary + "\r\n").encode()]
        if self.send_model and self.model:
            parts += [
                b'Content-Disposition: form-data; name="model"\r\n\r\n',
                self.model.encode() + b"\r\n",
                ("--" + boundary + "\r\n").encode(),
            ]
        parts += [
            b'Content-Disposition: form-data; name="file"; filename="a.wav"\r\n',
            b"Content-Type: audio/wav\r\n\r\n",
            wav + b"\r\n",
            ("--" + boundary + "--\r\n").encode(),
        ]
        body = b"".join(parts)

        up = urlparse(self.base)
        conn = http.client.HTTPSConnection(up.hostname, up.port or 443, timeout=30)
        try:
            conn.request("POST", up.path.rstrip("/") + self.path, body, {
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "Authorization": f"Bearer {self.key}",
                "Content-Length": str(len(body))})
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", "replace")
            if resp.status in (401, 403):
                if not self.auth_failed:
                    self.stats["asr_error"] = "识别 Key 无效"
                    log.error("识别 Key 被拒绝（HTTP %d），已停止上传；"
                              "请重新填写该服务商的 Key（识别用的是同一把）", resp.status)
                self.auth_failed = True
                return
            if resp.status >= 300:
                log.warning("识别返回 HTTP %d：%s", resp.status, raw[:120])
                return
            try:
                text = (json.loads(raw).get("text") or "").strip()
            except Exception:
                text = raw.strip()
            if text:
                log.info("识别片段: %r", text[:60])
                self.on_final(text)
        finally:
            conn.close()


def make_asr(on_final, stats):
    """按当前服务商选择识别实现。"""
    if ASR_KIND == "dashscope":
        return CloudASR(ASR_KEY or API_KEY, on_final, stats)
    return HttpASR(on_final, stats)


# ---------------- 音频采集 ----------------
class Recorder:
    """麦克风 / 系统声音 / 两者混合，统一转成 16k 单声道 int16 推给识别。"""

    def __init__(self, asr, stats, source="mic"):
        self.asr = asr
        self.stats = stats
        self.source = source
        self.mode = "sys"          # both 模式下：sys=只听系统声音，mic=只听麦克风
        # 两个独立的音源开关，界面上各管各的，可以同时打开
        self.mic_on = source in ("mic", "both")
        self.sys_on = source in ("system", "both")
        self.stop = threading.Event()
        self.paused = False        # 窗口收起成小球时不听任何声音

    def set_sources(self, mic=None, sys_=None):
        """独立开关麦克风 / 系统声音。"""
        if mic is not None:
            self.mic_on = bool(mic)
        if sys_ is not None:
            self.sys_on = bool(sys_)
        log.info("音源开关：麦克风=%s 系统声音=%s",
                 "开" if self.mic_on else "关", "开" if self.sys_on else "关")

    def sources(self):
        return {"mic": self.mic_on, "sys": self.sys_on}

    def set_paused(self, paused):
        """收起为小球时停止向云端推送音频。"""
        paused = bool(paused)
        if paused == self.paused:
            return
        self.paused = paused
        log.info("倾听%s", "已暂停（窗口收起 / 屏幕翻译中）" if paused else "已恢复")

    def _emit(self, floats):
        if self.paused:
            return
        floats = np.asarray(floats, dtype=np.float32)
        self.stats["rms"] = float(np.sqrt(np.mean(floats ** 2))) if len(floats) else 0.0
        if self.stats["rms"] > 0.02:
            self.stats["speech"] = True
            self.stats["speech_until"] = time.time() + 1.5
            self.stats.pop("silent", None)
        pcm = (np.clip(floats, -1.0, 1.0) * 32767).astype("<i2").tobytes()
        self.asr.push(pcm)

    def _mic_callback(self, indata, frames, t, status):
        if not self.mic_on:
            return
        self._emit(indata[:, 0])

    def run(self):
        import sounddevice as sd

        # 麦克风和系统声音各用一个后台线程管理，
        # 这样界面上的开关随时开了就立刻生效、关了立刻释放设备
        threading.Thread(target=self._mic_loop, args=(sd,), daemon=True).start()
        threading.Thread(target=self._loopback, daemon=True).start()

        log.info("开始收听（音源=%s）", self.source)
        try:
            while not self.stop.is_set():
                time.sleep(0.2)
                last = getattr(self.asr, "_last_audio", None)
                if last is not None and time.time() - last > 8:
                    self.stats["silent"] = True
        finally:
            self.stop.set()

    def _mic_loop(self, sd):
        """按开关状态开/关麦克风流。"""
        stream = None
        while not self.stop.is_set():
            if self.mic_on and stream is None:
                try:
                    stream = sd.InputStream(channels=1, samplerate=SAMPLE_RATE,
                                            blocksize=BLOCK, callback=self._mic_callback,
                                            dtype="float32")
                    stream.start()
                    self.stats.pop("error", None)
                    log.info("麦克风已打开")
                except Exception:
                    log.exception("打开麦克风失败")
                    self.stats["error"] = "麦克风打开失败"
                    stream = None
                    time.sleep(2.0)
                    continue
            elif not self.mic_on and stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
                stream = None
                log.info("麦克风已关闭")
            time.sleep(0.25)
        if stream is not None:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass

    def _loopback(self):
        try:
            import soundcard as sc
        except Exception:
            log.exception("缺少 soundcard 库")
            self.stats["error"] = "缺少 soundcard 库"
            return
        while not self.stop.is_set():
            if not self.sys_on:
                # 开关关着就不占用系统音频设备，等打开再连
                self.stats.pop("device", None)
                time.sleep(0.3)
                continue
            try:
                spk = sc.default_speaker()
                mic = sc.get_microphone(id=str(spk.name), include_loopback=True)
                self.stats["device"] = spk.name
                log.info("系统音频回环：%s", spk.name)
                silent_since = time.time()
                with mic.recorder(samplerate=SAMPLE_RATE, channels=1) as rec:
                    last_check = time.time()
                    while not self.stop.is_set():
                        if not self.sys_on:
                            break            # 关掉开关就断开回环，释放设备
                        blk = rec.record(numframes=BLOCK)
                        if blk is None or len(blk) == 0:
                            time.sleep(0.02)
                            continue
                        data = np.asarray(blk[:, 0], dtype=np.float32)
                        self._emit(data)
                        now = time.time()
                        if float(np.abs(data).max(initial=0.0)) > 1e-3:
                            silent_since = now
                        if now - last_check < 5:
                            continue
                        last_check = now
                        try:
                            cur = sc.default_speaker().name
                        except Exception:
                            cur = None
                        if cur and cur != spk.name:
                            log.warning("默认输出设备切换：%s → %s，重开回环", spk.name, cur)
                            break
                        if now - silent_since > 8:
                            self.stats["silent"] = True
            except Exception:
                log.exception("系统音频捕获失败，5 秒后重试")
                time.sleep(5)


# ---------------- 翻译调度 ----------------
class Worker:
    """收到一句识别结果就翻译，结果推给界面。"""

    def __init__(self, mt, on_ui):
        self.mt = mt
        self.on_ui = on_ui
        self.q = queue.Queue()
        self.ctx = deque(maxlen=CLOUD_CTX_TURNS)
        self.busy_until = 0.0

    def submit(self, text):
        self.q.put(text)

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            text = self.q.get()
            if text is None:
                return
            self.busy_until = time.time() + 3.0
            t0 = time.time()
            # 目标语言：任何外语都翻成中文，只有中文才翻成英文
            lang = _detect_lang(text)
            dst = "en" if lang == "zh" else "zh"
            out = self.mt.translate(text, dst, list(self.ctx))
            if out:
                self.ctx.append((text, out))
                log.info("成句翻译：%r → %r  %.2fs", text, out, time.time() - t0)
                self.on_ui(text, out, lang, dst, time.time() - t0)
            else:
                log.warning("翻译失败：%r", text)
            self.busy_until = 0.0


SCRIPT_RANGES = [
    ("ja", [(0x3040, 0x30FF), (0x31F0, 0x31FF)]),      # 平假名 / 片假名
    ("ko", [(0xAC00, 0xD7AF), (0x1100, 0x11FF)]),      # 谚文
    ("ru", [(0x0400, 0x04FF)]),                        # 西里尔
    ("ar", [(0x0600, 0x06FF), (0x0750, 0x077F)]),      # 阿拉伯
    ("th", [(0x0E00, 0x0E7F)]),                        # 泰文
    ("hi", [(0x0900, 0x097F)]),                        # 天城文
    ("el", [(0x0370, 0x03FF)]),                        # 希腊
    ("he", [(0x0590, 0x05FF)]),                        # 希伯来
]


def _detect_lang(text):
    """判断这句话是什么语言，返回短码，只用于界面标注。

    判定顺序：
      · 有假名 → 日语；有谚文 → 韩语；其它文字系统按 Unicode 区段认
      · 汉字占字母数 1/3 以上 → 中文（日语已被假名挡掉，不会误判）
      · 其余一律归到拉丁字母（英文/法文/西班牙文…），标注为 en

    注意：判定结果只影响显示标签和翻译方向，不影响翻译质量。
    """
    if not text:
        return "en"
    for code, ranges in SCRIPT_RANGES:
        for lo, hi in ranges:
            if any(lo <= ord(c) <= hi for c in text):
                return code
    cn = sum(1 for c in text if "\u4e00" <= c <= "\u9fff")
    letters = sum(1 for c in text if c.isalpha()) or 1
    if cn and cn / letters >= 0.34:
        return "zh"
    return _latin_guess(text)


# 拉丁字母常见虚词，用来区分主要几种欧洲语言（只为了显示标签好看）
LATIN_HINTS = {
    "fr": {"le", "la", "les", "des", "une", "du", "est", "et", "pour", "dans",
           "avec", "ce", "cette", "nous", "vous", "pas", "que", "sur"},
    "es": {"el", "los", "las", "una", "del", "que", "por", "para", "con", "es",
           "pero", "como", "muy", "también", "hoy", "aquí"},
    "de": {"der", "die", "das", "und", "ist", "nicht", "mit", "für", "auf",
           "ein", "eine", "wir", "sie", "auch", "sehr", "aber", "heute"},
    "pt": {"uma", "dos", "das", "que", "para", "com", "não", "muito",
           "também", "hoje", "aqui", "você", "está"},
    "it": {"il", "lo", "gli", "che", "per", "con", "una", "sono", "molto",
           "anche", "oggi", "questo", "della"},
}


def _latin_guess(text):
    """拉丁字母里粗略认一下语言；认不出来就算英文。"""
    import re as _re
    words = _re.findall(r"[A-Za-zÀ-ÿ']+", text.lower())
    if not words:
        return "en"
    best, best_hits = "en", 1
    for code, hints in LATIN_HINTS.items():
        hits = sum(1 for w in words if w in hints)
        if hits > best_hits:
            best, best_hits = code, hits
    # 至少要命中两个虚词才敢下结论，宁可标成 en 也别乱认
    return best


# ---------------- 界面 ----------------
def run_window(source="mic"):
    from overlay import Overlay

    geom = os.environ.get("LIVE_GEOM", "900x250+420+740")
    size, pos = geom.split("+")[0], geom.split("+")[1:]
    w, h = (int(v) for v in size.split("x"))
    ox, oy = int(pos[0]), int(pos[1])

    stats = {}
    ov = Overlay(w, h, ox, oy)
    ov.alpha_mul = float(os.environ.get("LIVE_ALPHA", "1.0"))
    ov.set_phase("loading")
    ov._render_and_push()

    ui_q = queue.Queue()
    holder = {}
    lines = []

    def updater():
        while True:
            # key 被服务端拒绝时，弹窗让用户重新输入（只弹一次）
            _mt = holder.get("mt")
            if (_mt is not None and getattr(_mt, "auth_failed", False)
                    and not holder.get("asking_key")):
                holder["asking_key"] = True
                try:
                    new_key = ask_api_key("API Key 已失效（或余额不足），请重新输入")
                    if new_key:
                        new_mt = CloudMT()
                        holder["mt"] = new_mt
                        w = holder.get("worker")
                        if w is not None:
                            w.mt = new_mt
                        new_mt.probe()
                        a = holder.get("asr")
                        if a is not None and hasattr(a, "set_key"):
                            a.set_key(new_key)
                finally:
                    holder["asking_key"] = False
            while not ui_q.empty():
                src, dst, lang, dolang, _cost = ui_q.get()
                lines.append((f"[{lang}→{dolang}] {src}", dst))
                del lines[:-60]

            if stats.get("error"):
                status = f"✗ {stats['error']}"
            elif stats.get("asr_error"):
                status = "● 识别连接重连中…"
            elif stats.get("speech") and time.time() < stats.get("speech_until", 0):
                status = "● 识别中 · 检测到人声"
            elif stats.get("silent"):
                status = "● 收听中 · 没收到声音，检查音源"
            else:
                status = "● 收听中 · 等待说话"
            rms = stats.get("rms", 0.0)
            lit = int(min(rms / 0.12, 1.0) * 30)
            meter = f"电平 {rms:.4f}  " + "█" * lit + "·" * (30 - lit)
            dev = stats.get("device")
            if dev:
                meter += "   " + (dev if len(dev) <= 22 else dev[:21] + "…")

            mt = holder.get("mt")
            _rec = holder.get("rec")
            ov.set_content(
                status=status, meter=meter, entries=lines,
                cloud=(mt.status() if mt else None),
                sources=(_rec.sources() if _rec is not None else None))

            worker = holder.get("worker")
            if worker and worker.busy_until > time.time():
                ov.set_mood("think")
            elif stats.get("rms", 0.0) > 0.02:
                ov.set_mood("listen")
            else:
                ov.set_mood("idle")
            time.sleep(0.25)

    def boot():
        try:
            key = ensure_key()
            if not key:
                log.error("没有可用的 API key，退出")
                ov.set_phase("loading", notice="未填写 API Key")
                threading.Timer(1.5, lambda: ov.close()).start()
                return
            mt = CloudMT()
            holder["mt"] = mt
            mt.probe()

            worker = Worker(mt, lambda *a: ui_q.put(a))
            holder["worker"] = worker
            worker.start()

            asr = make_asr(worker.submit, stats)
            holder["asr"] = asr
            asr.start()

            rec = Recorder(asr, stats, source=source)
            rec.set_sources(MIC_ON, SYS_ON)     # 沿用上次的开关状态
            holder["rec"] = rec
            ov.set_phase("expanding")
            threading.Thread(target=rec.run, daemon=True).start()
            threading.Thread(target=updater, daemon=True).start()
        except BaseException as exc:      # noqa: BLE001
            log.exception("初始化失败")
            ov.set_phase("loading", notice=f"加载失败：{exc}")

    threading.Thread(target=boot, daemon=True).start()

    def shutdown():
        for k in ("rec", "asr"):
            obj = holder.get(k)
            if obj is not None:
                obj.stop.set()

    ov.on_close = shutdown
    def _apply_pause():
        rec = holder.get("rec")
        if rec is None:
            return
        # 收起成小球 或 屏幕翻译页开着 → 暂停听音（两者互不干扰）
        rec.set_paused(bool(ov.collapsed or getattr(ov, "screen_data", None) is not None))

    def _on_collapse(collapsed):
        _apply_pause()
    ov.on_collapse = _on_collapse
    ov.on_screen_active = lambda active: _apply_pause()

    def _toggle_source(name):
        """点右上角的「麦克风」/「系统」：各自独立开关，可同时打开。"""
        rec = holder.get("rec")
        if rec is None:
            return
        if name == "mic":
            rec.set_sources(mic=not rec.mic_on)
        else:
            rec.set_sources(sys_=not rec.sys_on)
        if not rec.mic_on and not rec.sys_on:
            log.warning("两个音源都关掉了，暂时听不到声音")
        save_sources(rec.mic_on, rec.sys_on)
        ov.set_content(sources=rec.sources())

    ov.on_toggle_source = _toggle_source

    try:                          # 屏幕翻译 · 视觉大模型预览
        import screen_vlm as _sv

        def _screen_translate_entry():
            if not VISION_MODEL:
                name = providers.get(PROVIDER_ID)["name"]
                threading.Thread(
                    target=_sv.message,
                    args=("屏幕翻译",
                          f"当前服务商 {name} 的 API 没有视觉模型，\n屏幕翻译不可用。\n\n"
                          "请换用 阿里云百炼 / OpenAI / 硅基流动 的 Key。"),
                    daemon=True).start()
                return
            threading.Thread(target=_sv.screen_task,
                             args=(ov, API_KEY, CLOUD_BASE, VISION_MODEL),
                             daemon=True).start()

        ov.on_screen_translate = _screen_translate_entry
        ov.screen_menu_label = _sv.LABEL
    except Exception:
        log.exception("屏幕翻译(VLM) 模块加载失败")

    try:
        ov.run()
    except KeyboardInterrupt:
        shutdown()


def minimize_console():
    try:
        import ctypes

        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 6)
    except Exception:
        pass


def main():
    ap = argparse.ArgumentParser(description="实时语音翻译字幕 · API 版")
    ap.add_argument("--source", default=None, choices=["mic", "system", "both"],
                    help="音源初始状态：mic=只开麦克风，system=只开系统声音，"
                         "both=两个都开。不写这个参数就沿用上次界面上的开关")
    ap.add_argument("--console", action="store_true", help="只在终端里跑，不开窗口")
    args = ap.parse_args()

    if getattr(sys, "frozen", False):
        minimize_console()

    _load_config()
    source = args.source
    if source is not None:
        # 命令行指定了就覆盖配置文件里的开关
        globals()["MIC_ON"] = source in ("mic", "both")
        globals()["SYS_ON"] = source in ("system", "both")
    log.info("启动 API 版 v%s：识别=%s 翻译=%s 音源=%s",
             APP_VERSION, ASR_MODEL, CLOUD_MODEL,
             source or f"沿用上次（麦克风={'开' if MIC_ON else '关'} "
                       f"系统={'开' if SYS_ON else '关'}）")

    if args.console:
        key = ensure_key()
        if not key:
            log.error("没有可用的 API key，退出")
            return
        mt = CloudMT()
        worker = Worker(mt, lambda s, d, l, dl, c: print(f"{s}\n  → {d}", flush=True))
        worker.start()
        asr = make_asr(worker.submit, {})
        asr.start()
        try:
            rec = Recorder(asr, {}, source="both")
            rec.set_sources(MIC_ON, SYS_ON)
            rec.run()
        except KeyboardInterrupt:
            print("\n已停止")
        return

    run_window(source or "both")


if __name__ == "__main__":
    # 无控制台运行时看不到报错，统一写进日志文件
    def _hook(exc_type, exc, tb):
        log.error("未捕获异常", exc_info=(exc_type, exc, tb))

    sys.excepthook = _hook
    try:
        threading.excepthook = lambda a: log.error(
            "线程异常：%s", a.exc_value,
            exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    except Exception:
        pass
    try:
        main()
    except BaseException:
        log.exception("程序异常退出")
        raise
