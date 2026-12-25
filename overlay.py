"""字幕条窗口：纯 Win32 分层窗口 —— 抗锯齿胶囊 + 毛玻璃渐透背景。

设计要点（回到液态玻璃实验之前的版本）：
1. 背景截取 + 高斯模糊，形成毛玻璃底
2. 单层折射 + 色散，边缘有轻微形变
3. 顶部柔和高光
4. 垂直渐变透明度（上实下透）
5. 4 倍超采样绘制胶囊，边缘平滑无锯齿
"""
import ctypes
import logging
import math
import threading
import random
import time
from pathlib import Path
from ctypes import wintypes

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageGrab

log = logging.getLogger("lt")

import icon as grok

u = ctypes.windll.user32
g = ctypes.windll.gdi32
k = ctypes.windll.kernel32
shcore = ctypes.windll.shcore
try:
    ctypes.windll.winmm.timeBeginPeriod(1)   # 1ms 定时器精度，保证 30fps 节拍
except Exception:
    pass

try:
    shcore.SetProcessDpiAwareness(1)
except Exception:
    u.SetProcessDPIAware()
_hdc = u.GetDC(0)
SCALE = g.GetDeviceCaps(_hdc, 88) / 96.0
u.ReleaseDC(0, _hdc)

WS_EX_LAYERED = 0x00080000
WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
WS_POPUP = 0x80000000
SW_HIDE, SW_SHOW = 0, 5
WM_DESTROY, WM_CLOSE = 0x0002, 0x0010
WM_LBUTTONDOWN, WM_LBUTTONUP, WM_MOUSEMOVE = 0x0201, 0x0202, 0x0200
WM_RBUTTONUP = 0x0205
WM_LBUTTONDBLCLK, WM_CONTEXTMENU = 0x0203, 0x007B
WM_SETICON = 0x0080
WM_MOUSEWHEEL = 0x020A

# ---- 托盘图标 ----
SHELL = ctypes.windll.shell32      # Shell_NotifyIconW 在 shell32 里，不在 user32
TRAY_MSG = 0x8000 + 2          # WM_APP + 2
NIM_ADD, NIM_DELETE = 0, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP = 0x1, 0x2, 0x4
MF_STRING, MF_SEPARATOR = 0x0, 0x800
TPM_RETURNCMD, TPM_NONOTIFY = 0x100, 0x80


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", ctypes.c_byte * 16),
        ("hBalloonIcon", wintypes.HICON),
    ]
WM_APP = 0x8000
WM_TIMER = 0x0113
ULW_ALPHA = 2

ICON_IDLE = 66          # 右侧图标直径（逻辑像素）
BALL_SIZE = 76          # 收起后小球窗口的边长（逻辑像素）
ICON_LOADING = 132      # 加载时图标直径
ANIM_MS = 8             # 动画期间的定时器间隔（配合 30 帧节拍器）
FRAME_DT = 1.0 / 30.0   # 目标帧间隔：30fps
REST_MS = 60            # 兼容保留
IDLE_TICK_MS = 160      # 静止时检查眨眼的间隔

FONT_DIR = r"C:\Windows\Fonts"

TINT = np.array([24, 30, 40], dtype=np.float32)
TINT_WEIGHT = 0.05          # 染色强度，越小越通透（0 = 完全透明玻璃）
ALPHA_TOP = 0.50            # 顶部不透明度
ALPHA_BOTTOM = 0.26         # 底部更透
BLUR = 16                   # 背景模糊半径（越小越透亮）
DESATURATE = 0.10           # 去饱和比例（越小颜色越鲜亮）
BRIGHTEN = 1.16             # 整体提亮
RIM_WIDTH = 26              # 折射带宽度
LENS_STRENGTH = 9.0         # 折射位移强度
DISPERSION = 0.35           # 色散
SPECULAR = 0.70             # 顶部高光
GRAIN = 1.4                 # 磨砂颗粒强度（0 = 关闭）
GRAIN_SOFT = 0.7            # 颗粒柔和度（越大越细腻）
MILK = 0.035                # 乳白薄雾（提亮用）
OUTLINE = 46                # 玻璃边缘描边不透明度
TEXT_SHADOW = 0.50          # 文字阴影强度（柔和，不用硬描边）
TEXT_SHADOW_BLUR = 0.9      # 阴影模糊半径（越小文字越锐利）
TEXT_SHADOW_OFFSET = 1.2    # 阴影下移量
TEXT_STROKE = 0             # 文字描边宽度倍数（0 = 不描边）


def _smooth(x):
    """smoothstep：0→1 的柔和插值。"""
    x = max(0.0, min(1.0, x))
    return x * x * (3 - 2 * x)


class Overlay:
    def __init__(self, width=900, height=250, x=420, y=740):
        self.scale = SCALE
        self.w = int(width * SCALE)
        self.h = int(height * SCALE)
        sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
        self.w = min(self.w, sw - 40)
        self.h = min(self.h, sh - 40)
        self.x = max(20, min(int(x * SCALE), sw - self.w - 20))
        self.y = max(20, min(int(y * SCALE), sh - self.h - 20))

        self.alpha_mul = 1.0
        self.backdrop = None
        self._lock = threading.Lock()
        self._content = {"status": "● 收听中", "meter": "", "entries": (), "cloud": None,
                        "src_mode": None, "sources": None}
        self._hwnd = None
        self._dragging = False
        self._drag_origin = (0, 0)
        self._win_origin = (0, 0)
        self.on_close = None

        self._fields = self._build_fields()
        self._base_cache = None
        self._grain_cache = None
        self.phase = "loading"          # loading → expanding → ready
        self._t_load = time.time()
        self._t_expand = 0.0
        self._icon_cache = {}
        self._notice = ""               # 加载失败等提示
        self._timer_ms = 0
        # ---- 表情状态机（弹簧平滑）----
        self._mood = "idle"
        self._play = list(self.PLAYLISTS["idle"])
        self._play_i = 0
        self._eye_a = self._play[0]
        self._eye_b = self._play[0]
        self._eye_mix = 0.0
        self._mix_start = None
        self._hold_until = 0.0
        self._last_tick = time.time()
        self._next_frame = 0.0
        self._next_blink = time.time() + 3.0
        self._blink_until = 0.0
        self._wink = 0.0
        self._wink_until = 0.0
        self._frame_key = None
        self._frame_base = None
        self._base_key = None
        self._base_bgra = None
        self._buf = None
        self._eye_off = [0.0, 0.0]      # 眼睛偏移（viewBox 单位），弹簧跟随鼠标
        self._icon_shift = [0.0, 0.0]   # 图标整体偏移（像素）
        self._toggle_rect = None        # 音源开关的可点击区域（物理像素）
        self.on_toggle = None           # 点击开关时的回调
        self._toggle_rects = []         # 两个独立开关：[(名字, 区域)]
        self.on_toggle_source = None    # 回调：on_toggle_source("mic"/"sys")
        self.collapsed = False          # 收起成小球
        self.on_collapse = None         # 收起/展开回调：True=已收起
        self.on_screen_active = None    # 屏幕翻译页开关回调：True=进入，False=退出
        self._expanded_geom = None      # 展开时的 (w, h, x, y)，收起后还原用
        self._anim = None               # 收起/展开动画状态
        self._panel_snapshot = None     # 收起前那一帧面板，展开动画复用它
        self._ball_t0 = time.time()     # 小球呼吸节奏的起点
        self._ball_mood_at = 0.0        # 小球下次换心情的时间
        self._bounce_at = 0.0           # 小球下次弹一下的时间
        self._bounce_t0 = -99.0         # 当前这次弹跳的起点
        self._ball_queue = []           # 洗好的心情队列，保证轮着来不重复
        self._press_icon = False        # 本次按下是否落在角色上（抬起且没拖动就切换）
        self._moved = False             # 本次拖动是否真的移动过
        self._hbmp = None               # 当前 DIB 位图句柄（改窗口尺寸时重建）
        self._scroll = 0                # 正文滚动位置（像素）
        self._follow = True             # 是否自动跟到最新
        self._max_scroll = 0
        self._body = None
        self._layer_key = None
        self._talking_until = 0.0
        # ---- 屏幕翻译结果页 ----
        self.screen_data = None      # None = 正常语音字幕；dict = 结果页
        self._morph = None           # 拉伸果冻动画状态
        self._screen_close_rect = None
        self._screen_layer = None
        self._screen_layer_key = None
        self._screen_bgra = None
        self._speech_geom = None     # 去结果页之前的语音条几何
        self._callbacks = []
        self._make_window()
        self._set_timer(ANIM_MS)
        self._capture_backdrop()
        self._render_and_push()

    # ---------------- 遮罩与折射场 ----------------
    def _build_fields(self):
        """返回 (遮罩, 位移 dx, dy, 边缘权重 rim, ys)。

        语音字幕条是胶囊（圆角 = 高/2）；屏幕翻译结果页是大圆角矩形。
        """
        W, H = self.w, self.h
        ys, xs = np.mgrid[0:H, 0:W].astype(np.float32)

        screen = getattr(self, "screen_data", None) is not None
        rad = H / 2.0 if not screen else float(min(H / 2.0, 56 * self.scale))

        # 超采样绘制圆角形状，缩回后边缘抗锯齿（大窗口用 2 倍就够，省时间）
        s = 2 if screen else 4
        big = Image.new("L", (W * s, H * s), 0)
        ImageDraw.Draw(big).rounded_rectangle(
            [0, 0, W * s - 1, H * s - 1], radius=int(rad * s), fill=255)
        mask = np.asarray(big.resize((W, H), Image.LANCZOS), dtype=np.float32) / 255.0

        cx = np.clip(xs, rad, W - rad)
        cy = np.clip(ys, rad, H - rad)
        dist = np.hypot(xs - cx, ys - cy)
        edge = np.clip(rad - dist, 0, rad)                   # 0 = 在边缘
        rim = np.clip(1.0 - edge / (RIM_WIDTH * self.scale), 0, 1) ** 1.6
        rim = rim * (mask > 0.01)

        nx = -(xs - cx)
        ny = -(ys - cy)
        norm = np.maximum(np.hypot(nx, ny), 1e-3)
        strength = rim * LENS_STRENGTH * self.scale
        dx = nx / norm * strength
        dy = ny / norm * strength
        return mask, dx, dy, rim, ys

    def _alpha_gradient(self):
        col = np.linspace(ALPHA_TOP, ALPHA_BOTTOM, self.h).astype(np.float32)
        return np.repeat(col[:, None], self.w, axis=1)

    @staticmethod
    def _sample(chan, sx, sy):
        try:                      # cv2 的 remap 比 numpy 快一个数量级（折射每次合成都跑）
            import cv2
            return cv2.remap(np.ascontiguousarray(chan, dtype=np.float32),
                             np.ascontiguousarray(sx, dtype=np.float32),
                             np.ascontiguousarray(sy, dtype=np.float32),
                             cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        except Exception:
            pass
        hh, ww = chan.shape
        sx = np.clip(sx, 0, ww - 1.001)
        sy = np.clip(sy, 0, hh - 1.001)
        x0 = sx.astype(np.int32)
        y0 = sy.astype(np.int32)
        x1 = np.minimum(x0 + 1, ww - 1)
        y1 = np.minimum(y0 + 1, hh - 1)
        fx = sx - x0
        fy = sy - y0
        top = chan[y0, x0] * (1 - fx) + chan[y0, x1] * fx
        bot = chan[y1, x0] * (1 - fx) + chan[y1, x1] * fx
        return top * (1 - fy) + bot * fy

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
                if self.on_close:
                    try:
                        self.on_close()
                    except Exception:
                        pass
                self._tray_remove()
                u.PostQuitMessage(0)
                return 0
            if msg == TRAY_MSG:
                if lp in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self._tray_menu()
                elif lp == WM_LBUTTONDBLCLK:
                    self._toggle_visible()
                return 0
            if msg == 0x0312:      # WM_HOTKEY — 屏幕翻译（VLM）
                cb = getattr(self, "on_screen_translate", None)
                if cb:
                    try:
                        cb()
                    except Exception:
                        pass
                return 0
            if msg == WM_APP + 3:
                if self._callbacks:
                    cb = self._callbacks.pop(0)
                    try:
                        cb()
                    except Exception:
                        log.exception("窗口回调失败")
                return 0
            if msg == WM_APP + 1:
                self._render_and_push()
                return 0
            if msg == WM_TIMER:
                try:
                    self._tick()
                except Exception:
                    import traceback
                    traceback.print_exc()
                    u.KillTimer(hwnd, 1)
                return 0
            if msg == WM_LBUTTONDOWN:
                pt = wintypes.POINT()
                u.GetCursorPos(ctypes.byref(pt))
                cx, cy = pt.x - self.x, pt.y - self.y
                if self.screen_data is not None:
                    r = self._screen_close_rect
                    if r and r[0] <= cx <= r[2] and r[1] <= cy <= r[3]:
                        self.end_screen_result()
                        return 0
                # 点在音源开关上就切换音源，不要开始拖动
                if self._toggle_rect and not self.collapsed:
                    x0, y0, x1, y1 = self._toggle_rect
                    if x0 <= cx <= x1 and y0 <= cy <= y1:
                        if self.on_toggle:
                            try:
                                self.on_toggle()
                            except Exception:
                                pass
                        return 0
                # 两个独立的音源开关（麦克风 / 系统声音）
                if self._toggle_rects and not self.collapsed:
                    for name, rect in self._toggle_rects:
                        x0, y0, x1, y1 = rect
                        if x0 <= cx <= x1 and y0 <= cy <= y1:
                            if self.on_toggle_source:
                                try:
                                    self.on_toggle_source(name)
                                except Exception:
                                    pass
                            return 0
                # 记下按下点：抬起时若没移动过，就当作点击角色（收起/展开）
                self._press_icon = self._hit_ball(cx, cy)
                self._moved = False
                self._dragging = True
                self._drag_origin = (pt.x, pt.y)
                self._win_origin = (self.x, self.y)
                u.SetCapture(hwnd)
                return 0
            if msg == WM_MOUSEMOVE and self._dragging:
                pt = wintypes.POINT()
                u.GetCursorPos(ctypes.byref(pt))
                if (abs(pt.x - self._drag_origin[0]) > 3
                        or abs(pt.y - self._drag_origin[1]) > 3):
                    self._moved = True
                self.x = self._win_origin[0] + (pt.x - self._drag_origin[0])
                self.y = self._win_origin[1] + (pt.y - self._drag_origin[1])
                self._render_and_push()
                return 0
            if msg == WM_LBUTTONUP:
                if self._dragging:
                    self._dragging = False
                    u.ReleaseCapture()
                    if not self._moved and self._press_icon:
                        self._press_icon = False
                        self.toggle_collapsed()
                        return 0
                    if self._moved and not self.collapsed:   # 只有真的拖动过才重抓背景
                        self._capture_backdrop()
                    self._render_and_push()
                return 0
            if msg == WM_MOUSEWHEEL:
                delta = ctypes.c_short((wp >> 16) & 0xFFFF).value
                self._scroll_by(-delta / 120.0)
                return 0
            if msg == WM_RBUTTONUP:
                if self.screen_data is not None:
                    self.end_screen_result()
                    return 0
                if self.collapsed:
                    return 0          # 小球上右键不退出，避免误关；退出走托盘菜单
                u.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                return 0
            return u.DefWindowProcW(hwnd, msg, wp, lp)

        self._proc = WNDPROC(proc)

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                        ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                        ("hCursor", ctypes.c_void_p), ("hbrBackground", wintypes.HBRUSH),
                        ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

        hinst = k.GetModuleHandleW(None)
        self._class_name = f"DshSubtitle{id(self)}"
        wc = WNDCLASSW(0, self._proc, 0, 0, hinst, self._app_icon(), None, None, None,
                       self._class_name)
        u.RegisterClassW(ctypes.byref(wc))
        self._hwnd = u.CreateWindowExW(
            WS_EX_LAYERED | WS_EX_TOPMOST | WS_EX_APPWINDOW,
            self._class_name, "实时翻译字幕", WS_POPUP,
            self.x, self.y, self.w, self.h, None, None, hinst, None)
        u.ShowWindow(self._hwnd, SW_SHOW)
        self._keep_top()
        # 任务栏按钮的图标要靠 WM_SETICON 显式设置，否则会显示 Python 的默认图标
        try:
            hicon = self._app_icon()
            u.SendMessageW(self._hwnd, WM_SETICON, 0, hicon)    # ICON_SMALL
            u.SendMessageW(self._hwnd, WM_SETICON, 1, hicon)    # ICON_BIG
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "LiveTranslate.Subtitle")
        except Exception:
            pass
        self._tray_add()
        try:      # 屏幕翻译热键 Ctrl+Alt+T（注册失败也不影响托盘菜单）
            u.RegisterHotKey(self._hwnd, 0x4C31, 0x0003, ord("T"))
        except Exception:
            pass

        self._hdc_screen = u.GetDC(0)
        self._mem_dc = g.CreateCompatibleDC(self._hdc_screen)
        self._alloc_bits()

    def _alloc_bits(self):
        """按当前 self.w/self.h 重建 DIB 位图（收起成小球时要换尺寸）。"""

        class BIH(ctypes.Structure):
            _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG),
                        ("biHeight", wintypes.LONG), ("biPlanes", wintypes.WORD),
                        ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG),
                        ("biYPelsPerMeter", wintypes.LONG), ("biClrUsed", wintypes.DWORD),
                        ("biClrImportant", wintypes.DWORD)]

        class BI(ctypes.Structure):
            _fields_ = [("bmiHeader", BIH), ("bmiColors", wintypes.DWORD * 3)]

        if self._hbmp:
            try:
                g.DeleteObject(self._hbmp)
            except Exception:
                pass
            self._hbmp = None
        bmi = BI()
        bmi.bmiHeader.biSize = ctypes.sizeof(BIH)
        bmi.bmiHeader.biWidth = self.w
        bmi.bmiHeader.biHeight = -self.h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0
        self._bits = ctypes.c_void_p()
        self._hbmp = g.CreateDIBSection(self._mem_dc, ctypes.byref(bmi), 0,
                                        ctypes.byref(self._bits), None, 0)
        g.SelectObject(self._mem_dc, self._hbmp)

    # ---------------- 收起 / 展开 ----------------
    def _apply_geometry(self, nw, nh, nx, ny):
        """换尺寸并移动到新位置（屏幕内钳制）。"""
        sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
        nw = max(44, min(int(nw), sw - 8))
        nh = max(44, min(int(nh), sh - 8))
        nx = max(0, min(int(nx), sw - nw))
        ny = max(0, min(int(ny), sh - nh))
        self.w, self.h, self.x, self.y = nw, nh, nx, ny
        self._alloc_bits()
        u.SetWindowPos(self._hwnd, -1, nx, ny, nw, nh, 0x0010)   # SWP_NOACTIVATE
        # 尺寸变了，所有缓存都失效
        self._frame_base = None
        self._base_bgra = None
        self._buf = None
        self._frame_key = None
        self._base_key = None
        self._base_cache = None
        self._screen_bgra = None

    def _hit_ball(self, cx, cy):
        """按下点是否落在角色上（收起时整个窗口就是球）。"""
        if self.screen_data is not None:
            return False
        if self.collapsed:
            return 0 <= cx <= self.w and 0 <= cy <= self.h
        try:
            frame, ix, iy = self._icon_sprite()
        except Exception:
            return False
        pad = int(8 * self.scale)
        return (ix - pad <= cx <= ix + frame.width + pad
                and iy - pad <= cy <= iy + frame.height + pad)

    def toggle_collapsed(self, collapse=None):
        """收起成小球 / 展开成字幕条。collapse 为 None 时取反。"""
        target = (not self.collapsed) if collapse is None else bool(collapse)
        if (target == self.collapsed or not self._hwnd or self._anim is not None
                or self.screen_data is not None):
            return
        if target:
            # 以角色中心为锚点向内收；动画期间窗口尺寸不变，最后一步才真正缩小
            panel = self._render()
            frame, ix, iy = self._icon_sprite()
            ax = ix + frame.width // 2
            ay = iy + frame.height // 2
            self._expanded_geom = (self.w, self.h, self.x, self.y)
            ball = self._ball_image(int(BALL_SIZE * self.scale))
            self._panel_snapshot = panel          # 展开时直接复用，免得第一帧卡住动画
            self._ball_t0 = time.time()
            self._ball_mood_at = time.time() + 4.0
            self._anim = {"dir": -1, "t0": time.time(), "dur": 0.26,
                          "panel": panel, "ball": ball, "anchor": (ax, ay)}
            self.phase = "anim"
            self._set_timer(ANIM_MS)
            log.info("开始收起动画")
        else:
            # 展开：先按小球当前位置把窗口定位成展开尺寸（内容仍是那颗球，看不出跳变）
            bx = self.x + self.w // 2
            by = self.y + self.h // 2
            if self._expanded_geom:
                W, H, _, _ = self._expanded_geom
            else:
                W, H = int(900 * self.scale), int(250 * self.scale)
            size = int(ICON_IDLE * self.scale)
            ax = W - int(30 * self.scale) - size // 2
            ay = H // 2
            ball = self._ball_image(self.w).resize(
                (int(BALL_SIZE * self.scale),) * 2, Image.LANCZOS)
            self.collapsed = False
            self._apply_geometry(W, H, bx - ax, by - ay)
            panel = getattr(self, "_panel_snapshot", None)
            self._anim = {"dir": 1, "t0": time.time(), "dur": 0.30,
                          "panel": panel, "ball": ball, "anchor": (ax, ay)}
            self.phase = "anim"
            self._set_timer(ANIM_MS)
            log.info("开始展开动画，锚点在 (%d,%d)", bx, by)
        self._render_and_push()

    def _render_ball(self):
        """收起态：只有一个角色，周围一圈柔光描边，其余全透明（透明处鼠标可穿透）。"""
        return self._ball_image(self.w)

    # ---------------- 收起 / 展开动画 ----------------
    def _render_panel_still(self):
        """渲染一张静止的展开态面板（动画用，绕开 _render 的动画分支）。"""
        st = self._anim
        self._anim = None
        try:
            return self._render()
        finally:
            self._anim = st

    def _render_anim(self):
        st = self._anim
        now = time.time()
        p = max(0.0, min(1.0, (now - st["t0"]) / st["dur"]))
        ease = _smooth(p)
        ax, ay = st["anchor"]
        ball = st["ball"]
        bs = ball.size[0]

        if st.get("panel") is None:
            st["panel"] = self._render_panel_still()
        panel = st["panel"]
        W, H = panel.size
        s_min = bs / float(W)

        if st["dir"] < 0:                         # 收起
            s = 1.0 + (s_min - 1.0) * ease
            panel_a = 1.0 - _smooth((p - 0.45) / 0.55)
            ball_a = _smooth((p - 0.50) / 0.50)
        else:                                      # 展开
            s = s_min + (1.0 - s_min) * ease
            panel_a = _smooth(p / 0.55)
            ball_a = 1.0 - _smooth(p / 0.45)

        canvas = Image.new("RGBA", (self.w, self.h), (0, 0, 0, 0))
        if panel_a > 0.01:
            sw, sh = max(2, int(W * s)), max(2, int(H * s))
            scaled = panel.resize((sw, sh), Image.LANCZOS)
            if panel_a < 0.996:
                scaled.putalpha(scaled.getchannel("A").point(
                    lambda v: int(v * panel_a)))
            canvas.alpha_composite(scaled, (int(ax - ax * s), int(ay - ay * s)))
        if ball_a > 0.01:
            b = ball
            if ball_a < 0.996:
                b = ball.copy()
                b.putalpha(b.getchannel("A").point(lambda v: int(v * ball_a)))
            canvas.alpha_composite(b, (int(ax - bs / 2), int(ay - bs / 2)))

        if p >= 1.0:
            self._finish_anim()
            if self.collapsed:
                return self._render_ball()
        return canvas

    def _finish_anim(self):
        st = self._anim
        if st is None:
            return
        self._anim = None
        ax, ay = st["anchor"]
        collapsing = st["dir"] < 0
        if collapsing:
            bs = st["ball"].size[0]
            self.collapsed = True
            self._apply_geometry(bs, bs, self.x + ax - bs // 2, self.y + ay - bs // 2)
            log.info("窗口收起为小球 (%d,%d)", self.x, self.y)
        else:
            self._capture_backdrop()
            log.info("窗口已展开")
        self.phase = "ready"
        self._set_timer(REST_MS)
        if self.on_collapse:
            try:
                self.on_collapse(self.collapsed)
            except Exception:
                log.exception("收起回调失败")

    def _ball_image(self, n):
        """生成 n×n 的小球图（角色 + 柔光描边）。"""
        n = max(24, int(n))
        canvas = Image.new("RGBA", (n, n), (0, 0, 0, 0))
        size = int(n * 0.72)
        # 呼吸：轻微起伏，让它看着是活的
        t = time.time() - self._ball_t0
        squash = 1.0 + 0.030 * math.sin(t * 2 * math.pi / 4.6)
        # 偶尔弹一下：先压扁再回弹，像被弹了一下
        bt = time.time() - self._bounce_t0
        if 0.0 <= bt < 0.52:
            p = bt / 0.52
            squash *= 1.0 - 0.14 * math.sin(p * math.pi) * (1.0 - p * 0.3)
        frame = self._icon_frame(size, squash=squash,
                                 blink=self._blink_value(time.time()))
        ox, oy = (n - size) // 2, (n - size) // 2

        # 1) 描边柔光（按表情缓存，深色背景上也看得清）
        halo = self._ball_halo(size)
        pad = (halo.size[0] - size) // 2
        canvas.alpha_composite(halo, (ox - pad, oy - pad))

        # 2) 角色本体带一点投影
        body = self._with_shadow(frame)
        canvas.alpha_composite(body, (ox, oy))
        return canvas

    def _keep_top(self):
        u.SetWindowPos(self._hwnd, -1, 0, 0, 0, 0, 0x13)

    def _capture_backdrop(self):
        try:
            was_visible = bool(u.IsWindowVisible(self._hwnd))
            u.ShowWindow(self._hwnd, SW_HIDE)
            img = ImageGrab.grab(bbox=(self.x, self.y, self.x + self.w, self.y + self.h))
            if was_visible:      # 本来就藏着的（比如正在等 VLM）别把它弄出来
                u.ShowWindow(self._hwnd, SW_SHOW)
            self.backdrop = img.convert("RGB").filter(
                ImageFilter.GaussianBlur(BLUR * self.scale))
        except Exception:
            self.backdrop = None
        self._base_cache = None
        # 背景换了，渲染缓存也要作废（不然 _render 还会贴回旧底图）
        self._frame_key = None
        self._frame_base = None
        self._base_key = None
        self._base_bgra = None
        self._screen_bgra = None

    # ---------------- 绘制 ----------------
    def _font(self, size, bold=False):
        path = FONT_DIR + ("\\msyhbd.ttc" if bold else "\\msyh.ttc")
        try:
            return ImageFont.truetype(path, max(10, int(size * self.scale)))
        except Exception:
            return ImageFont.load_default()

    def _grain(self):
        """细颗粒噪声，模拟磨砂玻璃表面。"""
        if self._grain_cache is not None:
            return self._grain_cache
        rng = np.random.default_rng(20241218)
        n = rng.normal(0.0, 1.0, (self.h, self.w)).astype(np.float32)
        # 柔和化：先映射到 0-255 再轻微模糊，避免像电视雪花
        img = Image.fromarray(np.clip(n * 40 + 128, 0, 255).astype(np.uint8), "L")
        img = img.filter(ImageFilter.GaussianBlur(max(0.6, GRAIN_SOFT * self.scale)))
        arr = np.asarray(img, dtype=np.float32) - 128.0
        self._grain_cache = arr / 40.0
        return self._grain_cache

    def _compose_base(self):
        if self._base_cache is not None:
            return self._base_cache
        W, H = self.w, self.h
        mask, dx, dy, rim, ys = self._fields
        back = self.backdrop if self.backdrop is not None else Image.new("RGB", (W, H), (30, 34, 44))
        arr = np.asarray(back, dtype=np.float32)
        xs = np.mgrid[0:H, 0:W][1].astype(np.float32)

        # 单层折射 + 色散
        glass = np.empty_like(arr)
        for i, k_ in enumerate((1 + DISPERSION, 1.0, 1 - DISPERSION)):
            glass[..., i] = self._sample(arr[..., i], xs + dx * k_, ys + dy * k_)

        # 轻微去饱和（比例可调，越小越鲜亮）
        gray = glass.mean(axis=2, keepdims=True)
        glass = glass * (1.0 - DESATURATE) + gray * DESATURATE

        # 顶部柔和高光
        top_bias = np.clip(1.0 - ys / H, 0, 1)[..., None] ** 1.4
        spec = (rim[..., None] ** 2.0) * SPECULAR * 255.0 * (0.5 + 0.5 * top_bias)
        glass = np.clip(glass + spec, 0, 255)

        # 整体提亮 + 轻微染色
        glass = glass * BRIGHTEN
        glass = glass * (1.0 - TINT_WEIGHT) + TINT * TINT_WEIGHT

        # 磨砂：颗粒 + 乳白薄雾
        if GRAIN > 0:
            glass = glass + self._grain()[..., None] * GRAIN
        if MILK > 0:
            glass = glass * (1.0 - MILK) + 255.0 * MILK

        base = Image.fromarray(np.clip(glass, 0, 255).astype(np.uint8), "RGB")

        canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        canvas.paste(base, (0, 0))
        alpha = np.clip(mask * self._alpha_gradient() * self.alpha_mul, 0, 1)
        canvas.putalpha(Image.fromarray((alpha * 255).astype(np.uint8), "L"))

        d = ImageDraw.Draw(canvas)
        # 描边内缩 1px，避免半透明白线压到形状外的像素上（左上角会露白边）
        inset = max(1, int(self.scale))
        d.rounded_rectangle([inset, inset, W - 1 - inset, H - 1 - inset],
                            radius=max(2, H // 2 - inset),
                            outline=(255, 255, 255, OUTLINE), width=inset)
        self._base_cache = canvas
        return canvas

    # ---------------- 布局：固定头部 + 可滚动正文 ----------------
    def _header_height(self):
        # 胶囊左上角是圆弧，头部必须让进曲线以内
        return int(88 * self.scale)

    def _with_shadow(self, img):
        """给文字图层加柔和阴影（阴影在下、文字在上）。"""
        if TEXT_SHADOW <= 0:
            return img
        alpha = img.split()[3].filter(
            ImageFilter.GaussianBlur(max(0.5, TEXT_SHADOW_BLUR * self.scale)))
        alpha = alpha.point(lambda v: int(v * TEXT_SHADOW))
        shadow = Image.new("RGBA", img.size, (0, 0, 0, 0))
        shadow.putalpha(alpha)
        out = Image.new("RGBA", img.size, (0, 0, 0, 0))
        out.alpha_composite(shadow, (int(self.scale), int(TEXT_SHADOW_OFFSET * self.scale)))
        out.alpha_composite(img)
        return out

    def _body_layer(self, entries):
        """把全部译文排成一张长图，按内容缓存（滚动时只做裁剪）。"""
        key = (entries, self.w)
        if self._layer_key == key and self._body is not None:
            return self._body
        text_pad = int(46 * self.scale)
        right = self.w - int((30 + ICON_IDLE + 16) * self.scale)
        max_w = max(80, right - text_pad)
        rows = []
        for src, dst in entries:
            for ln in self._wrap(src, self._font(15), max_w):
                rows.append((ln, self._font(15), (188, 201, 214, 255), int(21 * self.scale)))
            if dst:
                for ln in self._wrap(dst, self._font(23, True), max_w):
                    rows.append((ln, self._font(23, True), (233, 190, 108, 255), int(31 * self.scale)))
        total = max(1, sum(g for *_, g in rows))
        img = Image.new("RGBA", (self.w, total), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        y = 0
        for text, font, color, gap in rows:
            d.text((text_pad, y), text, font=font, fill=color)
            y += gap
        img = self._with_shadow(img)
        self._body, self._layer_key = img, key
        return img

    def _render(self):
        if self._morph is not None:
            return self._render_morph()
        if self.screen_data is not None:
            return self._render_screen_result()
        if self._anim is not None:
            return self._render_anim()

        if self.collapsed:
            return self._render_ball()

        if self.phase == "loading":
            return self._render_loading()

        c = self._content
        key = (c["status"], c["meter"], c["entries"], c.get("cloud"),
               c.get("src_mode"),
               tuple(sorted((c.get("sources") or {}).items())),
               round(self.alpha_mul, 2), self._scroll)
        if self.phase == "ready" and self._frame_key == key and self._frame_base is not None:
            return self._draw_icon(self._frame_base.copy(), 1.0)

        canvas = self._compose_base().copy()
        fade = 1.0
        if self.phase == "expanding":
            p = min(1.0, (time.time() - self._t_expand) / 0.45)
            if p >= 1.0:
                self.phase = "ready"
                self._set_timer(REST_MS)
            else:
                ease = 1 - (1 - p) ** 3
                w2 = max(2, int(self.w * (0.20 + 0.80 * ease)))
                h2 = max(2, int(self.h * (0.52 + 0.48 * ease)))
                small = canvas.resize((w2, h2), Image.LANCZOS)
                canvas = Image.new("RGBA", (self.w, self.h), (0, 0, 0, 0))
                canvas.alpha_composite(small, ((self.w - w2) // 2, (self.h - h2) // 2))
                fade = ease

        w, h = self.w, self.h
        text_pad = int(46 * self.scale)
        header_h = self._header_height()
        body_h = max(10, h - header_h - int(30 * self.scale))

        # ---- 固定头部：状态 + 电平，永远不会被滚走 ----
        head = Image.new("RGBA", (w, header_h), (0, 0, 0, 0))
        hd = ImageDraw.Draw(head)
        hd.text((text_pad, int(32 * self.scale)), c["status"],
                font=self._font(15), fill=(126, 178, 208, 255))
        if c["meter"]:
            hd.text((text_pad, int(56 * self.scale)), c["meter"],
                    font=self._font(13), fill=(112, 136, 154, 255))

        # ---- 右上角：云端接入状态（画在头部图层里，跟文字一样有阴影）----
        cloud = c.get("cloud")
        if cloud is not None:
            badge = "已接入" if cloud else "未接入"
            color = (118, 208, 150, 255) if cloud else (152, 162, 174, 255)
            bf = self._font(12)
            right = w - int((30 + ICON_IDLE + 20) * self.scale)
            tw = hd.textlength(badge, font=bf)
            dot_r = max(1.5, 2.2 * self.scale)
            cy = int(39 * self.scale)
            cx = right - tw - int(10 * self.scale)
            hd.ellipse([cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r],
                       fill=color[:3] + (235,))
            hd.text((right - tw, int(31 * self.scale)), badge, font=bf, fill=color)

        head = self._with_shadow(head)
        canvas.alpha_composite(head, (0, 0))

        # ---- 右上角：音源开关（麦克风 / 系统声音）----
        src_mode = c.get("src_mode")
        self._toggle_rect = None
        self._toggle_rects = []
        sources = c.get("sources")
        if isinstance(sources, dict):
            self._draw_source_pills(canvas, bool(sources.get("mic")),
                                    bool(sources.get("sys")))
        elif src_mode in ("mic", "sys"):
            self._draw_switch(canvas, src_mode)

        # ---- 可滚动正文 ----
        body = self._body_layer(c["entries"])
        self._max_scroll = max(0, body.height - body_h)
        if self._follow:
            self._scroll = self._max_scroll
        self._scroll = max(0, min(self._scroll, self._max_scroll))
        if body.height > body_h:
            visible = body.crop((0, self._scroll, w, self._scroll + body_h))
            canvas.alpha_composite(visible, (0, header_h))
        else:
            # 内容不足一屏时垂直居中，避免下方留一大片空白
            canvas.alpha_composite(body, (0, header_h + (body_h - body.height) // 2))

        if self._scroll < self._max_scroll - 1:
            d2 = ImageDraw.Draw(canvas)
            hint = "▲ 滚轮查看历史"
            tw = d2.textlength(hint, font=self._font(11))
            d2.text((w - int((30 + ICON_IDLE + 16) * self.scale) - tw,
                     h - int(24 * self.scale)),
                    hint, font=self._font(11), fill=(200, 210, 220, 200))

        if fade < 1.0:
            for part in (canvas,):
                part.putalpha(part.getchannel("A").point(lambda v: int(v * fade)))
        if self.phase == "ready":
            self._frame_base = canvas.copy()
            self._frame_key = key
        return self._draw_icon(canvas, fade)

    # ---------------- 动画 ----------------
    @staticmethod
    def _blink_active(t, period=4.6, dur=0.18):
        return (t % period) <= dur

    @staticmethod
    def _blink(t, period=4.2, dur=0.18):
        p = t % period
        if p > dur:
            return 1.0
        return 0.12 + 0.88 * abs(math.cos(p / dur * math.pi))

    def _icon_frame(self, size, squash=1.0, blink=1.0):
        # 量化到 0.5 个 viewBox 单位（约 0.2px），肉眼无差但能大量命中缓存
        ex = round(float(self._eye_off[0]) * 2) / 2.0
        ey = round(float(self._eye_off[1]) * 2) / 2.0
        key = (size, self._eye_a, self._eye_b, round(self._eye_mix, 2),
               round(squash, 2), round(blink, 2), round(self._wink, 2), ex, ey)
        img = self._icon_cache.get(key)
        if img is None:
            img = grok.render(size, self._eye_a, self._eye_b, self._eye_mix,
                              squash=squash, blink=blink, wink=self._wink,
                              gaze_x=ex, gaze_y=ey)
            if len(self._icon_cache) > 120:
                self._icon_cache.clear()
            self._icon_cache[key] = img
        return img

    def _ball_halo(self, size):
        """小球外圈的柔光描边：按表情缓存，否则每帧重算（实测 4ms/帧）。"""
        key = (size, self._eye_a, self._eye_b, round(self._eye_mix, 2))
        halo = getattr(self, "_halo_cache", None)
        if halo is None:
            halo = self._halo_cache = {}
        got = halo.get(key)
        if got is not None:
            return got
        base = grok.render(size, self._eye_a, self._eye_b, self._eye_mix,
                           squash=1.0, blink=1.0, wink=0.0, gaze_x=0, gaze_y=0)
        spread = max(2, int(3 * self.scale))
        pad = spread * 2 + 2
        img = Image.new("RGBA", (size + pad * 2, size + pad * 2), (255, 255, 255, 0))
        alpha = Image.new("L", img.size, 0)
        alpha.paste(base.split()[3], (pad, pad))
        img.putalpha(alpha)
        try:
            img = img.filter(ImageFilter.MaxFilter(spread * 2 + 1))
        except Exception:
            pass
        img = img.filter(ImageFilter.GaussianBlur(max(1.2, 2.0 * self.scale)))
        img.putalpha(img.split()[3].point(lambda v: int(v * 0.55)))
        if len(halo) > 40:
            halo.clear()
        halo[key] = img
        return img

    # ---------------- 表情播放列表（对齐原版角色引擎） ----------------
    # 每个状态是一串表情，保持数秒后切下一个，切换时插值
    PLAYLISTS = {
        # 生命周期
        "sleeping": [13, 22, 4], "waking": [13], "idle": [0, 8],
        "listen": [10, 1, 19], "think": [8, 16, 14, 17, 5],
        "searching": [15, 9, 3, 20, 12, 18], "working": [7, 16, 11, 10],
        # 情绪（原版 Reactions 组）
        "excited": [2, 17, 21, 3, 11], "surprised": [3, 21],
        "suspicious": [14, 5, 23], "angry": [7, 16],
        "drowsy": [4, 22, 13], "happy": [2, 11, 17, 19],
        "curious": [3, 21, 0, 15], "confused": [14, 5, 8],
        "bored": [4, 22, 0], "proud": [15, 8, 2], "shy": [0, 24, 13],
        "sad": [4, 13, 22], "laughing": [2, 11, 17],
        "scared": [3, 21], "playful": [2, 17, 11, 8],
        "celebrate": [2, 8, 17],
    }
    HOLD_MS = {
        "sleeping": (6000, 10000), "waking": (800, 800), "idle": (9000, 16000),
        "listen": (2800, 5000), "think": (2000, 3600), "searching": (1000, 1800),
        "working": (1800, 3200), "excited": (1100, 2000), "surprised": (2500, 4000),
        "suspicious": (2600, 4500), "angry": (2200, 3800), "drowsy": (4000, 8000),
        "happy": (2500, 4500), "curious": (1800, 3200), "confused": (2200, 3800),
        "bored": (3500, 6000), "proud": (3500, 6000), "shy": (3000, 5500),
        "sad": (4000, 7000), "laughing": (1200, 2400), "scared": (900, 1800),
        "playful": (1500, 3000), "celebrate": (1400, 2600),
    }
    BLINK_MS = {
        "sleeping": (3600, 9000), "waking": (800, 800), "idle": (6000, 14000),
        "listen": (3000, 7000), "think": (3500, 7000), "searching": (1600, 4000),
        "working": (2800, 5500), "excited": (2000, 4000), "surprised": (1800, 3500),
        "suspicious": (4500, 8000), "angry": (3500, 7000), "drowsy": (4000, 8000),
        "happy": (2500, 5000), "curious": (2500, 5500), "confused": (2800, 5500),
        "bored": (4000, 8000), "proud": (3500, 7000), "shy": (3000, 6000),
        "sad": (4000, 8000), "laughing": (2500, 5000), "scared": (1200, 3000),
        "playful": (2000, 4500), "celebrate": (2200, 4500),
    }

    # 收起成小球时自己找乐子：隔几秒换一种心情
    BALL_MOODS = ["curious", "happy", "playful", "proud", "excited",
                  "shy", "drowsy", "bored", "searching", "celebrate", "idle"]
    BALL_MOOD_SEC = (5.0, 11.0)
    MORPH_SEC = 0.42        # 两个表情之间的过渡时长
    WINK_CHANCE = 0.30      # 眨眼时改成 wink 的概率
    WINK_SEC = 0.34         # wink 动作时长

    def set_mood(self, mood, force=False):
        """切换状态。收起成小球时，外部调用被忽略（小球自己轮流换心情）。"""
        if mood not in self.PLAYLISTS or mood == self._mood:
            return
        if self.collapsed and not force:
            return
        self._mood = mood
        self._play = list(self.PLAYLISTS[mood])
        self._play_i = 0
        self._goto_eye(self._play[0], time.time())
        lo, hi = self.BLINK_MS[mood]
        self._next_blink = time.time() + random.uniform(lo, hi) / 1000.0
        self._set_timer(ANIM_MS)

    def _goto_eye(self, idx, now):
        """开始向表情 idx 过渡（当前表情为起点）。"""
        if idx == self._eye_b:
            self._mix_start = None
            self._eye_mix = 0.0
            lo, hi = self.HOLD_MS[self._mood]
            self._hold_until = now + random.uniform(lo, hi) / 1000.0
            return
        self._eye_b = idx
        self._mix_start = now

    def _next_eye(self, now):
        self._play_i = (self._play_i + 1) % len(self._play)
        self._goto_eye(self._play[self._play_i], now)

    def _update_eyes(self, now):
        if self._mix_start is not None:
            p = (now - self._mix_start) / self.MORPH_SEC
            if p >= 1.0:
                self._eye_a = self._eye_b
                self._eye_mix = 0.0
                self._mix_start = None
                lo, hi = self.HOLD_MS[self._mood]
                self._hold_until = now + random.uniform(lo, hi) / 1000.0
            else:
                self._eye_mix = p * p * (3 - 2 * p)      # smoothstep
        elif now >= self._hold_until:
            self._next_eye(now)

    def _settled(self):
        return self._mix_start is None

    def _blink_value(self, now):
        if now >= self._next_blink:
            # 30% 概率是 wink（只闭一只眼，动作更慢）
            if random.random() < self.WINK_CHANCE:
                self._wink_until = now + self.WINK_SEC
                self._blink_until = 0.0
            else:
                self._blink_until = now + 0.18
                self._wink_until = 0.0
            lo, hi = self.BLINK_MS[self._mood]
            self._next_blink = now + random.uniform(lo, hi) / 1000.0
        if now < self._wink_until:
            p = 1.0 - (self._wink_until - now) / self.WINK_SEC
            self._wink = math.sin(p * math.pi)          # 合上再睁开
        else:
            self._wink = 0.0
        if now < self._blink_until:
            p = 1.0 - (self._blink_until - now) / 0.18
            return 0.12 + 0.88 * abs(math.cos(p * math.pi))
        return 1.0

    def _tick(self):
        now = time.time()
        dt = min(0.06, max(0.001, now - self._last_tick))
        self._last_tick = now
        # 收起成小球时自己换心情，免得一直是一个表情
        if self.collapsed and self._anim is None and now >= self._ball_mood_at:
            if not self._ball_queue:
                q = [m for m in self.BALL_MOODS if m != self._mood]
                random.shuffle(q)
                self._ball_queue = q
            if self._ball_queue:
                self.set_mood(self._ball_queue.pop(), force=True)
            lo, hi = self.BALL_MOOD_SEC
            self._ball_mood_at = now + random.uniform(lo, hi)
        # 隔一段时间自己弹一下
        if self.collapsed and self._anim is None and now >= self._bounce_at:
            self._bounce_t0 = now
            self._bounce_at = now + random.uniform(9.0, 20.0)
        self._update_eyes(now)
        moving = self._track_cursor(dt)
        blinking = (now < self._blink_until or now < self._wink_until
                    or now >= self._next_blink)
        if self.screen_data is not None:
            busy = self._morph is not None      # 结果页静止不重绘，只等滚轮
        else:
            busy = self.phase != "ready" or not self._settled() or blinking or moving
        # 30 帧节拍：系统定时器实际是 15.6ms 一格，留一点容差才能稳定赶上一帧
        if busy and now + 0.006 >= self._next_frame:
            self._render_and_push()
            # 收起态只是呼吸/眨眼，12 帧足够，省 CPU
            gap = (1.0 / 12.0) if (self.collapsed and self._settled()
                                   and self._anim is None) else FRAME_DT
            self._next_frame = now + gap
        self._set_timer(ANIM_MS if busy else IDLE_TICK_MS)

    EYE_REACH = 22.0        # 眼睛最大偏移（viewBox 单位，渲染时会连续限幅）

    def _track_cursor(self, dt):
        """眼睛朝鼠标方向偏移，返回本帧是否需要重绘。"""
        pt = wintypes.POINT()
        if not u.GetCursorPos(ctypes.byref(pt)):
            return False
        size = int(ICON_IDLE * self.scale)
        icon_cx = self.x + self.w - int(30 * self.scale) - size // 2
        icon_cy = self.y + self.h // 2
        dx = pt.x - icon_cx
        dy = pt.y - icon_cy
        dist = math.hypot(dx, dy)
        if dist < 1e-3:
            gx = gy = 0.0
        else:
            gx = dx / dist * self.EYE_REACH
            gy = dy / dist * self.EYE_REACH
        k = min(1.0, dt * 9.0)                 # 平滑跟随
        moved = abs(gx - self._eye_off[0]) > 0.05 or abs(gy - self._eye_off[1]) > 0.05
        self._eye_off[0] += (gx - self._eye_off[0]) * k
        self._eye_off[1] += (gy - self._eye_off[1]) * k
        # 整个图标也朝光标方向轻微偏移，让动作更明显
        if dist > 1e-3:
            self._icon_shift[0] += (dx / dist * self.ICON_SHIFT - self._icon_shift[0]) * k
            self._icon_shift[1] += (dy / dist * self.ICON_SHIFT - self._icon_shift[1]) * k
        return moved

    ICON_SHIFT = 11.0       # 图标整体偏移（物理像素）

    def _render_loading(self):
        """加载中：画面中央一只弹跳的 Grok，下面一行提示。"""
        canvas = Image.new("RGBA", (self.w, self.h), (0, 0, 0, 0))
        t = time.time() - self._t_load
        bob = math.sin(t * 3.6) * 4 * self.scale
        squash = 1.0 + 0.07 * math.sin(t * 3.6 + 1.1)
        size = int(ICON_LOADING * self.scale)
        frame = self._icon_frame(size, squash=squash,
                                  blink=self._blink_value(time.time()))
        cx = self.w // 2 - size // 2
        cy = self.h // 2 - size // 2 + int(bob)
        canvas.alpha_composite(frame, (cx, cy))

        d = ImageDraw.Draw(canvas)
        dots = "." * (1 + int(t * 2.2) % 3)
        label = "正在加载模型" + dots
        font = self._font(15)
        tw = d.textlength(label, font=font)
        d.text(((self.w - tw) / 2, cy + size + int(14 * self.scale)),
               label, font=font, fill=(158, 170, 186, 255))
        if self._notice:
            d.text(((self.w - tw) / 2, cy + size + int(40 * self.scale)),
                   self._notice, font=self._font(13), fill=(220, 120, 120, 255))
        return canvas

    def _draw_icon(self, canvas, alpha=1.0):
        """右侧空白处的 Grok（静止 + 偶尔眨眼）。"""
        frame, x, y = self._icon_sprite()
        if alpha < 1.0:
            frame = frame.copy()
            frame.putalpha(frame.getchannel("A").point(lambda v: int(v * alpha)))
        canvas.alpha_composite(frame, (x, y))
        return canvas

    def _icon_sprite(self):
        """返回 (图标图, x, y)，绘制与快速合成共用。"""
        size = int(ICON_IDLE * self.scale)
        frame = self._icon_frame(size, blink=self._blink_value(time.time()))
        x = self.w - int(30 * self.scale) - size + int(self._icon_shift[0])
        y = (self.h - size) // 2 + int(self._icon_shift[1])
        return frame, x, y

    # ---------------- 屏幕翻译结果页：玻璃 + 果冻拉伸 ----------------
    def post(self, cb):
        """把回调交给窗口线程（消息循环）去执行。"""
        self._callbacks.append(cb)
        if self._hwnd:
            u.PostMessageW(self._hwnd, WM_APP + 3, 0, 0)

    def _notify_screen_active(self, active):
        cb = getattr(self, "on_screen_active", None)
        if cb:
            try:
                cb(bool(active))
            except Exception:
                log.exception("屏幕翻译状态回调失败")

    def start_screen_loading(self, req_id, meta=""):
        """热键按下后：现有字幕条原地「果冻拉伸」成玻璃 loading 页。

        动画矩形从当前窗口 (x0,y0,w0,h0) 弹簧插值到结果页 (x1,y1,w1,h1)：
        窗口原地长大/滑到中央，不再先搬出一个屏幕中间的新窗口。
        """
        if self.screen_data is not None:
            return
        old = self._render()
        w0, h0, x0, y0 = self.w, self.h, self.x, self.y
        self._speech_geom = (w0, h0, x0, y0)

        sw, sh = u.GetSystemMetrics(0), u.GetSystemMetrics(1)
        w1 = min(sw - 120, int(sw * 0.72))
        h1 = min(sh - 160, int(sh * 0.72))
        x1, y1 = (sw - w1) // 2, (sh - h1) // 2

        self.screen_data = {"text": "", "meta": meta, "loading": True,
                            "req": req_id}
        self._notify_screen_active(True)
        self._screen_layer = None
        self._screen_layer_key = None
        self._screen_bgra = None
        self._screen_close_rect = None
        self._toggle_rects = []
        self._toggle_rect = None
        self._scroll = 0
        self._follow = False

        # ---- 1) 合成 loading 玻璃页（窗口此刻还藏着；只借用 w1 的数值排版）----
        self.w, self.h, self.x, self.y = w1, h1, x1, y1
        self._fields = self._build_fields()
        self._grain_cache = None
        self._capture_backdrop()
        target = self._render_screen_result()
        base = self._base_cache

        # ---- 2) 动画矩形：中心单调走到终态，宽高按弹簧放大（过冲回弹）----
        c0x, c0y = x0 + w0 / 2.0, y0 + h0 / 2.0
        c1x, c1y = x1 + w1 / 2.0, y1 + h1 / 2.0

        def _e(pp):
            return 1 - math.exp(-3.0 * pp) * (
                math.cos(8.0 * pp) + (3.0 / 8.0) * math.sin(8.0 * pp))

        xs, ys, xes, yes = [], [], [], []
        for i in range(0, 101):
            ee = _e(i / 100.0)
            ep = min(ee, 1.0)
            ww = w0 + (w1 - w0) * ee
            hh = h0 + (h1 - h0) * ee
            ccx = c0x + (c1x - c0x) * ep
            ccy = c0y + (c1y - c0y) * ep
            xs.append(int(ccx - ww / 2))
            ys.append(int(ccy - hh / 2))
            xes.append(int(ccx + ww / 2) + 1)
            yes.append(int(ccy + hh / 2) + 1)
        ux = max(0, min(xs))
        uy = max(0, min(ys))
        ux2 = min(sw, max(xes))
        uy2 = min(sh, max(yes))
        uw = max(w0, ux2 - ux)
        uh = max(h0, uy2 - uy)

        try:
            pm_old = self._premultiply(old)
            pm_target = self._premultiply(target)
        except Exception:
            pm_old = pm_target = None

        self._apply_geometry(uw, uh, ux, uy)   # 窗口改成动画包围盒（透明处看不见）
        self._morph = {"t0": time.time(), "dur": 1.45,
                       "old": None, "old_img": old,
                       "old_xy": (x0 - ux, y0 - uy),
                       "target": target, "w0": w0, "h0": h0,
                       "w1": w1, "h1": h1, "x1": x1, "y1": y1,
                       "c0x": c0x, "c0y": c0y, "c1x": c1x, "c1y": c1y,
                       "ux": ux, "uy": uy, "uw": uw, "uh": uh,
                       "pm_target": pm_target, "pm_old": pm_old,
                       "pad": np.zeros((uh, uw, 4), dtype=np.uint8),
                       "base": base, "prepared": True,
                       "placeholder": False}
        self.phase = "anim"
        self._set_timer(ANIM_MS)
        self._render_and_push()
        u.ShowWindow(self._hwnd, SW_SHOW)
        log.info("屏幕翻译 loading 页已弹出（%.2fs）",
                 time.time() - getattr(self, "_screen_req_t0", time.time()))

    def finish_screen_loading(self, text, meta, req_id=None):
        """VLM 返回后：把 loading 页的正文换成结果。"""
        sd = self.screen_data
        if sd is None or sd.get("req") != req_id:
            return False
        sd["text"] = text or ""
        sd["meta"] = meta or ""
        sd["loading"] = False
        self._screen_layer = None
        self._screen_layer_key = None
        self._screen_bgra = None
        self._scroll = 0
        self._follow = False
        self._frame_key = None
        self._render_and_push()
        return True

    def abort_screen_loading(self, req_id=None):
        """loading 中出错或被取消：回到语音字幕条。"""
        sd = self.screen_data
        if sd is None or sd.get("req") != req_id:
            return
        self.end_screen_result()

    def end_screen_result(self):
        """关掉结果页，变回原来的语音字幕条。"""
        if self.screen_data is None:
            return
        self.screen_data = None
        self._notify_screen_active(False)
        self._morph = None
        self._screen_layer = None
        self._screen_layer_key = None
        self._screen_bgra = None
        self._screen_close_rect = None
        g = self._speech_geom
        if g:
            w0, h0, x0, y0 = g
            self._apply_geometry(w0, h0, x0, y0)
            self._fields = self._build_fields()
            self._grain_cache = None
            self._capture_backdrop()
        self.phase = "ready"
        self._frame_key = None
        self._scroll = 0
        self._follow = True
        self._set_timer(REST_MS)
        self._render_and_push()

    def _render_morph(self):
        """拉伸变形：大小走欠阻尼弹簧（过冲 → 回弹）→ 果冻感。"""
        st = self._morph
        p = max(0.0, min(1.0, (time.time() - st["t0"]) / st["dur"]))
        if st.get("pm_target") is not None:
            return self._render_morph_fast(st, p)
        w, h = self.w, self.h
        canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))

        # 旧画面：原位淡出
        a_old = 1.0 - _smooth(p / 0.35)
        if st.get("old") is not None and a_old > 0.01:
            o = st["old"]
            if a_old < 0.999:
                o = o.copy()
                o.putalpha(o.getchannel("A").point(lambda v: int(v * a_old)))
            canvas.alpha_composite(o, st["old_xy"])

        # 新画面：宽高按椭圆弹簧从旧尺寸长到新尺寸，会过冲一点再回弹
        a, b = 3.0, 8.0          # 欠阻尼 → 过冲约 30% 的增量，果冻感明显
        e = 1 - math.exp(-a * p) * (math.cos(b * p) + (a / b) * math.sin(b * p))
        wc = max(2, int(st["w0"] + (st["w1"] - st["w0"]) * e))
        hc = max(2, int(st["h0"] + (st["h1"] - st["h0"]) * e))
        img = st["target"].resize((wc, hc), Image.BILINEAR)
        a_new = 1.0 if st.get("placeholder") else _smooth(p / 0.30)
        if a_new < 0.999:
            img.putalpha(img.getchannel("A").point(lambda v: int(v * a_new)))
        canvas.alpha_composite(img, ((w - wc) // 2, (h - hc) // 2))

        if p >= 1.0:
            return self._finish_morph(st)
        return canvas

    def _finish_morph(self, st):
        self._morph = None
        self._apply_geometry(st["w1"], st["h1"], st["x1"], st["y1"])
        # 复用 loading 页那份已算好的玻璃底，不用再花 0.4 秒重算
        if st.get("base") is not None:
            self._base_cache = st["base"]
        self.phase = "ready"
        self._frame_key = None
        return self._render_screen_result()

    def _render_morph_fast(self, st, p):
        """果冻动画快路径：预乘 BGRA + cv2，一帧 ~20ms → 30fps。"""
        import cv2

        a, b = 3.0, 8.0
        e = 1 - math.exp(-a * p) * (math.cos(b * p) + (a / b) * math.sin(b * p))
        wc = max(2, int(st["w0"] + (st["w1"] - st["w0"]) * e))
        hc = max(2, int(st["h0"] + (st["h1"] - st["h0"]) * e))
        ep = min(e, 1.0)      # 中心单调走到终态（过冲时以中心为锚点膨胀）
        ccx = st["c0x"] + (st["c1x"] - st["c0x"]) * ep
        ccy = st["c0y"] + (st["c1y"] - st["c0y"]) * ep

        out = st["pad"].copy()
        H, W = out.shape[:2]

        # 旧画面淡出（只在 p < 0.35 的那几帧还需要）
        a_old = 1.0 - _smooth(p / 0.35)
        old_pm = st.get("pm_old")
        if old_pm is not None and a_old > 0.01:
            o = old_pm if a_old >= 0.999 else cv2.convertScaleAbs(old_pm, alpha=a_old)
            ox, oy = st["old_xy"]
            oh, ow = o.shape[:2]
            x0, y0 = max(0, ox), max(0, oy)
            x1, y1 = min(W, ox + ow), min(H, oy + oh)
            if x1 > x0 and y1 > y0:
                out[y0:y1, x0:x1] = o[y0 - oy:y1 - oy, x0 - ox:x1 - ox]

        scaled = cv2.resize(st["pm_target"], (wc, hc),
                            interpolation=cv2.INTER_LINEAR)
        a_new = _smooth(p / 0.30)
        if a_new < 0.999:
            scaled = cv2.convertScaleAbs(scaled, alpha=a_new)

        x = int(ccx - wc / 2.0) - st["ux"]
        y = int(ccy - hc / 2.0) - st["uy"]
        # 过冲时可能超出窗口 → 裁掉超出窗口的部分
        sx0, sy0 = max(0, -x), max(0, -y)
        sx1, sy1 = min(wc, W - x), min(hc, H - y)
        if sx1 > sx0 and sy1 > sy0:
            sub = np.ascontiguousarray(scaled[sy0:sy1, sx0:sx1])
            dy0, dx0 = y + sy0, x + sx0
            dh, dw = sy1 - sy0, sx1 - sx0
            if old_pm is not None and a_old > 0.01:
                # 还在交叉淡入：target 以 alpha-over 叠到旧画面上
                dstc = np.ascontiguousarray(out[dy0:dy0 + dh, dx0:dx0 + dw])
                if dstc.shape == sub.shape:
                    inv = cv2.bitwise_not(sub[..., 3])
                    inv4 = cv2.merge([inv, inv, inv, inv])
                    o2 = cv2.multiply(dstc, inv4, scale=1.0 / 255.0)
                    out[dy0:dy0 + dh, dx0:dx0 + dw] = cv2.add(sub, o2)
                else:
                    out[dy0:dy0 + dh, dx0:dx0 + dw] = sub
            else:
                out[dy0:dy0 + dh, dx0:dx0 + dw] = sub

        if p >= 1.0:
            return self._finish_morph(st)
        return out

    def _screen_body_layer(self):
        """把模型返回的「原文 → 译文」排成长图（可滚动）。"""
        sd = self.screen_data
        key = (sd["text"], self.w)
        if self._screen_layer_key == key and self._screen_layer is not None:
            return self._screen_layer
        text_pad = int(46 * self.scale)
        right = self.w - int(60 * self.scale)
        max_w = max(120, right - text_pad)
        f_src = self._font(15)
        f_dst = self._font(23, True)
        rows = []
        for raw in sd["text"].splitlines():
            s = raw.strip()
            if not s:
                continue
            if "→" in s:
                src, dst = (x.strip() for x in s.split("→", 1))
            elif "->" in s:
                src, dst = (x.strip() for x in s.split("->", 1))
            else:
                src, dst = "", s
            if src:
                for ln in self._wrap(src, f_src, max_w):
                    rows.append((ln, f_src, (188, 201, 214, 255),
                                 int(21 * self.scale)))
            if dst:
                for ln in self._wrap(dst, f_dst, max_w):
                    rows.append((ln, f_dst, (233, 190, 108, 255),
                                 int(31 * self.scale)))
            rows.append(("", f_src, (0, 0, 0, 0), int(9 * self.scale)))
        total = max(1, sum(g for *_, g in rows))
        img = Image.new("RGBA", (self.w, total), (0, 0, 0, 0))
        d = ImageDraw.Draw(img)
        y = 0
        for text, font, color, gap in rows:
            if text:
                d.text((text_pad, y), text, font=font, fill=color)
            y += gap
        img = self._with_shadow(img)
        self._screen_layer, self._screen_layer_key = img, key
        return img

    def _render_screen_result(self):
        w, h = self.w, self.h
        # 和语音字幕条完全同一套玻璃：相同的透明度渐变、染色、高光、磨砂
        canvas = self._compose_base().copy()
        text_pad = int(46 * self.scale)
        header_h = int(108 * self.scale)

        head = Image.new("RGBA", (w, header_h), (0, 0, 0, 0))
        hd = ImageDraw.Draw(head)
        hd.text((text_pad, int(28 * self.scale)), "屏幕翻译 · 视觉大模型",
                font=self._font(16), fill=(126, 178, 208, 255))
        if self.screen_data.get("meta"):
            hd.text((text_pad, int(56 * self.scale)),
                    self.screen_data["meta"], font=self._font(12),
                    fill=(112, 136, 154, 255))

        # 右上角「返回」按钮（点了退出结果页）
        cf = self._font(12)
        label = "✕ 返回"
        tw = hd.textlength(label, font=cf)
        bh = int(28 * self.scale)
        bw = int(tw + 24 * self.scale)
        bx1 = w - int(34 * self.scale)
        bx0 = bx1 - bw
        by0 = int(26 * self.scale)
        hd.rounded_rectangle([bx0, by0, bx1, by0 + bh], radius=bh // 2,
                             fill=(255, 255, 255, 20),
                             outline=(255, 255, 255, 70), width=1)
        hd.text((bx0 + int(12 * self.scale), by0 + int(6 * self.scale)),
                label, font=cf, fill=(228, 236, 246, 235))
        self._screen_close_rect = (bx0, by0, bx1, by0 + bh)

        head = self._with_shadow(head)
        canvas.alpha_composite(head, (0, 0))

        if self.screen_data.get("loading"):
            # 先把窗口弹出来，正文（结果）稍后替换
            self._max_scroll = 0
            self._scroll = 0
            ly = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            dl = ImageDraw.Draw(ly)
            f1 = self._font(28, True)
            msg = "正在识别并翻译…"
            tw = dl.textlength(msg, font=f1)
            dl.text(((w - tw) / 2, h / 2 - int(46 * self.scale)), msg,
                    font=f1, fill=(233, 190, 108, 240))
            f2 = self._font(13)
            hint = "按 Ctrl+Alt+T 或点右上角「✕ 返回」可以取消"
            hw = dl.textlength(hint, font=f2)
            dl.text(((w - hw) / 2, h / 2 + int(14 * self.scale)), hint,
                    font=f2, fill=(168, 190, 210, 210))
            canvas.alpha_composite(self._with_shadow(ly))
            return canvas

        body = self._screen_body_layer()
        body_h = max(10, h - header_h - int(30 * self.scale))
        self._max_scroll = max(0, body.height - body_h)
        self._scroll = max(0, min(self._scroll, self._max_scroll))
        if body.height > body_h:
            vis = body.crop((0, self._scroll, w, self._scroll + body_h))
            canvas.alpha_composite(vis, (0, header_h))
        else:
            canvas.alpha_composite(body, (0, header_h))

        if self._scroll < self._max_scroll - 1:
            d2 = ImageDraw.Draw(canvas)
            hint = "▲ 滚轮查看全部"
            tw2 = d2.textlength(hint, font=self._font(11))
            d2.text((w - int(34 * self.scale) - tw2, h - int(24 * self.scale)),
                    hint, font=self._font(11), fill=(200, 210, 220, 200))
        return canvas

    def _scroll_by(self, notches):
        """滚轮滚动正文；滚到底部时恢复自动跟随。"""
        step = int(34 * self.scale)
        self._scroll = max(0, min(self._max_scroll, self._scroll + int(notches * step)))
        self._follow = self._scroll >= self._max_scroll - 1
        self._frame_key = None          # 强制重绘
        self._screen_bgra = None
        if self._hwnd:
            u.PostMessageW(self._hwnd, WM_APP + 1, 0, 0)

    def set_phase(self, phase, notice=""):
        self.phase = phase
        if notice:
            self._notice = notice
        if phase == "expanding":
            self._t_expand = time.time()
            self._set_timer(ANIM_MS)
        elif phase == "ready":
            self._set_timer(REST_MS)
        if self._hwnd:
            u.PostMessageW(self._hwnd, WM_APP + 1, 0, 0)

    def _set_timer(self, ms):
        if self._hwnd and ms != self._timer_ms:
            self._timer_ms = ms
            u.SetTimer(self._hwnd, 1, ms, None)

    def _wrap(self, text, font, max_w):
        """按像素宽度折行；中文逐字断，英文按单词断。"""
        if not text:
            return [""]
        has_cjk = any("\u4e00" <= ch <= "\u9fff" for ch in text)
        if not has_cjk and " " in text:
            lines, cur = [], ""
            for word in text.split(" "):
                cand = (cur + " " + word).strip()
                if not cur or font.getlength(cand) <= max_w:
                    cur = cand
                else:
                    lines.append(cur)
                    cur = word
            if cur:
                lines.append(cur)
            return lines
        lines, cur = [], ""
        for ch in text:
            if not cur or font.getlength(cur + ch) <= max_w:
                cur += ch
            else:
                lines.append(cur)
                cur = ch
        if cur:
            lines.append(cur)
        return lines

    def _render_and_push(self):
        if self._fast_push():
            return
        # 屏幕翻译页的静态缓存：拖动窗口只改位置，图像没变 → 直接推缓存（~几毫秒）
        if (self.screen_data is not None and self._screen_bgra is not None
                and self._morph is None and self._anim is None):
            self._push_array(self._screen_bgra)
            return
        img = self._render()
        self._base_key = None
        if isinstance(img, np.ndarray):      # 果冻动画快路径：已是预乘 BGRA
            self._push_array(img)
            return
        arr = self._premultiply(img)
        if (self.screen_data is not None and self._morph is None
                and self._anim is None):
            self._screen_bgra = arr
        self._push_array(arr)

    # ---------------- 快速合成（动画帧只更新图标区域） ----------------
    @staticmethod
    def _premultiply(img):
        """RGBA → 预乘 BGRA（UpdateLayeredWindow 要求）。"""
        arr = np.asarray(img, dtype=np.uint16)
        a = arr[..., 3]
        out = np.empty((arr.shape[0], arr.shape[1], 4), dtype=np.uint8)
        for i, ch in enumerate((2, 1, 0)):          # BGRA
            out[..., i] = (arr[..., ch] * a // 255).astype(np.uint8)
        out[..., 3] = a.astype(np.uint8)
        return out

    def _fast_push(self):
        """就绪态：底图预乘结果缓存，每帧只重算图标那块。"""
        if self.collapsed or self.phase != "ready" or self._frame_base is None:
            return False
        # 内容（状态/电平/译文）变了就必须走完整重绘，否则画面会停在旧的一帧
        c = self._content
        key = (c["status"], c["meter"], c["entries"], round(self.alpha_mul, 2))
        if key != self._frame_key:
            return False
        if self._base_key != self._frame_key or self._base_bgra is None:
            self._base_bgra = self._premultiply(self._frame_base)
            self._base_key = self._frame_key
        buf = self._buf
        if buf is None or buf.shape != self._base_bgra.shape:
            buf = np.empty_like(self._base_bgra)
            self._buf = buf
        np.copyto(buf, self._base_bgra)

        sprite, x, y = self._icon_sprite()
        ic = self._premultiply(sprite)
        h, w = ic.shape[:2]
        roi = buf[y:y + h, x:x + w]
        if roi.shape[:2] == (h, w):
            inv = (255 - ic[..., 3:4]).astype(np.uint16)
            roi[:] = (ic.astype(np.uint16) + roi.astype(np.uint16) * inv // 255).astype(np.uint8)
        self._push_array(buf)
        return True

    def _push_array(self, bgra):
        ctypes.memmove(self._bits, bgra.ctypes.data, self.w * self.h * 4)

        size = wintypes.SIZE(self.w, self.h)
        src = wintypes.POINT(0, 0)
        dst = wintypes.POINT(self.x, self.y)

        class BF(ctypes.Structure):
            _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
                        ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]

        u.UpdateLayeredWindow(self._hwnd, self._hdc_screen, ctypes.byref(dst),
                              ctypes.byref(size), self._mem_dc, ctypes.byref(src),
                              0, ctypes.byref(BF(0, 0, 255, 1)), ULW_ALPHA)
        self._keep_top()

    # ---------------- 对外 ----------------
    def set_content(self, status=None, meter=None, entries=None, cloud=None,
                    src_mode=None, sources=None):
        with self._lock:
            if status is not None:
                self._content["status"] = status
            if meter is not None:
                self._content["meter"] = meter
            if entries is not None:
                self._content["entries"] = tuple(entries)
            if cloud is not None:
                self._content["cloud"] = cloud
            if src_mode is not None:
                self._content["src_mode"] = src_mode
            if sources is not None:
                self._content["sources"] = sources
        if self._hwnd and self.screen_data is None:
            u.PostMessageW(self._hwnd, WM_APP + 1, 0, 0)

    def close(self):
        if self._hwnd:
            u.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)

    # ---------------- 音源开关 ----------------
    def _draw_source_pills(self, canvas, mic_on, sys_on):
        """右上角：麦克风 / 系统声音 两个独立开关，可以同时开。"""
        s = self.scale
        cy = int(70 * s)
        right = canvas.width - int((30 + ICON_IDLE + 20) * s)
        layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        f = self._font(11, True)

        items = [("mic", "麦克风", mic_on), ("sys", "系统", sys_on)]
        x1 = right
        self._toggle_rects = []
        for name, label, on in reversed(items):
            tw = d.textlength(label, font=f)
            pw = int(tw + 34 * s)
            ph = int(24 * s)
            x0 = x1 - pw
            y0 = cy - ph // 2
            y1 = cy + ph // 2
            color = (118, 208, 150) if on else (150, 162, 176)
            d.rounded_rectangle([x0, y0, x1, y1], radius=ph // 2,
                                fill=color + (72 if on else 30,),
                                outline=color + (180 if on else 90,),
                                width=max(1, int(s)))
            # 左侧指示点
            dot = int(3.5 * s)
            dx = x0 + int(11 * s)
            d.ellipse([dx - dot, cy - dot, dx + dot, cy + dot],
                      fill=(250, 252, 255, 235) if on else (150, 162, 176, 120))
            d.text((dx + int(8 * s), cy - int(8 * s)), label, font=f,
                   fill=(236, 244, 250, 240) if on else (176, 188, 200, 200))
            self._toggle_rects.append(
                (name, (x0 - int(3 * s), y0 - int(7 * s), x1 + int(3 * s), y1 + int(7 * s))))
            x1 = x0 - int(8 * s)

        layer = self._with_shadow(layer)
        canvas.alpha_composite(layer)

    def _draw_switch(self, canvas, mode):
        """右上角：麦克风 / 系统声音 二选一开关。"""
        on = (mode == "sys")
        label = "系统声音" if on else "麦克风"
        color = (118, 208, 150) if on else (152, 164, 178)

        track_w = int(44 * self.scale)
        track_h = int(23 * self.scale)
        right = canvas.width - int((30 + ICON_IDLE + 20) * self.scale)
        cy = int(70 * self.scale)
        x1 = right
        x0 = x1 - track_w
        y0 = cy - track_h // 2
        y1 = cy + track_h // 2

        f = self._font(11.5, True)
        layer = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(layer)
        tw = d.textlength(label, font=f)
        tx = x0 - int(10 * self.scale) - tw
        d.text((tx, cy - int(9 * self.scale)), label, font=f,
               fill=color + (235,))

        # 轨道
        d.rounded_rectangle([x0, y0, x1, y1], radius=track_h // 2,
                            fill=color + (90 if on else 55,),
                            outline=color + (170,), width=max(1, int(self.scale)))
        # 滑块
        knob_r = track_h // 2 - max(1, int(2 * self.scale))
        kx = (x1 - knob_r - int(3 * self.scale)) if on else (x0 + knob_r + int(3 * self.scale))
        d.ellipse([kx - knob_r, cy - knob_r, kx + knob_r, cy + knob_r],
                  fill=(250, 252, 255, 240))
        layer = self._with_shadow(layer)
        canvas.alpha_composite(layer)

        # 点击区域：文字 + 开关整体
        self._toggle_rect = (int(tx) - int(6 * self.scale), y0 - int(8 * self.scale),
                             x1 + int(6 * self.scale), y1 + int(8 * self.scale))

    # ---------------- 托盘图标 ----------------
    def _app_icon(self):
        """用 Grok 头像做程序图标（任务栏 + 托盘共用），失败退回系统默认。"""
        if getattr(self, "_hicon", None):
            return self._hicon
        try:
            import tempfile

            p = Path(tempfile.gettempdir()) / "live_translate_tray.ico"
            if not p.exists():
                grok.render(64).save(p, sizes=[(16, 16), (32, 32), (48, 48), (64, 64)])
            h = u.LoadImageW(None, str(p), 1, 32, 32, 0x0010)   # IMAGE_ICON | LR_LOADFROMFILE
            if h:
                self._hicon = h
                return h
        except Exception:
            pass
        self._hicon = u.LoadIconW(None, ctypes.cast(ctypes.c_void_p(32512), ctypes.c_wchar_p))
        return self._hicon

    def _tray_add(self):
        try:
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = self._hwnd
            nid.uID = 1
            nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
            nid.uCallbackMessage = TRAY_MSG
            nid.hIcon = self._app_icon()
            nid.szTip = "实时翻译字幕（右键退出）"
            SHELL.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))
            self._nid = nid
        except Exception:
            self._nid = None

    def _tray_remove(self):
        try:
            if getattr(self, "_nid", None) is not None:
                SHELL.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(self._nid))
                self._nid = None
        except Exception:
            pass

    def _tray_menu(self):
        hmenu = u.CreatePopupMenu()
        label = "显示字幕条" if getattr(self, "_hidden", False) else "隐藏字幕条"
        u.AppendMenuW(hmenu, MF_STRING, 1, label)
        if getattr(self, "on_screen_translate", None):
            u.AppendMenuW(hmenu, MF_STRING, 3,
                          getattr(self, "screen_menu_label", "屏幕翻译"))
        u.AppendMenuW(hmenu, MF_STRING, 2, "退出")
        pt = wintypes.POINT()
        u.GetCursorPos(ctypes.byref(pt))
        u.SetForegroundWindow(self._hwnd)
        cmd = u.TrackPopupMenu(hmenu, TPM_RETURNCMD | TPM_NONOTIFY,
                               pt.x, pt.y, 0, self._hwnd, None)
        u.PostMessageW(self._hwnd, 0, 0, 0)      # WM_NULL，让菜单正常收起
        u.DestroyMenu(hmenu)
        if cmd == 1:
            self._toggle_visible()
        elif cmd == 2:
            u.PostMessageW(self._hwnd, WM_CLOSE, 0, 0)
        elif cmd == 3:
            try:
                self.on_screen_translate()
            except Exception:
                pass

    def _toggle_visible(self):
        self._hidden = not getattr(self, "_hidden", False)
        u.ShowWindow(self._hwnd, SW_HIDE if self._hidden else SW_SHOW)
        if not self._hidden:
            self._keep_top()
            self._render_and_push()

    def run(self):
        msg = wintypes.MSG()
        while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            u.TranslateMessage(ctypes.byref(msg))
            u.DispatchMessageW(ctypes.byref(msg))
