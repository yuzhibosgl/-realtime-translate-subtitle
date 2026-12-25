"""玻璃质感的 Key 设置窗口：和应用字幕条同一套渲染方式。

为什么不用 tkinter：应用本体是纯 Win32 分层窗口 + Pillow 画的液态玻璃，
tkinter 对话框风格完全对不上。这里复用同样的做法：
抓屏 → 高斯模糊 → 染色 → 圆角遮罩 → 逐像素 alpha 推给 UpdateLayeredWindow。

输入框也是自己画的（不是原生 EDIT 子控件）：分层窗口里的子控件显示不正常，
会出现"文字框透出背后桌面"的问题。所以键盘输入自己处理：
  WM_CHAR 追加字符、退格删除、Ctrl+V 粘贴、Tab 切字段、回车提交。
API Key 都是 ASCII，不需要中文输入法。
"""
import ctypes
import threading
import time
from ctypes import wintypes

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageGrab

import providers

u = ctypes.windll.user32
g = ctypes.windll.gdi32
k = ctypes.windll.kernel32

WS_EX_LAYERED = 0x00080000
WS_EX_TOPMOST = 0x00000008
WS_POPUP = 0x80000000
ULW_ALPHA = 0x00000002
SW_SHOW = 5
WM_DESTROY, WM_CLOSE = 0x0002, 0x0010
WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MOUSEMOVE = 0x0201, 0x0202, 0x0200
WM_KEYDOWN, WM_CHAR, WM_TIMER = 0x0100, 0x0102, 0x0113
WM_CAPTURECHANGED = 0x0215

VK_BACK, VK_RETURN, VK_TAB, VK_ESCAPE, VK_V, VK_A = 0x08, 0x0D, 0x09, 0x1B, 0x56, 0x41
CF_UNICODETEXT = 13

# 必须声明签名：不声明时 ctypes 按 32 位 int 返回，
# GlobalLock / GetClipboardData 返回的是 64 位指针，
# 高位被截断后读到的是空字符串——这就是"粘贴没反应"的原因。
u.OpenClipboard.argtypes = [wintypes.HWND]
u.OpenClipboard.restype = wintypes.BOOL
u.GetClipboardData.argtypes = [wintypes.UINT]
u.GetClipboardData.restype = wintypes.HANDLE
u.CloseClipboard.restype = wintypes.BOOL
u.SetCapture.argtypes = [wintypes.HWND]
u.SetCapture.restype = wintypes.HWND
u.ReleaseCapture.restype = wintypes.BOOL
k.GlobalLock.argtypes = [wintypes.HGLOBAL]
k.GlobalLock.restype = ctypes.c_void_p
k.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
k.GlobalUnlock.restype = wintypes.BOOL

FONT_DIR = r"C:\Windows\Fonts"

C_TITLE = (232, 240, 248, 255)
C_TEXT = (214, 226, 238, 255)
C_DIM = (152, 172, 192, 235)
C_HINT = (138, 160, 182, 225)
C_GOOD = (126, 214, 170, 255)
C_BAD = (244, 148, 148, 255)
C_WARN = (240, 196, 130, 255)
C_ACCENT = (118, 196, 246, 255)


def _dpi_scale():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    hdc = u.GetDC(0)
    dpi = g.GetDeviceCaps(hdc, 88)
    u.ReleaseDC(0, hdc)
    return max(1.0, dpi / 96.0)


SCALE = _dpi_scale()


def _font(size, bold=False, mono=False):
    if mono:
        path = FONT_DIR + "\\consola.ttf"
    else:
        path = FONT_DIR + ("\\msyhbd.ttc" if bold else "\\msyh.ttc")
    try:
        return ImageFont.truetype(path, max(9, int(size * SCALE)))
    except Exception:
        return ImageFont.load_default()


def _clipboard_text():
    """读剪贴板文本；别的程序正占着剪贴板时重试几次。"""
    for _ in range(6):
        if u.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        return ""
    try:
        h = u.GetClipboardData(CF_UNICODETEXT)
        if not h:
            return ""
        ptr = k.GlobalLock(h)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr) or ""
        finally:
            k.GlobalUnlock(h)
    except Exception:
        return ""
    finally:
        u.CloseClipboard()


def _detect_provider(key, current_id):
    """Key 在该家被拒时，并发试其它家，猜出它属于谁。"""
    try:
        from live_translate_api import probe_key
    except Exception:
        return None
    import concurrent.futures as cf

    others = [p for p in providers.PROVIDERS if p["id"] != current_id]

    def check(p):
        try:
            state, _msg = probe_key(key, p["base"], p["model"], timeout=6)
        except Exception:
            return None
        return p if state == "ok" else None

    ex = cf.ThreadPoolExecutor(max_workers=len(others) or 1)
    try:
        futs = {ex.submit(check, p): p for p in others}
        # 谁先成功就用谁：不等待连不上的那家超时
        for fut in cf.as_completed(futs):
            try:
                hit = fut.result()
            except Exception:
                hit = None
            if hit is not None:
                for f in futs:
                    f.cancel()
                return hit
    except Exception:
        return None
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return None


class GlassKeyDialog:
    W = 660

    def __init__(self, reason="", provider_id=None, current_key="", current_asr_key=""):
        self.reason = reason
        self.pid = provider_id or providers.DEFAULT_ID
        self.texts = {"key": current_key or "", "asr": current_asr_key or ""}
        self.focus = "key"
        self.show_plain = False
        self.result = None
        self._hwnd = None
        self._status = ("", C_HINT)
        self._busy = False
        self._open = False              # 服务商下拉是否展开
        self._selector_rect = None
        self._option_rects = []
        self._buttons = []
        self._fields = {}
        self._toggle_rect = None
        self._mini = []                 # 输入框下面的小按钮（粘贴/清空/显示明文）

        # 拖动窗口
        self._dragging = False
        self._drag_off = (0, 0)
        self._press_at = None
        self._moved = False

        self.w = int(self.W * SCALE)
        self.h = int(self._height_for(self.pid) * SCALE)
        sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
        self.x = (sw - self.w) // 2
        self.y = max(40, (sh - self.h) // 2)

        self.backdrop = None
        self._proc_ref = None
        self._make_window()
        self._drop_backdrop()

    @staticmethod
    def _height_for(_pid=None):
        # 下拉展开时列表盖在 Key 输入区上，窗口高度不用变
        return 362

    # ---------------- 背景 ----------------
    def _drop_backdrop(self):
        try:
            u.ShowWindow(self._hwnd, 0)
            img = ImageGrab.grab(bbox=(self.x, self.y, self.x + self.w, self.y + self.h))
            u.ShowWindow(self._hwnd, SW_SHOW)
            self.backdrop = img.convert("RGB").filter(
                ImageFilter.GaussianBlur(18 * SCALE))
        except Exception:
            self.backdrop = Image.new("RGB", (self.w, self.h), (34, 44, 62))

    def _glass(self):
        w, h = self.w, self.h
        base = self.backdrop.resize((w, h)).convert("RGBA")
        tint = Image.new("RGBA", (w, h), (24, 32, 50, 226))
        base = Image.alpha_composite(base, tint)
        spec = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ImageDraw.Draw(spec).ellipse([-w * 0.3, -h * 0.9, w * 1.3, h * 0.35],
                                     fill=(255, 255, 255, 26))
        spec = spec.filter(ImageFilter.GaussianBlur(46 * SCALE))
        base = Image.alpha_composite(base, spec)
        rng = np.random.default_rng(7)
        noise = rng.integers(-4, 5, (h, w, 1), dtype=np.int16)
        arr = np.clip(np.asarray(base, dtype=np.int16) + noise, 0, 255).astype(np.uint8)
        base = Image.fromarray(arr, "RGBA")
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            [0, 0, w - 1, h - 1], radius=int(26 * SCALE), fill=255)
        out = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        out.paste(base, (0, 0), mask)
        rim = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        rd = ImageDraw.Draw(rim)
        rd.rounded_rectangle(
            [int(1.5 * SCALE), int(1.5 * SCALE), w - int(1.5 * SCALE), h - int(1.5 * SCALE)],
            radius=int(24 * SCALE), outline=(255, 255, 255, 34),
            width=max(1, int(1.4 * SCALE)))
        rd.rounded_rectangle([0, 0, w - 1, h - 1], radius=int(26 * SCALE),
                             outline=(168, 200, 228, 64), width=max(1, int(SCALE)))
        rim = rim.filter(ImageFilter.GaussianBlur(0.8 * SCALE))
        return Image.alpha_composite(out, rim)

    # ---------------- 绘制 ----------------
    def _field(self, d, x0, y, label, fid, hint=""):
        s = SCALE
        pad = int(34 * s)
        d.text((x0, y), label, font=_font(10, True), fill=C_DIM)
        y += int(21 * s)
        box = (x0, y, self.w - pad, y + int(34 * s))
        active = (self.focus == fid)
        d.rounded_rectangle(box, radius=int(9 * s), fill=(10, 16, 26, 200),
                            outline=(120, 190, 240, 170) if active else (150, 190, 224, 70),
                            width=max(1, int(1.4 * s if active else 1 * s)))
        text = self.texts[fid]
        shown = text if self.show_plain else "•" * len(text)
        f = _font(12, mono=True)
        tx = box[0] + int(12 * s)
        ty = box[1] + int(9 * s)
        if shown:
            # 太长就只显示尾部，保证光标可见
            fw = d.textlength(shown, font=f)
            maxw = box[2] - box[0] - int(34 * s)
            if fw > maxw:
                while shown and d.textlength(shown, font=f) > maxw:
                    shown = shown[1:]
            d.text((tx, ty), shown, font=f, fill=C_TEXT)
            cx = tx + d.textlength(shown, font=f) + 2
        else:
            d.text((tx, ty), hint, font=_font(10), fill=(120, 140, 160, 180))
            cx = tx
        if active and int(time.time() * 1.8) % 2 == 0:
            d.line([cx, box[1] + int(8 * s), cx, box[3] - int(8 * s)],
                   fill=(150, 200, 240, 220), width=max(1, int(1.2 * s)))
        self._fields[fid] = box
        return box[3] + int(13 * s)

    def _paint(self):
        glass = self._glass()
        # 所有半透明元素都画在独立图层上再叠加，
        # 直接往玻璃图层上画会用 alpha 覆盖，把玻璃"打穿"露出桌面
        img = Image.new("RGBA", glass.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        s = SCALE
        pad = int(34 * s)

        d.text((pad, int(24 * s)), "接入云端服务", font=_font(17, True), fill=C_TITLE)
        if self.reason:
            d.text((pad, int(54 * s)), self.reason, font=_font(10), fill=C_WARN)

        # ---- 服务商：点击展开的下拉 ----
        d.text((pad, int(82 * s)), "服务商", font=_font(10, True), fill=C_DIM)
        self._option_rects = []
        cur = providers.get(self.pid)
        sel = (pad, int(102 * s), self.w - pad, int(140 * s))
        self._selector_rect = sel
        d.rounded_rectangle(sel, radius=int(9 * s),
                            fill=(255, 255, 255, 26) if not self._open else (96, 168, 226, 190),
                            outline=(168, 204, 234, 140),
                            width=max(1, int(1.2 * s)))
        d.text((sel[0] + int(14 * s), sel[1] + int(10 * s)), providers.screen_name(cur),
               font=_font(11, True), fill=C_TITLE)
        # 右侧箭头
        cx, cy = sel[2] - int(22 * s), (sel[1] + sel[3]) // 2
        if self._open:
            d.line([cx - int(5 * s), cy + int(2 * s), cx, cy - int(3 * s), cx + int(5 * s), cy + int(2 * s)],
                   fill=C_TEXT, width=max(1, int(1.6 * s)))
        else:
            d.line([cx - int(5 * s), cy - int(2 * s), cx, cy + int(3 * s), cx + int(5 * s), cy - int(2 * s)],
                   fill=C_TEXT, width=max(1, int(1.6 * s)))

        if self._open:
            # 展开列表：盖在下面的输入区上
            ly = sel[3] + int(4 * s)
            row_h = int(30 * s)
            panel = (sel[0], ly, sel[2], ly + row_h * len(providers.PROVIDERS) + int(8 * s))
            d.rounded_rectangle(panel, radius=int(10 * s),
                                fill=(18, 26, 42, 246),
                                outline=(168, 204, 234, 120), width=max(1, int(s)))
            for i, p in enumerate(providers.PROVIDERS):
                r = (panel[0] + int(4 * s), ly + int(4 * s) + i * row_h,
                     panel[2] - int(4 * s), ly + int(4 * s) + (i + 1) * row_h)
                self._option_rects.append((p["id"], r))
                if p["id"] == self.pid:
                    d.rounded_rectangle(r, radius=int(7 * s), fill=(96, 168, 226, 170))
                d.text((r[0] + int(12 * s), r[1] + int(6 * s)), providers.screen_name(p),
                       font=_font(10.5, p["id"] == self.pid), fill=C_TITLE)
                d.text((r[2] - int(96 * s), r[1] + int(7 * s)),
                       "一个 Key" if not providers.needs_asr_key(p["id"]) else "需两个 Key",
                       font=_font(8.5), fill=(150, 200, 160, 220) if not providers.needs_asr_key(p["id"])
                       else (220, 170, 120, 220))
            self._toggle_rect = None
            self._fields = {}
        else:
            d.text((pad, sel[3] + int(8 * s)),
                   "获取：" + cur["where"], font=_font(9.5), fill=C_HINT)
            y = sel[3] + int(30 * s)
            y = self._field(d, pad, y, f"{providers.screen_name(cur)} 的 API Key", "key",
                            "粘贴 sk- 开头的 Key")
            # 输入框下面的小按钮：粘贴 / 清空 / 显示明文
            self._mini = []
            self._toggle_rect = None
            ty = y - int(4 * s)
            x = pad
            for action, label, on in (("paste", "粘贴", False),
                                      ("clear", "清空", False),
                                      ("plain", "显示明文", self.show_plain)):
                tw = d.textlength(label, font=_font(9.5))
                rect = (x, ty, x + int(tw + 30 * s), ty + int(20 * s))
                if action == "plain":
                    self._toggle_rect = rect
                self._mini.append((action, rect))
                d.rounded_rectangle(rect, radius=int(10 * s),
                                    fill=(255, 255, 255, 30) if on else (0, 0, 0, 0),
                                    outline=(150, 190, 224, 90), width=max(1, int(s)))
                d.text((rect[0] + int(9 * s), rect[1] + int(3 * s)), label,
                       font=_font(9.5, on), fill=C_TEXT if on else C_DIM)
                x = rect[2] + int(8 * s)

        if self._status[0]:
            d.text((pad, self.h - int(92 * s)), self._status[0], font=_font(10),
                   fill=self._status[1])

        # ---- 按钮 ----
        self._buttons = []
        bh = int(34 * s)
        bw1, bw2 = int(100 * s), int(146 * s)
        by = self.h - int(26 * s) - bh
        bx2 = self.w - pad - bw2
        bx1 = bx2 - int(12 * s) - bw1
        self._buttons.append(("cancel", (bx1, by, bx1 + bw1, by + bh), "退出", False))
        label2 = "正在验证…" if self._busy else "验证并保存"
        self._buttons.append(("save", (bx2, by, bx2 + bw2, by + bh), label2, True))
        for _a, rect, text, primary in self._buttons:
            if primary:
                fill = (86, 150, 214, 240) if not self._busy else (88, 98, 114, 200)
                outline = (150, 200, 240, 180)
            else:
                fill = (255, 255, 255, 22)
                outline = (170, 200, 226, 85)
            d.rounded_rectangle(rect, radius=bh // 2, fill=fill, outline=outline,
                                width=max(1, int(s)))
            tw = d.textlength(text, font=_font(11, primary))
            d.text((rect[0] + (rect[2] - rect[0] - tw) / 2, rect[1] + int(8 * s)),
                   text, font=_font(11, primary), fill=C_TITLE)
        return Image.alpha_composite(glass, img)

    # ---------------- 窗口 ----------------
    def _make_window(self):
        LRESULT = ctypes.c_longlong
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT,
                                     wintypes.WPARAM, wintypes.LPARAM)
        u.DefWindowProcW.restype = LRESULT
        u.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                     wintypes.WPARAM, wintypes.LPARAM]

        def proc(hwnd, msg, wp, lp):
            if msg in (WM_CLOSE, WM_DESTROY):
                u.PostQuitMessage(0)
                return 0
            if msg == WM_MOUSEMOVE:
                if self._dragging:
                    pt = wintypes.POINT()
                    u.GetCursorPos(ctypes.byref(pt))
                    nx = pt.x - self._drag_off[0]
                    ny = pt.y - self._drag_off[1]
                    if abs(pt.x - self._press_at[0]) > 3 or abs(pt.y - self._press_at[1]) > 3:
                        self._moved = True
                    if (nx, ny) != (self.x, self.y):
                        sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
                        self.x = max(0, min(nx, sw - self.w))
                        self.y = max(0, min(ny, sh - self.h))
                        self._blit()          # 只挪位不重画，拖动才跟手
                return 0
            if msg == WM_CAPTURECHANGED:
                self._dragging = False
                return 0
            if msg == WM_LBUTTONUP:
                if self._dragging:
                    u.ReleaseCapture()
                    self._dragging = False
                    if self._moved:
                        # 拖完了重新抓一次背景，玻璃才是当前桌面的样子
                        self._drop_backdrop()
                        self._refresh()
                        return 0
                pt = wintypes.POINT()
                u.GetCursorPos(ctypes.byref(pt))
                self._on_click(pt.x - self.x, pt.y - self.y)
                return 0
            if msg == WM_LBUTTONDOWN:
                # 点一下就让窗口拿到键盘焦点，否则打字进不来
                u.SetForegroundWindow(hwnd)
                u.SetFocus(hwnd)
                pt = wintypes.POINT()
                u.GetCursorPos(ctypes.byref(pt))
                self._press_at = (pt.x, pt.y)
                self._moved = False
                # 空白处按下就能拖窗口；控件上按下不拖，免得误触
                if not self._hits_control(pt.x - self.x, pt.y - self.y):
                    self._dragging = True
                    self._drag_off = (pt.x - self.x, pt.y - self.y)
                    u.SetCapture(hwnd)
                return 0
            if msg == WM_CHAR:
                ch = chr(wp & 0xFFFF)
                if ch in ("\r", "\n"):
                    self._submit()
                elif ch == "\x1b":
                    self._close(None)
                elif ch == "\t":
                    self._switch_focus()
                elif ch == "\x08":
                    self.texts[self.focus] = self.texts[self.focus][:-1]
                    self._refresh()
                elif ch == "\x16":                       # Ctrl+V
                    self._paste()
                elif ch >= " " and ch != "\x7f":
                    if len(self.texts[self.focus]) < 400:
                        self.texts[self.focus] += ch
                    self._refresh()
                return 0
            if msg == WM_KEYDOWN:
                if wp == VK_RETURN:
                    self._submit()
                elif wp == VK_TAB:
                    self._switch_focus()
                elif wp == VK_ESCAPE:
                    self._close(None)
                elif wp == VK_BACK:
                    self.texts[self.focus] = self.texts[self.focus][:-1]
                    self._refresh()
                elif wp == VK_V and (u.GetKeyState(0x11) & 0x8000):
                    self._paste()
                elif wp == VK_A and (u.GetKeyState(0x11) & 0x8000):
                    self.texts[self.focus] = ""      # Ctrl+A 先清空，方便整段重填
                    self._refresh()
                return 0
            if msg == WM_TIMER:
                if self.focus:
                    self._refresh()
                return 0
            return u.DefWindowProcW(hwnd, msg, wp, lp)

        self._proc_ref = WNDPROC(proc)

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                        ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                        ("hCursor", ctypes.c_void_p), ("hbrBackground", wintypes.HBRUSH),
                        ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

        hinst = k.GetModuleHandleW(None)
        cls = f"DshKeyDialog{id(self)}"
        wc = WNDCLASSW(0, self._proc_ref, 0, 0, hinst, None, None, None, None, cls)
        u.RegisterClassW(ctypes.byref(wc))
        self._hwnd = u.CreateWindowExW(
            WS_EX_LAYERED | WS_EX_TOPMOST, cls, "接入云端服务",
            WS_POPUP, self.x, self.y, self.w, self.h, None, None, hinst, None)

        self._hdc_screen = u.GetDC(0)
        self._mem_dc = g.CreateCompatibleDC(self._hdc_screen)
        self._alloc_bits()
        u.ShowWindow(self._hwnd, SW_SHOW)
        try:
            u.SetForegroundWindow(self._hwnd)
            u.SetFocus(self._hwnd)
        except Exception:
            pass
        u.SetTimer(self._hwnd, 1, 520, None)     # 光标闪烁

    def _alloc_bits(self):
        class BIH(ctypes.Structure):
            _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                        ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                        ("biClrImportant", wintypes.DWORD)]

        class BI(ctypes.Structure):
            _fields_ = [("bmiHeader", BIH), ("bmiColors", wintypes.DWORD * 3)]

        if getattr(self, "_hbmp", None):
            try:
                g.DeleteObject(self._hbmp)
            except Exception:
                pass
        bmi = BI()
        bmi.bmiHeader.biSize = ctypes.sizeof(BIH)
        bmi.bmiHeader.biWidth = self.w
        bmi.bmiHeader.biHeight = -self.h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        self._bits = ctypes.c_void_p()
        self._hbmp = g.CreateDIBSection(self._mem_dc, ctypes.byref(bmi), 0,
                                        ctypes.byref(self._bits), None, 0)
        g.SelectObject(self._mem_dc, self._hbmp)

    def _apply_size(self):
        target = int(self._height_for(self.pid) * SCALE)
        if target == self.h:
            return
        sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
        self.h = target
        self.y = max(40, (sh - self.h) // 2)
        self._alloc_bits()
        u.SetWindowPos(self._hwnd, -1, self.x, self.y, self.w, self.h, 0x0010)
        self._drop_backdrop()

    @staticmethod
    def _premultiply(img):
        arr = np.asarray(img, dtype=np.uint16)
        a = arr[..., 3]
        out = np.empty((arr.shape[0], arr.shape[1], 4), dtype=np.uint8)
        for i, ch in enumerate((2, 1, 0)):
            out[..., i] = (arr[..., ch] * a // 255).astype(np.uint8)
        out[..., 3] = a.astype(np.uint8)
        return out

    def _refresh(self):
        self._apply_size()
        img = self._paint()
        bgra = self._premultiply(img)
        ctypes.memmove(self._bits, bgra.ctypes.data, self.w * self.h * 4)
        self._blit()

    def _blit(self):
        """把已经画好的位图推给窗口；拖动时只改位置，不重画。"""
        size = wintypes.SIZE(self.w, self.h)
        src = wintypes.POINT(0, 0)
        dst = wintypes.POINT(self.x, self.y)

        class BF(ctypes.Structure):
            _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                        ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]

        u.UpdateLayeredWindow(self._hwnd, self._hdc_screen, ctypes.byref(dst),
                              ctypes.byref(size), self._mem_dc, ctypes.byref(src),
                              0, ctypes.byref(BF(0, 0, 255, 1)), ULW_ALPHA)

    def _hits_control(self, x, y):
        """判断点是否落在可交互控件上（是则不触发拖动）。"""
        if self._in(self._selector_rect, x, y):
            return True
        for _pid, rect in self._option_rects:
            if self._in(rect, x, y):
                return True
        for _fid, rect in self._fields.items():
            if self._in(rect, x, y):
                return True
        for _a, rect in self._mini:
            if self._in(rect, x, y):
                return True
        for _a, rect, _l, _p in self._buttons:
            if self._in(rect, x, y):
                return True
        return False
        size = wintypes.SIZE(self.w, self.h)
        src = wintypes.POINT(0, 0)
        dst = wintypes.POINT(self.x, self.y)

        class BF(ctypes.Structure):
            _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                        ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]

        u.UpdateLayeredWindow(self._hwnd, self._hdc_screen, ctypes.byref(dst),
                              ctypes.byref(size), self._mem_dc, ctypes.byref(src),
                              0, ctypes.byref(BF(0, 0, 255, 1)), ULW_ALPHA)

    # ---------------- 交互 ----------------
    @staticmethod
    def _in(rect, x, y):
        return rect and rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3]

    def _switch_focus(self):
        if providers.needs_asr_key(self.pid):
            self.focus = "asr" if self.focus == "key" else "key"
            self._refresh()

    def _paste(self):
        txt = _clipboard_text().strip()
        if not txt:
            return
        # 去掉各种不可见字符：换行、制表、空格、零宽空格、全角空格、BOM
        for bad in ("\r", "\n", "\t", " ", "\u3000", "\u200b", "\ufeff", "\u00a0"):
            txt = txt.replace(bad, "")
        if not txt:
            return
        # 直接替换而不是追加：Key 粘贴时几乎总是要整段覆盖，
        # 追加的话会变成"旧 key + 新 key"，验证必然失败
        self.texts[self.focus] = txt[:400]
        self._refresh()

    def _close(self, result):
        self.result = result
        u.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)

    def _on_click(self, x, y):
        if self._busy:
            return
        # 下拉展开时：点选项就选中并收起，点其他地方只收起
        if self._open:
            for pid, rect in self._option_rects:
                if self._in(rect, x, y):
                    self.pid = pid
                    self._open = False
                    self._status = ("", C_HINT)
                    self._refresh()
                    return
            if self._in(self._selector_rect, x, y):
                self._open = False
                self._refresh()
                return
            self._open = False
            self._refresh()
            return
        if self._in(self._selector_rect, x, y):
            self._open = True
            self._refresh()
            return
        for action, rect in self._mini:
            if self._in(rect, x, y):
                if action == "paste":
                    self._paste()
                elif action == "clear":
                    self.texts[self.focus] = ""
                    self._refresh()
                else:
                    self.show_plain = not self.show_plain
                    self._refresh()
                return
        for fid, rect in list(self._fields.items()):
            if self._in(rect, x, y):
                self.focus = fid
                self._refresh()
                return
        for action, rect, _lbl, _p in self._buttons:
            if self._in(rect, x, y):
                if action == "cancel":
                    self._close(None)
                else:
                    self._submit()
                return

    def _submit(self):
        if self._busy:
            return
        key = self.texts["key"].strip()
        asr_key = self.texts["asr"].strip() if providers.needs_asr_key(self.pid) else ""
        if not key:
            self._status = ("请先填入 API Key", C_BAD)
            self._refresh()
            return
        if providers.needs_asr_key(self.pid) and not asr_key:
            self._status = ("这个服务商不含识别，还需要一个阿里云百炼 Key", C_BAD)
            self._refresh()
            return
        self._busy = True
        self._status = ("正在验证…", C_HINT)
        self._refresh()

        def work():
            try:
                from live_translate_api import probe_key
                cur = providers.get(self.pid)
                state, msg = probe_key(key, cur["base"], cur["model"])

                # 选错服务商是最常见的坑：Key 本身没问题，只是拿错家的接口去验。
                # 这里自动试其它家，猜对了就切过去，省得用户自己找。
                switched = None
                if state == "auth":
                    self._status = ("正在确认这把 Key 属于哪一家…", C_HINT)
                    self._refresh()
                    hit = _detect_provider(key, self.pid)
                    if hit is not None:
                        self.pid = hit["id"]
                        switched = hit["name"]
                        state, msg = "ok", "连接正常"
                        self._status = (f"✓ 这是 {hit['name']} 的 Key，已自动切换", C_GOOD)
                        self._refresh()
                        time.sleep(0.9)
                if state == "ok" and asr_key:
                    st2, msg2 = probe_key(asr_key, providers.DASHSCOPE_ASR["base"],
                                          providers.DASHSCOPE_ASR["model"])
                    if st2 != "ok":
                        state, msg = st2, "识别 Key：" + msg2
                if state == "ok":
                    if switched:
                        self._status = (f"✓ 已切换到 {switched}，正在启动…", C_GOOD)
                    else:
                        self._status = ("✓ 验证通过，正在启动…", C_GOOD)
                    self._busy = False
                    self._refresh()
                    time.sleep(0.35)
                    self._close({"provider": self.pid, "key": key, "asr_key": asr_key})
                    return
                elif state == "auth":
                    self._status = (f"✗ {msg}—请在「服务商」里选对那一家", C_BAD)
                else:
                    self._status = (f"⚠ {msg}，按回车可强制保存", C_WARN)
            except Exception as exc:
                self._status = (f"⚠ 验证出错：{exc}", C_WARN)
                state = "net"
            self._busy = False
            self._force_ok = (state != "auth" and bool(key))
            self._refresh()

        threading.Thread(target=work, daemon=True).start()

    def run(self):
        self._refresh()
        msg = wintypes.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0):
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))
            # 网络不通时允许强制保存：再按一次回车
            if (self._status and self._status[1] == C_WARN and not self._busy
                    and msg.message == WM_CHAR and (msg.wParam & 0xFFFF) in (13, 10)):
                self.result = {"provider": self.pid, "key": self.texts["key"].strip(),
                               "asr_key": self.texts["asr"].strip()}
                break
        u.KillTimer(self._hwnd, 1)
        return self.result


def ask(reason="", provider_id=None, key="", asr_key=""):
    """在当前线程跑完整个窗口（调用方应不在主消息循环里）。"""
    dlg = GlassKeyDialog(reason=reason, provider_id=provider_id,
                         current_key=key, current_asr_key=asr_key)
    return dlg.run()
