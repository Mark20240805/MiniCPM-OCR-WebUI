#!/usr/bin/env python3
"""MiniCPM-OCR 整合包 WebUI + 本机 API 服务。

纯 Python 标准库 + Pillow,无其他第三方依赖。
  · /                中文图形界面
  · /api/health      两个推理服务健康状态
  · /api/ocr         图片 → MiniCPM-OCR-1.0 识别(文字/表格/公式/印章/图表/KIE)
  · /api/score       原图 + 候选文本 → Jev 渲染后评分(0~1)
  · /api/pipeline    识别 + 评分 一条龙
  · /api/sample      生成内置示例图(自检用)

说明:Jev 评分需要"原图 + 候选渲染图"两路输入。本包用 Pillow 把候选文本
排版成图片(Windows 系统字体),与 OpenBMB 官方 Chromium 渲染器排版有差异,
分数绝对值会略有偏移,但相对排序稳定,作质量参考足够用。
"""

from __future__ import annotations

import argparse
import base64
import io
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import urllib.parse
import xml.etree.ElementTree as ET
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
from PIL import Image, ImageDraw, ImageFont, ImageFilter, ImageOps


def _safe_stdio() -> None:
    """非中文 locale 的 Windows 上打印中文会抛 UnicodeEncodeError,这里兜底。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            if stream is None:
                continue
            if stream.isatty():
                stream.reconfigure(errors="replace")
            else:
                stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


_safe_stdio()

try:
    import pypdfium2 as pdfium  # PDF 页面渲染(BSD/Apache,宽松许可)
except ImportError:
    pdfium = None

try:
    import openpyxl  # 导出 Excel
except ImportError:
    openpyxl = None

try:
    from docx import Document  # 导出 Word
except ImportError:
    Document = None

NVIDIA_SMI = shutil.which("nvidia-smi")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUTPUTS = os.path.join(BASE_DIR, "outputs")

OCR_PORT = os.environ.get('MINICPM_OCR_PORT', '18500')
JEV_PORT = os.environ.get('MINICPM_JEV_PORT', '18510')
CTL_PORT = os.environ.get('MINICPM_CTL_PORT', '18999')
IDLE_ENABLED = os.environ.get('MINICPM_IDLE_ENABLED', '0') == '1'
IDLE_SECONDS = max(10, min(3600, int(os.environ.get('MINICPM_IDLE_SECONDS', '300') or '300')))
_IDLE_TARGETS = [t.strip() for t in
                 os.environ.get('MINICPM_IDLE_TARGETS', 'ocr,jev').split(',')
                 if t.strip() in ('ocr', 'jev')]


def _ocr_url() -> str:
    return f"http://127.0.0.1:{OCR_PORT}"


def _jev_url() -> str:
    return f"http://127.0.0.1:{JEV_PORT}"


# ────────────────────── 引擎空闲休眠 / 按需唤醒 ──────────────────────
_last_activity = time.time()
_engines_loaded = True  # 启动时引擎已由 launcher 加载


def touch_activity() -> None:
    global _last_activity
    _last_activity = time.time()


def _ctl_post(path: str, payload: dict, timeout: float = 30) -> dict:
    try:
        return _post_json(f"http://127.0.0.1:{CTL_PORT}{path}", payload, timeout=timeout)
    except Exception:
        return {"ok": False}


def _engine_alive(name: str) -> bool:
    port = OCR_PORT if name == "ocr" else JEV_PORT
    return _get_json(f"http://127.0.0.1:{port}/health", timeout=1.0) is not None


_WAKE_LOCK = threading.Lock()


def ensure_engine(name: str) -> str:
    """确保引擎已加载;已休眠则唤醒并返回其当前端口。"""
    global OCR_PORT, JEV_PORT, _engines_loaded
    if name not in ("ocr", "jev"):
        return name
    if _engine_alive(name):
        touch_activity()
        return OCR_PORT if name == "ocr" else JEV_PORT
    # 唤醒(阻塞等待模型重新加载);加锁避免并发请求重复启动引擎
    with _WAKE_LOCK:
        if _engine_alive(name):  # 双重检查:可能已被其他线程唤醒
            touch_activity()
            return OCR_PORT if name == "ocr" else JEV_PORT
        r = _ctl_post("/wake", {"name": name}, timeout=600)
        if not (r.get("ok") and r.get("port")):
            raise RuntimeError(
                r.get("error") or f"{name} 引擎唤醒失败;请确认启动器窗口未关闭后重试")
        if name == "ocr":
            OCR_PORT = str(r["port"])
        else:
            JEV_PORT = str(r["port"])
        _engines_loaded = True
        touch_activity()
    return OCR_PORT if name == "ocr" else JEV_PORT


def _idle_loop() -> None:
    """空闲休眠后台线程:超过阈值无请求 → 通知 launcher 卸载引擎释放显存。"""
    global _engines_loaded
    while True:
        time.sleep(10)
        try:
            if not IDLE_ENABLED:
                continue
            if time.time() - _last_activity < IDLE_SECONDS:
                continue
            alive_targets = [n for n in _IDLE_TARGETS if _engine_alive(n)]
            if not alive_targets:
                _engines_loaded = False
                continue
            for name in alive_targets:
                _ctl_post("/unload", {"name": name}, timeout=15)
            # targets 可能只配置了一个引擎:另一个仍常驻时不能把全局状态置 False
            _engines_loaded = any(_engine_alive(n) for n in ("ocr", "jev"))
        except Exception:
            pass

TASK_PROMPTS = {
    "text": "Text Recognition:",
    "table": "Table Recognition:",
    "formula": "Formula Recognition:",
    "seal": "Seal Recognition:",
    "chart": "Chart to Table:",
}

MAX_BODY = 64 * 1024 * 1024  # 64MB
MAX_CAND_CHARS = 50_000       # 单个评分候选文本上限
MAX_EXPORT_CHARS = 2_000_000  # 导出文本上限
MAX_IMAGE_PIXELS = 60_000_000  # 6000 万像素,防止超大图片解压炸弹
Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS

# 本机服务间通信一律绕过系统代理(用户机器上可能设置 http_proxy,
# 代理会拦截 127.0.0.1 请求并返回 502)
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


# ────────────────────────── HTTP 工具 ──────────────────────────

def _post_json(url: str, payload: dict, timeout: float = 300) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url, data=data, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = e.read().decode("utf-8", errors="replace")[:2000]
        except Exception:
            pass
        raise RuntimeError(f"上游 {url} 返回 HTTP {e.code}: {detail}") from None
    except urllib.error.URLError as e:
        raise RuntimeError(f"无法连接推理服务 {url}({e.reason});请从整合包启动器启动") from None


def _get_json(url: str, timeout: float = 3.0):
    try:
        with _OPENER.open(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def strip_data_url(b64: str) -> str:
    if "," in b64[:64] and b64.strip().startswith("data:"):
        return b64.split(",", 1)[1]
    return b64.strip()


# ────────────────────────── Pillow 渲染 ──────────────────────────

_FONT_PATHS = [
    r"C:\Windows\Fonts\msyh.ttc",     # 微软雅黑
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\simsun.ttc",   # 宋体
    r"C:\Windows\Fonts\arial.ttf",
]
_font_cache: dict[int, object] = {}


def _validate_image_b64(image_b64: str) -> None:
    """只读图片头做尺寸校验;失败给出可读错误,避免超大图把内存/显存打满。"""
    try:
        raw = base64.b64decode(strip_data_url(image_b64))
        with Image.open(io.BytesIO(raw)) as im:
            if im.width * im.height > MAX_IMAGE_PIXELS:
                raise RuntimeError(
                    f"图片像素过大(> {MAX_IMAGE_PIXELS // 10_000} 万像素),请先压缩或裁剪")
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f"图片无法解析: {e}") from None


def _load_font(size: int):
    if size in _font_cache:
        return _font_cache[size]
    font = None
    for p in _FONT_PATHS:
        if os.path.exists(p):
            try:
                font = ImageFont.truetype(p, size)
                break
            except Exception:
                continue
    if font is None:
        font = ImageFont.load_default()
    _font_cache[size] = font
    return font


def _wrap_text(draw, text: str, font, max_w: float) -> list[str]:
    lines: list[str] = []
    for raw in text.split("\n"):
        if raw == "":
            lines.append("")
            continue
        cur = ""
        cur_w = 0.0
        for ch in raw:
            ch_w = draw.textlength(ch, font=font)
            # 逐字累加宽度,避免对整行反复 textlength 导致长文本 O(n²)
            if not cur or cur_w + ch_w <= max_w:
                cur += ch
                cur_w += ch_w
            else:
                lines.append(cur)
                cur = ch
                cur_w = ch_w
        lines.append(cur)
    return lines


def render_text_png(text: str, category: str = "text") -> bytes:
    """把候选文本排版成白底 PNG(文字/公式类)。"""
    font_size = 22
    font = _load_font(font_size)
    margin, width = 28, 900
    max_w = width - margin * 2
    probe = Image.new("RGB", (width, 200))
    d = ImageDraw.Draw(probe)
    lines = _wrap_text(d, text, font, max_w)
    line_h = int(font_size * 1.55)
    height = min(3000, margin * 2 + line_h * max(1, len(lines)))
    img = Image.new("RGB", (width, height), "white")
    d = ImageDraw.Draw(img)
    y = margin
    for ln in lines:
        if y + line_h > height - margin:
            break
        d.text((margin, y), ln, fill=(17, 17, 17), font=font)
        y += line_h
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


_OTSL_CELL = re.compile(r"<(fcel|ecel|lcel|ucel|xcel|bcel)>")


def _parse_otsl(text: str) -> list[list[str]] | None:
    """把 OTSL(<nl> 行 / <fcel> 单元格)粗解析成行列文本;失败返回 None。"""
    if "<nl>" not in text:
        return None
    rows: list[list[str]] = []
    for row in text.split("<nl>"):
        parts = re.split(r"(<(?:fcel|ecel|lcel|ucel|xcel|bcel)>)", row)
        cells: list[str] = []
        cur_tag = None
        for seg in parts:
            m = _OTSL_CELL.fullmatch(seg.strip())
            if m:
                if cur_tag is not None:
                    cells.append("")  # 上一个标签没有内容 → 空单元格
                cur_tag = m.group(1)
            else:
                if cur_tag is None:
                    continue  # 行首散落文本,忽略
                cells.append(seg.strip() if cur_tag == "fcel" else "")
                cur_tag = None
        if cur_tag is not None:
            cells.append("")
        if cells:
            rows.append(cells)
    return rows or None


def _html_rows(text: str) -> list[list[str]] | None:
    """从 HTML <table> 里抽取行列文本(用于渲染)。"""
    rows: list[list[str]] = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", text, re.S | re.I):
        cells = re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)
        cells = [re.sub(r"<[^>]+>", "", c).strip() for c in cells]
        if cells:
            rows.append(cells)
    return rows or None


def _looks_like_otsl(text: str) -> bool:
    return ("<otsl" in text.lower()) or ("<fcel>" in text.lower()) or ("<nl>" in text.lower())


def otsl_to_html(text: str) -> str:
    """OTSL → HTML 表格。

    官方文档明确:Jev 的表格候选必须以 HTML 传输(renderer 不接受其他
    表格标记);且表格类绝对分天然偏低,应以候选间相对比较为准。
    """
    rows = _parse_otsl(text)
    if not rows:
        return text
    out = ["<table>"]
    for r in rows:
        out.append("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>")
    out.append("</table>")
    return "".join(out)


def render_table_png(text: str) -> bytes:
    """表格候选:OTSL/HTML → 画真实网格;都不是则退回纯文本渲染。"""
    rows = None
    if "<table" in text.lower():
        rows = _html_rows(text)
    if not rows and _looks_like_otsl(text):
        rows = _parse_otsl(text)
    if not rows:
        return render_text_png(text, "table")

    ncol = max(len(r) for r in rows)
    rows = [r + [""] * (ncol - len(r)) for r in rows]
    font = _load_font(20)
    small = _load_font(16)
    padx, pady, margin = 12, 10, 24
    col_cap = 300
    probe = Image.new("RGB", (10, 10))
    d = ImageDraw.Draw(probe)

    col_w = [60.0] * ncol
    # 每列宽度 = 列内最长单元格(按换行前的整段测量,超限截到 col_cap)
    for r in rows:
        for i, cell in enumerate(r):
            w = d.textlength(cell, font=font) + padx * 2 if cell else 0
            col_w[i] = min(col_cap, max(col_w[i], w, 60))

    line_h = int(20 * 1.5)
    # 单元格内换行,计算行高
    row_cells: list[list[list[str]]] = []
    row_h: list[int] = []
    for r in rows:
        wrapped_row = []
        h = line_h
        for i, cell in enumerate(r):
            inner_w = col_w[i] - padx * 2
            lines = _wrap_text(d, cell, font, inner_w) if cell else [""]
            wrapped_row.append(lines)
            h = max(h, len(lines) * line_h + pady * 2)
        row_cells.append(wrapped_row)
        row_h.append(h)

    total_w = min(1400, int(sum(col_w)) + margin * 2)
    total_h = min(3000, int(sum(row_h)) + margin * 2)
    img = Image.new("RGB", (total_w, total_h), "white")
    d = ImageDraw.Draw(img)
    y = margin
    x_edges = [margin]
    for w in col_w:
        x_edges.append(x_edges[-1] + w)
    gray = (120, 120, 120)
    for ri, (wrapped, h) in enumerate(zip(row_cells, row_h)):
        x = margin
        for ci, lines in enumerate(wrapped):
            ty = y + pady
            for ln in lines:
                if ty + line_h > y + h:
                    break
                d.text((x + padx, ty), ln, fill=(17, 17, 17), font=font)
                ty += line_h
            x += col_w[ci]
        y += h
        d.line([(margin, y), (min(x_edges[-1], total_w - margin), y)], fill=gray, width=1)
    # 竖线
    y_top, y_bot = margin, min(total_h - margin, y)
    for xe in x_edges:
        if xe <= total_w - margin:
            d.line([(xe, y_top), (xe, y_bot)], fill=gray, width=1)
    d.rectangle([x_edges[0], y_top, min(x_edges[-1], total_w - margin), y_bot],
                outline=gray, width=1)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def render_candidate_png(text: str, category: str) -> bytes:
    if category == "table":
        return render_table_png(text)
    return render_text_png(text, category)


# ────────────────────────── 图片预处理 ──────────────────────────

def _deskew(img: Image.Image, max_angle: int = 15) -> Image.Image:
    """基于水平投影标准差检测倾斜并转正(纯文字行效果最好)。"""
    gray = img.convert("L")
    scale = max(1, gray.width // 600)
    small = gray.resize((gray.width // scale, gray.height // scale))
    best_angle, best_score = 0.0, -1.0
    for angle in range(-max_angle, max_angle + 1):
        try:
            r = small.rotate(angle, resample=Image.BICUBIC, expand=False, fillcolor=255)
        except Exception:
            continue
        a = np.asarray(r, dtype=np.float32)
        m = (a < 128).astype(np.float32)
        if m.sum() < 50:
            continue
        score = m.sum(axis=1).std()
        if score > best_score:
            best_score, best_angle = score, float(angle)
    if abs(best_angle) > 0.4:
        img = img.rotate(best_angle, resample=Image.BICUBIC, expand=True,
                         fillcolor=(255, 255, 255))
    return img


def preprocess_image(img_bytes: bytes, options: dict) -> bytes:
    """预处理图片:EXIF转正 / 去噪 / 对比度增强 / 小图放大 / 倾斜矫正。"""
    img = Image.open(io.BytesIO(img_bytes))
    if img.width * img.height > MAX_IMAGE_PIXELS:
        raise RuntimeError(
            f"图片像素过大(> {MAX_IMAGE_PIXELS // 10_000} 万像素),请先压缩或裁剪")
    img = ImageOps.exif_transpose(img).convert("RGB")
    if options.get("deskew"):
        img = _deskew(img)
    if options.get("denoise"):
        img = img.filter(ImageFilter.MedianFilter(3))
    if options.get("enhance"):
        img = ImageOps.autocontrast(img)
    if options.get("upscale") and max(img.size) < 1200:
        img = img.resize((img.width * 2, img.height * 2), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


# ────────────────────────── 导出 Word / Excel ──────────────────────────

# OTSL 表格标记。表格之外还有正文时必须分段处理,不能整篇只留表格。
_OTSL_TAG = re.compile(r"</?(?:otsl|nl|fcel|ecel|lcel|ucel|xcel|bcel)>", re.I)
_PAGE_MARK = re.compile(r"^<!--\s*第\s*(\d+)\s*页\s*-->\s*$")


def _split_otsl_blocks(text: str) -> list[tuple[bool, str]]:
    """按行把文本切成 (是否表格, 内容) 交替的段,保留表格前后的正文。"""
    blocks: list[tuple[bool, str]] = []
    buf: list[str] = []
    current = False
    for line in text.splitlines():
        is_table = bool(_OTSL_TAG.search(line))
        if is_table != current:
            if buf:
                blocks.append((current, "\n".join(buf)))
                buf = []
            current = is_table
        buf.append(line)
    if buf:
        blocks.append((current, "\n".join(buf)))
    return blocks


def _table_rows_or_none(text: str) -> list[list[str]] | None:
    """OTSL 段 → 行列;异常庞大的表按纯文本保留,避免生成巨型表格。"""
    text = re.sub(r"</?otsl>", "", text, flags=re.I).strip()
    if not text:
        return None
    # 单行表格可能没有 <nl>,补一个空行让 _parse_otsl 能解析(空行会被丢弃)
    if "<nl>" not in text and _OTSL_CELL.search(text):
        text += "<nl>"
    rows = _parse_otsl(text)
    if not rows:
        return None
    if len(rows) > 500 or max(len(r) for r in rows) > 32:
        return None
    return rows


def _plain_to_doc(doc, chunk: str) -> None:
    for line in chunk.splitlines():
        s = line.strip()
        if not s or s == "---":
            continue
        mark = _PAGE_MARK.match(s)
        if mark:
            doc.add_heading(f"第 {mark.group(1)} 页", level=2)
        elif s.startswith("## "):
            doc.add_heading(s[3:], level=1)
        elif s.startswith("# "):
            doc.add_heading(s[2:], level=1)
        elif s.startswith("<!--"):
            continue
        else:
            doc.add_paragraph(s)


def _table_to_doc(doc, text: str) -> bool:
    rows = _table_rows_or_none(text)
    if not rows:
        return False
    ncol = max(len(r) for r in rows)
    table = doc.add_table(rows=len(rows), cols=ncol)
    table.style = "Table Grid"
    for i, r in enumerate(rows):
        for j in range(ncol):
            table.cell(i, j).text = r[j] if j < len(r) else ""
    return True


def export_docx(text: str, task: str) -> bytes:
    if Document is None:
        raise RuntimeError("runtime 内缺少 python-docx")
    doc = Document()
    doc.add_heading("MiniCPM-OCR 识别结果", 0)
    for block in text.split("\n\n---\n\n"):
        block = block.strip()
        if not block:
            continue
        for is_table, chunk in _split_otsl_blocks(block):
            chunk = chunk.strip()
            if not chunk:
                continue
            if not is_table:
                _plain_to_doc(doc, chunk)
                continue
            first = _OTSL_TAG.search(chunk)
            if not first:
                _plain_to_doc(doc, chunk)
                continue
            last = None
            for m in _OTSL_TAG.finditer(chunk):
                last = m
            prefix, suffix = chunk[:first.start()], chunk[last.end():]
            if prefix.strip():
                _plain_to_doc(doc, prefix)
            table_part = chunk[first.start():last.end()]
            if not _table_to_doc(doc, table_part):
                _plain_to_doc(doc, table_part)
            if suffix.strip():
                _plain_to_doc(doc, suffix)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def export_xlsx(text: str, task: str) -> bytes:
    if openpyxl is None:
        raise RuntimeError("runtime 内缺少 openpyxl")
    wb = openpyxl.Workbook()
    ws_text = wb.active
    ws_text.title = "识别结果"
    ws_table = None
    for block in text.split("\n\n---\n\n"):
        block = block.strip()
        if not block:
            continue
        for is_table, chunk in _split_otsl_blocks(block):
            chunk = chunk.strip()
            if not chunk:
                continue
            if not is_table:
                for line in chunk.splitlines():
                    s = line.strip()
                    if s and not s.startswith("<!--") and s != "---":
                        ws_text.append([s])
                continue
            first = _OTSL_TAG.search(chunk)
            if not first:
                continue
            last = None
            for m in _OTSL_TAG.finditer(chunk):
                last = m
            for label, part in (("text", chunk[:first.start()]),
                                ("table", chunk[first.start():last.end()]),
                                ("text", chunk[last.end():])):
                if not part.strip():
                    continue
                rows = _table_rows_or_none(part) if label == "table" else None
                if rows:
                    if ws_table is None:
                        ws_table = wb.create_sheet("表格")
                    for r in rows:
                        ws_table.append(r)
                else:
                    for line in part.splitlines():
                        s = line.strip()
                        if s and not s.startswith("<!--") and s != "---":
                            ws_text.append([s])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ────────────────────────── GPU 监控 ──────────────────────────

def gpu_info() -> dict:
    if not NVIDIA_SMI:
        return {"available": False}
    try:
        out = subprocess.run(
            [NVIDIA_SMI,
             "--query-gpu=memory.used,memory.total,temperature.gpu,utilization.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
            creationflags=0x08000000,
        ).stdout.strip().splitlines()
        if out:
            p = [x.strip() for x in out[0].split(",")]
            used = int(float(p[0]))
            total = int(float(p[1]))
            return {
                "available": True,
                "memory_used_mb": used,
                "memory_total_mb": total,
                "memory_pct": round(used / total * 100, 1) if total else 0,
                "temperature_c": float(p[2]) if len(p) > 2 and p[2] else None,
                "utilization_pct": float(p[3]) if len(p) > 3 and p[3] else None,
            }
    except Exception:
        pass
    return {"available": False}


# ────────────────────────── 推理调用 ──────────────────────────

def build_prompt(task: str, custom_prompt: str = "", kie_fields: str = "") -> str:
    if task == "custom" and custom_prompt.strip():
        return custom_prompt.strip()
    if task == "kie" and kie_fields.strip():
        names = [f.strip() for f in re.split(r"[,，、;\s]+", kie_fields) if f.strip()]
        if names:
            quoted = ", ".join(f'"{n}"' for n in names)
            keys = ", ".join(f'"{n}"' for n in names)
            return (f"Extract the {quoted}. Format the output as a JSON object "
                    f'with keys: {keys}. If an item is not in the image, use "###".')
    return TASK_PROMPTS.get(task, TASK_PROMPTS["text"])


def call_ocr(image_b64: str, prompt: str, max_tokens: int = 2048) -> tuple[str, dict]:
    _validate_image_b64(image_b64)
    touch_activity()
    port = ensure_engine("ocr")
    body = {
        "model": "minicpm-ocr",
        "messages": [{
            "role": "user",
            "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64," + image_b64}},
            ],
        }],
        "temperature": 0,
        "max_tokens": max_tokens,
        "stream": False,
    }
    t0 = time.time()
    data = _post_json(f"http://127.0.0.1:{port}/v1/chat/completions", body, timeout=300)
    elapsed = time.time() - t0
    choice = (data.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    content = msg.get("content") or ""
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S).strip()
    meta = {
        "elapsed": round(elapsed, 2),
        "finish_reason": choice.get("finish_reason"),
        "usage": data.get("usage"),
    }
    return content, meta


def _extract_score(obj) -> float | None:
    """从 /v1/systemone 响应里递归找第一个数值(概率)。"""
    if isinstance(obj, bool):
        return None
    if isinstance(obj, (int, float)):
        return float(obj)
    if isinstance(obj, dict):
        for v in obj.values():
            s = _extract_score(v)
            if s is not None:
                return s
    if isinstance(obj, list):
        for v in obj:
            s = _extract_score(v)
            if s is not None:
                return s
    return None


# ────────────────────── PDF / Word 处理 ──────────────────────

def pdf_pages_to_png(pdf_bytes: bytes, dpi: int = 150,
                     max_pages: int = 30) -> tuple[list[tuple[int, bytes]], int]:
    """PDF → 逐页 PNG。返回 [(页码, png字节)], 总页数。"""
    if pdfium is None:
        raise RuntimeError("runtime\\ 内缺少 pypdfium2,请运行 setup_download.py 重新获取")
    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        total = len(doc)
        if total == 0:
            raise RuntimeError("这个 PDF 没有可识别的页面")
        scale = dpi / 72.0
        pages = []
        for i in range(min(total, max_pages)):
            bitmap = doc[i].render(scale=scale)
            img = bitmap.to_pil()
            bitmap.close()
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            pages.append((i + 1, buf.getvalue()))
        return pages, total
    finally:
        doc.close()


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_para_text(p) -> str:
    return "".join(t.text or "" for t in p.iter(f"{_W}t"))


def _docx_para_style(p) -> str:
    ps = p.find(f"{_W}pPr/{_W}pStyle")
    if ps is not None:
        return (ps.get(f"{_W}val") or "").lower()
    return ""


def docx_to_markdown(docx_bytes: bytes, ocr_embedded: bool = True,
                     max_embed_images: int = 10) -> tuple[str, int]:
    """docx → Markdown:正文/表格直接抽取;内嵌图片走 OCR。返回 (md, 已OCR图片数)。"""
    md: list[str] = []
    ocr_parts: list[str] = []
    with zipfile.ZipFile(io.BytesIO(docx_bytes)) as z:
        try:
            doc_info = z.getinfo("word/document.xml")
        except KeyError:
            raise RuntimeError("这不是有效的 .docx(找不到 word/document.xml)") from None
        if doc_info.file_size > 20 * 1024 * 1024:
            raise RuntimeError("Word 文档主体过大(>20MB),请拆分后再试")
        root = ET.fromstring(z.read("word/document.xml"))
        body = root.find(f"{_W}body")
        if body is None:
            raise RuntimeError("这不是有效的 .docx(找不到文档主体)")
        for el in body:
            if el.tag == f"{_W}p":
                txt = _docx_para_text(el).strip()
                if not txt:
                    continue
                m = re.match(r"heading(\d)", _docx_para_style(el))
                md.append(("#" * int(m.group(1)) + " " + txt) if m else txt)
            elif el.tag == f"{_W}tbl":
                rows_md = []
                ncols = 0
                for tr in el.findall(f"{_W}tr"):
                    cells = []
                    for tc in tr.findall(f"{_W}tc"):
                        cell_txt = " ".join(
                            _docx_para_text(p).strip()
                            for p in tc.findall(f"{_W}p")
                            if _docx_para_text(p).strip())
                        cells.append(cell_txt.replace("|", "\\|").replace("\n", " "))
                    ncols = max(ncols, len(cells))
                    rows_md.append("| " + " | ".join(cells) + " |")
                if rows_md:
                    rows_md.insert(1, "|" + " --- |" * max(1, ncols))
                    md.append("\n".join(rows_md))  # 表格行必须连续,不能按段落空行分隔
        if ocr_embedded:
            media = sorted(n for n in z.namelist()
                           if n.lower().startswith("word/media/")
                           and re.search(r"\.(png|jpe?g|bmp|webp)$", n, re.I))
            idx = 0
            for name in media:
                if idx >= max_embed_images:
                    md.append(f"(还有 {len(media) - idx} 张内嵌图片未识别,已达上限)")
                    break
                try:
                    if z.getinfo(name).file_size > 20 * 1024 * 1024:
                        continue  # 跳过超大内嵌媒体
                    data = z.read(name)
                    img = Image.open(io.BytesIO(data))
                    if img.width * img.height > MAX_IMAGE_PIXELS:
                        continue  # 跳过超大内嵌图,避免解压炸弹
                    img = img.convert("RGB")
                    if img.width < 80 or img.height < 80:
                        continue  # 跳过图标/装饰小图
                    buf = io.BytesIO()
                    img.save(buf, "PNG")
                    text, _meta = call_ocr(base64.b64encode(buf.getvalue()).decode(),
                                           TASK_PROMPTS["text"])
                    idx += 1
                    ocr_parts.append(
                        f"### 内嵌图片 {idx}({name.rsplit('/', 1)[-1]})\n\n{text}")
                except Exception:
                    continue
            if ocr_parts:
                md.append("---\n\n# 文档内嵌图片识别\n\n" + "\n\n".join(ocr_parts))
    if not md:
        raise RuntimeError("文档里没有抽取到文字内容(可能是扫描版 PDF 转的 Word,"
                           "请把扫描页直接按图片识别)")
    return "\n\n".join(md), len(ocr_parts)


def call_jev(orig_b64: str, render_b64: str, ocr_text: str) -> tuple[dict, float | None]:
    touch_activity()
    port = ensure_engine("jev")
    body = {
        "state": ocr_text,
        "files": [
            "data:image/png;base64," + orig_b64,
            "data:image/png;base64," + render_b64,
        ],
        "questions": {"q": {"type": "noul"}},
    }
    t0 = time.time()
    data = _post_json(f"http://127.0.0.1:{port}/v1/systemone", body, timeout=120)
    elapsed = time.time() - t0
    answers = data.get("answers")
    score = _extract_score(answers.get("q") if isinstance(answers, dict) else None)
    if score is None:
        score = _extract_score(answers)
    data["_elapsed_sec"] = round(elapsed, 2)
    return data, score


# ────────────────────── PDF 大文件任务制(后台逐页+进度+可取消) ──────────────────────

JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
PDF_PAGE_HARD_CAP = 500
MAX_RUNNING_JOBS = 2  # 同时运行的 PDF 任务上限:多标签页 / 局域网连点时不至于堆满内存


class JobBusy(RuntimeError):
    """已达 PDF 任务并发上限,新任务应被拒绝(HTTP 429)。"""


def parse_page_spec(spec: str, total: int, limit: int | None = None) -> list[int] | None:
    """解析页码写法 '1-10,15,20-22' → 升序页号列表;空/全部 → None。

    limit: 最多收集多少个页号,防止恶意的超大范围(如 1-999999999)耗尽内存。
    """
    spec = (spec or "").strip().lower()
    if not spec or spec in ("all", "全部", "*"):
        return None
    pages: set[int] = set()
    max_take = max(0, min(total, limit if limit is not None else total))
    for part in re.split(r"[,，;；\s]+", spec):
        if not part or len(pages) >= max_take:
            continue
        m = re.match(r"^(\d+)-(\d+)$", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                a, b = b, a
            a, b = max(1, a), min(total, b)
            for p in range(a, b + 1):
                if len(pages) >= max_take:
                    break
                pages.add(p)
        elif part.isdigit():
            p = int(part)
            if 1 <= p <= total:
                pages.add(p)
        else:
            raise RuntimeError(f"页码格式不对: {part}(示例: 1-10,15,20-22)")
    result = sorted(pages)
    if not result:
        raise RuntimeError("页码范围为空,或全部超出了 PDF 页数")
    return result[:max_take]


def _pdf_job_worker(job: dict) -> None:
    """后台线程:逐页渲染 + OCR;每页完成即更新计数并增量落盘。"""
    try:
        doc = pdfium.PdfDocument(job["pdf_bytes"])
        job["pdf_bytes"] = b""  # 文档已打开,释放原始 PDF 字节,避免完成任务长期占用内存
        try:
            real_total = len(doc)
            job["total"] = real_total
            job["process_total"] = len(job["page_list"])
            scale = job["dpi"] / 72.0
            merged: list[str] = []
            out_path = os.path.join(OUTPUTS, job["id"] + ".md")
            consec_fail = 0
            for idx, pno in enumerate(job["page_list"]):
                if job["cancel"]:
                    job["status"] = "cancelled"
                    break
                job["current"] = pno
                bitmap = doc[pno - 1].render(scale=scale)
                img = bitmap.to_pil()
                bitmap.close()
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                b64 = base64.b64encode(buf.getvalue()).decode()
                t0 = time.time()
                try:
                    text, meta = call_ocr(b64, job["prompt"])
                    if meta.get("finish_reason") == "length":
                        text += "\n\n⚠ 本页输出被截断"
                    consec_fail = 0
                except Exception as e:
                    text = f"(第 {pno} 页识别失败: {e})"
                    consec_fail += 1
                    if consec_fail >= 3:
                        # 推理服务连续失联,中止任务而不是烧完剩余页
                        job["pages"].append({"page": pno, "text": text,
                                             "elapsed": round(time.time() - t0, 2)})
                        merged.append(f"<!-- 第 {pno} 页 -->\n\n{text}")
                        job["done"] = idx + 1
                        job["status"] = "error"
                        job["error"] = ("推理服务连续失联,任务已中止;"
                                        "请确认启动窗口未关闭后重试")
                        break
                rec = {"page": pno, "text": text,
                       "elapsed": round(time.time() - t0, 2)}
                job["pages"].append(rec)
                merged.append(f"<!-- 第 {pno} 页 -->\n\n{text}")
                with JOBS_LOCK:
                    job["done"] = idx + 1
                    job["elapsed"] = round(time.time() - job["t0"], 2)
                try:  # 增量落盘:中途出问题也有已完成部分
                    os.makedirs(OUTPUTS, exist_ok=True)
                    with open(out_path, "w", encoding="utf-8") as f:
                        f.write("\n\n---\n\n".join(merged))
                except Exception:
                    pass
            if job["status"] == "running":
                job["status"] = "done"
            job["text"] = "\n\n---\n\n".join(
                f"<!-- 第 {p['page']} 页 -->\n\n{p['text']}" for p in job["pages"])
        finally:
            doc.close()
    except Exception as e:
        job["pdf_bytes"] = b""
        job["status"] = "error"
        job["error"] = str(e)


def _start_pdf_job(pdf_bytes: bytes, prompt: str, dpi: int, max_pages: int,
                   pages_spec: str | None = None) -> dict:
    if pdfium is None:
        raise RuntimeError("runtime\\ 内缺少 pypdfium2,请运行 setup_download.py 重新获取")
    doc = pdfium.PdfDocument(pdf_bytes)
    try:
        total = len(doc)
        if total == 0:
            raise RuntimeError("这个 PDF 没有可识别的页面")
    finally:
        doc.close()
    max_pages = max(1, min(PDF_PAGE_HARD_CAP, max_pages))
    all_pages = list(range(1, min(total, max_pages) + 1))
    if pages_spec:
        selected = parse_page_spec(pages_spec, total, limit=max_pages)
        page_list = (selected if selected is not None else all_pages)[:max_pages]
    else:
        page_list = all_pages
    # 秒级时间戳在并发/连点时会重名,追加随机后缀避免任务互相覆盖
    job_id = time.strftime("pdf-%Y%m%d-%H%M%S") + "-" + secrets.token_hex(2)
    job = {
        "id": job_id, "status": "running", "pdf_bytes": pdf_bytes,
        "prompt": prompt, "dpi": dpi, "max_pages": max_pages,
        "total": total, "page_list": page_list, "process_total": len(page_list),
        "done": 0, "current": 0, "pages": [], "text": "",
        "cancel": False, "error": None,
        "t0": time.time(), "elapsed": 0.0,
        "file": os.path.join(OUTPUTS, job_id + ".md"),
    }
    with JOBS_LOCK:
        running = sum(1 for v in JOBS.values() if v["status"] == "running")
        if running >= MAX_RUNNING_JOBS:
            raise JobBusy(f"已有 {running} 个 PDF 任务在跑,请等其中一个完成或先取消再试")
        # 只保留最近 12 个已结束的任务,防止内存增长
        finished = sorted((k for k, v in JOBS.items() if v["status"] != "running"),
                          key=lambda k: JOBS[k]["t0"])
        for k in finished[:-12]:
            JOBS.pop(k, None)
        JOBS[job_id] = job
    threading.Thread(target=_pdf_job_worker, args=(job,), daemon=True).start()
    return job


def _job_public(job: dict) -> dict:
    return {
        "job_id": job["id"], "status": job["status"],
        "total": job["total"], "process_total": job["process_total"],
        "done": job["done"], "current": job["current"],
        "elapsed": job["elapsed"], "error": job["error"],
        "file": os.path.basename(job["file"]),  # 不向局域网客户端暴露服务器绝对路径
    }


# ────────────────────────── 示例图 ──────────────────────────

def make_sample_png() -> bytes:
    font_t = _load_font(26)
    font_b = _load_font(20)
    img = Image.new("RGB", (760, 420), "white")
    d = ImageDraw.Draw(img)
    d.text((40, 30), "示例文档 Sample Invoice", fill=(17, 17, 17), font=font_t)
    d.text((40, 80), "Invoice No: 2026-1114-008", font=font_b, fill=(17, 17, 17))
    d.text((40, 110), "Date: 2026-11-14", font=font_b, fill=(17, 17, 17))
    d.text((40, 140), "Total amount: EUR 1,284.50", font=font_b, fill=(17, 17, 17))
    d.text((40, 170), "Company: Great Wall Trading Co., Ltd.", font=font_b, fill=(17, 17, 17))
    # 小表格(列宽保证文字不重叠: 40|60-300|300-420|420-640)
    x0, y0, x1 = 40, 230, 640
    rows = [("", "Item", "Qty", "Price"),
            ("", "USB-C Cable 1m", "3", "EUR 12.90"),
            ("", "65W Charger", "1", "EUR 39.90"),
            ("", "Mechanical Keyboard", "1", "EUR 205.90")]
    rh = 34
    col_x = [40, 60, 300, 420, 640]
    gray = (130, 130, 130)
    for i, r in enumerate(rows):
        yy = y0 + i * rh
        for ci in range(1, len(col_x)):
            d.text((col_x[ci] + 8, yy + 8), r[ci - 1] if ci - 1 < len(r) else "",
                   font=font_b, fill=(17, 17, 17))
        d.line([(x0, yy + rh), (x1, yy + rh)], fill=gray, width=1)
    for xe in col_x:
        d.line([(xe, y0), (xe, y0 + rh * len(rows))], fill=gray, width=1)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


# ────────────────────────── 页面 ──────────────────────────

from pathlib import Path
try:
    INDEX_HTML = (Path(__file__).resolve().parent / "index.html").read_text(encoding="utf-8")
except OSError as e:
    INDEX_HTML = ("<!doctype html><meta charset='utf-8'><title>MiniCPM-OCR</title>"
                  "<h1>缺少 app/index.html</h1><p>请重新解压完整仓库,或从 GitHub 重新下载。</p>"
                  f"<pre>{e}</pre>")



# ────────────────────────── HTTP Handler ──────────────────────────

class Handler(BaseHTTPRequestHandler):
    server_version = "MiniCPM-OCR-Pack/1.0"

    def log_message(self, fmt, *args):
        print(f"[WebUI] {fmt % args}", flush=True)

    def _send(self, code: int, body: bytes, ctype: str):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _host_ok(self) -> bool:
        """只接受 localhost / IP 字面量,阻止 DNS rebinding 借域名访问本机服务。"""
        host = (self.headers.get("Host") or "").strip()
        if not host:
            return False
        if host.startswith("["):  # [::1]:18800
            name = host[1:host.find("]")] if "]" in host else host
        else:
            name = host.rsplit(":", 1)[0]
        if name.lower() == "localhost":
            return True
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            return False

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n < 0:
            raise RuntimeError("Content-Length 非法")
        if n > MAX_BODY:
            raise RuntimeError("请求体过大(>64MB)")
        raw = self.rfile.read(n) if n else b"{}"
        return json.loads(raw.decode("utf-8"))

    def do_GET(self):
        if not self._host_ok():
            self._json({"error": "forbidden: host"}, 403)
            return
        u = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(u.query)
        if u.path == "/":
            self._send(200, INDEX_HTML.encode("utf-8"), "text/html; charset=utf-8")
        elif u.path == "/api/health":
            ocr = _get_json(_ocr_url() + "/health") or {}
            jev = _get_json(_jev_url() + "/health") or {}
            self._json({
                "ocr": ocr.get("status") == "ok",
                "jev": jev.get("status") == "ok",
                "ocr_port": OCR_PORT,
                "jev_port": JEV_PORT,
                "webui_port": self.server.server_address[1],
                "idle_enabled": IDLE_ENABLED,
                "idle_seconds": IDLE_SECONDS,
            })
        elif u.path == "/api/sample":
            self._json({"image_b64": base64.b64encode(make_sample_png()).decode()})
        elif u.path == "/api/gpu":
            self._json(gpu_info())
        elif u.path == "/api/pdf/status":
            job = JOBS.get((qs.get("job_id") or [""])[0])
            if not job:
                self._json({"error": "任务不存在"}, 404)
            else:
                self._json(_job_public(job))
        elif u.path == "/api/pdf/result":
            job = JOBS.get((qs.get("job_id") or [""])[0])
            if not job:
                self._json({"error": "任务不存在"}, 404)
            else:
                out = _job_public(job)
                out.update({"text": job["text"], "pages": job["pages"]})
                self._json(out)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._host_ok():
            self._json({"error": "forbidden: host"}, 403)
            return
        # 防跨站请求伪造:浏览器跨站 POST 会带 Origin,只放行同源
        # (本机脚本/curl 不带 Origin,不受影响;局域网访问时与本机 Host 一致)
        origin = self.headers.get("Origin")
        if origin:
            host = (self.headers.get("Host") or "").strip().lower()
            o = urllib.parse.urlparse(origin)
            if o.scheme not in ("http", "https") or o.netloc.lower() != host:
                self._json({"error": "forbidden: cross-origin request"}, 403)
                return
        try:
            body = self._read_json()
            if self.path == "/api/ocr":
                self._json(self.api_ocr(body))
            elif self.path == "/api/score":
                self._json(self.api_score(body))
            elif self.path == "/api/pipeline":
                self._json(self.api_pipeline(body))
            elif self.path == "/api/export":
                self._json(self.api_export(body))
            elif self.path == "/api/pdf/start":
                b64 = strip_data_url(body.get("file_b64") or "")
                if not b64:
                    raise RuntimeError("缺少 file_b64(PDF)")
                prompt = build_prompt(body.get("task", "text"),
                                      body.get("custom_prompt", ""),
                                      body.get("kie_fields", ""))
                dpi = max(96, min(220, int(body.get("dpi", 150))))
                max_pages = int(body.get("max_pages", PDF_PAGE_HARD_CAP))
                pages_spec = body.get("pages") or None
                job = _start_pdf_job(base64.b64decode(b64), prompt, dpi, max_pages,
                                     pages_spec=pages_spec)
                self._json(_job_public(job))
            elif self.path == "/api/pdf/cancel":
                job = JOBS.get(body.get("job_id") or "")
                if not job:
                    self._json({"error": "任务不存在"}, 404)
                else:
                    job["cancel"] = True
                    self._json({"ok": True, "status": job["status"]})
            else:
                self._json({"error": "not found"}, 404)
        except JobBusy as e:
            self._json({"error": str(e)}, 429)
        except Exception as e:
            self._json({"error": str(e)}, 500)

    # ---- 业务 ----
    def api_ocr(self, body: dict) -> dict:
        prompt = build_prompt(body.get("task", "text"),
                              body.get("custom_prompt", ""), body.get("kie_fields", ""))
        file_b64 = body.get("file_b64")
        filename = (body.get("filename") or "").lower().strip()
        if file_b64:
            raw = base64.b64decode(strip_data_url(file_b64))
            if filename.endswith(".pdf"):
                return self.api_ocr_pdf(raw, prompt, body)
            if filename.endswith(".docx"):
                return self.api_ocr_docx(raw)
            if filename.endswith(".doc"):
                raise RuntimeError("暂不支持老版 .doc:请先在 Word 里『另存为 .docx』再上传")
            # 其他后缀一律当图片处理
            body = {**body, "image_b64": base64.b64encode(raw).decode()}
        b64 = strip_data_url(body.get("image_b64") or "")
        if not b64:
            raise RuntimeError("缺少图片或文件(file_b64 / image_b64)")
        pre = body.get("preprocess")
        if isinstance(pre, dict) and any(pre.values()):
            b64 = base64.b64encode(
                preprocess_image(base64.b64decode(b64), pre)).decode()
        text, meta = call_ocr(b64, prompt)
        if meta.get("finish_reason") == "length":
            text += "\n\n⚠ 输出可能被截断(max_tokens);可在 config.json 增大 ctx 或联系调整。"
        return {"text": text, "kind": "image", **meta}

    def api_ocr_pdf(self, raw: bytes, prompt: str, body: dict) -> dict:
        dpi = max(96, min(220, int(body.get("dpi", 150))))
        max_pages = max(1, min(100, int(body.get("max_pages", 30))))
        pages, total = pdf_pages_to_png(raw, dpi=dpi, max_pages=max_pages)
        t0 = time.time()
        results, merged = [], []
        for pno, png in pages:
            b64 = base64.b64encode(png).decode()
            try:
                text, meta = call_ocr(b64, prompt)
                if meta.get("finish_reason") == "length":
                    text += "\n\n⚠ 本页输出被截断"
            except Exception as e:
                text, meta = f"(第 {pno} 页识别失败: {e})", {"elapsed": None}
            results.append({"page": pno, "text": text, "elapsed": meta.get("elapsed")})
            merged.append(f"<!-- 第 {pno} 页 -->\n\n{text}")
        return {
            "kind": "pdf",
            "text": "\n\n---\n\n".join(merged),
            "pages": results,
            "total_pages": total,
            "processed_pages": len(pages),
            "truncated": total > len(pages),
            "elapsed": round(time.time() - t0, 2),
            "finish_reason": "stop",
        }

    def api_ocr_docx(self, raw: bytes) -> dict:
        t0 = time.time()
        text, n_img = docx_to_markdown(raw)
        return {
            "kind": "docx",
            "text": text,
            "embedded_images_ocr": n_img,
            "elapsed": round(time.time() - t0, 2),
            "finish_reason": "stop",
        }

    def _score_one(self, b64: str, text: str, cat: str) -> dict:
        orig = text
        converted = False
        if cat == "table" and "<table" not in text.lower() and _looks_like_otsl(text):
            converted = True
            text = otsl_to_html(text)
        render_png = render_candidate_png(text, cat)
        render_b64 = base64.b64encode(render_png).decode()
        raw, score = call_jev(b64, render_b64, text)
        verdict = None
        if isinstance(raw.get("verdicts"), list) and raw["verdicts"]:
            verdict = raw["verdicts"][0]
        elif isinstance(raw.get("verdict"), str):
            verdict = raw["verdict"]
        elif isinstance(raw.get("answers"), dict):
            v = raw["answers"].get("q")
            if isinstance(v, dict) and isinstance(v.get("verdict"), str):
                verdict = v["verdict"]
        return {
            "candidate": orig,
            "score": score,
            "verdict": verdict,
            "raw": raw,
            "render_image_b64": render_b64,
            "elapsed": raw.pop("_elapsed_sec", None),
            "otsl_converted": converted,
        }

    def api_score(self, body: dict) -> dict:
        """Jev 评分。支持单候选(ocr_text)或多候选(candidates 列表,官方 best-of-N 用法)。"""
        b64 = strip_data_url(body.get("image_b64") or "")
        cat = body.get("category", "text")
        if cat not in ("text", "table", "formula"):
            raise RuntimeError("category 必须是 text/table/formula")
        if not b64:
            raise RuntimeError("缺少 image_b64")
        _validate_image_b64(b64)
        cands = body.get("candidates")
        if isinstance(cands, list):
            items = [str(c).strip() for c in cands if str(c).strip()]
        elif body.get("ocr_text"):
            items = [str(body["ocr_text"]).strip()]
        else:
            items = []
        if not items:
            raise RuntimeError("缺少候选文本(candidates 或 ocr_text)")
        items = items[:20]  # 最多 20 个候选
        for t in items:
            if len(t) > MAX_CAND_CHARS:
                raise RuntimeError(f"候选文本过长(>{MAX_CAND_CHARS} 字),请分段评分")
        results = [self._score_one(b64, t, cat) for t in items]
        best_index = max(
            range(len(results)),
            key=lambda i: (results[i]["score"] is not None,
                           results[i]["score"] if results[i]["score"] is not None else -1.0))
        return {"results": results, "best_index": best_index,
                "count": len(results), "category": cat}

    def api_pipeline(self, body: dict) -> dict:
        if body.get("file_b64") and (body.get("filename") or "").lower().endswith((".pdf", ".docx")):
            raise RuntimeError("评分流水线只支持图片区域;PDF/Word 请在『文字识别』页使用")
        b64 = strip_data_url(body.get("image_b64") or "")
        if not b64:
            raise RuntimeError("缺少 image_b64")
        prompt = build_prompt(body.get("task", "text"), body.get("custom_prompt", ""),
                              body.get("kie_fields", ""))
        text, meta = call_ocr(b64, prompt)
        ocr_res = {"text": text, **meta}
        if not text:
            return {"ocr": ocr_res,
                    "score": {"score": None, "verdict": "empty", "raw": {}, "elapsed": 0}}
        try:
            sr = self.api_score({**body, "image_b64": b64, "ocr_text": text})
        except Exception as e:
            score_res = {"score": None, "verdict": f"score-failed: {e}",
                         "raw": {}, "elapsed": None, "render_image_b64": ""}
        else:
            best = sr["results"][sr["best_index"]]
            score_res = {
                "score": best["score"], "verdict": best["verdict"],
                "raw": best["raw"], "render_image_b64": best["render_image_b64"],
                "elapsed": best["elapsed"],
                "results": sr["results"], "best_index": sr["best_index"],
            }
        return {"ocr": ocr_res, "score": score_res}

    def api_export(self, body: dict) -> dict:
        fmt = (body.get("format") or "xlsx").lower()
        text = body.get("text") or ""
        if len(text) > MAX_EXPORT_CHARS:
            raise RuntimeError(f"导出文本过长(>{MAX_EXPORT_CHARS} 字)")
        task = body.get("task", "")
        if fmt == "docx":
            data = export_docx(text, task)
            return {"file_b64": base64.b64encode(data).decode(),
                    "filename": "ocr-result.docx",
                    "content_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
        if fmt == "xlsx":
            data = export_xlsx(text, task)
            return {"file_b64": base64.b64encode(data).decode(),
                    "filename": "ocr-result.xlsx",
                    "content_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}
        raise RuntimeError("format 必须是 docx 或 xlsx")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=18800)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    threading.Thread(target=_idle_loop, daemon=True).start()
    print(f"[WebUI] MiniCPM-OCR 整合包服务已启动 http://{args.host}:{args.port} "
          f"(OCR→{_ocr_url()}, Jev→{_jev_url()}, "
          f"空闲休眠 {'开' if IDLE_ENABLED else '关'}/{IDLE_SECONDS}s)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
