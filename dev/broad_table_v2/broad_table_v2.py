# -*- coding: utf-8 -*-
"""
broad_table_v2.py —— 96 孔板显色图像识别、光照色差消除、打标签与批处理一体化引擎（CLI + Tkinter GUI）

核心特性：
1. 完整继承并固化前期经 7 板 672 孔标定验证的识别与取色算法（透视矫正 + 霍夫圆/1D K-means/最小二乘仿射晶格 + 彩色液面 RANSAC 单应兜底 + Lab L通道 CLAHE + 0.28 孔距中心圆抗反光取色）。
2. 同时输出三套色差标尺：空洞ΔRGB（RGB欧氏距离）、空洞ΔE76（CIE76 Lab距离）、空洞ΔE00（标准 CIEDE2000 色差）。
3. 内置防呆与异常质控拦截：原图体积过小（<2.0 MB 疑似聊天软件重编码冷偏）告警、超本底高明度反光孔（L>79%）拦截、低彩度浑浊暗化孔（ΔRGB≥60 且 S<15%）标记、已登记空孔（empty）跳过。
4. 支持自定义空白基准映射（blank_ref）：既兼容常规「同列 G 行空白」，也原生支持补板 M1（同行空白组）、标曲板 B2（A 行 0 浓度空白）、重构板 B34（分区空白）。
5. 双模式运行：
   - 无参数或 `--gui`：启动桌面可视化 Tkinter 界面（左图采样圆叠加缩放 + 右表 RGB布局/数据表/质控诊断 + 单张/文件夹批处理导出）。
   - 命令行子命令：`single`（单板处理）、`batch`（多板批处理并汇总 CSV/XLSX/JSON）、`init-templates`（导出修正版 P1~P8 与后续 M1/P3/B2/B34 真实标签模板）、`--self-test`（算法与色差公式自检）。
"""
import argparse
import colorsys
import csv
import glob
import io
import json
import math
import os
import re
import sys
import time
from datetime import datetime

import cv2
import numpy as np
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from PIL import Image, ImageDraw, ImageFont

if sys.stdout is not None and hasattr(sys.stdout, "buffer"):
    try:
        sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
        sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")
    except Exception:
        pass

VERSION = "2.0.0"
ROWS = "ABCDEFGH"

TYPE_FILL = {
    "样品": "FFFFFFFF",
    "本底": "FFFFD9A0",
    "本底(无显色剂)": "FFFFD9A0",
    "空白": "FFE0E0E0",
    "试剂空白": "FFE0E0E0",
    "质控": "FFFFF2A0",
    "化学质控": "FFFFF2A0",
    "纯水空白": "FFD8D8F0",
    "参考-水": "FFD8D8F0",
    "留空": "FFF0F0F0",
    "未加样(空孔)": "FFF5E6E6",
    "参考液": "FFE8D8F8",
    "参考-红": "FFE8D8F8",
    "参考-绿": "FFE8D8F8",
    "参考-蓝": "FFE8D8F8",
}

SUP_MAP = {
    "⁰": "0", "¹": "1", "²": "2", "³": "3", "⁴": "4",
    "⁵": "5", "⁶": "6", "⁷": "7", "⁸": "8", "⁹": "9",
    "⁺": "+", "⁻": "-", "₆": "6", "₄": "4", "₂": "2", "₃": "3",
}


def plain_text(s):
    return "".join(SUP_MAP.get(ch, ch) for ch in str(s or ""))


def imread_unicode(path):
    arr = np.fromfile(path, dtype=np.uint8)
    return cv2.imdecode(arr, cv2.IMREAD_COLOR)


def imwrite_unicode(path, img, ext=".png"):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    ok, buf = cv2.imencode(ext, img)
    if not ok:
        raise RuntimeError(f"图像编码失败: {path}")
    buf.tofile(path)


# ==============================================================================
# 一、孔板定位算法（板框分割 -> 透视归一化 -> 霍夫圆+1D聚类仿射拟合 / 彩色液面单应兜底）
# ==============================================================================

def detect_plate_bbox(img, scale=0.25):
    """1/4 降采样 Otsu 亮区分割提取浅色孔板最大外轮廓（退化时 Canny 边缘兜底）。"""
    small = cv2.resize(img, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    gray = cv2.GaussianBlur(gray, (5, 5), 0)
    _, th = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    th = cv2.morphologyEx(th, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    th = cv2.morphologyEx(th, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    cnts, _ = cv2.findContours(th, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        edges = cv2.Canny(gray, 40, 120)
        edges = cv2.dilate(edges, np.ones((7, 7), np.uint8), iterations=2)
        cnts, _ = cv2.findContours(edges, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not cnts:
            raise RuntimeError("未检测到孔板外轮廓")
    c = max(cnts, key=cv2.contourArea)
    c = (c.astype(np.float32) / scale).astype(np.int32)
    x, y, w, h = cv2.boundingRect(c)
    return (x, y, w, h), c


def kmeans_1d(x, k, iters=60):
    """分位数初始化的一维 K-means 聚类，用于从候选圆心坐标恢复 12 列 / 8 行中心轴。"""
    c = np.quantile(x, np.linspace(0.5 / k, 1.0 - 0.5 / k, k))
    lab = np.zeros(len(x), dtype=int)
    for _ in range(iters):
        lab = np.abs(x[:, None] - c[None, :]).argmin(1)
        for i in range(k):
            sel = lab == i
            if sel.any():
                c[i] = x[sel].mean()
    return np.sort(c), lab


def locate_by_hough(img, rows=8, cols=12, verbose=False):
    """主定位路线：板框透视矫正至 1200×800 -> 多阈值霍夫圆 -> 1D 聚类 -> 二维仿射拟合 -> 逆透视回原图。"""
    _, contour = detect_plate_bbox(img)
    peri = cv2.arcLength(contour, True)
    ap = cv2.approxPolyDP(contour, 0.02 * peri, True)
    quad = ap.reshape(4, 2).astype(np.float32) if len(ap) == 4 else cv2.boxPoints(cv2.minAreaRect(contour))
    s = quad.sum(1)
    d = np.diff(quad, axis=1).ravel()
    quad = np.array(
        [quad[np.argmin(s)], quad[np.argmin(d)], quad[np.argmax(s)], quad[np.argmax(d)]],
        dtype=np.float32,
    )
    tw, th = 1200, 800
    m_persp = cv2.getPerspectiveTransform(
        quad, np.array([[0, 0], [tw, 0], [tw, th], [0, th]], dtype=np.float32)
    )
    warp = cv2.warpPerspective(img, m_persp, (tw, th))
    g = cv2.GaussianBlur(cv2.cvtColor(warp, cv2.COLOR_BGR2GRAY), (7, 7), 1.5)

    pts = None
    for p2 in (30, 26, 22, 18):
        cir = cv2.HoughCircles(
            g, cv2.HOUGH_GRADIENT, dp=1.2, minDist=62,
            param1=120, param2=p2, minRadius=26, maxRadius=56
        )
        n = 0 if cir is None else cir.shape[1]
        if verbose:
            print(f"  [Hough] param2={p2} 检出候选圆 {n}")
        if n >= 80:
            pts = cir[0][:, :2].astype(float)
            break
        if pts is None and n >= 55:
            pts = cir[0][:, :2].astype(float)
    if pts is None or len(pts) < 55:
        return None

    cx, _ = kmeans_1d(pts[:, 0], cols)
    cy, _ = kmeans_1d(pts[:, 1], rows)
    jj = np.abs(pts[:, 0][:, None] - cx[None, :]).argmin(1)
    ii = np.abs(pts[:, 1][:, None] - cy[None, :]).argmin(1)
    pick = {}
    for j, i, p in zip(jj, ii, pts):
        d0 = float(np.hypot(p[0] - cx[j], p[1] - cy[i]))
        k = (int(i), int(j))
        if k not in pick or d0 < pick[k][2]:
            pick[k] = (p[0], p[1], d0)

    tol = 0.40 * min(
        np.diff(cx).mean() if cols > 1 else 80.0,
        np.diff(cy).mean() if rows > 1 else 80.0,
    )
    kept = {k: v for k, v in pick.items() if v[2] < tol}
    if len(kept) < 55:
        return None

    ks = np.array([[k[1], k[0]] for k in kept], float)
    ps = np.array([[v[0], v[1]] for v in kept.values()], float)
    mat_a = np.c_[ks, np.ones(len(ks))]
    ax, *_ = np.linalg.lstsq(mat_a, ps[:, 0], rcond=None)
    ay, *_ = np.linalg.lstsq(mat_a, ps[:, 1], rcond=None)
    m_inv = np.linalg.inv(m_persp)

    centers = {}
    detected = set(kept.keys())
    for i in range(rows):
        for j in range(cols):
            pt_w = np.array([[[ax[0] * j + ax[1] * i + ax[2], ay[0] * j + ay[1] * i + ay[2]]]], dtype=np.float32)
            q = cv2.perspectiveTransform(pt_w, m_inv)[0][0]
            centers[(i, j)] = (float(q[0]), float(q[1]))

    sc = img.shape[1] / float(tw)
    dx = abs(ax[0]) * sc
    dy = abs(ay[1]) * sc
    if dy > 0 and abs(dx - dy) / dy > 0.15:
        return None
    return centers, (float(dx), float(dy)), detected, "hough"


def locate_by_blob(img, rows=8, cols=12, verbose=False):
    """兜底定位路线：高饱和彩色液面连通域引导 + 6 轮最小二乘迭代 + RANSAC 单应变换插值。"""
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    v, sat = hsv[:, :, 2], hsv[:, :, 1]
    _, bright = cv2.threshold(v, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    bright = cv2.morphologyEx(bright, cv2.MORPH_CLOSE, np.ones((25, 25), np.uint8))
    cnts, _ = cv2.findContours(bright, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    if not cnts:
        raise RuntimeError("Blob 兜底未找到孔板亮区")
    x, y, w, h = cv2.boundingRect(max(cnts, key=cv2.contourArea))

    mask = ((sat > 90) & (v > 40)).astype(np.uint8) * 255
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((5, 5), np.uint8))
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((9, 9), np.uint8))
    n, _, stats, cents = cv2.connectedComponentsWithStats(mask, 8)
    pts = []
    for idx in range(1, n):
        area = stats[idx, cv2.CC_STAT_AREA]
        if area < (w * h) / 400.0:
            continue
        cx, cy = cents[idx]
        if not (x - 20 <= cx <= x + w + 20 and y - 20 <= cy <= y + h + 20):
            continue
        bw, bh = stats[idx, cv2.CC_STAT_WIDTH], stats[idx, cv2.CC_STAT_HEIGHT]
        if not (0.55 < bw / max(bh, 1) < 1.8):
            continue
        pts.append([cx, cy])
    pts = np.array(pts, dtype=float)
    if len(pts) < 8:
        raise RuntimeError(f"高饱和液面基准点不足（仅 {len(pts)} 个），无法拟合网格")

    ox, oy = pts[:, 0].min(), pts[:, 1].min()
    dx = (pts[:, 0].max() - ox) / max(cols - 1, 1)
    dy = (pts[:, 1].max() - oy) / max(rows - 1, 1)
    P, I, J = pts, np.zeros(len(pts), int), np.zeros(len(pts), int)
    for _ in range(6):
        j = np.round((pts[:, 0] - ox) / dx).astype(int)
        i = np.round((pts[:, 1] - oy) / dy).astype(int)
        keep = (i >= 0) & (i <= rows - 1) & (j >= 0) & (j <= cols - 1)
        P, I, J = pts[keep], i[keep], j[keep]
        sx, *_ = np.linalg.lstsq(np.c_[J, np.ones(len(J))], P[:, 0], rcond=None)
        sy, *_ = np.linalg.lstsq(np.c_[I, np.ones(len(I))], P[:, 1], rcond=None)
        ox, dx, oy, dy = sx[1], sx[0], sy[1], sy[0]

    src = np.stack([J, I], axis=1).astype(np.float32)
    dst = P.astype(np.float32)
    hm = None
    if len(src) >= 6:
        hm, _ = cv2.findHomography(src, dst, cv2.RANSAC, 3.0)
    centers = {}
    for i in range(rows):
        for j in range(cols):
            if hm is not None:
                p = cv2.perspectiveTransform(np.array([[[j, i]]], dtype=np.float32), hm)[0][0]
                centers[(i, j)] = (float(p[0]), float(p[1]))
            else:
                centers[(i, j)] = (float(ox + j * dx), float(oy + i * dy))
    detected = set(zip(I.tolist(), J.tolist()))
    return centers, (float(dx), float(dy)), detected, "blob"


def find_lattice(img, rows=8, cols=12, verbose=False):
    res = locate_by_hough(img, rows, cols, verbose=verbose)
    if res is not None:
        return res
    if verbose:
        print("  [Lattice] 霍夫圆路线未达阈值，切换至彩色液面 RANSAC 单应路线")
    return locate_by_blob(img, rows, cols, verbose=verbose)


# ==============================================================================
# 二、光照色差消除与孔内抗反光取色 + 三标尺色差（ΔRGB / ΔE76 / CIEDE2000）
# ==============================================================================

def normalize_lighting(img, clip=2.0, tile=8):
    """CIELAB 空间 L 明度通道分块 CLAHE 光照均衡化，保持 a*/b* 色度通道不被扭曲。"""
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB)
    l_ch, a_ch, b_ch = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=clip, tileGridSize=(tile, tile))
    return cv2.cvtColor(cv2.merge([clahe.apply(l_ch), a_ch, b_ch]), cv2.COLOR_LAB2BGR)


def sample_well_colors(norm_img, centers, spacing, frac=0.28):
    """在每个孔心周围取半径 rad = int(min(dx, dy) * 0.28) 的中心圆掩模求均值 RGB 与 HSL。"""
    dx, dy = spacing
    rad = max(3, int(min(dx, dy) * frac))
    ys, xs = np.ogrid[-rad:rad + 1, -rad:rad + 1]
    circ = (xs * xs + ys * ys) <= rad * rad
    out = {}
    for (i, j), (cx, cy) in centers.items():
        x0, y0 = int(round(cx)) - rad, int(round(cy)) - rad
        patch = norm_img[max(0, y0):y0 + 2 * rad + 1, max(0, x0):x0 + 2 * rad + 1]
        if patch.shape[0] != 2 * rad + 1 or patch.shape[1] != 2 * rad + 1:
            pad = (
                (0, max(0, 2 * rad + 1 - patch.shape[0])),
                (0, max(0, 2 * rad + 1 - patch.shape[1])),
                (0, 0),
            )
            patch = np.pad(patch, pad, mode="edge")
        b, g, r = [patch[:, :, k][circ].mean() / 255.0 for k in range(3)]
        hh, ll, ss = colorsys.rgb_to_hls(r, g, b)
        out[(i, j)] = dict(
            R=int(round(r * 255)),
            G=int(round(g * 255)),
            B=int(round(b * 255)),
            H=int(round(hh * 360)),
            S=int(round(ss * 100)),
            L=int(round(ll * 100)),
        )
    return out


def rgb_to_lab_d65(rgb):
    """标准 sRGB (0~255) -> D65 CIELAB (L*, a*, b*)。"""
    c = np.array(rgb, dtype=float) / 255.0
    c = np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)
    m = np.array([
        [0.4124, 0.3576, 0.1805],
        [0.2126, 0.7152, 0.0722],
        [0.0193, 0.1192, 0.9505],
    ])
    xyz = m @ c
    white = np.array([0.95047, 1.00000, 1.08883])
    t = xyz / white
    d = 6.0 / 29.0
    f = np.where(t > d ** 3, np.cbrt(t), t / (3.0 * d ** 2) + 4.0 / 29.0)
    return (
        float(116.0 * f[1] - 16.0),
        float(500.0 * (f[0] - f[1])),
        float(200.0 * (f[1] - f[2])),
    )


def delta_e_cie76(lab1, lab2):
    return float(math.sqrt(sum((a - b) ** 2 for a, b in zip(lab1, lab2))))


def delta_e_ciede2000(lab1, lab2, kl=1.0, kc=1.0, kh=1.0):
    """ISO/CIE 11664-6:2014 标准 CIEDE2000 (ΔE00) 精确实现。"""
    L1, a1, b1 = lab1
    L2, a2, b2 = lab2
    C1 = math.hypot(a1, b1)
    C2 = math.hypot(a2, b2)
    C_bar = 0.5 * (C1 + C2)
    C_bar7 = C_bar ** 7
    G = 0.5 * (1.0 - math.sqrt(C_bar7 / (C_bar7 + 25.0 ** 7)))
    a1p = (1.0 + G) * a1
    a2p = (1.0 + G) * a2
    C1p = math.hypot(a1p, b1)
    C2p = math.hypot(a2p, b2)

    def _hp(ap, b):
        if ap == 0.0 and b == 0.0:
            return 0.0
        ang = math.degrees(math.atan2(b, ap))
        return ang + 360.0 if ang < 0.0 else ang

    h1p = _hp(a1p, b1)
    h2p = _hp(a2p, b2)

    dLp = L2 - L1
    dCp = C2p - C1p
    if C1p * C2p == 0.0:
        dhp = 0.0
    else:
        diff = h2p - h1p
        if abs(diff) <= 180.0:
            dhp = diff
        elif diff > 180.0:
            dhp = diff - 360.0
        else:
            dhp = diff + 360.0
    dHp = 2.0 * math.sqrt(C1p * C2p) * math.sin(math.radians(dhp * 0.5))

    Lp_bar = 0.5 * (L1 + L2)
    Cp_bar = 0.5 * (C1p + C2p)
    if C1p * C2p == 0.0:
        hp_bar = h1p + h2p
    else:
        if abs(h1p - h2p) <= 180.0:
            hp_bar = 0.5 * (h1p + h2p)
        elif (h1p + h2p) < 360.0:
            hp_bar = 0.5 * (h1p + h2p + 360.0)
        else:
            hp_bar = 0.5 * (h1p + h2p - 360.0)

    T = (
        1.0
        - 0.17 * math.cos(math.radians(hp_bar - 30.0))
        + 0.24 * math.cos(math.radians(2.0 * hp_bar))
        + 0.32 * math.cos(math.radians(3.0 * hp_bar + 6.0))
        - 0.20 * math.cos(math.radians(4.0 * hp_bar - 63.0))
    )
    d_theta = 30.0 * math.exp(-(((hp_bar - 275.0) / 25.0) ** 2))
    Cp_bar7 = Cp_bar ** 7
    RC = 2.0 * math.sqrt(Cp_bar7 / (Cp_bar7 + 25.0 ** 7))
    SL = 1.0 + (0.015 * ((Lp_bar - 50.0) ** 2)) / math.sqrt(20.0 + ((Lp_bar - 50.0) ** 2))
    SC = 1.0 + 0.045 * Cp_bar
    SH = 1.0 + 0.015 * Cp_bar * T
    RT = -math.sin(math.radians(2.0 * d_theta)) * RC

    vL = dLp / (kl * SL)
    vC = dCp / (kc * SC)
    vH = dHp / (kh * SH)
    return float(math.sqrt(vL * vL + vC * vC + vH * vH + RT * vC * vH))


# ==============================================================================
# 三、内置真实排版配方模板生成器（涵盖已纠偏 P1~P8 + 后续 4 块补做新板 M1/P3/B2/B34）
# ==============================================================================

PLATE_META = {
    "P1": ("邻菲啰啉", "Phen", "Fe2+/总铁", "橙红", "pH 3~6"),
    "P2": ("二甲酚橙", "XO", "Zn2+/Cd2+/Fe3+/Al3+", "黄→红紫", "pH 5~6"),
    "P3": ("二苯碳酰二肼", "DPC", "Cr(VI)", "紫红", "0.05~0.3M H2SO4"),
    "P4": ("丁二酮肟", "DMG", "Ni2+", "红褐", "强碱 pH>=12"),
    "P5": ("铬天青S", "CAS", "Al3+", "蓝紫", "pH 5~6"),
    "P6": ("双环己酮草酰二腙", "BCO", "Cu2+", "蓝", "pH 8.5~9.5"),
    "P7": ("锌试剂", "Zincon", "Zn2+/Cu2+", "蓝", "pH 8.5~9.5 硼酸"),
    "P8": ("新铜试剂", "Neocuproine", "Cu+", "橙黄", "pH 4~6"),
    "M1": ("六体系拼盘验证", "ComboM1", "Zn/Fe/Ni/Cu", "多色拼盘", "中期前必做质控+解封"),
    "B2": ("四主通道联合标曲", "CalibB2", "Fe/Ni/Cu/Zn", "7浓度×3复孔", "0~20 mg/L 同pH标曲"),
    "B34": ("XO过渡区+CAS三元重构", "ComboB34", "Zn/Cd/Al", "酸碱过渡+CPB增敏", "pH5.95~7.66 & 乙酸+CPB"),
}


def generate_builtin_templates():
    """生成全套真实孔位字典（全中文全称版）：{plate_id: {well: {label, metal, ph, conc, typ, add, blank_ref}}}。"""
    tpls = {}
    metals = [("A", "铁", "铁"), ("B", "镉", "镉"), ("C", "镍", "镍"),
              ("D", "铝", "铝"), ("E", "锌", "锌"), ("F", "铬", "铬")]
    phs = ["pH1.58", "pH3.22", "pH5.04", "pH5.12", "pH5.95", "pH7.66", "pH9.39", "pH10.63", "pH12.02"]
    base_phs = ["pH5.95", "pH7.66", "pH12.02"]

    def _add_h_row(d, pid, cn_name, empty_h10_12=False, empty_h2=False):
        for c in range(1, 13):
            w = f"H{c}"
            if c in (7, 8):
                d[w] = dict(label=f"{pid}-{cn_name}|无金属|-|-|留空", metal="无金属", ph="-", conc="-",
                            typ="留空", add="—", blank_ref="")
            elif c == 2 and empty_h2:
                d[w] = dict(label=f"{pid}-{cn_name}|无金属|-|-|未加样(空孔)", metal="无金属", ph="-", conc="-",
                            typ="未加样(空孔)", add="未加样(缓冲用完空孔)", blank_ref="")
            elif c in (10, 11, 12):
                cname = {10: "红", 11: "绿", 12: "蓝"}[c]
                if empty_h10_12:
                    d[w] = dict(label=f"{pid}-{cn_name}|无金属|-|-|未加样(空孔)", metal="无金属", ph="-", conc="-",
                                typ="未加样(空孔)", add="未加参考液(空孔)", blank_ref="")
                else:
                    d[w] = dict(label=f"{pid}-{cn_name}|无金属|-|-|参考-{cname}", metal="无金属", ph="-", conc="-",
                                typ=f"参考-{cname}", add=f"{cname}参考液 200", blank_ref=f"G{c}")
            else:
                d[w] = dict(label=f"{pid}-{cn_name}|无金属|-|-|参考-水", metal="无金属", ph="-", conc="-",
                            typ="参考-水", add="纯水 200", blank_ref=f"G{c}")

    # 1. P1/P2/P4/P5/P6/P7/P8 真实纠偏配方（中文全称 + 真实空孔/体积偏差标注）
    std_recipes = {
        "P1": ("邻菲啰啉", lambda m_cn: f"磷酸缓冲 140 / {m_cn} 20 / 盐酸羟胺 20 / 邻菲啰啉 20", ("亚铁", "pH5.04", "G3")),
        "P2": ("二甲酚橙", lambda m_cn: f"磷酸缓冲 160 / {m_cn} 20 / 二甲酚橙 20", ("二价锌", "pH5.95", "G5")),
        "P4": ("丁二酮肟", lambda m_cn: f"磷酸缓冲 140 / {m_cn} 20 / 高碘酸钠 20 / 丁二酮肟 20", ("二价镍", "pH12.02", "G9")),
        "P5": ("铬天青S", lambda m_cn: f"磷酸缓冲 160 / {m_cn} 20 / 铬天青S 20", ("三价铝", "pH5.95", "G5")),
        "P6": ("双环己酮草酰二腙", lambda m_cn: f"磷酸缓冲 160 / {m_cn} 20 / 双环己酮草酰二腙 20", ("二价铜", "pH9.39", "G7")),
        "P7": ("锌试剂", lambda m_cn: f"磷酸缓冲 160 / {m_cn} 20 / 锌试剂 20", ("二价锌", "pH9.39", "G7")),
        "P8": ("新铜试剂", lambda m_cn: f"磷酸缓冲 140 / {m_cn} 20 / 抗坏血酸 20 / 新铜试剂 20", ("一价铜", "pH5.12", "G4")),
    }
    for pid, (cn_reag, fn_add, (qc_m, qc_ph, qc_bk)) in std_recipes.items():
        d = {}
        for r_let, m_en, m_cn in metals:
            for idx, ph in enumerate(phs, start=1):
                w = f"{r_let}{idx}"
                conc = "10mg/L" if idx <= 5 else "1mg/L"
                if pid == "P7" and idx == 2:
                    d[w] = dict(label=f"{pid}-{cn_reag}|{m_cn}|{ph}|{conc}|未加样(空孔)", metal=m_cn, ph=ph,
                                conc=conc, typ="未加样(空孔)", add="未加样(缓冲用完)", blank_ref="")
                else:
                    d[w] = dict(label=f"{pid}-{cn_reag}|{m_cn}|{ph}|{conc}|样品", metal=m_cn, ph=ph,
                                conc=conc, typ="样品", add=fn_add(m_cn), blank_ref=f"G{idx}")
            for b_i, b_ph in enumerate(base_phs, start=10):
                w = f"{r_let}{b_i}"
                conc = "10mg/L" if b_i == 10 else "1mg/L"
                if pid == "P8" and b_i == 12:
                    d[w] = dict(label=f"{pid}-{cn_reag}|{m_cn}|{b_ph}|{conc}|未加样(空孔)", metal=m_cn, ph=b_ph,
                                conc=conc, typ="未加样(空孔)", add="未加样(缓冲不够)", blank_ref="")
                else:
                    d[w] = dict(label=f"{pid}-{cn_reag}|{m_cn}|{b_ph}|{conc}|本底(无显色剂)", metal=m_cn, ph=b_ph,
                                conc=conc, typ="本底(无显色剂)", add=f"磷酸缓冲 180 / {m_cn} 20", blank_ref=f"G{b_i}")
        for idx, ph in enumerate(phs, start=1):
            w = f"G{idx}"
            vol = "磷酸缓冲 160 / 二甲酚橙 20 (共180µL)" if (pid == "P2" and idx <= 8) else f"磷酸缓冲 180 / {cn_reag} 20"
            d[w] = dict(label=f"{pid}-{cn_reag}|无金属|{ph}|-|试剂空白", metal="无金属", ph=ph,
                        conc="-", typ="试剂空白", add=vol, blank_ref="")
        for q_col in (10, 11, 12):
            w = f"G{q_col}"
            if pid == "P1" and q_col == 11:
                d[w] = dict(label=f"{pid}-{cn_reag}|{qc_m}|{qc_ph}|质控液|未加样(空孔)", metal=qc_m, ph=qc_ph,
                            conc="质控液", typ="未加样(空孔)", add="漏加试剂", blank_ref=qc_bk)
            elif pid == "P8" and q_col == 12:
                d[w] = dict(label=f"{pid}-{cn_reag}|{qc_m}|{qc_ph}|质控液|未加样(空孔)", metal=qc_m, ph=qc_ph,
                            conc="质控液", typ="未加样(空孔)", add="未加样(整列空)", blank_ref=qc_bk)
            else:
                d[w] = dict(label=f"{pid}-{cn_reag}|{qc_m}|{qc_ph}|质控液|化学质控", metal=qc_m, ph=qc_ph,
                            conc="质控液", typ="化学质控", add="质控液 3 孔同液", blank_ref=qc_bk)
        _add_h_row(d, pid, cn_reag, empty_h10_12=(pid == "P5"), empty_h2=(pid == "P7"))
        tpls[pid] = d

    # 2. 补做第 1 板（M1：中期前必做六体系质控复孔救活 + 铜/硼酸解封拼盘板）
    m1 = {}
    for c in range(1, 13):
        if c <= 3:
            m1[f"A{c}"] = dict(label="补1-二甲酚橙|锌|pH5.95|10mg/L|化学质控", metal="锌", ph="pH5.95", conc="10mg/L",
                               typ="化学质控", add="统配: 5号磷酸缓冲 160 / 锌(100) 20 / 二甲酚橙 20", blank_ref="A10,A11,A12")
        elif c <= 6:
            m1[f"A{c}"] = dict(label="补1-二甲酚橙|铁|pH5.95|10mg/L|样品", metal="铁", ph="pH5.95", conc="10mg/L",
                               typ="样品", add="5号磷酸缓冲 160 / 铁(100) 20 / 二甲酚橙 20", blank_ref="A10,A11,A12")
        elif c <= 9:
            m1[f"A{c}"] = dict(label="补1-二甲酚橙|镍|pH5.95|10mg/L|样品", metal="镍", ph="pH5.95", conc="10mg/L",
                               typ="样品", add="5号磷酸缓冲 160 / 镍(100) 20 / 二甲酚橙 20", blank_ref="A10,A11,A12")
        else:
            m1[f"A{c}"] = dict(label="补1-二甲酚橙|无金属|pH5.95|-|试剂空白", metal="无金属", ph="pH5.95", conc="-",
                               typ="试剂空白", add="5号磷酸缓冲 180 / 二甲酚橙 20", blank_ref="")

        if c <= 3:
            m1[f"B{c}"] = dict(label="补1-邻菲啰啉|铁|pH4.8乙酸|10mg/L|化学质控", metal="铁", ph="pH4.8乙酸", conc="10mg/L",
                               typ="化学质控", add="统配: 铁(100)20+盐酸羟胺20 -> 乙酸缓冲140+邻菲啰啉20", blank_ref="B10")
        elif c <= 6:
            m1[f"B{c}"] = dict(label="补1-邻菲啰啉|铁|pH3.22|10mg/L|样品", metal="铁", ph="pH3.22", conc="10mg/L",
                               typ="样品", add="铁(100)20+盐酸羟胺20 -> 2号磷酸缓冲140+邻菲啰啉20", blank_ref="B11")
        elif c <= 9:
            m1[f"B{c}"] = dict(label="补1-邻菲啰啉|铁|pH5.04|10mg/L|样品", metal="铁", ph="pH5.04", conc="10mg/L",
                               typ="样品", add="铁(100)20+盐酸羟胺20 -> 3号磷酸缓冲140+邻菲啰啉20", blank_ref="B12")
        else:
            bph = {10: ("pH4.8乙酸", "乙酸缓冲 160"), 11: ("pH3.22", "2号磷酸缓冲 160"), 12: ("pH5.04", "3号磷酸缓冲 160")}[c]
            m1[f"B{c}"] = dict(label=f"补1-邻菲啰啉|无金属|{bph[0]}|-|试剂空白", metal="无金属", ph=bph[0], conc="-",
                               typ="试剂空白", add=f"{bph[1]} / 盐酸羟胺 20 / 邻菲啰啉 20", blank_ref="")

        row_cfg = {
            "C": ("丁二酮肟", "镍", "pH12.02", "9号磷酸缓冲 140 / 镍 20 / 高碘酸钠 20 / 丁二酮肟 20", "9号磷酸缓冲 160 / 高碘酸钠 20 / 丁二酮肟 20", "9号磷酸缓冲 160 / 镍(100) 20 / 高碘酸钠 20"),
            "D": ("双环己酮草酰二腙", "铜", "pH9.39", "7号磷酸缓冲 160 / 铜 20 / 双环己酮草酰二腙 20", "7号磷酸缓冲 180 / 双环己酮草酰二腙 20", "7号磷酸缓冲 180 / 铜(100) 20"),
            "E": ("新铜试剂", "铜", "pH5.12", "4号磷酸缓冲 140 / 铜 20 / 抗坏血酸 20 / 新铜试剂 20", "4号磷酸缓冲 160 / 抗坏血酸 20 / 新铜试剂 20", "4号磷酸缓冲 180 / 铜(100) 20"),
            "F": ("锌试剂(硼酸)", "锌", "pH9.0硼酸", "硼酸缓冲 160 / 锌 20 / 锌试剂 20", "硼酸缓冲 180 / 锌试剂 20", "硼酸缓冲 180 / 锌(100) 20"),
        }
        for rl, (cn_r, mt, ph_s, s_add, bk_add, bs_add) in row_cfg.items():
            bk_ref = f"{rl}7,{rl}8,{rl}9"
            if c <= 3:
                m1[f"{rl}{c}"] = dict(label=f"补1-{cn_r}|{mt}|{ph_s}|10mg/L|化学质控", metal=mt, ph=ph_s, conc="10mg/L",
                                      typ="化学质控", add="统配(100): " + s_add, blank_ref=bk_ref)
            elif c <= 6:
                m1[f"{rl}{c}"] = dict(label=f"补1-{cn_r}|{mt}|{ph_s}|1mg/L|样品", metal=mt, ph=ph_s, conc="1mg/L",
                                      typ="样品", add="工作液(10): " + s_add, blank_ref=bk_ref)
            elif c <= 9:
                m1[f"{rl}{c}"] = dict(label=f"补1-{cn_r}|无金属|{ph_s}|-|试剂空白", metal="无金属", ph=ph_s, conc="-",
                                      typ="试剂空白", add=bk_add, blank_ref="")
            else:
                m1[f"{rl}{c}"] = dict(label=f"补1-{cn_r}|{mt}|{ph_s}|10mg/L|本底(无显色剂)", metal=mt, ph=ph_s, conc="10mg/L",
                                      typ="本底(无显色剂)", add=bs_add, blank_ref=bk_ref)

        if c <= 3:
            m1[f"G{c}"] = dict(label="补1-锌试剂(磷酸对照)|锌|pH9.39磷酸|10mg/L|样品", metal="锌", ph="pH9.39磷酸", conc="10mg/L",
                               typ="样品", add="7号磷酸缓冲 160 / 锌(100) 20 / 锌试剂 20", blank_ref="G7,G8,G9")
        elif c <= 6:
            m1[f"G{c}"] = dict(label="补1-锌试剂(磷酸对照)|锌|pH9.39磷酸|1mg/L|样品", metal="锌", ph="pH9.39磷酸", conc="1mg/L",
                               typ="样品", add="7号磷酸缓冲 160 / 锌(10) 20 / 锌试剂 20", blank_ref="G7,G8,G9")
        elif c <= 9:
            m1[f"G{c}"] = dict(label="补1-锌试剂(磷酸对照)|无金属|pH9.39磷酸|-|试剂空白", metal="无金属", ph="pH9.39磷酸", conc="-",
                               typ="试剂空白", add="7号磷酸缓冲 180 / 锌试剂 20", blank_ref="")
        else:
            m1[f"G{c}"] = dict(label="补1-锌试剂(磷酸对照)|锌|pH9.39磷酸|10mg/L|本底(无显色剂)", metal="锌", ph="pH9.39磷酸", conc="10mg/L",
                               typ="本底(无显色剂)", add="7号磷酸缓冲 180 / 锌(100) 20", blank_ref="G7,G8,G9")
    _add_h_row(m1, "补1", "六体系拼盘")
    tpls["M1"] = m1

    # 3. 板 3（二苯碳酰二肼 — 六价铬专一性板）
    p3 = {}
    p3_rows = [("A", "六价铬", "10mg/L", "六价铬(100)"), ("B", "六价铬", "1mg/L", "六价铬(10)"),
               ("C", "三价铬", "10mg/L", "三价铬(100)"), ("D", "三价铁", "10mg/L", "铁(100)"),
               ("E", "二价铜", "10mg/L", "铜(100)"), ("F", "二价镍", "10mg/L", "镍(100)")]
    for rl, mt, cc, m_add in p3_rows:
        for idx, ph in enumerate(phs, start=1):
            p3[f"{rl}{idx}"] = dict(label=f"板3-二苯碳酰二肼|{mt}|{ph}+稀硫酸|{cc}|样品", metal=mt, ph=ph, conc=cc,
                                    typ="样品", add=f"{idx}号磷酸缓冲 100 / {m_add} 20 / 二苯碳酰二肼 20 / 0.5mol/L稀硫酸 60", blank_ref=f"G{idx}")
        for b_i, b_ph in enumerate(base_phs, start=10):
            bk_c = {10: 5, 11: 6, 12: 9}[b_i]
            p3[f"{rl}{b_i}"] = dict(label=f"板3-二苯碳酰二肼|{mt}|{b_ph}+稀硫酸|{cc}|本底(无显色剂)", metal=mt, ph=b_ph, conc=cc,
                                    typ="本底(无显色剂)", add=f"{bk_c}号磷酸缓冲 120 / {m_add} 20 / 0.5mol/L稀硫酸 60", blank_ref=f"G{bk_c}")
    for idx, ph in enumerate(phs, start=1):
        p3[f"G{idx}"] = dict(label=f"板3-二苯碳酰二肼|无金属|{ph}+稀硫酸|-|试剂空白", metal="无金属", ph=ph, conc="-",
                             typ="试剂空白", add=f"{idx}号磷酸缓冲 120 / 二苯碳酰二肼 20 / 0.5mol/L稀硫酸 60", blank_ref="")
    for q_col in (10, 11, 12):
        p3[f"G{q_col}"] = dict(label="板3-二苯碳酰二肼|六价铬|强酸统配|1mg/L|化学质控", metal="六价铬", ph="强酸", conc="1mg/L",
                               typ="化学质控", add="统配: 纯水 100 / 六价铬(10) 20 / 二苯碳酰二肼 20 / 0.5mol/L稀硫酸 60", blank_ref="G1")
    _add_h_row(p3, "板3", "二苯碳酰二肼")
    tpls["P3"] = p3

    # 4. 补做第 3 板（B2：四主通道 7 浓度×3 复孔标准曲线板）
    b2 = {}
    concs = [("A", "0mg/L", "0", "试剂空白"), ("B", "0.5mg/L", "5", "样品"), ("C", "1mg/L", "10", "样品"),
             ("D", "2mg/L", "20", "样品"), ("E", "5mg/L", "50", "样品"), ("F", "10mg/L", "100", "化学质控"),
             ("G", "20mg/L", "200", "样品")]
    ch_defs = [
        (1, 3, "邻菲啰啉", "铁", "pH4.8乙酸", "A1,A2,A3", lambda wc: "乙酸缓冲 140 / 纯水 20 / 盐酸羟胺20+邻菲啰啉20" if wc == "0" else f"铁({wc})20+盐酸羟胺20 -> 乙酸缓冲140+邻菲啰啉20"),
        (4, 6, "丁二酮肟", "镍", "pH12.02", "A4,A5,A6", lambda wc: "9号磷酸缓冲 140 / 纯水 20 / 高碘酸钠20+丁二酮肟20" if wc == "0" else f"9号磷酸缓冲 140 / 镍({wc})20 / 高碘酸钠20+丁二酮肟20"),
        (7, 9, "双环己酮草酰二腙", "铜", "pH9.39", "A7,A8,A9", lambda wc: "7号磷酸缓冲 160 / 纯水 20 / 双环己酮草酰二腙 20" if wc == "0" else f"7号磷酸缓冲 160 / 铜({wc})20 / 双环己酮草酰二腙 20"),
        (10, 12, "二甲酚橙", "锌", "pH5.95", "A10,A11,A12", lambda wc: "5号磷酸缓冲 160 / 纯水 20 / 二甲酚橙 20" if wc == "0" else f"5号磷酸缓冲 160 / 锌({wc})20 / 二甲酚橙 20"),
    ]
    for rl, cc, wc, r_typ in concs:
        for c1, c2, cn_r, mt, ph_s, bk_ref, fn_a in ch_defs:
            for c in range(c1, c2 + 1):
                m_val = "无金属" if wc == "0" else mt
                b2[f"{rl}{c}"] = dict(
                    label=f"标曲板-{cn_r}|{m_val}|{ph_s}|{cc}|{r_typ}",
                    metal=m_val, ph=ph_s, conc=cc, typ=r_typ,
                    add=fn_a(wc), blank_ref="" if wc == "0" else bk_ref,
                )
    _add_h_row(b2, "标曲板", "四通道联合")
    tpls["B2"] = b2

    # 5. 补做第 4 板（B34：二甲酚橙过渡酸度 + 铬天青S三元增敏重构板）
    b34 = {}
    t_phs = [(1, 3, "pH5.95", "C1,C2,C3"), (4, 6, "pH6.50", "C4,C5,C6"),
             (7, 9, "pH7.00", "C7,C8,C9"), (10, 12, "pH7.66", "C10,C11,C12")]
    for c1, c2, ph_s, bk_r in t_phs:
        for c in range(c1, c2 + 1):
            b34[f"A{c}"] = dict(label=f"重构板-二甲酚橙|锌|{ph_s}|5mg/L|样品", metal="锌", ph=ph_s, conc="5mg/L",
                                typ="样品", add=f"{ph_s}磷酸缓冲 160 / 锌(50) 20 / 二甲酚橙 20", blank_ref=bk_r)
            b34[f"B{c}"] = dict(label=f"重构板-二甲酚橙|镉|{ph_s}|5mg/L|样品", metal="镉", ph=ph_s, conc="5mg/L",
                                typ="样品", add=f"{ph_s}磷酸缓冲 160 / 镉(50) 20 / 二甲酚橙 20", blank_ref=bk_r)
            b34[f"C{c}"] = dict(label=f"重构板-二甲酚橙|无金属|{ph_s}|-|试剂空白", metal="无金属", ph=ph_s, conc="-",
                                typ="试剂空白", add=f"{ph_s}磷酸缓冲 180 / 二甲酚橙 20", blank_ref="")
    cas_rows = [
        ("D", "铬天青S三元组", "pH5.5乙酸+溴化十六烷基吡啶", "G1,G2,G3", ["铝|10mg/L", "铝|1mg/L", "铝+铁(抗坏血酸掩蔽)|1mg/L", "铝本底|10mg/L"]),
        ("E", "铬天青S二元组", "pH5.5乙酸(无增敏剂)", "G4,G5,G6", ["铝|10mg/L", "铝|1mg/L", "铁干扰对照|1mg/L", "铁本底|10mg/L"]),
        ("F", "铬天青S原磷酸组", "pH5.95磷酸+溴化十六烷基吡啶", "G7,G8,G9", ["铝|10mg/L", "铝|1mg/L", "铝(无增敏剂)|10mg/L", "铝本底|10mg/L"]),
    ]
    for rl, cn_r, ph_s, bk_r, grps in cas_rows:
        for g_i, g_desc in enumerate(grps):
            mt, cc = g_desc.split("|")
            is_base = "本底" in mt
            tp = "本底(无显色剂)" if is_base else "样品"
            for c in range(g_i * 3 + 1, g_i * 3 + 4):
                b34[f"{rl}{c}"] = dict(label=f"重构板-{cn_r}|{mt}|{ph_s}|{cc}|{tp}", metal=mt, ph=ph_s, conc=cc,
                                       typ=tp, add=f"{cn_r}：{mt}（{cc}）", blank_ref=bk_r)
    for c in range(1, 13):
        if c <= 3:
            b34[f"G{c}"] = dict(label="重构板-铬天青S三元组|无金属|pH5.5乙酸+增敏|-|试剂空白", metal="无金属", ph="pH5.5乙酸", conc="-",
                                typ="试剂空白", add="乙酸缓冲 160 / 溴化十六烷基吡啶 20 / 铬天青S 20", blank_ref="")
        elif c <= 6:
            b34[f"G{c}"] = dict(label="重构板-铬天青S二元组|无金属|pH5.5乙酸|-|试剂空白", metal="无金属", ph="pH5.5乙酸", conc="-",
                                typ="试剂空白", add="乙酸缓冲 180 / 铬天青S 20", blank_ref="")
        elif c <= 9:
            b34[f"G{c}"] = dict(label="重构板-铬天青S原磷酸组|无金属|pH5.95磷酸+增敏|-|试剂空白", metal="无金属", ph="pH5.95磷酸", conc="-",
                                typ="试剂空白", add="5号磷酸缓冲 160 / 溴化十六烷基吡啶 20 / 铬天青S 20", blank_ref="")
        else:
            b34[f"G{c}"] = dict(label="重构板-铬天青S三元组|铝|pH5.5乙酸+增敏|10mg/L|化学质控", metal="铝", ph="pH5.5乙酸", conc="10mg/L",
                                typ="化学质控", add="统配: 乙酸缓冲 140 / 铝(100) 20 / 溴化十六烷基吡啶 20 / 铬天青S 20", blank_ref="G1,G2,G3")
    _add_h_row(b34, "重构板", "铬天青S")
    tpls["B34"] = b34
    return tpls


def save_templates_xlsx(out_xlsx):
    """将内置全套模板（P1~P8 纠偏版 + M1/P3/B2/B34 新板）导出为可人工审阅/修改的 Excel 模板工作簿。"""
    tpls = generate_builtin_templates()
    wb = Workbook()
    ws0 = wb.active
    ws0.title = "说明"
    ws0.append(["字段", "说明"])
    ws0.append(["用途", "broad_table_v2 统一标签与空白基准映射模板（已纠偏 P2~P8 误填羟胺问题，并内置后续 4 块补做板 M1/P3/B2/B34）"])
    ws0.append(["生成时间", datetime.now().strftime("%Y-%m-%d %H:%M:%S")])
    ws0.append(["空白基准列 blank_ref", "支持单孔（如 G5）或多复孔均值（如 A10,A11,A12）；留空表示该孔本身是空白或跳过色差计算。"])
    ws0.column_dimensions["A"].width = 24
    ws0.column_dimensions["B"].width = 92

    order = ["M1", "P3", "B2", "B34", "P1", "P2", "P4", "P5", "P6", "P7", "P8"]
    for pid in order:
        ws = wb.create_sheet(pid)
        ws.append(["孔位", "行", "列", "标签", "金属", "pH", "浓度档", "样品类型", "加样", "空白基准孔"])
        for c in ws[1]:
            c.font = Font(bold=True)
        d = tpls[pid]
        for r_let in ROWS:
            for col in range(1, 13):
                w = f"{r_let}{col}"
                t = d[w]
                ws.append([w, r_let, col, t["label"], t["metal"], t["ph"], t["conc"], t["typ"], t["add"], t["blank_ref"]])
        for idx, wd in enumerate([8, 5, 5, 42, 12, 14, 10, 16, 40, 16], start=1):
            ws.column_dimensions[get_column_letter(idx)].width = wd
        ws.freeze_panes = "A2"
    os.makedirs(os.path.dirname(os.path.abspath(out_xlsx)), exist_ok=True)
    wb.save(out_xlsx)
    return out_xlsx


def load_plate_template(template_xlsx, plate_id):
    """优先从外部 xlsx 读取指定板模板（兼容旧 96孔板标签表_7块板.xlsx 与新版 10 列模板）；若无则回退内置模板。"""
    builtins = generate_builtin_templates()
    if not template_xlsx or not os.path.exists(template_xlsx):
        return builtins.get(plate_id, {})
    wb = load_workbook(template_xlsx, data_only=True)
    candidates = [plate_id] + [s for s in wb.sheetnames if s.upper().startswith(plate_id.upper() + " ")]
    sheet_name = next((c for c in candidates if c in wb.sheetnames), None)
    if not sheet_name:
        return builtins.get(plate_id, {})
    ws = wb[sheet_name]
    out = {}
    for r in ws.iter_rows(min_row=2, values_only=True):
        if not r or not r[0]:
            continue
        w = str(r[0]).strip()
        m = re.match(r"^([A-H])(\d+)$", w)
        col_num = int(m.group(2)) if m else 1
        row_let = m.group(1) if m else "A"
        bk = str(r[9]).strip() if len(r) > 9 and r[9] is not None else ("" if row_let == "G" else f"G{col_num}")
        out[w] = dict(
            label=str(r[3] or ""),
            metal=str(r[4] or ""),
            ph=str(r[5] or ""),
            conc=str(r[6] or ""),
            typ=str(r[7] or ""),
            add=str(r[8] or ""),
            blank_ref=bk,
        )
    return out


# ==============================================================================
# 四、单板处理核心：导出表 + 标签表 + 2192×1108 标签图 PNG + 定位校验图 + 质控诊断
# ==============================================================================

def infer_plate_id(img_path):
    base = os.path.basename(img_path).upper()
    for k in ("B34", "M1", "B2", "P1", "P2", "P3", "P4", "P5", "P6", "P7", "P8"):
        if k in base:
            return k
    m = re.search(r"板\s*([1-8])", base)
    if m:
        return f"P{m.group(1)}"
    return "P0"


def compute_plate_metrics(vals, detected, tpl):
    """组装 96 孔完整记录，按 blank_ref（默认同列 G 行）计算 空洞ΔRGB / ΔE76 / ΔE00 及异常标记。"""
    records = {}
    for i, r_let in enumerate(ROWS):
        for j in range(12):
            col = j + 1
            w = f"{r_let}{col}"
            v = vals[(i, j)]
            t = tpl.get(w, {})
            typ = t.get("typ", "样品" if (r_let in "ABCDEF" and col <= 9) else "")
            bk_ref = t.get("blank_ref")
            if bk_ref is None:
                bk_ref = "" if r_let == "G" else f"G{col}"
            records[w] = dict(
                well=w, row=r_let, col=col, i=i, j=j,
                R=v["R"], G=v["G"], B=v["B"], H=v["H"], S=v["S"], L=v["L"],
                inferred=(i, j) not in detected,
                label=t.get("label", ""),
                metal=t.get("metal", ""),
                ph=t.get("ph", ""),
                conc=t.get("conc", ""),
                typ=typ,
                add=t.get("add", ""),
                blank_ref=bk_ref,
                d_rgb=None, d_e76=None, d_e00=None, flag="",
            )

    # 背景/空白最高明度基线（用于拦截超本底反光孔）
    bg_l = [
        r["L"] for r in records.values()
        if any(k in r["typ"] for k in ("空白", "本底")) and "未加样" not in r["typ"]
    ]
    max_bg_l = max(bg_l) if bg_l else 79

    for w, r in records.items():
        if "未加样" in r["typ"] or "空孔" in r["typ"]:
            r["flag"] = "EMPTY(未加样跳过)"
            continue
        refs = [x.strip() for x in str(r["blank_ref"] or "").split(",") if x.strip() in records]
        if refs:
            b_rgb = tuple(float(np.mean([records[k][ch] for k in refs])) for ch in ("R", "G", "B"))
            cur_rgb = (float(r["R"]), float(r["G"]), float(r["B"]))
            r["d_rgb"] = float(math.dist(cur_rgb, b_rgb))
            lab_cur = rgb_to_lab_d65(cur_rgb)
            lab_bk = rgb_to_lab_d65(b_rgb)
            r["d_e76"] = delta_e_cie76(lab_cur, lab_bk)
            r["d_e00"] = delta_e_ciede2000(lab_cur, lab_bk)

        flags = []
        if r["L"] > max(79, max_bg_l) and r["typ"] not in ("留空", "参考-水"):
            flags.append(f"GLARE(L={r['L']}>{max(79, max_bg_l)})")
        if r["d_rgb"] is not None and r["d_rgb"] >= 60.0 and r["S"] < 15 and r["typ"] == "样品":
            flags.append("LOW_CHROMA(低彩度浑浊)")
        if r["inferred"]:
            flags.append("INFERRED(网格推算)")
        r["flag"] = ";".join(flags)
    return records


def save_export_xlsx(records, img_name, out_path):
    """保存 100% 兼容原 broad_table.exe 的《*_原图导出.xlsx》（RGB布局 10×13 + 数据表 97×11）。"""
    wb = Workbook()
    ws_data = wb.active
    ws_data.title = "数据表"
    ws_data.append(["孔位", "行", "列", "R", "G", "B", "H(°)", "S(%)", "L(%)", "置信度", "是否推算"])
    for c in ws_data[1]:
        c.font = Font(bold=True)
    for i, r_let in enumerate(ROWS):
        for j in range(12):
            r = records[f"{r_let}{j+1}"]
            ws_data.append([
                r["well"], i, j, r["R"], r["G"], r["B"], r["H"], r["S"], r["L"],
                1.0, "是" if r["inferred"] else "否"
            ])

    ws_rgb = wb.create_sheet("RGB布局", 0)
    ws_rgb["A1"] = img_name
    ws_rgb.merge_cells("A1:M1")
    ws_rgb["A1"].font = Font(bold=True, size=12)
    for j in range(1, 13):
        c = ws_rgb.cell(row=2, column=j + 1, value=str(j))
        c.font = Font(bold=True)
        c.alignment = Alignment(horizontal="center")
    thin = Side(style="thin", color="FF999999")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for i, r_let in enumerate(ROWS):
        ws_rgb.cell(row=3 + i, column=1, value=r_let).font = Font(bold=True)
        for j in range(12):
            r = records[f"{r_let}{j+1}"]
            c = ws_rgb.cell(row=3 + i, column=2 + j,
                            value=f"R{r['R']} G{r['G']} B{r['B']}\nH{r['H']} S{r['S']} L{r['L']}")
            c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            c.border = border
    ws_rgb.column_dimensions["A"].width = 6
    for j in range(2, 14):
        ws_rgb.column_dimensions[get_column_letter(j)].width = 24
    for r_i in range(3, 11):
        ws_rgb.row_dimensions[r_i].height = 46
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    wb.save(out_path)
    return out_path


def save_label_xlsx(records, plate_id, img_name, route, spacing, out_path):
    """保存带配色与色差列的《*_标签.xlsx》（RGB布局 10×13 + 数据表 + 说明）。"""
    reag, abbr, target, color, window = PLATE_META.get(
        plate_id, ("自定义板", plate_id, "-", "-", "-")
    )
    wb = Workbook()
    ws = wb.active
    ws.title = "RGB布局"
    ws["A1"] = f"{plate_id} {reag}（{abbr}）96 孔标签"
    ws.merge_cells("A1:M1")
    ws["A1"].font = Font(bold=True, size=12)
    ws.cell(row=2, column=1, value="行\\列").font = Font(bold=True)
    for j in range(1, 13):
        c = ws.cell(row=2, column=j + 1, value=str(j))
        c.font = Font(bold=True)
        c.alignment = Alignment(horizontal="center")
    thin = Side(style="thin", color="FF999999")
    border = Border(left=thin, right=thin, top=thin, bottom=thin)
    for i, r_let in enumerate(ROWS):
        c0 = ws.cell(row=3 + i, column=1, value=r_let)
        c0.font = Font(bold=True)
        c0.alignment = Alignment(horizontal="center", vertical="center")
        for col in range(1, 13):
            r = records[f"{r_let}{col}"]
            txt = f"R{r['R']} G{r['G']} B{r['B']}\nH{r['H']} S{r['S']} L{r['L']}"
            if r["label"]:
                txt += f"\n【{r['label']}】"
            cell = ws.cell(row=3 + i, column=col + 1, value=txt)
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            cell.border = border
            fk = "参考液" if "参考-" in r["typ"] and "水" not in r["typ"] else r["typ"]
            if fk in TYPE_FILL:
                cell.fill = PatternFill("solid", fgColor=TYPE_FILL[fk], fill_type="solid")
    ws.column_dimensions["A"].width = 6
    for j in range(2, 14):
        ws.column_dimensions[get_column_letter(j)].width = 26
    for r_i in range(3, 11):
        ws.row_dimensions[r_i].height = 48
    ws.freeze_panes = "B3"

    ws2 = wb.create_sheet("数据表")
    ws2.append([
        "孔位", "行", "列", "R", "G", "B", "H(°)", "S(%)", "L(%)",
        "空洞ΔRGB", "空洞ΔE76", "空洞ΔE00", "标签", "加样", "空白基准", "推算", "质控标记"
    ])
    for c in ws2[1]:
        c.font = Font(bold=True)
    for r_let in ROWS:
        for col in range(1, 13):
            r = records[f"{r_let}{col}"]
            ws2.append([
                r["well"], r_let, col, r["R"], r["G"], r["B"], r["H"], r["S"], r["L"],
                None if r["d_rgb"] is None else round(r["d_rgb"], 1),
                None if r["d_e76"] is None else round(r["d_e76"], 1),
                None if r["d_e00"] is None else round(r["d_e00"], 2),
                r["label"], r["add"], r["blank_ref"],
                "是" if r["inferred"] else "否", r["flag"]
            ])
    for idx, wd in enumerate([7, 5, 5, 6, 6, 6, 7, 7, 7, 10, 10, 10, 40, 36, 12, 6, 22], start=1):
        ws2.column_dimensions[get_column_letter(idx)].width = wd
    ws2.freeze_panes = "A2"

    ws3 = wb.create_sheet("说明")
    n_inf = sum(1 for r in records.values() if r["inferred"])
    notes = [
        ("引擎版本", f"broad_table_v2 ({VERSION})"),
        ("原图文件", img_name),
        ("板号与体系", f"{plate_id} {reag}（{abbr}）｜靶标 {target}｜窗口 {window}"),
        ("定位算法路线", f"{route}（格点间距 {spacing[0]:.1f}×{spacing[1]:.1f} px，直接检出 {96-n_inf}/96，拟合推算 {n_inf}/96）"),
        ("光照色差消除", "CIELAB L通道 CLAHE (clipLimit=2.0, tile=8×8) + 板内对应试剂空白扣除"),
        ("取色区域", "孔心圆形掩模半径 rad = 0.28 × min(dx, dy)，避开孔壁高光环"),
        ("色差三标尺", "空洞ΔRGB=RGB欧氏距离；空洞ΔE76=CIE76 Lab距离；空洞ΔE00=ISO/CIE标准CIEDE2000"),
        ("生成时间", datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    ]
    for row in notes:
        ws3.append(list(row))
    ws3.column_dimensions["A"].width = 16
    ws3.column_dimensions["B"].width = 92
    for row in ws3.iter_rows(min_row=1, max_row=ws3.max_row, min_col=1, max_col=1):
        row[0].font = Font(bold=True)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    wb.save(out_path)
    return out_path


def save_label_png(records, plate_id, img_name, out_png):
    """生成 2192×1108 标准米黄底色（#F9F1CE）板级标签图 PNG。"""
    reag, abbr, target, color, window = PLATE_META.get(
        plate_id, ("自定义板", plate_id, "-", "-", "-")
    )
    cell_w, cell_h, left, top = 168, 118, 150, 108
    w_px = left + cell_w * 12 + 26
    h_px = top + cell_h * 8 + 56
    im = Image.new("RGB", (w_px, h_px), (249, 241, 206))
    draw = ImageDraw.Draw(im)

    def _font(sz):
        for fp in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf"):
            if os.path.exists(fp):
                try:
                    return ImageFont.truetype(fp, sz)
                except Exception:
                    pass
        return ImageFont.load_default()

    f_t, f_s, f_xs, f_b = _font(26), _font(16), _font(14), _font(19)
    draw.text(
        (left, 18),
        f"{plate_id} {reag}（{abbr}）｜{plain_text(target)}｜{color}｜窗口 {window}",
        font=f_t, fill=(40, 40, 40),
    )
    draw.text(
        (left, 56),
        f"{img_name} · 96 孔标签图（2192×1108）· 色块＝实测孔色 · 每格印 金属/条件/类型 + RGB + HSL/ΔRGB",
        font=f_s, fill=(90, 90, 90),
    )

    for c in range(12):
        r_top = records[f"A{c+1}"]
        ph_txt = plain_text(r_top["ph"]).replace("pH", "")
        col_hdr = f"第{c+1}列 pH{ph_txt}" if (c < 9 and ph_txt and ph_txt != "-") else f"第{c+1}列"
        draw.text((left + c * cell_w + 8, top - 26), col_hdr[:13], font=f_xs, fill=(60, 60, 60))

    for ri, r_let in enumerate(ROWS):
        y = top + ri * cell_h
        r_first = records[f"{r_let}1"]
        row_tag = plain_text(r_first["metal"])
        if r_let == "G":
            row_tag = "空白/质控"
        elif r_let == "H":
            row_tag = "参考行"
        draw.text((14, y + 44), f"{r_let} {row_tag[:6]}".strip(), font=f_b, fill=(40, 40, 40))

        for c in range(12):
            r = records[f"{r_let}{c+1}"]
            R, G, B = r["R"], r["G"], r["B"]
            x = left + c * cell_w
            outline_col = (200, 30, 30) if ("EMPTY" in r["flag"] or "GLARE" in r["flag"]) else (120, 120, 120)
            draw.rectangle([x + 2, y + 2, x + cell_w - 4, y + cell_h - 4], fill=(R, G, B), outline=outline_col, width=2 if outline_col[0] == 200 else 1)
            lum = 0.299 * R + 0.587 * G + 0.114 * B
            fg = (20, 20, 20) if lum > 140 else (255, 255, 255)

            if "未加样" in r["typ"]:
                top_line = "[未加样/空孔]"
            elif "参考-" in r["typ"]:
                top_line = "纯水" if "水" in r["typ"] else r["typ"].replace("参考-", "") + "参考液"
            elif r["typ"] == "留空":
                top_line = "[留空]"
            else:
                m_short = plain_text(r["metal"])
                p_short = plain_text(r["ph"])
                top_line = f"{m_short} {p_short}".strip()
                if r["typ"] and r["typ"] != "样品":
                    short_t = r["typ"].replace("本底(无显色剂)", "本底").replace("化学质控", "质控").replace("试剂空白", "空白")
                    top_line += f" [{short_t}]"

            draw.text((x + 8, y + 26), top_line[:16], font=f_s, fill=fg)
            draw.text((x + 8, y + 52), f"R{R} G{G} B{B}", font=f_xs, fill=fg)
            d_str = f" Δ{r['d_rgb']:.0f}" if r["d_rgb"] is not None else ""
            draw.text((x + 8, y + 76), f"H{r['H']} S{r['S']} L{r['L']}{d_str}", font=f_xs, fill=fg)
            if r["inferred"]:
                draw.text((x + cell_w - 28, y + 4), "推", font=f_xs, fill=(255, 120, 0))

    draw.text(
        (left, h_px - 34),
        "【本底】缓冲+金属无显色剂；【空白】缓冲+显色剂；【质控】统配阳性复孔；「推」＝网格拟合孔位；红框＝已标记未加样空孔或超本底反光孔。",
        font=f_xs, fill=(100, 100, 100),
    )
    os.makedirs(os.path.dirname(os.path.abspath(out_png)), exist_ok=True)
    im.save(out_png)
    return out_png


def save_vis_overlay(orig_img, centers, spacing, detected, out_vis):
    """输出原图孔位定位与采样圆校验图（绿圈=直接检出，橙圈=拟合推算）。"""
    vis = orig_img.copy()
    rad = max(4, int(min(spacing) * 0.28))
    lw = max(2, int(round(orig_img.shape[1] / 900)))
    fs = max(0.45, orig_img.shape[1] / 3600.0)
    for (i, j), (cx, cy) in centers.items():
        ok = (i, j) in detected
        col = (0, 210, 0) if ok else (0, 140, 255)
        cv2.circle(vis, (int(round(cx)), int(round(cy))), rad, col, lw)
        cv2.putText(
            vis, f"{ROWS[i]}{j+1}",
            (int(round(cx)) - rad, int(round(cy)) - rad - 4),
            cv2.FONT_HERSHEY_SIMPLEX, fs, col, max(1, lw - 1), cv2.LINE_AA,
        )
    imwrite_unicode(out_vis, vis, ext=".png")
    return out_vis


def process_single_plate(img_path, out_dir, plate_id=None, template_xlsx=None, save_vis=True, frac=0.28, verbose=False):
    """单张孔板原图全链路处理入口，返回结构化诊断字典。"""
    t0 = time.time()
    if not os.path.exists(img_path):
        raise FileNotFoundError(f"找不到图片: {img_path}")
    file_bytes = os.path.getsize(img_path)
    warnings = []
    if file_bytes < 2_000_000:
        warnings.append(f"IMAGE_SMALL({file_bytes} bytes < 2MB，疑似聊天重编码压缩副本，存在G/B冷偏风险)")

    pid = plate_id or infer_plate_id(img_path)
    reag, abbr, target, color, window = PLATE_META.get(pid, ("自定义板", pid, "-", "-", "-"))
    stem = os.path.splitext(os.path.basename(img_path))[0]

    img = imread_unicode(img_path)
    if img is None:
        raise RuntimeError(f"无法解码图像: {img_path}")
    h_im, w_im = img.shape[:2]
    centers, spacing, detected, route = find_lattice(img, 8, 12, verbose=verbose)
    norm_im = normalize_lighting(img, clip=2.0, tile=8)
    vals = sample_well_colors(norm_im, centers, spacing, frac=frac)

    tpl = load_plate_template(template_xlsx, pid)
    records = compute_plate_metrics(vals, detected, tpl)

    os.makedirs(out_dir, exist_ok=True)
    f_export = save_export_xlsx(records, os.path.basename(img_path), os.path.join(out_dir, f"{stem}_原图导出.xlsx"))
    f_label = save_label_xlsx(records, pid, os.path.basename(img_path), route, spacing, os.path.join(out_dir, f"{stem}_标签.xlsx"))
    f_png = save_label_png(records, pid, os.path.basename(img_path), os.path.join(out_dir, f"{pid}-{reag}-标签图.png"))
    f_vis = None
    if save_vis:
        f_vis = save_vis_overlay(img, centers, spacing, detected, os.path.join(out_dir, f"{stem}_定位校验.png"))

    # 板级统计摘要（自动排除已标未加样空孔与 GLARE 反光孔）
    valid_samples = [
        r for r in records.values()
        if r["typ"] == "样品" and r["d_rgb"] is not None and "EMPTY" not in r["flag"] and "GLARE" not in r["flag"]
    ]
    d_list = sorted(r["d_rgb"] for r in valid_samples)
    med_drgb = float(np.median(d_list)) if d_list else 0.0
    max_rec = max(valid_samples, key=lambda x: x["d_rgb"]) if valid_samples else None

    qcs = [r for r in records.values() if "质控" in r["typ"] and "EMPTY" not in r["flag"]]
    qc_spread = 0.0
    if len(qcs) >= 2:
        pts_q = [(q["R"], q["G"], q["B"]) for q in qcs]
        qc_spread = float(max(math.dist(a, b) for a in pts_q for b in pts_q))

    glare_wells = [r["well"] for r in records.values() if "GLARE" in r["flag"]]
    empty_wells = [r["well"] for r in records.values() if "EMPTY" in r["flag"]]
    if glare_wells:
        warnings.append(f"GLARE_WELLS({','.join(glare_wells)})")
    if qc_spread > 40.0:
        warnings.append(f"QC_SPREAD_HIGH({qc_spread:.1f}>40)")

    return dict(
        ok=True,
        plate_id=pid,
        reagent=reag,
        abbr=abbr,
        image=os.path.abspath(img_path),
        image_bytes=file_bytes,
        resolution=f"{w_im}x{h_im}",
        route=route,
        detected_wells=len(detected),
        inferred_wells=96 - len(detected),
        spacing_px=[round(spacing[0], 1), round(spacing[1], 1)],
        valid_sample_count=len(valid_samples),
        sample_drgb_median=round(med_drgb, 1),
        strongest_sample=f"{max_rec['well']}({max_rec['d_rgb']:.1f})" if max_rec else "-",
        qc_count=len(qcs),
        qc_max_spread_drgb=round(qc_spread, 1),
        empty_wells=empty_wells,
        glare_wells=glare_wells,
        warnings=warnings,
        outputs=dict(export_xlsx=f_export, label_xlsx=f_label, label_png=f_png, vis_png=f_vis),
        elapsed_sec=round(time.time() - t0, 2),
        records=records,
    )


def process_batch(image_paths, out_dir, template_xlsx=None, manifest_map=None, save_vis=True, verbose=False):
    """多板一键批处理：生成各板单文件 + 跨板《多板整合总表.xlsx》+《孔级全量_v2.csv》+《batch_report.json》。"""
    t0 = time.time()
    os.makedirs(out_dir, exist_ok=True)
    dir_exp = os.path.join(out_dir, "导出表")
    dir_lab = os.path.join(out_dir, "标签表")
    dir_png = os.path.join(out_dir, "标签图")
    dir_vis = os.path.join(out_dir, "定位校验")
    for d in (dir_exp, dir_lab, dir_png):
        os.makedirs(d, exist_ok=True)
    if save_vis:
        os.makedirs(dir_vis, exist_ok=True)

    summaries = []
    all_rows = []

    for img_p in image_paths:
        pid = (manifest_map or {}).get(os.path.basename(img_p)) or (manifest_map or {}).get(img_p) or infer_plate_id(img_p)
        tmp_dir = os.path.join(out_dir, "_tmp_single")
        res = process_single_plate(img_p, tmp_dir, plate_id=pid, template_xlsx=template_xlsx, save_vis=save_vis, verbose=verbose)

        # 归档到分类子目录
        for k, dst_folder in (("export_xlsx", dir_exp), ("label_xlsx", dir_lab), ("label_png", dir_png), ("vis_png", dir_vis)):
            src_f = res["outputs"].get(k)
            if src_f and os.path.exists(src_f):
                dst_f = os.path.join(dst_folder, os.path.basename(src_f))
                if os.path.abspath(src_f) != os.path.abspath(dst_f):
                    if os.path.exists(dst_f):
                        os.remove(dst_f)
                    os.replace(src_f, dst_f)
                res["outputs"][k] = dst_f
        try:
            os.rmdir(tmp_dir)
        except Exception:
            pass

        recs = res.pop("records")
        summaries.append(res)
        for r_let in ROWS:
            for col in range(1, 13):
                r = recs[f"{r_let}{col}"]
                all_rows.append([
                    pid, res["reagent"], res["abbr"], r["well"], r_let, col,
                    r["metal"], r["ph"], r["conc"], r["typ"],
                    r["R"], r["G"], r["B"], r["H"], r["S"], r["L"],
                    "是" if r["inferred"] else "",
                    "" if r["d_rgb"] is None else round(r["d_rgb"], 1),
                    "" if r["d_e76"] is None else round(r["d_e76"], 1),
                    "" if r["d_e00"] is None else round(r["d_e00"], 2),
                    r["blank_ref"], r["flag"], r["label"], r["add"],
                ])

    # 写出孔级全量_v2.csv（UTF-8-SIG）
    csv_header = [
        "板号", "试剂", "缩写", "孔位", "行", "列", "金属", "pH", "浓度档", "样品类型",
        "R", "G", "B", "H(°)", "S(%)", "L(%)", "推算",
        "空洞ΔRGB", "空洞ΔE", "空洞ΔE00", "空白基准", "质控标记", "标签", "加样",
    ]
    csv_path = os.path.join(out_dir, "孔级全量_v2.csv")
    with open(csv_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(csv_header)
        w.writerows(all_rows)

    # 写出多板整合总表.xlsx
    xlsx_path = os.path.join(out_dir, "多板整合总表_v2.xlsx")
    wb = Workbook()
    ws0 = wb.active
    ws0.title = "总览"
    ws0.append([
        "板号", "试剂", "缩写", "原图", "定位路线", "直接检出", "推算孔",
        "有效样品孔", "样品ΔRGB中位", "最强有效样品孔", "质控孔数", "质控最大互差ΔRGB", "告警项"
    ])
    for c in ws0[1]:
        c.font = Font(bold=True)
    for s in summaries:
        ws0.append([
            s["plate_id"], s["reagent"], s["abbr"], os.path.basename(s["image"]),
            s["route"], s["detected_wells"], s["inferred_wells"],
            s["valid_sample_count"], s["sample_drgb_median"], s["strongest_sample"],
            s["qc_count"], s["qc_max_spread_drgb"], "; ".join(s["warnings"]) or "正常"
        ])
    ws1 = wb.create_sheet("数据")
    ws1.append(csv_header)
    for c in ws1[1]:
        c.font = Font(bold=True)
    for row in all_rows:
        ws1.append([None if x == "" else x for x in row])
    wb.save(xlsx_path)

    report = dict(
        ok=True,
        engine_version=VERSION,
        plate_count=len(summaries),
        total_wells=len(all_rows),
        csv_path=csv_path,
        master_xlsx=xlsx_path,
        elapsed_sec=round(time.time() - t0, 2),
        plates=summaries,
    )
    rep_path = os.path.join(out_dir, "batch_report.json")
    with open(rep_path, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    report["report_json"] = rep_path
    return report


# ==============================================================================
# 五、自检（--self-test）与 Tkinter 桌面可视化界面（--gui / 双击启动）
# ==============================================================================

def run_self_test():
    """验证 OpenCV / Lab / CIEDE2000 数学精度与合成 96 孔板图像定位取色闭环。"""
    # 1. Sharma (2005) CIEDE2000 标准测试对 #1: (50, 2.6772, -79.7751) vs (50, 0, -82.7485) -> 2.0425
    de00 = delta_e_ciede2000((50.0, 2.6772, -79.7751), (50.0, 0.0, -82.7485))
    assert abs(de00 - 2.0425) < 1e-3, f"CIEDE2000 校验失败: {de00}"

    # 2. 合成一张 1600×1080 模拟 96 孔板图验证霍夫定位 + 取色
    canvas = np.full((1080, 1600, 3), 35, dtype=np.uint8)
    cv2.rectangle(canvas, (140, 110), (1460, 970), (225, 228, 230), -1)
    for i in range(8):
        for j in range(12):
            cx = 235 + j * 102
            cy = 195 + i * 98
            col = (40, 60, 190) if (i == 0 and j == 1) else (195, 200, 202)
            cv2.circle(canvas, (cx, cy), 34, col, -1)
            cv2.circle(canvas, (cx, cy), 36, (130, 135, 138), 2)
    centers, spacing, detected, route = find_lattice(canvas, 8, 12)
    assert route == "hough" and len(detected) >= 90, f"合成孔板定位异常: route={route}, n={len(detected)}"
    norm = normalize_lighting(canvas)
    vals = sample_well_colors(norm, centers, spacing, frac=0.28)
    assert vals[(0, 1)]["R"] > vals[(0, 1)]["B"] + 60, "合成阳性孔取色异常"
    tpls = generate_builtin_templates()
    assert set(["P1", "P2", "P3", "P4", "P5", "P6", "P7", "P8", "M1", "B2", "B34"]).issubset(tpls.keys())
    return dict(ok=True, version=VERSION, ciede2000_check=round(de00, 4), synth_detected=len(detected), templates=len(tpls))


def launch_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk
    from PIL import ImageTk

    root = tk.Tk()
    root.title(f"BroadTable v{VERSION} —— 96 孔板显色识别 · 色差消除 · 批量打标签工作台")
    root.geometry("1320x780")
    root.minsize(1060, 640)

    state = dict(last_result=None, vis_pil=None, tk_img=None, template_path="")

    top_bar = ttk.Frame(root, padding=(8, 6))
    top_bar.pack(side=tk.TOP, fill=tk.X)

    pid_var = tk.StringVar(value="AUTO")
    status_var = tk.StringVar(value="就绪：可导入单张孔板原图，或一键批量处理整个原图文件夹。")

    def _choose_tpl():
        p = filedialog.askopenfilename(title="选择标签模板 Excel", filetypes=[("Excel 模板", "*.xlsx")])
        if p:
            state["template_path"] = p
            status_var.set(f"已加载标签模板：{os.path.basename(p)}")

    def _gen_tpl():
        p = filedialog.asksaveasfilename(
            title="导出内置真实标签模板（含 M1/P3/B2/B34 及纠偏版 P1~P8）",
            defaultextension=".xlsx",
            initialfile="后续4板与纠偏7板真实标签模板.xlsx",
            filetypes=[("Excel 工作簿", "*.xlsx")],
        )
        if p:
            save_templates_xlsx(p)
            state["template_path"] = p
            messagebox.showinfo("模板已生成", f"已导出 11 块板真实标签模板：\n{p}")

    def _refresh_view(res):
        state["last_result"] = res
        for item in tree.get_children():
            tree.delete(item)
        recs = res.get("records", {})
        for r_let in ROWS:
            for col in range(1, 13):
                r = recs[f"{r_let}{col}"]
                tree.insert("", tk.END, values=(
                    r["well"], r["typ"], f"({r['R']},{r['G']},{r['B']})",
                    f"{r['H']}/{r['S']}/{r['L']}",
                    "" if r["d_rgb"] is None else f"{r['d_rgb']:.1f}",
                    "" if r["d_e76"] is None else f"{r['d_e76']:.1f}",
                    "" if r["d_e00"] is None else f"{r['d_e00']:.2f}",
                    r["flag"] or "OK", r["label"]
                ))
        vis_p = res["outputs"].get("vis_png")
        if vis_p and os.path.exists(vis_p):
            state["vis_pil"] = Image.open(vis_p)
            _draw_canvas()
        warn_str = " | ".join(res["warnings"]) if res["warnings"] else "无异常告警"
        status_var.set(
            f"[{res['plate_id']} {res['reagent']}] 定位={res['route']}({res['detected_wells']}/96) | "
            f"样品ΔRGB中位={res['sample_drgb_median']} 最强={res['strongest_sample']} | "
            f"质控互差={res['qc_max_spread_drgb']} | {warn_str}"
        )

    def _draw_canvas(*_):
        pil_im = state.get("vis_pil")
        if pil_im is None:
            return
        cw = max(320, canvas.winfo_width() - 12)
        ch = max(240, canvas.winfo_height() - 12)
        ratio = min(cw / pil_im.width, ch / pil_im.height)
        nw, nh = max(1, int(pil_im.width * ratio)), max(1, int(pil_im.height * ratio))
        resized = pil_im.resize((nw, nh), Image.Resampling.LANCZOS)
        state["tk_img"] = ImageTk.PhotoImage(resized)
        canvas.delete("all")
        canvas.create_image(cw // 2 + 6, ch // 2 + 6, image=state["tk_img"], anchor=tk.CENTER)

    def _open_single():
        img_p = filedialog.askopenfilename(
            title="选择孔板原图（建议使用 3.3~3.9 MB 相机原图）",
            filetypes=[("图片文件", "*.jpg *.jpeg *.png *.bmp *.tif *.tiff")],
        )
        if not img_p:
            return
        out_d = filedialog.askdirectory(title="选择导出结果保存目录")
        if not out_d:
            return
        pid = None if pid_var.get() == "AUTO" else pid_var.get()
        try:
            img = imread_unicode(img_p)
            centers, spacing, detected, route = find_lattice(img, 8, 12)
            vals = sample_well_colors(normalize_lighting(img), centers, spacing, frac=0.28)
            use_pid = pid or infer_plate_id(img_p)
            recs = compute_plate_metrics(vals, detected, load_plate_template(state["template_path"], use_pid))
            res = process_single_plate(img_p, out_d, plate_id=pid, template_xlsx=state["template_path"] or None, save_vis=True)
            res["records"] = recs
            _refresh_view(res)
            messagebox.showinfo("单板导出完成", f"已输出原图导出表、标签表、2192×1108 标签图与定位校验图至：\n{out_d}")
        except Exception as exc:
            messagebox.showerror("处理失败", str(exc))

    def _open_batch():
        in_d = filedialog.askdirectory(title="选择包含多张孔板原图的文件夹")
        if not in_d:
            return
        out_d = filedialog.askdirectory(title="选择批量结果输出目录")
        if not out_d:
            return
        imgs = []
        for ext in ("*.jpg", "*.jpeg", "*.png"):
            imgs.extend(glob.glob(os.path.join(in_d, ext)))
        imgs = sorted(set(imgs))
        if not imgs:
            messagebox.showwarning("未找到图片", f"目录中没有 jpg/png 图片：\n{in_d}")
            return
        try:
            rep = process_batch(imgs, out_d, template_xlsx=state["template_path"] or None, save_vis=True)
            status_var.set(f"批量完成：共处理 {rep['plate_count']} 块板（{rep['total_wells']} 孔），耗时 {rep['elapsed_sec']}s")
            messagebox.showinfo(
                "批量导出完成",
                f"已处理 {rep['plate_count']} 块板（{rep['total_wells']} 孔）！\n"
                f"汇总 CSV：{rep['csv_path']}\n"
                f"整合总表：{rep['master_xlsx']}",
            )
        except Exception as exc:
            messagebox.showerror("批处理失败", str(exc))

    ttk.Label(top_bar, text="板号识别：").pack(side=tk.LEFT)
    cb = ttk.Combobox(top_bar, textvariable=pid_var, width=8, state="readonly",
                      values=["AUTO", "M1", "P3", "B2", "B34", "P1", "P2", "P4", "P5", "P6", "P7", "P8"])
    cb.pack(side=tk.LEFT, padx=(0, 8))
    ttk.Button(top_bar, text="导入单张原图并导出", command=_open_single).pack(side=tk.LEFT, padx=3)
    ttk.Button(top_bar, text="批量处理原图文件夹", command=_open_batch).pack(side=tk.LEFT, padx=3)
    ttk.Button(top_bar, text="加载标签模板(.xlsx)", command=_choose_tpl).pack(side=tk.LEFT, padx=3)
    ttk.Button(top_bar, text="生成内置11板真实模板", command=_gen_tpl).pack(side=tk.LEFT, padx=3)

    paned = ttk.PanedWindow(root, orient=tk.HORIZONTAL)
    paned.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)

    left_frame = ttk.LabelFrame(paned, text="定位与抗反光采样圆校验预览（绿=直接检出，橙=晶格推算）")
    canvas = tk.Canvas(left_frame, bg="#1e1e1e")
    canvas.pack(fill=tk.BOTH, expand=True)
    canvas.bind("<Configure>", _draw_canvas)
    paned.add(left_frame, weight=5)

    right_frame = ttk.LabelFrame(paned, text="96 孔实测色值 · 三标尺色差（ΔRGB / ΔE76 / ΔE00）与异常质控标记")
    cols = ("well", "typ", "rgb", "hsl", "drgb", "de76", "de00", "flag", "label")
    tree = ttk.Treeview(right_frame, columns=cols, show="headings", height=26)
    headers = [
        ("well", "孔位", 50), ("typ", "类型", 88), ("rgb", "RGB", 98), ("hsl", "H/S/L", 82),
        ("drgb", "空洞ΔRGB", 72), ("de76", "ΔE76", 60), ("de00", "ΔE00", 60),
        ("flag", "质控状态", 130), ("label", "标签文本", 210),
    ]
    for cid, h_txt, wd in headers:
        tree.heading(cid, text=h_txt)
        tree.column(cid, width=wd, anchor=tk.CENTER if cid != "label" else tk.W)
    ysb = ttk.Scrollbar(right_frame, orient=tk.VERTICAL, command=tree.yview)
    tree.configure(yscrollcommand=ysb.set)
    tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
    ysb.pack(side=tk.RIGHT, fill=tk.Y)
    paned.add(right_frame, weight=6)

    status_bar = ttk.Label(root, textvariable=status_var, relief=tk.SUNKEN, anchor=tk.W, padding=(8, 4))
    status_bar.pack(side=tk.BOTTOM, fill=tk.X)
    root.mainloop()


# ==============================================================================
# 六、CLI 命令行入口（供 Antigravity 与 DeepSeek 执行器脚本化调用）
# ==============================================================================

def main():
    if len(sys.argv) == 1 or "--gui" in sys.argv:
        launch_gui()
        return

    if "--self-test" in sys.argv:
        res = run_self_test()
        print(json.dumps(res, ensure_ascii=False))
        return

    ap = argparse.ArgumentParser(
        prog="broad_table_v2.exe",
        description="96 孔板显色图像识别、光照色差消除与批量打标签工具（GUI + CLI 一体版）",
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_s = sub.add_parser("single", help="处理单张孔板原图并导出 xlsx + 2192×1108 标签图 PNG")
    p_s.add_argument("--image", "-i", required=True, help="输入原图路径")
    p_s.add_argument("--out-dir", "-o", required=True, help="输出目录路径")
    p_s.add_argument("--plate-id", "-p", default=None, help="指定板号（如 M1/P3/B2/B34/P1..P8；缺省按文件名推断）")
    p_s.add_argument("--template", "-t", default=None, help="可选，自定义标签模板 xlsx 路径")
    p_s.add_argument("--frac", type=float, default=0.28, help="中心圆取色半径占孔距比例，默认 0.28")
    p_s.add_argument("--no-vis", action="store_true", help="不输出原图定位校验图")
    p_s.add_argument("--verbose", "-v", action="store_true")

    p_b = sub.add_parser("batch", help="批量处理整个目录或 manifest 清单的多张孔板原图")
    p_b.add_argument("--input-dir", "-d", default=None, help="输入原图文件夹")
    p_b.add_argument("--manifest", "-m", default=None, help="可选 JSON 清单：{filename: plate_id} 或 [{image, plate_id}]")
    p_b.add_argument("--out-dir", "-o", required=True, help="批量输出根目录")
    p_b.add_argument("--template", "-t", default=None, help="可选，自定义标签模板 xlsx 路径")
    p_b.add_argument("--no-vis", action="store_true", help="不输出定位校验图")
    p_b.add_argument("--verbose", "-v", action="store_true")

    p_t = sub.add_parser("init-templates", help="导出内置 11 块板（后续 4 新板 + 纠偏版 P1~P8）真实标签模板 xlsx")
    p_t.add_argument("--out", "-o", required=True, help="模板 xlsx 输出路径")

    args = ap.parse_args()
    if args.cmd == "init-templates":
        out_p = save_templates_xlsx(args.out)
        print(json.dumps({"ok": True, "template_xlsx": os.path.abspath(out_p)}, ensure_ascii=False))
    elif args.cmd == "single":
        res = process_single_plate(
            args.image, args.out_dir, plate_id=args.plate_id,
            template_xlsx=args.template, save_vis=not args.no_vis,
            frac=args.frac, verbose=args.verbose,
        )
        res.pop("records", None)
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "batch":
        manifest_map = {}
        imgs = []
        if args.manifest:
            with open(args.manifest, encoding="utf-8-sig") as f:
                m_data = json.load(f)
            if isinstance(m_data, dict):
                for k, v in m_data.items():
                    manifest_map[k] = v
                    if os.path.exists(k):
                        imgs.append(k)
            elif isinstance(m_data, list):
                for it in m_data:
                    imgs.append(it["image"])
                    manifest_map[it["image"]] = it["plate_id"]
        if args.input_dir:
            for ext in ("*.jpg", "*.jpeg", "*.png"):
                imgs.extend(sorted(glob.glob(os.path.join(args.input_dir, ext))))
        imgs = list(dict.fromkeys(imgs))
        if not imgs:
            raise SystemExit("未找到待处理图片，请检查 --input-dir 或 --manifest")
        rep = process_batch(
            imgs, args.out_dir, template_xlsx=args.template,
            manifest_map=manifest_map, save_vis=not args.no_vis, verbose=args.verbose,
        )
        print(json.dumps(rep, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
