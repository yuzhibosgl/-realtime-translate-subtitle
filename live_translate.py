"""实时语音翻译字幕 —— 麦克风听写 → 语音识别 → 翻译 → 屏幕悬浮显示。

全部离线运行：模型放在 exe 同目录的 models/ 子文件夹中。

用法:
    实时翻译.exe               # 悬浮窗模式（默认）
    实时翻译.exe --console     # 只在终端打印
    实时翻译.exe --selftest    # 自检：录 3 秒并识别，用于排查麦克风
按 Esc 或点击窗口右上角 × 退出。
"""
import argparse
import json
import logging
import os
import queue
import sys
import threading
import time
import warnings
from collections import deque
from pathlib import Path

# transformers 5.x 对 NLLB 分词器会输出一条误报（它建议的修复反而会丢内容），这里静音
os.environ.setdefault("TRANSFORMERS_VERBOSITY", "error")
warnings.filterwarnings("ignore", message=".*incorrect regex pattern.*")

import numpy as np
import sounddevice as sd

# 打包成无控制台程序后 stdout 为 None
if sys.stdout is None:
    class _Null:
        def write(self, *_a):
            pass

        def flush(self):
            pass

    sys.stdout = sys.stderr = _Null()

def _log_path():
    for base in (Path(__file__).resolve().parent if not getattr(sys, "frozen", False)
                 else Path(sys.executable).parent,
                 Path(os.environ.get("TEMP", "."))):
        try:
            p = Path(base) / "live_translate.log"
            with open(p, "a", encoding="utf-8"):
                return p
        except Exception:
            continue
    return Path("live_translate.log")


LOG_PATH = _log_path()
try:
    logging.basicConfig(
        filename=str(LOG_PATH), level=logging.INFO,
        encoding="utf-8",
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
except Exception:
    # 日志写不了也不能让程序崩溃（例如目录只读）
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
log = logging.getLogger("lt")

SAMPLE_RATE = 16000
BLOCK = 1024
EN_PROMPT = "Classroom lecture in English about study and translation."
PROBE_SECONDS = 8.0        # 语种探测用的音频长度（秒）
LANG_STICKY = 0.6          # 语种置信度低于此值时沿用上次判断
BEAM_SIZE = int(os.environ.get("LIVE_BEAM", "5"))  # 解码宽度，越大越准

# NLLB 翻译模型（比 opus-mt 准确得多），目录在 MODELS 定义后解析
NLLB_LANG = {"en": "eng_Latn", "zh": "zho_Hans"}
NLLB_BEAM = int(os.environ.get("LIVE_NLLB_BEAM", "5"))
NLLB_CHUNK_CHARS = int(os.environ.get("LIVE_NLLB_CHUNK", "80"))  # 单块最大字符数
MT_BACKEND = os.environ.get("LIVE_MT", "").lower()   # 空 = 自动（有 NLLB 就用）

# ---------------- 云端翻译（OpenAI 兼容接口） ----------------
MT_MODE = os.environ.get("LIVE_MT_MODE", "auto").lower()   # auto / cloud / local
CLOUD_KEY_FILE = Path(os.environ.get("LIVE_MT_KEY_FILE", r"D:\API Key.txt"))
CLOUD_BASE = os.environ.get("LIVE_MT_BASE_URL", "https://api.deepseek.com").rstrip("/")
CLOUD_MODEL = os.environ.get("LIVE_MT_MODEL", "deepseek-chat")
CLOUD_TIMEOUT = float(os.environ.get("LIVE_MT_TIMEOUT", "2.5"))
CLOUD_CTX_TURNS = 4

# 已知的术语误译：原文含关键词时才替换，避免误伤。
# 格式：(原文关键词, 错误译文, 正确译文)
MT_FIXES = (
    ("derivative", "衍生物", "导数"),
    ("derivative", "衍生值", "导数"),
    ("derivative", "衍生品", "导数"),
    ("reasoning", "理性", "推理"),
    ("theorem", "理论", "定理"),
    ("invertible", "不可倒置", "可逆"),
    ("complexity", "复杂程度", "复杂度"),
    ("integral", "整体", "积分"),
)

ASR_PROMPT = "以下是普通话的句子。"

MIN_SPEECH = 0.35       # 最短语音片段
SILENCE_END = 0.65      # 静音多久算说完
MAX_SEGMENT = 12.0
NOISE_FLOOR = 0.006     # 绝对阈值下限，防止底噪为零时过度敏感


def app_dir():
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent


def _is_ascii(s):
    try:
        str(s).encode("ascii")
        return True
    except UnicodeEncodeError:
        return False


def _load_mt_config():
    """读取程序目录的 mt_config.json，覆盖云端翻译配置（方便改地址/模型）。"""
    global CLOUD_BASE, CLOUD_MODEL, CLOUD_KEY_FILE, MT_MODE
    p = app_dir() / "mt_config.json"
    if not p.exists():
        return
    try:
        cfg = json.loads(p.read_text(encoding="utf-8-sig"))
    except Exception:
        log.exception("mt_config.json 解析失败，使用默认配置")
        return
    if cfg.get("base_url"):
        CLOUD_BASE = str(cfg["base_url"]).rstrip("/")
    if cfg.get("model"):
        CLOUD_MODEL = str(cfg["model"])
    if cfg.get("key_file"):
        CLOUD_KEY_FILE = Path(cfg["key_file"])
    if cfg.get("mode"):
        MT_MODE = str(cfg["mode"]).lower()


def models_dir():
    """模型目录。sentencepiece 在 Windows 上无法读取含中文的路径，
    因此程序放在中文目录时，自动把模型复制到英文目录再使用。"""
    local = app_dir() / "models"
    if local.exists() and _is_ascii(local):
        return local

    alt = Path(os.environ.get("LOCALAPPDATA", os.environ.get("TEMP", "."))) / "LiveTranslate" / "models"
    if not local.exists():
        # 源码目录没有模型，直接使用已复制好的英文路径副本
        if (alt / "whisper-base" / "model.bin").exists() or (alt / "whisper-small" / "model.bin").exists():
            return alt
        raise SystemExit(f"找不到模型目录：{local}（也不存在 {alt}）")

    subs = tuple(p.name for p in local.iterdir() if p.is_dir() and (p / "model.bin").exists())
    ready = all((alt / s / "model.bin").exists() for s in subs)
    if not ready:
        import shutil

        print(f"[准备] 首次运行：正在复制模型到 {alt} ...", flush=True)
        log.info("复制模型 %s -> %s", local, alt)
        alt.mkdir(parents=True, exist_ok=True)
        for sub in subs:
            src, dst = local / sub, alt / sub
            if not (dst / "model.bin").exists() and src.exists():
                tmp = alt / (sub + ".tmp")
                shutil.rmtree(tmp, ignore_errors=True)
                shutil.copytree(src, tmp)      # 先复制到临时目录，避免半成品
                shutil.rmtree(dst, ignore_errors=True)
                tmp.rename(dst)
        print("[准备] 复制完成", flush=True)
    return alt


MODELS = models_dir()
NLLB_DIR = MODELS / "nllb-600m"
ASR_SIZE = "medium"         # 识别模型大小（默认 medium），可用 --model 覆盖


def whisper_dir(size):
    d = MODELS / f"whisper-{size}"
    if (d / "model.bin").exists():
        return d

    # 不再静默降级：找不到就报错，否则用户会以为在跑 medium，实际是 base
    avail = sorted(
        p.name[len("whisper-"):]
        for p in MODELS.iterdir()
        if p.is_dir() and p.name.startswith("whisper-") and (p / "model.bin").exists()
    )
    msg = (f"找不到识别模型 whisper-{size}（目录 {d} 不存在或不完整）；"
           f"当前可用模型：{', '.join(avail) if avail else '无'}")
    log.error(msg)
    raise SystemExit(msg)


def asr_choices():
    """--model 的可选值从磁盘实际存在的模型目录生成，换模型不用改代码。"""
    try:
        found = sorted(
            p.name[len("whisper-"):]
            for p in MODELS.iterdir()
            if p.is_dir() and p.name.startswith("whisper-") and (p / "model.bin").exists()
        )
    except Exception:
        found = []
    return found or ["base", "small", "medium"]


def setup_cuda_dlls():
    """把 CUDA 运行库目录加入 DLL 搜索路径（GPU 模式需要）。

    优先用随程序打包的副本，其次用当前环境里 pip 安装的 nvidia 包。
    """
    import glob

    cands = []
    base = app_dir()
    for root in (base / "_internal" / "nvidia", base / "nvidia"):
        if root.exists():
            cands += glob.glob(str(root / "*" / "bin"))
    try:
        import site

        for sp in site.getsitepackages():
            nv = Path(sp) / "nvidia"
            if nv.exists():
                cands += glob.glob(str(nv / "*" / "bin"))
    except Exception:
        pass

    added = []
    for d in cands:
        if os.path.isdir(d):
            os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
            try:
                os.add_dll_directory(d)
            except Exception:
                pass
            added.append(d)
    log.info("GPU DLL 目录: %s", added)
    return added


class CloudMT:
    """OpenAI 兼容的云端翻译（默认 DeepSeek）。

    失败/超时立即返回 None，由调用方回退到本地模型；连续失败 3 次自动停用，
    避免每句都白等一次超时。
    """

    SYSTEM = ("你是实时字幕翻译引擎。把用户给的句子翻译成{lang}，"
              "先结合上下文修掉语音识别可能的同音词、专名错误，再翻译；"
              "术语准确、语句自然，只输出译文，不加解释。")

    def _system(self, lang):
        s = self.SYSTEM.format(lang=lang)
        if self._summary:
            s += "\n前文提要：" + self._summary
        return s

    def _conn(self):
        """复用一个 HTTPS 长连接，省掉每句一次的 TLS 握手（约 200-300ms）。"""
        import http.client

        if self._http is None:
            self._http = http.client.HTTPSConnection(self._host, self._port,
                                                     timeout=CLOUD_TIMEOUT)
        return self._http

    def _refresh_summary(self, pairs):
        """每 N 句更新一次前情提要，让长对话保持术语和话题一致。"""
        import http.client

        try:
            convo = "\n".join(s for s, _t in pairs[-8:])
            body = json.dumps({
                "model": CLOUD_MODEL,
                "messages": [
                    {"role": "system", "content": "用一句中文概括这段讲话的主题，"
                                                  "并列出出现过的专有名词，40 字以内。"},
                    {"role": "user", "content": convo}],
                "temperature": 0.0, "max_tokens": 80})
            conn = http.client.HTTPSConnection(self._host, self._port,
                                               timeout=CLOUD_TIMEOUT * 2)
            conn.request("POST", self._path, body, {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self.key}",
                "Content-Length": str(len(body.encode()))})
            data = json.loads(conn.getresponse().read())
            conn.close()
            s = data["choices"][0]["message"]["content"].strip()
            if s:
                self._summary = s
                log.info("前情提要已更新：%s", s)
        except Exception:
            log.debug("前情提要更新失败", exc_info=True)

    def _drop_conn(self):
        try:
            if self._http is not None:
                self._http.close()
        except Exception:
            pass
        self._http = None

    def __init__(self):
        self.key = ""
        self.enabled = MT_MODE in ("auto", "cloud")
        self.dead = False
        self.fail = 0
        self.reason = ""
        self._http = None
        self._host = self._port = self._path = None
        self._warm = False
        self._probe_failed = False
        self._summary = ""
        self._turns = 0
        try:
            from urllib.parse import urlparse

            u = urlparse(CLOUD_BASE)
            base_path = u.path.rstrip("/")
            if not base_path.endswith("/v1"):
                base_path += "/v1"
            self._host = u.hostname
            self._port = u.port or 443
            self._path = base_path + "/chat/completions"
        except Exception:
            pass
        if not self.enabled:
            return
        try:
            if CLOUD_KEY_FILE.exists():
                self.key = CLOUD_KEY_FILE.read_text(encoding="utf-8-sig").strip().split()[0]
        except Exception:
            self.key = ""
        if not self.key:
            self.dead = True
            self.reason = "未找到 API key"
        log.info("云端翻译 %s：模型=%s 地址=%s",
                 "已启用" if self.key else "不可用", CLOUD_MODEL, CLOUD_BASE)

    def status(self):
        """True=已接入并验证可用，False=未接入/已停用，None=尚未验证。"""
        if not self.enabled or self.dead:
            return False
        if self._warm:
            return True
        return False if self._probe_failed else None

    def probe(self):
        """启动时先打一次小请求，让界面上的接入状态一开始就是准的。"""
        if not self.enabled or self.dead:
            return
        t0 = time.time()
        out = self.translate("Hello.", "en", "zh", [])
        if out:
            log.info("云端探活成功 %.0fms（译文：%s）", (time.time() - t0) * 1000, out)
        else:
            self._probe_failed = True
            log.warning("云端探活失败，界面标记为「未接入」，翻译走本地")

    def translate(self, text, src, dst, context):
        """返回译文；不可用或失败时返回 None。"""
        if not self.enabled or self.dead or not text.strip():
            return None
        lang = "中文" if dst == "zh" else "English"
        msgs = [{"role": "system", "content": self._system(lang)}]
        for s, t in context:
            msgs.append({"role": "user", "content": s})
            msgs.append({"role": "assistant", "content": t})
        msgs.append({"role": "user", "content": text})

        body = json.dumps({
            "model": CLOUD_MODEL,
            "messages": msgs,
            "temperature": 0.0,
            "max_tokens": min(400, 40 + len(text) * 3),
            "stream": False,
        })
        headers = {"Content-Type": "application/json",
                   "Authorization": f"Bearer {self.key}",
                   "Content-Length": str(len(body.encode()))}

        for attempt in (0, 1):
            try:
                conn = self._conn()
                conn.request("POST", self._path, body, headers)
                resp = conn.getresponse()
                data = json.loads(resp.read())
                out = data["choices"][0]["message"]["content"].strip()
                if not self._warm:
                    self._warm = True
                    log.info("云端翻译已接通：%s", CLOUD_MODEL)
                self.fail = 0
                self._probe_failed = False
                self._turns += 1
                if self._turns % 10 == 0 and context:
                    threading.Thread(target=self._refresh_summary,
                                     args=(list(context),), daemon=True).start()
                return out or None
            except Exception as exc:
                self._drop_conn()
                if attempt == 0:
                    continue          # 连接可能被复用端关闭，重连一次
                self.fail += 1
                log.warning("云端翻译失败(%d)：%s", self.fail, exc)
                if self.fail >= 3:
                    self.dead = True
                    self.reason = str(exc)
                    log.warning("云端翻译连续失败，本次运行改用本地模型")
                return None
        return None


def _clean_tail(text):
    """清掉 Whisper 在句尾常见的标点幻觉，如 `.." .` 或 `,,`。"""
    if not text:
        return text
    import re as _re

    t = text.rstrip()
    for _ in range(4):          # 反复清理，直到不再变化
        before = t
        # 连续重复的标点压成一个
        t = _re.sub(r'([.。!！?？,，;；:：])\1+', r"\1", t)
        # 结尾孤立的引号/括号
        t = _re.sub(r'[\.。,，;；:：\s]*["\'”’)\]]\s*$', "", t)
        # 结尾散落的多个句点
        t = _re.sub(r'(?:[\.。,，;；:：]\s*){2,}$', lambda m: m.group(0).strip()[:1], t)
        if t == before:
            break
    return t.strip()


def _collapse_repeats(text):
    """折叠 Whisper 在音乐/噪声上的复读（如"标签标签标签"）。

    只在同一片段连续重复 3 次以上时折叠，正常的"很好很好"不受影响。
    """
    if not text:
        return text
    import re as _re

    for size in (1, 2, 3, 4, 5, 6):
        text = _re.sub(r"(.{%d,20}?)\1{2,}" % size, r"\1", text)
    return text


def _split_for_mt(text, limit):
    """按句子 → 分句 → 词边界逐级切分，避免模型在长输入上提前截断。"""
    if len(text) <= limit:
        return [text]
    import re

    # 第一级：句子边界
    sentences = [p for p in re.split(r"(?<=[.!?。！？])\s*", text) if p.strip()]
    parts = []
    for s in sentences:
        if len(s) <= limit:
            parts.append(s)
            continue
        # 第二级：分句（逗号、分号、冒号）
        for c in re.split(r"(?<=[,;:，；：])\s*", s):
            if c.strip():
                parts.append(c)

    chunks, cur = [], ""
    for p in parts:
        if not cur:
            cur = p
        elif len(cur) + len(p) <= limit:
            cur += p
        else:
            chunks.append(cur)
            cur = p
    if cur:
        chunks.append(cur)

    # 仍然超长（没有标点）时按字数硬切
    final = []
    for c in chunks:
        while len(c) > limit:
            cut = c.rfind(" ", 0, limit)          # 优先在空格处断开，避免切断单词
            if cut < limit // 2:                  # 没有合适空格（中文等）才硬切
                cut = limit
            final.append(c[:cut])
            c = c[cut:].lstrip()
        if c:
            final.append(c)
    return final


class Pipeline:
    def __init__(self, asr_size="small", gpu=False):
        from faster_whisper import WhisperModel

        wdir = whisper_dir(asr_size)
        if not (wdir / "model.bin").exists():
            raise SystemExit(f"缺少识别模型目录：{wdir}")
        print(f"[加载] 语音识别模型 {wdir.name} ...", flush=True)
        t0 = time.time()
        self.device = "cpu"
        if gpu:
            setup_cuda_dlls()
            try:
                self.asr = WhisperModel(str(wdir), device="cuda", compute_type="float16")
                self.device = "cuda"
            except Exception:
                log.exception("GPU 初始化失败，回退 CPU")
                print("[提示] GPU 不可用，已回退到 CPU 模式", flush=True)
        if self.device == "cpu":
            self.asr = WhisperModel(str(wdir), device="cpu", compute_type="int8")
            if asr_size == "medium":
                print("[提示] CPU 模式下 medium 每句约需 6-8 秒，建议改用 --model small",
                      flush=True)
                log.warning("CPU + medium，速度较慢")
        log.info("ASR(%s) 就绪 %.1fs, 设备=%s", wdir.name, time.time() - t0, self.device)
        print(f"[加载] 识别模型就绪 {time.time() - t0:.1f}s ({self.device})", flush=True)

        # 语种探测单独用一个小模型：探测本身要编码一遍音频，用主模型做等于每句算两次。
        # 小模型只需要判"这句是中文还是英文"，70 ms 就够，准确率实测 0.99+。
        self._detector = self.asr
        self._detector_name = wdir.name
        if asr_size != "base":
            bdir = MODELS / "whisper-base"
            if (bdir / "model.bin").exists():
                try:
                    self._detector = WhisperModel(
                        str(bdir), device=self.device,
                        compute_type=("float16" if self.device == "cuda" else "int8"))
                    self._detector_name = "whisper-base"
                except Exception:
                    log.exception("语种探测模型加载失败，改回主模型")
            else:
                log.info("未找到 whisper-base，语种探测沿用主模型")
        log.info("语种探测使用 %s", self._detector_name)

        self._mt = {}
        self._lock = threading.Lock()
        self._beam = BEAM_SIZE
        self._last_lang = None
        self._ctx = {"zh": "", "en": ""}    # 各语种上一句原文，作为解码上下文
        self._nllb_models = None
        self.cloud = CloudMT()
        self._ctx_pairs = deque(maxlen=CLOUD_CTX_TURNS)
        # 有 NLLB 就优先用它，否则退回 opus-mt
        if MT_BACKEND == "nllb" or (not MT_BACKEND and (NLLB_DIR / "model.bin").exists()):
            self.mt_backend = "nllb"
        else:
            self.mt_backend = "opus"
        # 云端探活：尽早确定界面上的"已接入/未接入"
        try:
            self.cloud.probe()
        except Exception:
            log.exception("云端探活异常")

        # 预热 VAD 模型，避免第一句话有额外延迟
        try:
            from faster_whisper.vad import get_speech_timestamps

            get_speech_timestamps(np.zeros(SAMPLE_RATE, dtype=np.float32), sampling_rate=SAMPLE_RATE)
            log.info("VAD 预热完成")
        except Exception:
            log.exception("VAD 预热失败")
        # 预先加载两个翻译模型，缺文件时立刻暴露，运行期不再懒加载
        if self.mt_backend == "nllb":
            try:
                t0 = time.time()
                tok, tr, dev = self._nllb()
                self._translate_nllb("Hello, this is a warm up.", "en")   # 预热
                log.info("NLLB 翻译就绪 %.1fs 设备=%s", time.time() - t0, dev)
                print(f"[加载] 翻译模型 NLLB-600M 就绪 ({dev})", flush=True)
            except Exception:
                log.exception("NLLB 加载失败，回退 opus-mt")
                print("[提示] NLLB 不可用，回退到 opus-mt", flush=True)
                self.mt_backend = "opus"
        if self.mt_backend == "opus":
            for pair in ("en-zh", "zh-en"):
                try:
                    t0 = time.time()
                    self._translator(pair)
                    log.info("翻译模型 %s 就绪 %.1fs", pair, time.time() - t0)
                except Exception:
                    log.exception("翻译模型 %s 加载失败", pair)

    def _nllb(self):
        """懒加载 NLLB：GPU 优先，失败回退 CPU。"""
        if self._nllb_models is None:
            import ctranslate2
            from transformers import AutoTokenizer

            if not (NLLB_DIR / "model.bin").exists():
                raise SystemExit(f"缺少 NLLB 模型目录：{NLLB_DIR}")
            tok = AutoTokenizer.from_pretrained(str(NLLB_DIR), src_lang="eng_Latn")
            device = "cuda" if self.device == "cuda" else "cpu"
            compute = "int8_float16" if device == "cuda" else "int8"
            try:
                tr = ctranslate2.Translator(str(NLLB_DIR), device=device,
                                            compute_type=compute,
                                            inter_threads=1, intra_threads=2)
            except Exception:
                log.exception("NLLB 在 %s 上初始化失败，回退 CPU", device)
                device, compute = "cpu", "int8"
                tr = ctranslate2.Translator(str(NLLB_DIR), device="cpu",
                                            compute_type=compute)
            self._nllb_models = (tok, tr, device)
        return self._nllb_models

    def _translate_nllb(self, text, src_key):
        tok, tr, _dev = self._nllb()
        tok.src_lang = NLLB_LANG[src_key]
        tgt = NLLB_LANG["zh" if src_key == "en" else "en"]
        out_lang = "zh" if src_key == "en" else "en"

        # 这个 int8 模型输入超过约 30 个 token 会提前吐出 EOS 导致截断，
        # 因此按标点切块分别翻译，再按目标语言习惯拼接。
        pieces = []
        for chunk in _split_for_mt(text, NLLB_CHUNK_CHARS):
            piece = self._translate_piece(tok, tr, chunk, tgt, out_lang, depth=0)
            if piece:
                pieces.append(piece)
        return (" " if out_lang == "en" else "").join(pieces)

    def _translate_piece(self, tok, tr, chunk, tgt, out_lang, depth):
        """翻译一个片段；若输出明显偏短（被截断）则二分重试。"""
        ids = tok(chunk, add_special_tokens=True)["input_ids"]
        tokens = tok.convert_ids_to_tokens(ids)
        res = tr.translate_batch(
            [tokens], target_prefix=[[tgt]], beam_size=NLLB_BEAM,
            max_decoding_length=256, repetition_penalty=1.15,
            no_repeat_ngram_size=3,
        )[0]
        out_ids = tok.convert_tokens_to_ids(res.hypotheses[0][1:])
        piece = tok.decode(out_ids, skip_special_tokens=True).strip()

        # 正常中英转换的长度比：en→zh 约 0.35-0.9，zh→en 约 1.2-3.0
        ratio = len(piece) / max(1, len(chunk))
        too_short = ratio < (0.20 if out_lang == "zh" else 0.5)
        if too_short and depth < 3 and len(chunk) > 24:
            # 二分重试，取两次结果拼起来
            mid = len(chunk) // 2
            cut = chunk.rfind(" ", 0, mid)
            if cut < mid // 2:
                cut = mid
            left = self._translate_piece(tok, tr, chunk[:cut].strip(), tgt, out_lang, depth + 1)
            right = self._translate_piece(tok, tr, chunk[cut:].strip(), tgt, out_lang, depth + 1)
            joined = (left + (" " if out_lang == "en" else "") + right).strip()
            if joined:
                log.info("长句二分重译：%d 字 → %d + %d", len(chunk), len(left), len(right))
                return joined
        return piece

    def _translator(self, pair):
        if pair not in self._mt:
            import ctranslate2
            from transformers import AutoTokenizer

            d = MODELS / pair
            if not d.exists():
                raise SystemExit(f"缺少翻译模型目录：{d}")
            tok = AutoTokenizer.from_pretrained(str(d))
            tr = ctranslate2.Translator(str(d), device="cpu", compute_type="int8")
            self._mt[pair] = (tok, tr)
        return self._mt[pair]

    def transcribe(self, audio):
        # 视频音量常常偏小，先做峰值归一化再识别，能明显减少漏字
        peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
        if peak > 1e-4:
            audio = (audio / peak * 0.9).astype(np.float32)

        # 每段重新判断语种（中文提示词会让模型把英文强行识别成中文），
        # 但探测交给小模型：用主模型探测等于把同一段音频编码两遍，占总耗时一半以上。
        probe = audio[: int(min(PROBE_SECONDS, len(audio) / SAMPLE_RATE) * SAMPLE_RATE)]
        lang, prob = None, 0.0
        try:
            _, info0 = self._detector.transcribe(
                probe, beam_size=1, language=None,
                vad_filter=False, without_timestamps=True,
            )
            lang = info0.language
            prob = float(getattr(info0, "language_probability", 0.0) or 0.0)
        except Exception:
            log.exception("语种判断失败，交给模型自动识别")

        # 置信度低时沿用上一次的语种，避免中英混说时整段判错
        if prob < LANG_STICKY and self._last_lang:
            log.info("语种置信度低 %.2f，沿用上次语种 %s", prob, self._last_lang)
            lang = self._last_lang

        # 只处理中英文：静音或噪声时模型可能幻觉出其他语言，直接丢弃
        if not (lang or "").startswith(("zh", "en")):
            log.info("跳过非中英文片段 (lang=%s p=%.2f)", lang, prob)
            return "", lang

        key = "zh" if lang.startswith("zh") else "en"
        self._last_lang = key

        # 提示词 = 领域词 + 上一句原文，给解码器提供上下文
        base = ASR_PROMPT if key == "zh" else EN_PROMPT
        ctx = self._ctx[key]
        prompt = (base + " " + ctx).strip() if ctx else base

        segments, info = self.asr.transcribe(
            audio, language=lang, beam_size=self._beam, vad_filter=False,
            condition_on_previous_text=False,
            initial_prompt=prompt[:400],
        )
        # 过滤"没有人声"的段落：Whisper 在噪声上会凭空编出句子
        kept = []
        for s in segments:
            if getattr(s, "no_speech_prob", 0.0) > 0.6 and getattr(s, "avg_logprob", 0.0) < -1.0:
                log.info("丢弃疑似噪声段 no_speech=%.2f logprob=%.2f",
                         s.no_speech_prob, s.avg_logprob)
                continue
            kept.append(s)
        text = "".join(s.text for s in kept).strip()
        text = _collapse_repeats(text)
        text = _clean_tail(text)
        # 静音/噪声时 Whisper 可能把提示词原样回吐，过滤掉
        bare = text.strip("。.，, ")
        if not bare or bare in (ASR_PROMPT.strip("。."), EN_PROMPT.strip(".")):
            return "", info.language
        if text:
            self._ctx[key] = bare[-120:]
        return text, info.language

    def translate(self, text, src):
        if not text:
            return text, None
        if src.startswith("en"):
            pair, dst = "en-zh", "zh"
        elif src.startswith("zh"):
            pair, dst = "zh-en", "en"
        else:
            return text, None

        # 1) 联网时优先云端（快且准），失败立刻回退本地
        cloud_out = self.cloud.translate(text, src, dst, self._ctx_pairs)
        if cloud_out:
            self._ctx_pairs.append((text, cloud_out))
            return self._fix_terms(text, cloud_out), dst

        if self.mt_backend == "nllb":
            try:
                src_key = "en" if src.startswith("en") else "zh"
                out = self._fix_terms(text, self._translate_nllb(text, src_key))
                self._ctx_pairs.append((text, out))
                return out, dst
            except Exception:
                log.exception("NLLB 翻译失败，本条回退 opus-mt")

        with self._lock:
            tok, tr = self._translator(pair)
        tokens = tok.convert_ids_to_tokens(tok(text)["input_ids"])
        res = tr.translate_batch(
            [tokens], beam_size=4, repetition_penalty=1.3,
            no_repeat_ngram_size=3, max_decoding_length=256,
        )[0]
        out_ids = tok.convert_tokens_to_ids(res.hypotheses[0])
        out = tok.decode(out_ids, skip_special_tokens=True).strip()
        return self._fix_terms(text, out), dst

    @staticmethod
    def _fix_terms(src, out):
        """修正已知的术语误译；只在原文确实出现该词时替换。"""
        if not out or not src:
            return out
        low = src.lower()
        for keyword, wrong, right in MT_FIXES:
            if keyword in low and wrong in out:
                out = out.replace(wrong, right)
                log.info("术语修正 %s → %s", wrong, right)
        return out


class Recorder:
    """持续录音，用 Silero 神经网络 VAD 切句（不受环境音量影响）。"""

    CHECK_INTERVAL = 0.5        # 每 0.5 秒分析一次
    MAX_BUFFER = 26.0           # 缓冲上限（秒），够放若干待处理分段
    TAIL_GUARD = 0.55           # 末尾这么多秒内不判结束

    def __init__(self, on_segment, stats=None, source="mic"):
        self.on_segment = on_segment
        self.source = source
        # both 模式下实时切换：sys = 只听系统声音，mic = 只听麦克风
        self.mode = "sys"
        self.stats = stats if stats is not None else {}
        self.q = queue.Queue()
        self.q_mic = queue.Queue()
        self.q_sys = queue.Queue()
        self.stop = threading.Event()
        self.buf = np.zeros(0, dtype=np.float32)
        self.vad_opts = None
        self.paused = False           # 窗口收起成小球时不听任何声音

    def _callback(self, indata, frames, time_info, status):
        if self.paused:
            return
        if self.source == "both" and self.mode != "mic":
            return                       # 开关切到系统声音时，麦克风数据直接丢弃
        target = self.q_mic if self.source == "both" else self.q
        target.put(indata[:, 0].copy())

    def set_paused(self, paused):
        """收起为小球时暂停倾听；恢复时丢掉积压的旧音频，避免一展开就冒出旧字幕。"""
        paused = bool(paused)
        if paused == self.paused:
            return
        self.paused = paused
        if paused:
            self.buf = np.zeros(0, dtype=np.float32)
            for q in (self.q, self.q_mic, self.q_sys):
                try:
                    while True:
                        q.get_nowait()
                except queue.Empty:
                    pass
        else:
            self.buf = np.zeros(0, dtype=np.float32)
        log.info("倾听%s", "已暂停（窗口收起）" if paused else "已恢复")

    def _mix_loop(self):
        """麦克风 + 系统音频：两路各自取满一块再相加，避免时间轴错乱。"""
        log.info("混合模式：麦克风 + 系统音频")
        while not self.stop.is_set():
            a = self._take(self.q_mic, BLOCK)
            b = self._take(self.q_sys, BLOCK)
            if self.paused:
                continue                 # 收起时不往外送数据（队列已被清空）
            mixed = (a + b) * 0.7            # 留余量防削顶
            self.q.put(np.clip(mixed, -1.0, 1.0).astype(np.float32))

    @staticmethod
    def _take(q, n):
        """从队列里凑够 n 个采样；不够就补零，保证时间轴对齐。"""
        parts, got = [], 0
        while got < n:
            try:
                blk = q.get(timeout=0.05)
            except queue.Empty:
                break
            parts.append(blk)
            got += len(blk)
        if not parts:
            return np.zeros(n, dtype=np.float32)
        data = np.concatenate(parts)
        if len(data) >= n:
            rest = data[n:]
            if len(rest):
                q.queue.appendleft(rest)
            return data[:n].astype(np.float32)
        return np.pad(data, (0, n - len(data))).astype(np.float32)

    # ---------------- 系统音频（WASAPI 回环） ----------------
    def _loopback_pump(self):
        """把电脑正在播放的声音录进来，和麦克风共用同一条处理流水线。"""
        try:
            import soundcard as sc
        except Exception:
            log.exception("缺少 soundcard 库，无法捕获系统音频")
            self.stats["error"] = "缺少 soundcard 库"
            return
        while not self.stop.is_set():
            try:
                speaker = sc.default_speaker()
                mic = sc.get_microphone(id=str(speaker.name), include_loopback=True)
                self.stats["device"] = speaker.name
                log.info("系统音频回环: %s", speaker.name)
                silent_since = time.time()
                warned = False
                with mic.recorder(samplerate=SAMPLE_RATE, channels=1) as rec:
                    last_check = time.time()
                    while not self.stop.is_set():
                        block = rec.record(numframes=BLOCK)
                        if block is None or len(block) == 0:
                            time.sleep(0.02)
                            continue
                        data = np.asarray(block[:, 0], dtype=np.float32)
                        target = self.q_sys if self.source == "both" else self.q
                        if self.paused:
                            pass                 # 窗口收起，不往外送
                        elif not (self.source == "both" and self.mode != "sys"):
                            target.put(data)     # 开关切到麦克风时，系统声音丢弃

                        now = time.time()
                        if float(np.abs(data).max(initial=0.0)) > 1e-3:
                            silent_since = now
                            warned = False
                            self.stats.pop("silent", None)
                        if now - last_check < 5:
                            continue
                        last_check = now
                        # 默认播放设备变了（插耳机 / 切 HDMI），自动跟着换
                        try:
                            cur = sc.default_speaker().name
                        except Exception:
                            cur = None
                        if cur and cur != speaker.name:
                            log.warning("默认输出设备已切换：%s → %s，重开回环",
                                        speaker.name, cur)
                            break
                        if not warned and now - silent_since > 8:
                            warned = True
                            log.warning("系统音频持续静音 %.0fs，请确认声音正从 "
                                        "「%s」播放", now - silent_since, speaker.name)
                            self.stats["silent"] = now - silent_since
            except Exception:
                log.exception("系统音频捕获失败，5 秒后重试")
                self.stats["error"] = "系统音频捕获失败"
                time.sleep(5)

    def _process(self):
        from faster_whisper.vad import get_speech_timestamps

        if len(self.buf) < int(1.0 * SAMPLE_RATE):
            return
        stamps = get_speech_timestamps(self.buf, self.vad_opts, sampling_rate=SAMPLE_RATE)
        cutoff = len(self.buf) - int(self.TAIL_GUARD * SAMPLE_RATE)
        ready = [s for s in stamps if s["end"] <= cutoff]

        if ready:
            self.stats["speech"] = True
            # 把所有已就绪的段都提交，不能只取最后一段（否则中间的语音会丢）
            for s in ready:
                seg = self.buf[s["start"]:s["end"]].copy()
                if len(seg) < int(MIN_SPEECH * SAMPLE_RATE):
                    continue
                log.info("切出语音 %.1fs (本批 %d 段)", len(seg) / SAMPLE_RATE, len(ready))
                try:
                    self.on_segment(seg)
                except Exception:
                    log.exception("提交语音段失败")
            self.buf = self.buf[ready[-1]["end"]:]
            return

        self.stats["speech"] = bool(stamps)
        # 整段没有任何语音：直接裁掉旧数据，绝不把静音送去识别
        # （静音会让 Whisper 幻觉出北欧小语种，白费 GPU）
        if not stamps:
            if len(self.buf) > int(2 * SAMPLE_RATE):
                self.buf = self.buf[-int(1 * SAMPLE_RATE):]
            return

        # 兜底：长时间连续说话没有自然停顿点时，强制切出开头一段，
        # 绝不能像以前那样直接丢掉前面所有内容。
        hard = int(MAX_SEGMENT * SAMPLE_RATE)
        if len(self.buf) > hard:
            seg = self.buf[:hard].copy()
            log.info("强制切分 %.1fs（长时间连续说话）", len(seg) / SAMPLE_RATE)
            try:
                self.on_segment(seg)
            except Exception:
                log.exception("提交语音段失败")
            self.buf = self.buf[hard:]

    def run(self):
        from faster_whisper.vad import VadOptions

        self.vad_opts = VadOptions(
            threshold=0.45,
            min_speech_duration_ms=250,
            min_silence_duration_ms=450,
            speech_pad_ms=120,
            max_speech_duration_s=MAX_SEGMENT,   # 长句自动切成 ≤12 秒的分段
        )
        stream = None
        if self.source in ("mic", "both"):
            try:
                stream = sd.InputStream(channels=1, samplerate=SAMPLE_RATE, blocksize=BLOCK,
                                        callback=self._callback, dtype="float32")
                stream.start()
            except Exception:
                log.exception("打开麦克风失败")
                if self.source == "mic":
                    self.stats["error"] = "麦克风打开失败"
                    return
        if self.source in ("system", "both"):
            threading.Thread(target=self._loopback_pump, daemon=True).start()
        if self.source == "both":
            threading.Thread(target=self._mix_loop, daemon=True).start()

        self.stats["running"] = True
        log.info("开始收听 (音源=%s)", self.source)
        print(f"[收听] 音源={self.source}，请开始播放或说话", flush=True)
        last_check = time.time()
        try:
            while not self.stop.is_set():
                if self.paused:
                    # 收起成小球：不读队列、不判句，缓冲区保持为空
                    if len(self.buf):
                        self.buf = np.zeros(0, dtype=np.float32)
                    self.stats["rms"] = 0.0
                    self.stats["speech"] = False
                    time.sleep(0.2)
                    last_check = time.time()
                    continue
                try:
                    block = self.q.get(timeout=0.2)
                except queue.Empty:
                    block = None
                if block is not None:
                    self.buf = np.concatenate([self.buf, block]) if len(self.buf) else block.copy()
                    self.stats["rms"] = float(np.sqrt(np.mean(block ** 2)))
                if time.time() - last_check >= self.CHECK_INTERVAL:
                    last_check = time.time()
                    self._process()
        except Exception:
            log.exception("录音循环异常")
            self.stats["error"] = "录音异常"
        finally:
            try:
                stream.stop()
                stream.close()
            except Exception:
                pass


class SegmentWorker(threading.Thread):
    """识别 + 翻译线程。

    先把短片段累积成完整句子再翻译，避免逐句翻译造成的语义断裂。
    """

    IDLE_FLUSH = 1.2        # 停顿这么久就翻译已累积的内容
    SOFT_CHARS = 120        # 累积超过这个字数先翻一次，避免等太久
    HARD_CHARS = 260        # 硬上限（放宽，避免长句被拆碎）

    def __init__(self, pipe, on_result):
        super().__init__(daemon=True)
        self.pipe = pipe
        self.on_result = on_result
        self.q = queue.Queue()
        self.failed = 0
        self.pending = ""
        self.pending_lang = None
        self.last_add = 0.0
        self.started = 0.0
        self.busy_until = 0.0      # 在忙（识别/翻译）到这个时刻，供界面显示"思考"表情

    def submit(self, audio):
        if self.q.qsize() >= 8:
            log.warning("处理积压，丢弃一段")
            return
        self.q.put(audio)

    @staticmethod
    def _ends_sentence(t):
        return t.rstrip()[-1:] in "。！？!?." if t.strip() else False

    def _flush(self, reason=""):
        if not self.pending.strip():
            self.pending, self.pending_lang = "", None
            return
        text, lang = self.pending.strip(), self.pending_lang
        self.pending, self.pending_lang = "", None
        self.busy_until = time.time() + 1.2
        t0 = time.time()
        try:
            out, dst = self.pipe.translate(text, lang)
        except Exception:
            self.failed += 1
            log.exception("翻译失败（已跳过）")
            return
        cost = time.time() - t0
        log.info("成句翻译(%s): %r -> %r %.2fs", reason, text, out, cost)
        self.on_result(text, out, lang, dst, cost)

    def _add(self, text, lang):
        if not text:
            return
        if self.pending and lang != self.pending_lang:
            self._flush("语种切换")
        self.pending = (self.pending + (" " if lang.startswith("en") and self.pending else "") + text).strip()
        self.pending_lang = lang
        self.last_add = time.time()
        if not self.started:
            self.started = self.last_add

        if self._ends_sentence(self.pending):
            self._flush("句末")
        elif len(self.pending) >= self.HARD_CHARS:
            self._flush("长度上限")
        elif len(self.pending) >= self.SOFT_CHARS and self.pending.rstrip()[-1:] in "，,；;":
            self._flush("分句")

    def run(self):
        while True:
            try:
                audio = self.q.get(timeout=0.3)
            except queue.Empty:
                if self.pending and time.time() - self.last_add >= self.IDLE_FLUSH:
                    self._flush("停顿")
                continue
            if audio is None:
                break
            try:
                self.busy_until = time.time() + 1.2
                text, lang = self.pipe.transcribe(audio)
                if text:
                    log.info("识别片段: %r (%s)", text, lang)
                self._add(text, lang)
            except Exception:
                self.failed += 1
                log.exception("处理语音段失败（已跳过，录音继续）")
        self._flush("退出")


def selftest(pipe):
    """录 3 秒，报告电平并尝试识别，用于排查麦克风。"""
    print(f"自检日志: {LOG_PATH}")
    print("请对着麦克风正常说一句话（3 秒）...")
    rec = sd.rec(int(3 * SAMPLE_RATE), samplerate=SAMPLE_RATE, channels=1, dtype="float32")
    sd.wait()
    audio = rec[:, 0]
    rms = float(np.sqrt(np.mean(audio ** 2)))
    peak = float(np.max(np.abs(audio)))
    print(f"录音电平: rms={rms:.4f} peak={peak:.4f}")
    if peak < 1e-5:
        print("!! 完全没收到声音，检查系统麦克风权限或换一个输入设备")
        return
    text, lang = pipe.transcribe(audio)
    out, dst = pipe.translate(text, lang)
    print(f"识别({lang}): {text}")
    print(f"译文({dst}): {out}")


def run_console(pipe):
    def show(text, out, lang, dst, cost):
        print(f"\n[{lang}→{dst or '-'}] ({cost:.2f}s)")
        print(f"  原文: {text}")
        if out:
            print(f"  译文: {out}", flush=True)

    worker = SegmentWorker(pipe, show)
    worker.start()
    try:
        Recorder(worker.submit).run()
    except KeyboardInterrupt:
        print("\n已停止")


def run_window(build_pipe, source="mic"):
    """字幕条窗口（纯 Win32 分层窗口 + 毛玻璃背景）。"""
    from overlay import Overlay

    geom = os.environ.get("LIVE_GEOM", "900x250+420+740")
    size, pos = geom.split("+")[0], geom.split("+")[1:]
    w, h = (int(v) for v in size.split("x"))
    ox, oy = int(pos[0]), int(pos[1])

    stats = {}
    ov = Overlay(w, h, ox, oy)
    ov.alpha_mul = float(os.environ.get("LIVE_ALPHA", "1.0"))
    ov.set_phase("loading")          # 先出 Grok 加载动画
    ov._render_and_push()

    ui_q = queue.Queue()
    holder = {}

    lines = []

    def updater():
        """定时刷新状态与电平，把新译文推给窗口。"""
        while True:
            while not ui_q.empty():
                src, dst, lang, dolang, _cost = ui_q.get()
                lines.append((f"[{lang}→{dolang}] {src}", dst))
                del lines[:-60]      # 保留较长历史，可用滚轮回看

            status = "● 收听中 · 等待说话"
            meter = ""
            if stats.get("error"):
                status = f"✗ {stats['error']}"
            else:
                rms = stats.get("rms", 0.0)
                lit = int(min(rms / 0.12, 1.0) * 30)
                if stats.get("speech"):
                    status = "● 收听中 · 检测到人声"
                elif stats.get("silent"):
                    # 系统声音模式下长期没收到任何声音，直接提示换设备
                    status = "● 收听中 · 没收到声音，检查输出设备"
                else:
                    status = "● 收听中 · 等待说话"
                meter = f"电平 {rms:.4f}  " + "█" * lit + "·" * (30 - lit)
                dev = stats.get("device")
                if dev and source != "mic":
                    meter += "   " + (dev if len(dev) <= 22 else dev[:21] + "…")
            _p = holder.get("pipe")
            _rec = holder.get("rec")
            ov.set_content(
                status=status, meter=meter, entries=lines,
                cloud=(_p.cloud.status() if _p is not None else None),
                src_mode=(_rec.mode if (source == "both" and _rec is not None) else None))

            # 表情状态：翻译中 → 思考；听到人声 → 聆听；否则待机
            worker_obj = holder.get("worker")
            busy = worker_obj is not None and time.time() < worker_obj.busy_until
            if busy:
                ov.set_mood("think")
            elif stats.get("speech"):
                ov.set_mood("listen")
            else:
                ov.set_mood("idle")
            time.sleep(0.25)

    def boot():
        """后台加载模型，加载完成后展开窗口并开始录音。"""
        try:
            pipe = build_pipe()
            if pipe.device == "cuda":
                SegmentWorker.IDLE_FLUSH = 0.8
            holder["pipe"] = pipe
            ov.set_phase("expanding")        # 加载完成 → 展开
            worker = SegmentWorker(pipe, lambda *a: ui_q.put(a))
            worker.start()
            rec = Recorder(worker.submit, stats, source=source)
            holder["rec"] = rec
            threading.Thread(target=rec.run, daemon=True).start()
            holder["worker"] = worker
            threading.Thread(target=updater, daemon=True).start()
        except BaseException as exc:         # noqa: BLE001
            log.exception("初始化失败")
            ov.set_phase("loading", notice=f"加载失败：{exc}")

    threading.Thread(target=boot, daemon=True).start()

    def shutdown():
        rec = holder.get("rec")
        if rec:
            rec.stop.set()

    ov.on_close = shutdown
    def _on_collapse(collapsed):
        rec = holder.get("rec")
        if rec is not None:
            rec.set_paused(collapsed)
    ov.on_collapse = _on_collapse
    if source == "both":
        def _toggle():
            rec = holder.get("rec")
            if rec is None:
                return
            rec.mode = "mic" if rec.mode == "sys" else "sys"
            log.info("音源切换：%s", "麦克风" if rec.mode == "mic" else "系统声音")
        ov.on_toggle = _toggle
    try:
        ov.run()
    except KeyboardInterrupt:
        rec = holder.get("rec")
        if rec:
            rec.stop.set()


def minimize_console():
    try:
        import ctypes

        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 6)
    except Exception:
        pass


def main():
    ap = argparse.ArgumentParser(description="实时语音翻译字幕")
    ap.add_argument("--console", action="store_true", help="只在终端输出")
    ap.add_argument("--selftest", action="store_true", help="录 3 秒自检麦克风")
    ap.add_argument("--model", default=ASR_SIZE, choices=asr_choices(),
                    help="识别模型（从 models 目录读取实际可用的）：base 最快，"
                         "medium 最准（建议配合 --gpu）")
    ap.add_argument("--gpu", action="store_true", help="使用 GPU 加速（需要 CUDA 运行库）")
    ap.add_argument("--source", default="mic", choices=["mic", "system", "both"],
                    help="音源：mic=麦克风，system=电脑播放的声音，both=两者")
    args = ap.parse_args()

    if getattr(sys, "frozen", False) and not args.selftest:
        minimize_console()

    _load_mt_config()
    log.info("启动, 参数=%s, 目录=%s", vars(args), app_dir())
    def build_pipe():
        return Pipeline(args.model, gpu=args.gpu)

    if args.selftest or args.console:
        pipe = build_pipe()
        if pipe.device == "cuda":
            SegmentWorker.IDLE_FLUSH = 0.8
        if args.selftest:
            selftest(pipe)
        else:
            run_console(pipe)
    else:
        run_window(build_pipe, args.source)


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
