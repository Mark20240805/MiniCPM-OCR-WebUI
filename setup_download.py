#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
MiniCPM-OCR 整合包 一键下载脚本
================================
运行本脚本后,会自动下载:
  1. 便携 Python (python.org embeddable,免安装)
  2. llama.cpp 推理引擎 (CUDA 版)
  3. MiniCPM-OCR-1.0 识别模型 + 视觉投影器
  4. MiniCPM-OCR-Jev 评分模型 + 视觉投影器
  5. 安装 Python 依赖 (Pillow/numpy/pypdfium2/openpyxl/python-docx)
  6. 生成 config.json

完成后双击「启动MiniCPM-OCR.bat」即可使用。

用法:
  python setup_download.py                 # 交互式:按显存推荐精度
  python setup_download.py --vram 8        # 按显存档位(4/6/8/12/16)
  python setup_download.py --ocr Q8_0 --jev Q8_0   # 手动指定精度
  python setup_download.py --source hf     # 模型源:modelscope(默认)/hf
  python setup_download.py --cuda 13.5     # 引擎 CUDA 版本:12.4(默认)/13.5
  python setup_download.py --verify-only   # 只校验已下载文件的 SHA256,不下载
  python setup_download.py --no-verify     # 跳过 SHA256 校验(不推荐)

依赖:仅需系统已安装 Python 3.8+(用于运行本脚本下载,之后整合包自包含)。
"""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

BASE = os.path.dirname(os.path.abspath(__file__))
RUNTIME = os.path.join(BASE, "runtime")
LLAMACPP = os.path.join(BASE, "llamacpp")
MODELS = os.path.join(BASE, "models")
PIP_CACHE = os.path.join(BASE, "_pipcache")   # pip 下载缓存(装完即删)


def _safe_stdio() -> None:
    """输出兜底:非中文 locale 的 Windows 上打印中文会抛 UnicodeEncodeError。

    重定向到管道/日志(CI、teeing)时改用 UTF-8;直接写控制台时保持原编码,
    只把无法表示的字符替换掉。否则一个进度条就能把整个下载流程打断。
    """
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

# ─────────────────────────── 可调参数 ───────────────────────────
PY_VER = "3.12.10"                 # 便携 Python 版本(3.12.14+ 的 ftp 目录暂无 Windows 二进制)
LLAMA_TAG = "b12359"              # llama.cpp 版本(已验证支持 MiniCPM-OCR-Jev)
CUDA_VER = "12.4"                 # 默认 CUDA 版本

# ─────────────────── 官方 SHA256 校验值(供应链完整性) ───────────────────
# 来源:
#   · 模型 —— ModelScope 仓库文件元数据(Sha256 字段),与 HuggingFace 同源同文件
#   · 引擎 —— GitHub Releases API 的 asset digest
#   · Python —— python.org 官方包与华为云镜像双源交叉校验一致
# 注意:若修改 LLAMA_TAG 或 PY_VER,对应哈希需同步更新;查不到哈希的文件
#       (如随时更新的 get-pip.py)会跳过校验,不会误报。
SHA256 = {
    # MiniCPM-OCR-1.0 识别模型
    "MiniCPM-OCR-1_0-F16.gguf":    "49d08e4dfb3310df2873828257f23fec53d3defad1782ae1fc78cae76dda1859",
    "MiniCPM-OCR-1_0-Q8_0.gguf":   "791486a476bdacb48acb3f31aa3a18dbb5be87e723a4074bcd13a37d61c852e2",
    "MiniCPM-OCR-1_0-Q6_K.gguf":   "97cd603be2ab488b82c06584e8e531e67dd0e5515167cff305735c48d0f1aabc",
    "MiniCPM-OCR-1_0-Q5_K_M.gguf": "34aa54a4cd9871f1a4bbd2686a6c6b27a3a01cb5b7f1812463cc7b885343f16f",
    "MiniCPM-OCR-1_0-Q5_K_S.gguf": "cdd2d8fb50410cf1d5770e7a1c6f68bb64d1c2be6a691cc6e09708545637437a",
    "MiniCPM-OCR-1_0-Q5_0.gguf":   "9cbb4f0f7b4cd371c40655420705de0ae1f3bced6a4e89d6d423c30bce8d5bea",
    "MiniCPM-OCR-1_0-Q5_1.gguf":   "51c4ba0f41bf91f9bcae5eac1e0f3d99f8cf2f8f4aa7a227d0ec67b792e75049",
    "MiniCPM-OCR-1_0-Q4_K_M.gguf": "c80a703400633f298cc2fddf6d493a541be36918c0801c0b1bf3f14c5703ce49",
    "MiniCPM-OCR-1_0-Q4_K_S.gguf": "5f76f7c3c88a920cf74055a8f06c8efa2f37f6832db1613c7cd8100cfd51a728",
    "MiniCPM-OCR-1_0-Q4_0.gguf":   "9c193d8e51755a52d759f6c6c8ec4793243226b2c9e7ee0650cd990627aae87c",
    "MiniCPM-OCR-1_0-Q4_1.gguf":   "79a53427f8a2561f640a84743b9963e577277c681454550ff53a56bf3efd0643",
    "mmproj-model-f16-4x.gguf":    "ceed82261b3b1380c3165f8b37c10117a50093be1362cbfeeb692fa036444682",
    # MiniCPM-OCR-Jev 评分模型
    "MiniCPM-OCR-Jev-F16.gguf":    "34c8b3216e614a92193898c68bac0cdcf28cf31b44ae470006fc2ae28033b4eb",
    "MiniCPM-OCR-Jev-Q8_0.gguf":   "7e5227dd810ab20c56076750cb8eeb9bbe3ea52d1b84263975ba64566e30a746",
    "MiniCPM-OCR-Jev-Q6_K.gguf":   "8e98ff5a8323b3a8ea704b55b63155bf2ee06a20236dce5a892cbbc997768472",
    "MiniCPM-OCR-Jev-Q5_K_M.gguf": "cd77ea2abd61272fd049614999e609883fdd37d8399f01023e79b4676fdaf03b",
    "MiniCPM-OCR-Jev-Q5_K_S.gguf": "6e471e6de5f788df2d76e3ce0dbb45c636dd5ac4ef1e96361bde3c0917511b60",
    "MiniCPM-OCR-Jev-Q5_0.gguf":   "791fed0ad3228162918faf92ea00a5fe41ffcc8775aaeed5ec0b96d6a6fcbb36",
    "MiniCPM-OCR-Jev-Q5_1.gguf":   "f1dc181297d48b4d7fb94d2be092f9f80b840d561b7d53b25d2e00c6ae9e1cac",
    "MiniCPM-OCR-Jev-Q4_K_M.gguf": "f4921483b445b32c25c4c77ddca9f86e707b0f505ecc3dfef31e041dff6f4edb",
    "MiniCPM-OCR-Jev-Q4_K_S.gguf": "65a9bc481afe1fb95fa1ccce99f6b2f5c69b8f7eb3f3a6ba3cb9883acd9b57ed",
    "MiniCPM-OCR-Jev-Q4_0.gguf":   "5f03a2d10e361b5f688f53fd423181bfbb838a763147f1862047c83097c49a4b",
    "MiniCPM-OCR-Jev-Q4_1.gguf":   "3c0e8c092942afba6a2769e9b5e4519198fb66ae3d438d7a6c3a1c9ab6da5008",
    "MiniCPM-OCR-Jev-IQ4_XS.gguf": "98def07c7dad4924baae6a579795eb46291bca3af0562a5c38f23b23db6a8b9b",
    "MiniCPM-OCR-Jev-IQ4_NL.gguf": "990a58b6497c4c863bbe58f36437438727a6353077e6ce4a2702a1047b291806",
    "MiniCPM-OCR-Jev-IQ3_M.gguf":  "8699d1c256a7c471fc1281cabd6678d75f5e453ca4c1eb6cf001fc7a5d248977",
    "MiniCPM-OCR-Jev-IQ3_XS.gguf": "19b03f7452d9841a2a36608787ecf5ac4a397cd4495250ca661cbf02c9a6bacb",
    "mmproj-model-f16.gguf":       "cad9364b900f79a90c12e371aa07a7cb901966c9f673262379c31b051eeb313a",
    # llama.cpp 引擎(对应 LLAMA_TAG = b12359)
    "llama-b12359-bin-win-cuda-12.4-x64.zip":   "e9c0abf442e8339c06728366c1ad2c711332f9939c0c00603fb75d85fd44c914",
    "cudart-llama-bin-win-cuda-12.4-x64.zip":   "8c79a9b226de4b3cacfd1f83d24f962d0773be79f1e7b75c6af4ded7e32ae1d6",
    "llama-b12359-bin-win-cuda-13.5-x64.zip":   "1de9ca1ff408d6e348ea0007c6880ad2393311a02e7799bcde26dc16daef03dd",
    "cudart-llama-bin-win-cuda-13.5-x64.zip":   "c2bf4cc202bfbaaa7a0b75f5082457c3811326947bb216059b72839d844e9cba",
    # 便携 Python(embeddable)
    "python-3.12.10-embed-amd64.zip": "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3",
}

VERIFY = True                     # 是否做 SHA256 校验(--no-verify 关闭)
# 是否沿用系统代理。默认直连(国内源更快,也避免本机代理劫持回环请求);
# 公司网络必须走代理时,设环境变量 MINICPM_USE_SYSTEM_PROXY=1 再运行。
USE_SYSTEM_PROXY = os.environ.get("MINICPM_USE_SYSTEM_PROXY", "").strip().lower() in (
    "1", "true", "yes", "on")

# 模型精度 → 文件大小(MB,仅用于展示与下载预估)
OCR_QUANTS = {
    "F16": 1516, "Q8_0": 812, "Q6_K": 630, "Q5_K_M": 578,
    "Q4_K_M": 529, "Q4_0": 501,
}
JEV_QUANTS = {
    "F16": 3776, "Q8_0": 2012, "Q6_K": 1556, "Q5_K_M": 1411,
    "Q4_K_M": 1274, "IQ4_XS": 1202,
}

# 显存档位 → 推荐精度组合
VRAM_PRESETS = {
    "4":  ("4 GB",   "Q4_K_M", "IQ4_XS", "较紧张,建议主要用识别功能"),
    "6":  ("6 GB",   "Q8_0",   "Q6_K",   "均衡,推荐"),
    "8":  ("8 GB",   "Q8_0",   "Q8_0",   "推荐(默认),双模型约 5.8 GB"),
    "12": ("12 GB",  "F16",    "Q8_0",   "识别最高精度"),
    "16": ("16 GB+", "F16",    "F16",    "全精度"),
}

# 下载源模板
MS = "https://modelscope.cn/models"
OCR_SOURCES = [
    f"{MS}/OpenBMB/MiniCPM-OCR-1.0-gguf/resolve/master/",
    "https://hf-mirror.com/openbmb/MiniCPM-OCR-1.0-gguf/resolve/main/",
    "https://huggingface.co/openbmb/MiniCPM-OCR-1.0-gguf/resolve/main/",
]
JEV_SOURCES = [
    f"{MS}/OpenBMB/MiniCPM-OCR-Jev-gguf/resolve/master/",
    "https://hf-mirror.com/openbmb/MiniCPM-OCR-Jev-gguf/resolve/main/",
    "https://huggingface.co/openbmb/MiniCPM-OCR-Jev-gguf/resolve/main/",
]

PY_URLS = [
    f"https://mirrors.huaweicloud.com/python/{PY_VER}/python-{PY_VER}-embed-amd64.zip",
    f"https://mirrors.tuna.tsinghua.edu.cn/python/{PY_VER}/python-{PY_VER}-embed-amd64.zip",
    f"https://www.python.org/ftp/python/{PY_VER}/python-{PY_VER}-embed-amd64.zip",
]
GET_PIP_URLS = [
    "https://bootstrap.pypa.io/get-pip.py",
    "https://mirrors.aliyun.com/pypi/get-pip.py",
]

PIP_DEPS = [
    "Pillow>=10,<13",
    "numpy>=1.24,<3",
    "pypdfium2>=4,<6",
    "openpyxl>=3.1,<4",
    "python-docx>=1.1,<2",
]
PIP_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"
PIP_FALLBACK = "https://pypi.org/simple"


# ─────────────────────────── 基础工具 ───────────────────────────

def log(msg: str = "", end: str = "\n") -> None:
    print(msg, end=end, flush=True)


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return f"{n:.1f}GB"


def sha256_file(path: str, desc: str = "") -> str:
    """流式计算文件 SHA256(大文件带进度提示,不占内存)。"""
    size = os.path.getsize(path)
    show = size > 200 * 1024 * 1024 and sys.stdout.isatty()   # 大文件且终端才显示进度
    if show:
        log(f"  校验 {desc} 中(约 {human(size)}) ...")
    h = hashlib.sha256()
    done = 0
    last = 0.0
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
            done += len(chunk)
            if show:
                now = time.time()
                if now - last >= 0.2:
                    last = now
                    log(f"\r  校验 {desc}  {done / size * 100:5.1f}%", end="")
    if show:
        log("")
    return h.hexdigest()


def _safe_remove(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def _safe_extract(z: zipfile.ZipFile, dest: str) -> None:
    """解压前检查路径,防止恶意/损坏 zip 写到目标目录之外(zip slip)。"""
    dest_abs = os.path.abspath(dest)
    for m in z.infolist():
        target = os.path.abspath(os.path.join(dest, m.filename))
        if target != dest_abs and not target.startswith(dest_abs + os.sep):
            raise RuntimeError(f"压缩包包含非法路径: {m.filename}")
    z.extractall(dest)


# ─────────────────── 下载:多源 / 分段 / 低速切换 ───────────────────

class SlowSource(RuntimeError):
    """当前源速度过低。已下载部分保留,换源后可继续续传。"""


# GitHub 直连在国内常年很慢,这些镜像都是"前缀 + 原始 URL"的用法。
# 列表顺序只作兜底,真正用哪个由 _pick_source() 实测速度决定。
GH_MIRRORS = [
    "https://gh-proxy.com/",
    "https://ghfast.top/",
    "https://ghproxy.net/",
    "https://gh-proxy.net/",
    "https://hk.gh-proxy.com/",
]

# 大文件分段并发数:单连接被限速时,多连接往往能跑满带宽。
DL_WORKERS = max(1, min(8, int(os.environ.get("MINICPM_DL_WORKERS", "4") or "4")))
MIN_SPEED = 60 * 1024                 # 低于 60 KB/s 视为慢源
SLOW_GRACE = 20                       # 连续慢 20 秒才切源,避免网络抖动误判
SPEED_SAMPLE = 5                      # 每 5 秒统计一次瞬时速度
SLOW_MIN_REMAIN = 16 * 1024 * 1024    # 剩余不足 16MB 时不判慢(快下完了)
RANGE_MIN_SIZE = 40 * 1024 * 1024     # 小于 40 MB 不值得分段


def _opener():
    """默认直连(绕开系统代理);MINICPM_USE_SYSTEM_PROXY=1 时才走代理。"""
    if USE_SYSTEM_PROXY:
        return urllib.request.build_opener()
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _probe_speed(url: str, want: int = 256 * 1024, timeout: float = 6.0) -> float:
    """拉一小段实测速度(B/s);0 表示不可用。"""
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0", "Range": f"bytes=0-{want - 1}"})
    t0, got = time.time(), 0
    try:
        with _opener().open(req, timeout=timeout) as r:
            while got < want:
                chunk = r.read(64 * 1024)
                if not chunk or time.time() - t0 > timeout:
                    break
                got += len(chunk)
    except Exception:
        return 0.0
    return got / max(0.05, time.time() - t0)


def _pick_source(urls: list[str], desc: str) -> str:
    """候选源 ≥3 个时并发测速再选;全挂就按原顺序试。

    并发探测是为了不让最慢的那个源把启动时间拖成"候选数 × 超时";
    代价是共享带宽时各源测得的绝对值偏低,但相互排名仍然有效。
    """
    if len(urls) < 3:
        return urls[0]
    log(f"  测速选源({len(urls)} 个候选,并发探测) ...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(urls)) as ex:
        speeds = list(ex.map(_probe_speed, urls))
    best, best_speed = urls[0], -1.0
    for u, s in zip(urls, speeds):
        host = urllib.parse.urlparse(u).netloc or u[:40]
        log(f"    {host:34s} {human(s) + '/s' if s else '不可用'}")
        if s > best_speed:
            best, best_speed = u, s
    if best_speed <= 0:
        log("    全部不可用,按原顺序尝试")
        return urls[0]
    log(f"    选用 {urllib.parse.urlparse(best).netloc}({human(best_speed)}/s)")
    return best


def _download_ranged(url: str, dest: str, desc: str) -> bool:
    """多连接分段下载;返回 False 表示该源不支持,交给单流下载。

    先发 Range: bytes=0-0 探测服务端是否支持分段,支持才切开并发拉取。
    多个线程共用一个文件句柄 + 一把锁串行落盘(瓶颈在网络,不在磁盘),
    这样既避免 Windows 多句柄写同一文件的麻烦,也能跑满带宽。
    """
    if DL_WORKERS < 2:
        return False
    try:
        probe = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0", "Range": "bytes=0-0"})
        with _opener().open(probe, timeout=30) as r:
            if getattr(r, "status", 200) != 206:
                return False
            cr = r.headers.get("Content-Range") or ""
            if "/" not in cr:
                return False
            total = int(cr.rsplit("/", 1)[1])
    except Exception:
        return False
    if total < RANGE_MIN_SIZE:
        return False

    step = (total + DL_WORKERS - 1) // DL_WORKERS
    spans = [(i * step, min(total, (i + 1) * step) - 1) for i in range(DL_WORKERS)]
    spans = [(a, b) for a, b in spans if a <= b]

    os.makedirs(os.path.dirname(dest), exist_ok=True)
    lock = threading.Lock()
    done = [0] * len(spans)
    stop = threading.Event()          # 判定整体过慢时,通知各线程收手

    def pull(idx: int, start: int, end: int) -> None:
        hdr = {"User-Agent": "Mozilla/5.0", "Range": f"bytes={start}-{end}"}
        with _opener().open(urllib.request.Request(url, headers=hdr), timeout=60) as r:
            if getattr(r, "status", 200) != 206:
                raise RuntimeError("服务端未按 Range 返回")
            pos = start
            while pos <= end and not stop.is_set():
                chunk = r.read(min(1024 * 256, end - pos + 1))
                if stop.is_set():
                    break
                if not chunk:
                    raise RuntimeError("连接提前结束")
                with lock:
                    fh.seek(pos)
                    fh.write(chunk)
                    done[idx] = pos + len(chunk) - start
                pos += len(chunk)

    log(f"  {desc} 分段下载({len(spans)} 线程, 共 {human(total)}) ...")
    t0, mark, tty = time.time(), -10, sys.stdout.isatty()
    sample_t, sample_done, slow_since = time.time(), 0, None
    with open(dest, "wb") as fh:
        fh.truncate(total)
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(spans)) as ex:
            futs = [ex.submit(pull, i, a, b) for i, (a, b) in enumerate(spans)]
            while not all(f.done() for f in futs):
                time.sleep(0.3)
                got = sum(done)
                now = time.time()

                # 多连接合计也慢时,同样要换源(单流那套判断在这里不生效)
                if now - sample_t >= SPEED_SAMPLE:
                    speed = (got - sample_done) / (now - sample_t)
                    sample_t, sample_done = now, got
                    if total - got > SLOW_MIN_REMAIN and speed < MIN_SPEED:
                        slow_since = slow_since or now
                        if now - slow_since >= SLOW_GRACE:
                            stop.set()
                            log(f"\n  ⚠ {desc} {len(spans)} 线程合计仅 "
                                f"{human(speed)}/s,准备换源")
                            break
                    else:
                        slow_since = None

                pct = got / total * 100
                speed = got / max(0.1, now - t0)
                if tty:
                    bar = "#" * int(pct / 4) + "-" * (25 - int(pct / 4))
                    log(f"\r  {desc}  [{bar}] {pct:5.1f}%  "
                        f"{human(got)}/{human(total)}  {human(speed)}/s", end="")
                elif pct >= mark + 10:
                    mark = pct
                    log(f"  {desc} {pct:.0f}%  {human(got)}/{human(total)}  {human(speed)}/s")
            errs = [f.exception() for f in futs if f.exception()]
    log("")

    if stop.is_set():
        _safe_remove(dest)
        raise SlowSource(f"{desc} 分段下载速度过低,换源重试")
    if errs:
        log(f"  ✗ 分段下载中断: {errs[0]} —— 改用单流重下")
        _safe_remove(dest)
        return False
    if sum(done) < total:
        log(f"  ✗ 分段下载不完整({human(sum(done))}/{human(total)}) —— 改用单流重下")
        _safe_remove(dest)
        return False
    return True


def _download_one(url: str, dest: str, desc: str, resume: bool = True,
                  allow_ranged: bool = True) -> None:
    """单源下载:没有历史文件且是大文件时先试分段,否则单流(可断点续传)。

    单流过程中若持续低于 MIN_SPEED,抛 SlowSource 让上层换源;
    已写入的字节保留,下一个源会用 Range 从断点继续。
    """
    if allow_ranged and not os.path.exists(dest):
        if _download_ranged(url, dest, desc):
            return

    os.makedirs(os.path.dirname(dest), exist_ok=True)
    existing = os.path.getsize(dest) if os.path.exists(dest) else 0
    headers = {"User-Agent": "Mozilla/5.0"}
    if resume and existing > 0:
        headers["Range"] = f"bytes={existing}-"
    req = urllib.request.Request(url, headers=headers)
    with _opener().open(req, timeout=60) as resp:
        status = getattr(resp, "status", 200)
        if status == 416:  # 文件已完整
            log(f"  ✓ {desc} 已完整,跳过")
            return
        if status == 206:  # 断点续传
            mode = "ab"
        else:  # 服务器忽略 Range,重新下载
            mode = "wb"
            existing = 0
        total = existing + int(resp.headers.get("Content-Length", 0) or 0)
        done = existing
        t0 = time.time()
        tty = sys.stdout.isatty()
        last_mark = -10
        sample_t, sample_bytes, slow_since = time.time(), done, None
        with open(dest, mode) as f:
            while True:
                # 读小块(32KB)而不是 256KB:慢速源上大块会阻塞很久,
                # 低速检测要等到读完一块才轮到,切源就会拖到半分钟以上。
                chunk = resp.read(32 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)

                # 低速检测:连续 SLOW_GRACE 秒低于 MIN_SPEED 就换源
                now = time.time()
                if now - sample_t >= SPEED_SAMPLE:
                    speed = (done - sample_bytes) / (now - sample_t)
                    sample_t, sample_bytes = now, done
                    remaining = total - done if total else 0
                    if total and remaining > SLOW_MIN_REMAIN and speed < MIN_SPEED:
                        slow_since = slow_since or now
                        if now - slow_since >= SLOW_GRACE:
                            raise SlowSource(
                                f"{desc} 仅 {human(speed)}/s,连续 {SLOW_GRACE}s "
                                f"低于 {human(MIN_SPEED)}/s")
                    else:
                        slow_since = None

                pct = (done / total * 100) if total > 0 else 0
                if tty:
                    elapsed = max(0.01, time.time() - t0)
                    speed = done / elapsed
                    bar = "#" * int(pct / 4) + "-" * (25 - int(pct / 4))
                    log(f"\r  {desc}  [{bar}] {pct:5.1f}%  "
                        f"{human(done)}/{human(total)}  {human(speed)}/s",
                        end="")
                elif pct >= last_mark + 10:   # 非终端(日志/重定向)只打里程碑
                    last_mark = pct
                    log(f"  {desc} {pct:.0f}%  {human(done)}/{human(total)}")
        log("")


def download(url: str, dest: str, desc: str = "", mirrors: list | None = None,
             expected: str | None = None) -> None:
    """多源 fallback 下载 + SHA256 校验。

    expected 为期望哈希;不传则按文件名从 SHA256 表自动查找。
    校验不通过时删除坏文件、同源重下一次,仍失败则换下一个源。
    """
    urls: list[str] = []
    for u in [url] + (mirrors or []):
        if u and u not in urls:
            urls.append(u)
    if expected is None:
        expected = SHA256.get(os.path.basename(dest))
    check = VERIFY and bool(expected)
    if VERIFY and not expected:
        log(f"  ! {desc} 无官方哈希记录,跳过校验")

    first = _pick_source(urls, desc)
    urls = [first] + [u for u in urls if u != first]
    last_err = None
    bad_hash = False
    allow_ranged = True     # 哈希失败过一次就不再信任分段下载

    for u in urls:
        attempts = 2 if check else 1   # 校验失败时允许同源重下一次
        for attempt in range(attempts):
            try:
                if attempt == 0:
                    _download_one(u, dest, desc, allow_ranged=allow_ranged)
                else:
                    _safe_remove(dest)      # 清掉坏文件,从头下载
                    _download_one(u, dest, desc, resume=False, allow_ranged=False)
            except SlowSource as e:
                # 慢源不重试,直接换下一个(已下载字节保留,可续传)
                last_err = e
                log(f"\n  ⚠ {e}")
                log("    切换下一个源(已下载部分保留)")
                break
            except urllib.error.HTTPError as e:
                if e.code == 416:            # 服务端认为已完整 → 交给校验判断
                    if not check:
                        log(f"  ✓ {desc} 已完整,跳过")
                        return
                    got = sha256_file(dest, desc)
                    if got == expected:
                        log(f"  ✓ {desc} 已完整,校验通过")
                        return
                    last_err = RuntimeError(f"{desc} SHA256 不符")
                    bad_hash = True
                    log(f"\n  ✗ {desc} 已存在但校验不符,重新下载")
                    continue
                last_err = e
                break
            except Exception as e:  # noqa: BLE001
                last_err = e
                break

            if not check:
                return
            got = sha256_file(dest, desc)
            if got == expected:
                log(f"  ✓ {desc} 校验通过 (SHA256 {got[:12]}…)")
                return
            last_err = RuntimeError(f"{desc} SHA256 校验失败")
            bad_hash = True
            allow_ranged = False
            log(f"\n  ✗ {desc} 校验失败")
            log(f"    期望: {expected}")
            log(f"    实际: {got}")
            if attempt + 1 < attempts:
                log("    删除后重试同一源 ...")
        log(f"  源不可用: {u[:70]}... ({last_err})")

    if check and bad_hash:         # 只有哈希不符才删;网络中断保留部分文件供断点续传
        _safe_remove(dest)
    raise RuntimeError(f"下载失败 {dest}: {last_err}")


def extract_zip(zip_path: str, dest_dir: str) -> None:
    os.makedirs(dest_dir, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path) as z:
            _safe_extract(z, dest_dir)
    except Exception:
        if os.path.exists(zip_path):
            os.remove(zip_path)  # 损坏的 zip 删除,下次重下
        raise
    os.remove(zip_path)


def run(cmd: list[str], desc: str = "") -> int:
    log(f"  → {desc}")
    env = os.environ.copy()
    # pip 默认把下载的 wheel 缓存在 %LOCALAPPDATA%\pip\Cache(约 100 MB),
    # 卸载整合包时不会跟着删掉。这里定向到包内,装完再清理,保证
    # "删除文件夹 = 卸载干净"。
    env["PIP_CACHE_DIR"] = PIP_CACHE
    if not USE_SYSTEM_PROXY:      # 默认不让 pip 走系统代理
        for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy",
                  "ALL_PROXY", "all_proxy"):
            env.pop(k, None)
        env["NO_PROXY"] = env["no_proxy"] = "*"
    return subprocess.call(cmd, cwd=BASE, env=env)


# ─────────────────────────── 便携 Python ───────────────────────────

def _deps_ok(py_exe: str) -> bool:
    """检查运行依赖是否齐全(用作自愈判据)。"""
    return subprocess.call(
        [py_exe, "-c", "import PIL, numpy, pypdfium2, openpyxl, docx"],
        cwd=BASE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0


def _patch_pth() -> None:
    """启用 embeddable Python 的 site 与 site-packages(幂等)。

    每次都执行:即使 runtime 是别处拷来的、_pth 没改过,也能自动修好。
    """
    pth = None
    for name in os.listdir(RUNTIME):
        if name.endswith("._pth"):
            pth = os.path.join(RUNTIME, name)
            break
    if not pth:
        return
    with open(pth, encoding="utf-8") as f:
        lines = [ln.rstrip("\n") for ln in f if ln.strip()]
    changed = False
    if "import site" not in lines:
        lines.append("import site")
        changed = True
    if not any("site-packages" in ln for ln in lines):
        lines.insert(len(lines) - 1, "Lib\\site-packages")
        changed = True
    if changed:
        with open(pth, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def setup_python() -> str:
    """下载并配置便携 Python,返回 python.exe 路径。

    幂等且自愈:runtime 存在但依赖缺失(上次中断/解压不全)会补装,
    不会因目录存在就盲目跳过、导致之后启动失败。
    """
    py_exe = os.path.join(RUNTIME, "python.exe")
    if os.path.exists(py_exe):
        log("✓ 便携 Python 已存在")
    else:
        log("\n[1/5] 下载便携 Python ...")
        zip_path = os.path.join(BASE, "_python_embed.zip")
        zip_name = f"python-{PY_VER}-embed-amd64.zip"
        download(PY_URLS[0], zip_path, "python embeddable", PY_URLS[1:],
                 expected=SHA256.get(zip_name))
        log("  解压中 ...")
        with zipfile.ZipFile(zip_path) as z:
            _safe_extract(z, RUNTIME)
        os.remove(zip_path)

    _patch_pth()

    if _deps_ok(py_exe):
        log("✓ 运行依赖已就绪")
        return py_exe

    # pip 可能缺失(上次中断在 get-pip 之前)
    has_pip = subprocess.call(
        [py_exe, "-m", "pip", "--version"], cwd=BASE,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0
    if not has_pip:
        log("  安装 pip ...")
        getpip = os.path.join(BASE, "_get-pip.py")
        download(GET_PIP_URLS[0], getpip, "get-pip", GET_PIP_URLS[1:])
        run([py_exe, getpip, "--no-warn-script-location"], "get-pip")
        _safe_remove(getpip)

    log("  安装依赖 (Pillow/numpy/pypdfium2/openpyxl/python-docx,约 100MB) ...")
    rc = run([py_exe, "-m", "pip", "install", *PIP_DEPS, "-i", PIP_INDEX,
              "--disable-pip-version-check"], "pip install 依赖")
    if rc != 0:
        log("  清华镜像安装失败,改用 PyPI 官方源重试 ...")
        rc = run([py_exe, "-m", "pip", "install", *PIP_DEPS, "-i", PIP_FALLBACK,
                  "--disable-pip-version-check"], "pip install 依赖 (PyPI)")
    if rc != 0 or not _deps_ok(py_exe):
        raise RuntimeError("依赖安装失败,请检查网络后重试(重跑本脚本会续装)")
    shutil.rmtree(PIP_CACHE, ignore_errors=True)
    log("✓ 便携 Python 就绪")
    return py_exe


# ─────────────────────────── llama.cpp 引擎 ───────────────────────────

ENGINE_SENTINELS = ("llama-server.exe", "ggml-base.dll", "ggml-cuda.dll", "llama.dll")


def _engine_ok() -> bool:
    """引擎关键文件齐全才算装好(避免半解压状态被误判为已完成)。"""
    return all(os.path.exists(os.path.join(LLAMACPP, n)) for n in ENGINE_SENTINELS)


def setup_engine() -> None:
    if _engine_ok():
        log("✓ 推理引擎已存在")
        return
    if os.path.isdir(LLAMACPP) and os.listdir(LLAMACPP):
        log("! 引擎目录不完整(可能上次解压中断),重新下载补齐 ...")

    log("\n[2/5] 下载 llama.cpp 引擎 (CUDA 版) ...")
    tag = LLAMA_TAG
    gh = f"https://github.com/ggml-org/llama.cpp/releases/download/{tag}"
    main_zip = f"{gh}/llama-{tag}-bin-win-cuda-{CUDA_VER}-x64.zip"
    cudart_zip = f"{gh}/cudart-llama-bin-win-cuda-{CUDA_VER}-x64.zip"

    def _sources(url: str) -> list[str]:
        """镜像前缀 + 官方直连,由 download() 实测速度择优。"""
        return [m + url for m in GH_MIRRORS] + [url]

    log(f"  {len(GH_MIRRORS)} 个国内镜像 + 官方直连,先测速再下载"
        f"(分段并发 {DL_WORKERS},可用 MINICPM_DL_WORKERS 调整)")
    log("  网络实在慢也可以手动下载,放到本目录并改名为")
    log("    _llama.zip / _cudart.zip  —— 脚本会校验 SHA256 后直接使用")
    src = _sources(main_zip)
    download(src[0], os.path.join(BASE, "_llama.zip"), "llama.cpp 主程序", src[1:],
             expected=SHA256.get(os.path.basename(main_zip)))
    src = _sources(cudart_zip)
    download(src[0], os.path.join(BASE, "_cudart.zip"), "CUDA 运行库", src[1:],
             expected=SHA256.get(os.path.basename(cudart_zip)))

    log("  解压中 ...")
    extract_zip(os.path.join(BASE, "_llama.zip"), LLAMACPP)
    extract_zip(os.path.join(BASE, "_cudart.zip"), LLAMACPP)
    log("✓ 推理引擎就绪")


# ─────────────────────────── 模型 ───────────────────────────

def _model_file(name: str, size_mb: int, sources: list[str]) -> str:
    dest = os.path.join(MODELS, name)
    if os.path.exists(dest):
        looks_complete = os.path.getsize(dest) >= size_mb * 1000 * 1000 * 0.9
        if looks_complete:
            if VERIFY and name in SHA256:
                if sha256_file(dest, name) == SHA256[name]:
                    log(f"  ✓ {name} 已存在,校验通过")
                    return dest
                log(f"  ✗ {name} 已存在但校验不符,删除重新下载")
                _safe_remove(dest)
            else:
                log(f"  ✓ {name} 已存在,跳过")
                return dest
        # 体积不足 → 走下面的下载逻辑(支持断点续传)
    download(sources[0] + name, dest, name, [s + name for s in sources[1:]],
             expected=SHA256.get(name))
    return dest


def setup_models(ocr_quant: str, jev_quant: str) -> None:
    log("\n[3/5] 下载模型文件 ...")
    os.makedirs(MODELS, exist_ok=True)

    _model_file(f"MiniCPM-OCR-1_0-{ocr_quant}.gguf", OCR_QUANTS[ocr_quant], OCR_SOURCES)
    _model_file("mmproj-model-f16-4x.gguf", 901, OCR_SOURCES)

    _model_file(f"MiniCPM-OCR-Jev-{jev_quant}.gguf", JEV_QUANTS[jev_quant], JEV_SOURCES)
    _model_file("mmproj-model-f16.gguf", 671, JEV_SOURCES)
    log("✓ 模型就绪")


# ─────────────────────────── config.json ───────────────────────────

def write_config(ocr_quant: str, jev_quant: str) -> None:
    log("\n[4/5] 生成 config.json ...")
    cfg = {
        "ocr": {
            "model": f"MiniCPM-OCR-1_0-{ocr_quant}.gguf",
            "mmproj": "mmproj-model-f16-4x.gguf",
            "port_candidates": [18500, 18501, 18502],
            "ctx_size": 8192,
            "alias": "minicpm-ocr",
            "extra_args": ["--jinja", "--reasoning", "off"],
        },
        "jev": {
            "model": f"MiniCPM-OCR-Jev-{jev_quant}.gguf",
            "mmproj": "mmproj-model-f16.gguf",
            "port_candidates": [18510, 18511, 18512],
            "ctx_size": 16384,
            "alias": "minicpm-ocr-jev",
            "extra_args": [],
        },
        "webui": {
            "port_candidates": [18800, 18801, 18802, 18803, 18804, 18805],
            "lan": False,
        },
        "idle_unload": {
            "enabled": True,
            "idle_seconds": 300,
            "targets": ["ocr", "jev"],
        },
        "ngl": 999,
    }
    path = os.path.join(BASE, "config.json")
    if os.path.exists(path):
        # 保留用户对 lan / idle_seconds / 端口 等的自定义,只更新模型文件名
        try:
            with open(path, encoding="utf-8") as f:
                old = json.load(f)
            if isinstance(old, dict):
                cfg = _merge_cfg(cfg, old)
                log("  检测到已有 config.json,保留你的其他设置(仅更新模型文件名)")
        except Exception:  # noqa: BLE001
            log("  已有 config.json 无法解析,将重写为默认配置")
    # 模型相关字段始终以本次选择的精度为准(即使旧配置里是别的精度)
    for _k in ("ocr", "jev"):
        if not isinstance(cfg.get(_k), dict):
            cfg[_k] = {}
    cfg["ocr"]["model"] = f"MiniCPM-OCR-1_0-{ocr_quant}.gguf"
    cfg["ocr"]["mmproj"] = "mmproj-model-f16-4x.gguf"
    cfg["jev"]["model"] = f"MiniCPM-OCR-Jev-{jev_quant}.gguf"
    cfg["jev"]["mmproj"] = "mmproj-model-f16.gguf"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    log("✓ config.json 已生成")


def _merge_cfg(base: dict, override: dict) -> dict:
    """递归合并:override 覆盖 base,嵌套字典逐项合并。"""
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge_cfg(out[k], v)
        else:
            out[k] = v
    return out


# ─────────────────────────── 交互 ───────────────────────────

def pick_quant(quants: dict, default: str, label: str) -> str:
    keys = list(quants.keys())
    log(f"  可选 {label} 精度:")
    for i, k in enumerate(keys, 1):
        mark = " ← 默认" if k == default else ""
        log(f"    {i}. {k:8s} ({quants[k]:5d} MB){mark}")
    while True:
        try:
            s = input(f"  请选择(回车={default}): ").strip()
            if not s:
                return default
            idx = int(s) - 1
            if 0 <= idx < len(keys):
                return keys[idx]
        except ValueError:
            pass
        log("  输入无效,请重新选择")


def interactive() -> tuple[str, str]:
    log("=" * 60)
    log("  MiniCPM-OCR 整合包 一键部署")
    log("  请根据显卡显存选择模型精度组合:")
    log("=" * 60)
    for k in ("4", "6", "8", "12", "16"):
        label, ocr, jev, note = VRAM_PRESETS[k]
        log(f"  {k}. {label:6s}  识别 {ocr:7s} + 评分 {jev:7s}  ({note})")
    log("  0. 手动选择精度")
    log("-" * 60)

    while True:
        s = input("请输入序号 [回车默认 8GB]: ").strip() or "8"
        if s in VRAM_PRESETS:
            label, ocr, jev, note = VRAM_PRESETS[s]
            log(f"已选择: {label} → 识别 {ocr} + 评分 {jev}")
            return ocr, jev
        if s == "0":
            ocr = pick_quant(OCR_QUANTS, "Q8_0", "识别模型")
            jev = pick_quant(JEV_QUANTS, "Q8_0", "评分模型")
            return ocr, jev
        log("  输入无效,请输入 0/4/6/8/12/16")


# ─────────────────────────── 校验已安装文件 ───────────────────────────

def verify_installed() -> int:
    """校验当前目录下已下载文件的 SHA256,并检查运行环境是否齐全。"""
    log("=" * 60)
    log("  校验已安装文件 (SHA256)")
    log("=" * 60)

    if not os.path.isdir(MODELS):
        log("✗ 未找到 models 目录,尚未下载任何模型")
        return 1

    ok = bad = missing = 0
    for name in sorted(n for n in SHA256 if n.endswith(".gguf")):
        path = os.path.join(MODELS, name)
        if not os.path.exists(path):
            missing += 1
            continue
        size = os.path.getsize(path)
        got = sha256_file(path, name)
        if got == SHA256[name]:
            ok += 1
            log(f"  ✓ {name}  ({human(size)})")
        else:
            bad += 1
            log(f"  ✗ {name} 哈希不符")
            log(f"      期望 {SHA256[name]}")
            log(f"      实际 {got}")
            log("      → 建议删除该文件后重新运行本脚本下载")

    # 运行环境
    log("-" * 60)
    py_exe = os.path.join(RUNTIME, "python.exe")
    if os.path.exists(py_exe) and _deps_ok(py_exe):
        log("  ✓ 便携 Python + 运行依赖")
    else:
        log("  ✗ 便携 Python 或运行依赖不完整(运行本脚本补齐)")
    if _engine_ok():
        log("  ✓ 推理引擎")
    else:
        log("  ✗ 推理引擎不完整(运行本脚本补齐)")

    log("-" * 60)
    log(f"模型校验结果: 通过 {ok} · 损坏 {bad} · 未下载 {missing}")
    log("提示: 未下载的模型属于其他显存档位,不算异常。")
    if bad:
        log("✗ 存在损坏文件,请按上面的提示删除后重新下载")
        return 1
    if ok == 0:
        log("✗ 没有任何可校验的模型文件")
        return 1
    log("✓ 已安装文件校验通过")
    return 0


# ─────────────────────────── 主流程 ───────────────────────────

def main() -> int:
    if sys.version_info < (3, 8):
        log(f"需要 Python 3.8 或更高版本(当前 {sys.version_info.major}."
            f"{sys.version_info.minor}),请到 python.org 安装新版后重试。")
        return 1
    ap = argparse.ArgumentParser(description="MiniCPM-OCR 整合包一键下载")
    ap.add_argument("--vram", choices=["4", "6", "8", "12", "16"],
                    help="显存档位(4/6/8/12/16 GB)")
    ap.add_argument("--ocr", help="识别模型精度(如 Q8_0/F16)")
    ap.add_argument("--jev", help="评分模型精度(如 Q8_0/F16)")
    ap.add_argument("--source", choices=["modelscope", "hf"], default="modelscope",
                    help="模型下载源(modelscope 默认,国内快 / hf)")
    ap.add_argument("--cuda", choices=["12.4", "13.5"], default="12.4",
                    help="引擎 CUDA 版本(12.4 默认,兼容更广)")
    ap.add_argument("--yes", action="store_true", help="跳过确认直接下载")
    ap.add_argument("--no-verify", action="store_true",
                    help="跳过 SHA256 校验(不推荐,仅用于哈希表未覆盖的特殊情况)")
    ap.add_argument("--verify-only", action="store_true",
                    help="不下载,只校验当前目录已安装文件的完整性")
    args = ap.parse_args()

    global CUDA_VER, VERIFY
    CUDA_VER = args.cuda
    VERIFY = not args.no_verify

    if args.verify_only:
        return verify_installed()

    if args.source == "hf":
        # 调整模型源顺序:hf-mirror 优先
        global OCR_SOURCES, JEV_SOURCES
        OCR_SOURCES = OCR_SOURCES[1:] + OCR_SOURCES[:1]
        JEV_SOURCES = JEV_SOURCES[1:] + JEV_SOURCES[:1]

    # 确定精度
    if args.ocr and args.jev:
        ocr_q, jev_q = args.ocr, args.jev
    elif args.vram:
        _, ocr_q, jev_q, _ = VRAM_PRESETS[args.vram]
    else:
        ocr_q, jev_q = interactive()

    if ocr_q not in OCR_QUANTS or jev_q not in JEV_QUANTS:
        log(f"错误: 精度无效(识别 {ocr_q} / 评分 {jev_q})")
        log(f"  识别可选: {', '.join(OCR_QUANTS)}")
        log(f"  评分可选: {', '.join(JEV_QUANTS)}")
        return 1

    # 预估下载量
    total_mb = (OCR_QUANTS[ocr_q] + JEV_QUANTS[jev_q] + 901 + 671
                + 1200 + 12)  # 模型 + 投影器 + 引擎 + Python
    log("=" * 60)
    log(f"  识别模型: MiniCPM-OCR-1_0-{ocr_q}.gguf  ({OCR_QUANTS[ocr_q]} MB)")
    log(f"  评分模型: MiniCPM-OCR-Jev-{jev_q}.gguf  ({JEV_QUANTS[jev_q]} MB)")
    log(f"  视觉投影器 ×2,推理引擎,便携 Python 及其依赖")
    log(f"  预计下载约 {human(total_mb * 1024 * 1024)},磁盘占用更多")
    log(f"  下载后自动做 SHA256 校验(官方公布值);加 --no-verify 可跳过")
    log("=" * 60)

    # 磁盘空间检查
    free_mb = shutil.disk_usage(BASE).free / (1000 * 1000)
    if free_mb < total_mb * 1.5:
        log(f"⚠ 磁盘剩余 {human(free_mb * 1000 * 1000)} 可能不足"
            f"(下载+解压约需 {human(total_mb * 1.5 * 1000 * 1000)})")

    if not args.yes:
        s = input("确认开始下载? [Y/n]: ").strip().lower()
        if s in ("n", "no"):
            log("已取消。")
            return 0

    try:
        setup_python()
        setup_engine()
        setup_models(ocr_q, jev_q)
        write_config(ocr_q, jev_q)
    except Exception as e:  # noqa: BLE001
        log(f"\n✗ 出错了: {e}")
        log("  可重新运行本脚本续传(已下载的部分会保留)。")
        return 1

    log("")
    log("=" * 60)
    log("  ✓ 全部就绪!")
    log("  双击「启动MiniCPM-OCR.bat」即可使用")
    log("  首次启动需把模型载入显存,约 20~60 秒")
    log("=" * 60)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        log("\n已中断,可重新运行续传。")
        sys.exit(130)
