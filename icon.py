"""Grok blob 图标渲染器（对齐原版角色引擎）。

原版是一个统一角色：
- 身形固定（blob），靠 squash / 轻微倾斜做呼吸感
- 眼睛在**同一状态的表情播放列表**里循环，每个表情保持数秒，切换时平滑插值
- 视线（gaze）跟随鼠标，全程弹簧驱动

几何数据来自 grok-icon-study 的 geometry-data.js：
25 种眼睛（每种两个多边形、各 48 点，可任意插值）+ 18 种身形。
"""
import json
import math
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw


def _geo_path():
    """定位 grok_geo.json：打包成 exe 后它在 exe 旁边或 _MEIPASS 里。"""
    cands = []
    if getattr(sys, "frozen", False):
        cands.append(Path(sys.executable).parent / "grok_geo.json")
        base = getattr(sys, "_MEIPASS", None)
        if base:
            cands.append(Path(base) / "grok_geo.json")
    cands.append(Path(__file__).parent / "grok_geo.json")
    for c in cands:
        if c.exists():
            return c
    raise SystemExit("找不到 grok_geo.json（应与程序放在同一目录）")


_GEO = json.loads(_geo_path().read_text(encoding="utf-8"))
VIEW = _GEO["viewBox"]              # [minX, minY, w, h]
EYES = np.asarray(_GEO["eyes"], dtype=np.float32)      # (25, 2, 48, 2)
SHAPES = _GEO["shapes"]
BODY_NAME = "blob"                  # 角色固定身形
FACE = SHAPES[BODY_NAME]["face"]

BODY_COLOR = (12, 14, 18)
EYE_COLOR = (246, 248, 251)
BODY_RADIUS = 114.0
EYE_LIMIT = 113.0                   # 眼睛顶点允许的最大半径


def _parse_path(d, steps=14):
    import re

    seq = [(m if m in "MLCZ" else float(m))
           for m in re.findall(r"[MLCZ]|[-+]?[0-9]*\.?[0-9]+(?:[eE][-+]?[0-9]+)?", d)]
    polys, cur, px, py, cmd, i = [], [], 0.0, 0.0, None, 0
    while i < len(seq):
        t = seq[i]
        if isinstance(t, str):
            cmd = t
            i += 1
            if cmd == "Z" and cur:
                polys.append(cur)
                cur = []
            continue
        if cmd == "M":
            if cur:
                polys.append(cur)
            px, py = seq[i], seq[i + 1]
            cur = [(px, py)]
            i += 2
            cmd = "L"
        elif cmd == "L":
            px, py = seq[i], seq[i + 1]
            cur.append((px, py))
            i += 2
        elif cmd == "C":
            x1, y1, x2, y2, x, y = seq[i:i + 6]
            for s in range(1, steps + 1):
                u = s / steps
                m = 1 - u
                cur.append((m**3 * px + 3 * m * m * u * x1 + 3 * m * u * u * x2 + u**3 * x,
                            m**3 * py + 3 * m * m * u * y1 + 3 * m * u * u * y2 + u**3 * y))
            px, py = x, y
            i += 6
        else:
            i += 1
    if cur:
        polys.append(cur)
    return polys


_BODY_VB = np.asarray(_parse_path(SHAPES[BODY_NAME]["path"])[0], dtype=np.float32)


def _to_px(pts, size):
    vx, vy, vw, vh = VIEW
    k = size / max(vw, vh)
    ox = (size - vw * k) / 2.0
    oy = (size - vh * k) / 2.0
    return (pts - np.array([vx, vy], dtype=np.float32)) * k + np.array([ox, oy], dtype=np.float32)


def render(size, eye_a=0, eye_b=None, mix=0.0, *, blink=1.0, wink=0.0,
           squash=1.0, gaze_x=0.0, gaze_y=0.0, ss=3):
    """渲染一帧。

    eye_a / eye_b : 两个表情编号，mix=0 表示完全是 eye_a
    blink         : 眼睛纵向缩放（1=睁开）
    squash        : 身形纵向比例（<1 压扁）
    gaze_x/gaze_y : 视线偏移（viewBox 单位，会自动限幅不越界）
    """
    if eye_b is None:
        eye_b = eye_a
    mix = float(min(1.0, max(0.0, mix)))
    pts = EYES[eye_a] * (1.0 - mix) + EYES[eye_b] * mix

    side = max(8, int(size * ss))
    img = Image.new("RGBA", (side, side), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # 身形（固定 blob，只做纵向压扁）
    body = _to_px(_BODY_VB, side)
    cy = side / 2.0
    if squash != 1.0:
        body = body.copy()
        body[:, 1] = cy + (body[:, 1] - cy) * squash
    d.polygon([tuple(p) for p in body], fill=BODY_COLOR + (255,))

    # 视线限幅：保证每个眼睛顶点不越出轮廓
    if gaze_x or gaze_y:
        rel = pts.reshape(-1, 2).astype(np.float64) - np.array([BODY_RADIUS, BODY_RADIUS])
        raw = np.array([gaze_x, gaze_y], dtype=np.float64)
        reach = float(np.hypot(*raw))
        if reach > 1e-6:
            u = raw / reach
            proj = rel @ u
            base = (rel * rel).sum(axis=1)
            disc = np.maximum(proj * proj - (base - EYE_LIMIT * EYE_LIMIT), 0.0)
            t_max = max(0.0, float(np.min(-proj + np.sqrt(disc))))
            if reach > t_max:
                s = t_max / reach
                gaze_x *= s
                gaze_y *= s

    # 眼睛
    vx, vy, vw, vh = VIEW
    k = side / max(vw, vh)
    flat = _to_px(pts.reshape(-1, 2), side).reshape(pts.shape)
    fx, fy = FACE["x"], FACE["y"]
    fsx, fsy, feye = FACE["sx"], FACE["sy"], FACE["eye"]
    c0 = side / 2.0
    flat = flat.copy()
    flat[..., 0] = c0 + (flat[..., 0] - c0) * fsx * feye + (fx + gaze_x) * k
    flat[..., 1] = c0 + (flat[..., 1] - c0) * fsy * feye * blink + (fy + gaze_y) * k
    for i, poly in enumerate(flat):
        if i == 1 and wink > 0.0:               # wink：只闭第二只眼
            poly = poly.copy()
            cye = poly[:, 1].mean()
            poly[:, 1] = cye + (poly[:, 1] - cye) * (1.0 - wink)
        d.polygon([tuple(p) for p in poly], fill=EYE_COLOR + (255,))

    return img.resize((size, size), Image.LANCZOS)


if __name__ == "__main__":
    # 抽查几个表情
    sheet = Image.new("RGBA", (6 * 130, 130 if False else 130), (245, 246, 248, 255))
    for i, idx in enumerate([0, 8, 10, 1, 19, 16]):
        sheet.alpha_composite(render(124, idx), (i * 130 + 3, 3))
    sheet.convert("RGB").save("eyes_check.png")   # 在当前目录抽查表情用
    print("已渲染抽查")
