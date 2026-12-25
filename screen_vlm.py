# -*- coding: utf-8 -*-
"""屏幕翻译 · 视觉大模型（VLM）预览版

截图 → 直接交给 qwen3-vl-plus（阿里云百炼多模态大模型）
→ 模型自己看懂画面 → 一次性返回逐行「原文 → 译文」→ 结果窗。

入口：托盘图标右键 →「屏幕翻译（视觉大模型）」；或全局热键 Ctrl+Alt+T。
"""
from __future__ import annotations

import base64
import io
import itertools
import json
import time
import urllib.request

from PIL import Image, ImageGrab

MODEL = "qwen3-vl-plus"
LABEL = "屏幕翻译（视觉大模型）"
MAX_WIDTH = 1280          # 截图先缩到这个宽度再发：越小越快
TIMEOUT = 120

SYSTEM_PROMPT = (
    "你是屏幕翻译助手。请把截图里的文字翻译：非中文翻译成简体中文，中文翻译成英文。"
    "按从上到下、从左到右的顺序，每行输出「原文 → 译文」。"
    "只输出翻译结果，不要解释，不要 markdown 代码块。"
)
USER_PROMPT = "请翻译这张截图里的所有文字。"


# ------------------------------------------------------------------ 截图 / 调模型
def shrink(img, width=MAX_WIDTH):
    """把截图缩到指定宽度（保持比例）。"""
    if img.width <= width:
        return img
    h = int(img.height * width / img.width)
    return img.resize((width, h), Image.LANCZOS)


def call_vlm(png_bytes, api_key, base):
    """发一次多模态 chat/completions 请求。返回 (文字, 用时秒, usage)。"""
    b64 = base64.b64encode(png_bytes).decode()
    payload = {
        "model": MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": [
                {"type": "text", "text": USER_PROMPT},
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64," + b64}},
            ]},
        ],
        "temperature": 0.1,
        "max_tokens": 1500,
        "enable_thinking": False,
    }
    url = base.rstrip("/") + "/chat/completions"
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json",
                 "Authorization": "Bearer " + api_key})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        data = json.loads(r.read())
    dt = time.time() - t0
    content = (data["choices"][0]["message"].get("content") or "").strip()
    usage = data.get("usage") or {}
    return content, dt, usage


# ------------------------------------------------------------------ 字幕条显隐
def _set_overlay(ov, show):
    try:
        import ctypes
        u = ctypes.windll.user32
        u.ShowWindow(ov._hwnd, 5 if show else 0)
        if show:
            ov._keep_top()
            ov._render_and_push()
    except Exception:
        pass


# ------------------------------------------------------------------ 小提示窗
def message(title, text):
    import tkinter as tk

    root = tk.Tk()
    root.title(title)
    root.attributes("-topmost", True)
    root.configure(bg="#0b1224")
    tk.Label(root, text=text, bg="#0b1224", fg="#e8eefc",
             font=("微软雅黑", 12), padx=24, pady=18).pack()
    tk.Button(root, text="确定", command=root.destroy).pack(pady=(0, 12))
    root.bind("<Escape>", lambda e: root.destroy())
    try:
        root.focus_force()
    except Exception:
        pass
    root.mainloop()


# ------------------------------------------------------------------ 结果窗
# ------------------------------------------------------------------ 总流程
_req_seq = itertools.count(1)


def screen_task(ov, api_key, base):
    """热键：立刻果冻拉伸成「正在识别并翻译…」玻璃页 → 再发 VLM → 换成译文。"""
    import logging
    log = logging.getLogger("api")

    # 已经在结果页（或 loading 页）→ 再按一次热键 = 收起 / 取消
    if getattr(ov, "screen_data", None) is not None:
        ov.post(ov.end_screen_result)
        return

    rid = next(_req_seq)
    ov._screen_req_t0 = time.time()
    _set_overlay(ov, False)
    started = False
    try:
        time.sleep(0.06)           # 让隐藏生效，截图里别带上字幕条自己
        shot = ImageGrab.grab().convert("RGB")
        shot = shrink(shot)
        buf = io.BytesIO()
        shot.save(buf, "PNG")
        log.info("屏幕翻译(VLM)：发送 %dx%d 截图", shot.width, shot.height)

        # ↓ 不等模型：立刻让窗口出来（果冻拉伸 → loading 玻璃页）
        meta = f"{MODEL} · 识别并翻译中…"
        ov.post(lambda: ov.start_screen_loading(rid, meta))
        started = True

        try:
            out, dt, usage = call_vlm(buf.getvalue(), api_key, base)
        except Exception as exc:
            log.exception("VLM 请求失败")
            ov.post(lambda: ov.abort_screen_loading(rid))
            message("屏幕翻译", f"请求失败：{exc}")
            return

        if not out:
            ov.post(lambda: ov.abort_screen_loading(rid))
            message("屏幕翻译", "模型返回了空内容，换个画面再试。")
            return

        detail = (f"{MODEL} · {dt:.1f} 秒 · "
                  f"{usage.get('total_tokens', '?')} tokens")
        log.info("屏幕翻译(VLM) 完成：%.1fs %s", dt, usage.get("total_tokens"))
        ov.post(lambda: ov.finish_screen_loading(out, detail, rid))
    except Exception:
        log.exception("屏幕翻译失败")
        try:
            message("屏幕翻译", "出错了，详见 live_translate_api.log")
        except Exception:
            pass
        if started:
            try:
                ov.post(lambda: ov.abort_screen_loading(rid))
            except Exception:
                pass
    finally:
        if not started:
            _set_overlay(ov, True)
