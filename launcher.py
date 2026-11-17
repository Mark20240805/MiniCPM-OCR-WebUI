#!/usr/bin/env python3
"""MiniCPM-OCR 整合包 Windows 一键启动器。

职责:
  1. 启动 llama.cpp 推理引擎 × 2:
       - MiniCPM-OCR-1.0 识别服务(OpenAI 兼容 /v1/chat/completions)
       - MiniCPM-OCR-Jev 评分服务(llama.cpp /v1/systemone 决策接口)
  2. 启动包内便携 Python 跑 WebUI(app/server.py)
  3. 就绪后自动打开浏览器,并保持控制台显示日志
  4. 内置控制通道(127.0.0.1:18999):供 WebUI 按需「卸载引擎释放显存 /
     唤醒引擎」,实现空闲自动休眠 + 请求时自动重启
  5. 全部子进程绑定在同一 Job Object 上:无论 Ctrl+C、直接关闭窗口还是
     启动器被强杀,服务都会随之自动停止,不留后台残留

所有组件均为包内自带,不依赖系统 Python / 显卡驱动之外的任何环境。
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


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

BASE = Path(__file__).resolve().parent
RUNTIME_PY = BASE / "runtime" / "python.exe"
LLAMA_SERVER = BASE / "llamacpp" / "llama-server.exe"
APP_PY = BASE / "app" / "server.py"
APP_INDEX = BASE / "app" / "index.html"
CONFIG_PATH = BASE / "config.json"
LOGS = BASE / "logs"
PID_FILE = LOGS / "pids.json"
LOG_MAX_BYTES = 8 * 1024 * 1024   # 单个日志超过 8 MB 就轮转一份

NVIDIA_SMI = shutil.which("nvidia-smi")

CTL_PORT_CANDIDATES = [18999, 18990, 18991, 18992, 18993]

# 引擎注册表:name -> {proc, port, cfg, loaded}
ENGINES: dict[str, dict] = {}
ENGINES_LOCK = threading.Lock()
WAKE_LOCK = threading.Lock()   # 串行化唤醒,避免并发请求重复拉起同一个引擎
SHUTDOWN = threading.Event()   # 控制通道 /shutdown 触发退出(等价于 Ctrl+C)

# 本机服务健康检查一律绕过系统代理(用户机器上可能设置 http_proxy,
# 代理会拦截 127.0.0.1 请求并返回 502)
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def setup_job_object() -> None:
    """把启动器进程绑进带 KILL_ON_JOB_CLOSE 的 Job Object。

    之后创建的子进程(两个 llama-server / WebUI)自动继承同一 Job;
    启动器进程以任何方式退出(关窗口/被 taskkill/崩溃)时,系统内核
    会连带终止 Job 内全部进程,保证不残留后台服务。Win10/11 支持嵌套
    Job,即使从终端/IDE 内启动也有效;绑定失败则静默退回旧行为。
    """
    from ctypes import wintypes

    k32 = ctypes.windll.kernel32
    JobObjectExtendedLimitInformation = 9
    JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000

    class IO_COUNTERS(ctypes.Structure):
        _fields_ = [(n, ctypes.c_ulonglong) for n in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

    class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", ctypes.c_ulong),
        ]

    class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
            ("IoInfo", IO_COUNTERS),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    job = k32.CreateJobObjectW(None, None)
    if not job:
        return
    info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
    info.BasicLimitInformation.LimitFlags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not k32.SetInformationJobObject(job, JobObjectExtendedLimitInformation,
                                       ctypes.byref(info), ctypes.sizeof(info)):
        return
    if not k32.AssignProcessToJobObject(job, k32.GetCurrentProcess()):
        return
    # 句柄保持打开即可:启动器进程退出时句柄随之关闭,触发 KILL_ON_JOB_CLOSE。
    globals()["_JOB_HANDLE"] = job


def load_config() -> dict:
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _pid_alive(pid: int) -> bool:
    k32 = ctypes.windll.kernel32
    SYNCHRONIZE = 0x00100000
    WAIT_TIMEOUT = 0x00000102
    try:
        h = k32.OpenProcess(SYNCHRONIZE, False, int(pid))
    except Exception:
        return False
    if not h:
        return False
    try:
        return k32.WaitForSingleObject(h, 0) == WAIT_TIMEOUT
    finally:
        k32.CloseHandle(h)


def gpu_vram_str() -> str:
    """返回 '显存 6.7/8.0GB' 之类的字串;查询失败返回空。"""
    if not NVIDIA_SMI:
        return ""
    try:
        out = subprocess.run(
            [NVIDIA_SMI, "--query-gpu=memory.used,memory.total",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5,
            creationflags=0x08000000,
        ).stdout.strip().splitlines()
        if out:
            used, total = (out[0].split(",") + ["", ""])[:2]
            return f"显存 {int(used)/1024:.1f}/{int(total)/1024:.1f}GB"
    except Exception:
        pass
    return ""


def lan_ip() -> str:
    """获取本机局域网 IP(UDP connect 技巧,不发实际数据包);失败回退 127.0.0.1。"""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def log(msg: str) -> None:
    print(f"[启动器] {msg}", flush=True)


def open_log(name: str):
    """以追加方式打开日志;超过 8 MB 先把旧文件轮转成 .1(只留一份)。

    常驻跑几周后,llama.cpp 会把每个请求的耗时都写进日志,
    logs\\ 目录会一直膨胀;这里给个上限,避免用户某天发现日志占了几个 G。
    """
    LOGS.mkdir(exist_ok=True)
    path = LOGS / name
    try:
        if path.is_file() and path.stat().st_size > LOG_MAX_BYTES:
            path.replace(path.with_name(path.name + ".1"))
    except OSError:
        pass
    return open(path, "a", encoding="utf-8")


def http_ok(url: str, timeout: float = 2.0) -> bool:
    try:
        with _OPENER.open(url, timeout=timeout):
            return True
    except Exception:
        return False


def port_busy(port: int) -> bool:
    """TCP 连接判断端口是否已被占用(不要求对方是 HTTP 服务)。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.4)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False
    finally:
        s.close()


def wait_http(url: str, deadline_s: float, what: str,
              proc: subprocess.Popen | None = None) -> bool:
    t0 = time.time()
    while time.time() - t0 < deadline_s:
        # 进程已经退出时立即返回:缺 DLL / 驱动不兼容时能马上给出信号
        if proc is not None and proc.poll() is not None:
            print()
            log(f"{what} 进程已退出(退出码 {proc.returncode}),停止等待")
            return False
        if http_ok(url, timeout=2.0):
            return True
        time.sleep(1.0)
        print(".", end="", flush=True)
    print()
    log(f"等待 {what} 超时({deadline_s:.0f} 秒)")
    return False


def free_port(candidates: list[int]) -> int | None:
    for p in candidates:
        try:
            port = int(p)
        except (TypeError, ValueError):
            continue
        if not port_busy(port):
            return port
    return None


def start_llama(name: str, cfg: dict, ngl: int) -> tuple[subprocess.Popen, int] | None:
    """启动一个 llama-server 实例,返回 (进程, 端口);失败返回 None。"""
    model_path = BASE / "models" / cfg["model"]
    mmproj_path = BASE / "models" / cfg["mmproj"]
    if not model_path.is_file() or not mmproj_path.is_file():
        log(f"✗ {name} 模型文件缺失:")
        log(f"    {model_path}  {'存在' if model_path.is_file() else '缺失'}")
        log(f"    {mmproj_path}  {'存在' if mmproj_path.is_file() else '缺失'}")
        log("  请确认 models\\ 目录完整(详见 使用说明.txt)。")
        return None

    port = free_port(cfg["port_candidates"])
    if port is None:
        log(f"✗ {name} 的候选端口 {cfg['port_candidates']} 全部被占用,请关闭冲突程序后重试")
        return None

    args = [
        str(LLAMA_SERVER),
        "-m", str(model_path),
        "--mmproj", str(mmproj_path),
        "--host", "127.0.0.1",
        "--port", str(port),
        "-ngl", str(ngl),
        "-c", str(cfg.get("ctx_size", 8192)),
        "--parallel", "1",
        "--alias", cfg.get("alias", name),
    ]
    args += [str(x) for x in cfg.get("extra_args", [])]

    log(f"启动 {name}(端口 {port},模型 {cfg['model']})...")
    log("  正在把模型载入显存,首次约 20~60 秒(下方圆点即加载进度)...")
    llog = open_log(f"llama-{name}.log")
    proc = subprocess.Popen(
        args, stdout=llog, stderr=subprocess.STDOUT,
        cwd=str(BASE / "llamacpp"),
        creationflags=0x08000000,  # CREATE_NO_WINDOW
    )
    if not wait_http(f"http://127.0.0.1:{port}/health", 300, name, proc=proc):
        log(f"{name} 启动失败,详见 logs\\llama-{name}.log")
        v = gpu_vram_str()
        if v:
            log(f"  当前 {v};若日志里是 out of memory,请改用更低精度档重装")
        proc.terminate()
        return None
    if proc.poll() is not None:
        # 端口 /health 有应答,但应答的不是我们刚启动的进程(已退出)
        # → 端口被其他程序占用,误判就绪
        log(f"✗ {name} 进程启动后立刻退出,端口 {port} 上的应答来自其他程序。")
        log("  请检查端口占用(任务管理器/ netstat -ano),或改 config.json 端口候选。")
        return None
    log(f"{name} 已就绪({cfg['model']})")
    return proc, port


# ────────────────────────── 控制通道 ──────────────────────────

def _ctl_status() -> dict:
    with ENGINES_LOCK:
        return {
            name: {
                "loaded": e["loaded"] and e["proc"].poll() is None,
                "port": e["port"],
            }
            for name, e in ENGINES.items()
        }


def _ctl_unload(name: str) -> dict:
    if name not in ENGINES:
        return {"error": f"未知引擎 {name}", "ok": False}
    eng = ENGINES[name]
    with ENGINES_LOCK:
        if not eng["loaded"]:
            return {"ok": True, "loaded": False, "note": "本已休眠"}
        eng["loaded"] = False  # 先标记,再停进程,避免主循环误判"意外退出"
        try:
            eng["proc"].terminate()
        except Exception:
            pass
    log(f"⚡ {name} 引擎已休眠(空闲卸载,显存已释放)")
    return {"ok": True, "loaded": False}


def _ctl_wake(name: str) -> dict:
    if name not in ENGINES:
        return {"error": f"未知引擎 {name}", "ok": False}
    eng = ENGINES[name]
    with WAKE_LOCK:
        with ENGINES_LOCK:
            if eng["loaded"] and eng["proc"].poll() is None:
                return {"ok": True, "loaded": True, "port": eng["port"]}
        # 重新加载(慢,不能占用 ENGINES_LOCK,否则状态查询会阻塞)
        res = start_llama(name, eng["cfg"], int(load_config().get("ngl", 999)))
        if res is None:
            return {"ok": False, "error": f"{name} 唤醒失败,详见 logs\\llama-{name}.log"}
        proc, port = res
        with ENGINES_LOCK:
            eng["proc"], eng["port"], eng["loaded"] = proc, port, True
    log(f"⚡ {name} 引擎已唤醒(端口 {port})")
    return {"ok": True, "loaded": True, "port": port}


class CtlHandler(BaseHTTPRequestHandler):
    server_version = "MiniCPM-OCR-Ctl/1.0"

    def log_message(self, fmt, *args):
        pass  # 控制通道请求不刷屏

    def _json(self, obj, code: int = 200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/status":
            self._json(_ctl_status())
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        try:
            # 先把请求体读干净,否则提前返回 403 时客户端会看到连接被中止,
            # 而不是完整的 403 响应(浏览器和 curl 都可能报 socket 错误)。
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if 0 < n <= 1024 * 1024 else b""
            # 控制通道只给本机 WebUI 用:拒绝浏览器跨站请求。
            # 恶意网页可以用 text/plain 发简单 POST,所以同时要求 application/json
            # (跨站 JSON 会触发 preflight,而本服务不响应 OPTIONS)。
            if self.headers.get("Origin"):
                self._json({"error": "forbidden: cross-origin request", "ok": False}, 403)
                return
            ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self._json({"error": "forbidden: content-type must be application/json",
                            "ok": False}, 403)
                return
            if n < 0 or n > 1024 * 1024:
                self._json({"error": "request body too large", "ok": False}, 413)
                return
            body = json.loads(raw or b"{}")
            name = body.get("name")
            if self.path == "/unload":
                self._json(_ctl_unload(name))
            elif self.path == "/wake":
                self._json(_ctl_wake(name))
            elif self.path == "/shutdown":
                # 供「停止.bat」在终端窗口丢失/卡住时优雅退出:走正常收尾流程
                SHUTDOWN.set()
                self._json({"ok": True, "note": "正在关闭全部服务"})
            else:
                self._json({"error": "not found"}, 404)
        except Exception as e:
            self._json({"error": str(e), "ok": False}, 500)


def start_ctl_server() -> int:
    port = free_port(CTL_PORT_CANDIDATES)
    if port is None:
        port = 0  # 交给系统分配
    httpd = ThreadingHTTPServer(("127.0.0.1", port), CtlHandler)
    actual = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return actual


def main() -> int:
    setup_job_object()
    cfg = load_config()
    log("═" * 60)
    log("  MiniCPM-OCR · OpenBMB 文档识别 + 质量评分 一键整合包")
    log("  识别: MiniCPM-OCR-1.0 (1.3B)   评分: MiniCPM-OCR-Jev (2B)")
    log("═" * 60)

    if not RUNTIME_PY.is_file():
        log("整合包不完整:缺少 runtime\\python.exe")
        return 1
    if not LLAMA_SERVER.is_file():
        log("整合包不完整:缺少 llamacpp\\llama-server.exe")
        return 1
    if not APP_PY.is_file():
        log("整合包不完整:缺少 app\\server.py")
        return 1
    if not APP_INDEX.is_file():
        log("整合包不完整:缺少 app\\index.html")
        return 1
    if not isinstance(cfg, dict) or not cfg.get("ocr") or not cfg.get("jev"):
        log("config.json 缺失或格式不正确,请先运行 install.bat / setup_download.py")
        return 1
    for _name in ("ocr", "jev"):
        _c = cfg.get(_name)
        if (not isinstance(_c, dict) or not _c.get("model")
                or not _c.get("mmproj")
                or not isinstance(_c.get("port_candidates"), list)
                or not _c.get("port_candidates")):
            log(f"config.json 的 {_name} 配置不完整(需要 model / mmproj / port_candidates)")
            log("请重新运行 install.bat / setup_download.py 生成默认配置")
            return 1

    LOGS.mkdir(exist_ok=True)

    # ── 0. 防止重复启动(占位文件登记 launcher 自身 PID)─────────
    if PID_FILE.exists():
        claim_pid = None
        try:
            claim_pid = json.loads(PID_FILE.read_text(encoding="utf-8")).get("launcher")
        except Exception:
            pass
        if claim_pid and claim_pid != os.getpid() and _pid_alive(claim_pid):
            log("═" * 60)
            log(f"✗ 检测到整合包已经在运行(PID {claim_pid} 的启动窗口)。")
            log("  请直接使用原来的窗口/网页;若要重启,先关闭原窗口再双击启动。")
            log("  如确认没有在运行,可删除 logs\\pids.json 后重试。")
            log("═" * 60)
            return 1
        log("发现上次未清理干净的 pids.json(属已退出的实例),忽略并继续。")
        PID_FILE.unlink(missing_ok=True)
    # 立刻登记本实例,防止并发二次启动
    PID_FILE.write_text(json.dumps({"launcher": os.getpid()}, ensure_ascii=False),
                        encoding="utf-8")

    try:
        ngl = int(cfg.get("ngl", 999))
    except (TypeError, ValueError):
        log("config.json 的 ngl 必须是整数(如 999)")
        return 1

    # ── 1. 识别服务 MiniCPM-OCR-1.0 ─────────────────────────────
    vram0 = gpu_vram_str()
    if vram0:
        log(f"启动前显存占用 {vram0}(双模型常驻约需 5.8 GB)")
    ocr = start_llama("ocr", cfg.get("ocr", {}), ngl)
    if ocr is None:
        return 1
    ocr_proc, ocr_port = ocr
    ENGINES["ocr"] = {"proc": ocr_proc, "port": ocr_port,
                      "cfg": cfg.get("ocr", {}), "loaded": True}

    # ── 2. 评分服务 MiniCPM-OCR-Jev ──────────────────────────────
    jev = start_llama("jev", cfg.get("jev", {}), ngl)
    if jev is None:
        ocr_proc.terminate()
        return 1
    jev_proc, jev_port = jev
    ENGINES["jev"] = {"proc": jev_proc, "port": jev_port,
                      "cfg": cfg.get("jev", {}), "loaded": True}

    # ── 2.5 控制通道 ────────────────────────────────────────────
    ctl_port = start_ctl_server()
    idle_cfg = cfg.get("idle_unload", {})
    if not isinstance(idle_cfg, dict):
        idle_cfg = {}
    idle_enabled = bool(idle_cfg.get("enabled", True))
    try:
        idle_seconds = max(10, min(3600, int(idle_cfg.get("idle_seconds", 300))))
    except (TypeError, ValueError):
        log("config.json 的 idle_unload.idle_seconds 不是整数,改用默认 300 秒")
        idle_seconds = 300
    _targets = idle_cfg.get("targets", ["ocr", "jev"])
    if isinstance(_targets, str):
        _targets = [t.strip() for t in _targets.split(",")]
    _targets = [t for t in _targets if t in ("ocr", "jev")] or ["ocr", "jev"]
    idle_targets = ",".join(_targets)
    log(f"控制通道已就绪(端口 {ctl_port});空闲休眠 {'开' if idle_enabled else '关'}"
        f"({idle_seconds} 秒,目标 {idle_targets})")

    # ── 3. WebUI ─────────────────────────────────────────────────
    webui_cfg = cfg.get("webui")
    if not isinstance(webui_cfg, dict):
        webui_cfg = {}
    lan = bool(webui_cfg.get("lan", False))
    webui_host = "0.0.0.0" if lan else "127.0.0.1"
    _webui_ports = webui_cfg.get(
        "port_candidates", [18800, 18801, 18802, 18803, 18804, 18805])
    if not isinstance(_webui_ports, list) or not _webui_ports:
        _webui_ports = [18800, 18801, 18802, 18803, 18804, 18805]
    webui_port = free_port(_webui_ports)
    if webui_port is None:
        log("WebUI 候选端口全部被占用,请关闭占用程序后重试")
        ocr_proc.terminate()
        jev_proc.terminate()
        return 1

    app_env = os.environ.copy()
    app_env.update({
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "MINICPM_OCR_PORT": str(ocr_port),
        "MINICPM_JEV_PORT": str(jev_port),
        "MINICPM_CTL_PORT": str(ctl_port),
        "MINICPM_IDLE_ENABLED": "1" if idle_enabled else "0",
        "MINICPM_IDLE_SECONDS": str(idle_seconds),
        "MINICPM_IDLE_TARGETS": idle_targets,
        "NO_PROXY": "127.0.0.1,localhost",
        "no_proxy": "127.0.0.1,localhost",
    })
    log(f"启动 WebUI 服务(端口 {webui_port},监听 {webui_host})...")
    demo_log = open_log("demo.log")
    demo_proc = subprocess.Popen(
        [str(RUNTIME_PY), str(APP_PY), "--port", str(webui_port),
         "--host", webui_host],
        env=app_env, stdout=demo_log, stderr=subprocess.STDOUT,
        cwd=str(BASE / "app"),
        # 不接控制台:Ctrl+C 只落到启动器,由启动器统一收尾(否则 WebUI 会同时
        # 收到一次中断、在 demo.log 里留下无意义的 traceback)
        creationflags=0x08000000,  # CREATE_NO_WINDOW
    )

    # ── 4. 看门狗 ────────────────────────────────────────────────
    children = [ocr_proc.pid, jev_proc.pid, demo_proc.pid]
    watchdog_log = open(LOGS / "watchdog.log", "w", encoding="utf-8")
    subprocess.Popen(
        [str(RUNTIME_PY), str(BASE / "watchdog.py"), str(os.getpid()), *map(str, children)],
        stdout=watchdog_log, stderr=subprocess.STDOUT,
        creationflags=0x08000000,
        cwd=str(BASE),
    )
    log(f"看门狗已就位(守护 PID {os.getpid()})")

    PID_FILE.write_text(json.dumps({
        "launcher": os.getpid(),
        "ocr": ocr_proc.pid, "jev": jev_proc.pid, "demo": demo_proc.pid,
        "ocr_port": ocr_port, "jev_port": jev_port, "demo_port": webui_port,
    }, ensure_ascii=False), encoding="utf-8")

    url = f"http://127.0.0.1:{webui_port}/"
    if wait_http(url + "api/health", 90, "WebUI", proc=demo_proc):
        log("═" * 60)
        log(f"✔ MiniCPM-OCR 已就绪: {url}")
        if lan:
            log(f"  局域网访问(手机/平板): http://{lan_ip()}:{webui_port}/")
        log(f"  识别服务 OpenAI 接口: http://127.0.0.1:{ocr_port}/v1")
        log(f"  评分服务决策接口:     http://127.0.0.1:{jev_port}/v1/systemone")
        log("  本窗口常驻显示运行状态(每 30 秒刷新);关闭本窗口即停止全部服务")
        log("  详细后台日志: logs\\llama-ocr.log / llama-jev.log / demo.log")
        log("═" * 60)
        try:
            webbrowser.open(url)
        except Exception:
            log(f"(请手动打开浏览器访问 {url})")
    else:
        log("WebUI 启动失败,详见 logs\\demo.log")
        for p in (demo_proc, jev_proc, ocr_proc):
            p.terminate()
        return 1

    # ── 5. 常驻直到退出 ──────────────────────────────────────────
    t0 = time.time()
    last_beat = 0.0
    try:
        while not SHUTDOWN.is_set():
            # WebUI 退出 → 关闭全部(引擎可能被空闲休眠,不再作为退出依据)
            if demo_proc.poll() is not None:
                log("WebUI 已退出,随之关闭全部服务")
                break
            # 引擎意外退出(非主动休眠)→ 标记休眠,下次请求会自动唤醒
            with ENGINES_LOCK:
                for name, eng in ENGINES.items():
                    if eng["loaded"] and eng["proc"].poll() is not None:
                        log(f"⚠ {name} 引擎意外退出,已标记为休眠(下次请求自动重启)")
                        eng["loaded"] = False
            now = time.time()
            if now - last_beat >= 30:
                last_beat = now
                up = int(now - t0)
                vram = gpu_vram_str()

                def state(name):
                    e = ENGINES[name]
                    if e["loaded"] and e["proc"].poll() is None:
                        return "●"
                    return "◌" if not e["loaded"] else "○"

                extra = f" · {vram}" if vram else ""
                log(f"[状态] 已运行 {up//60}m{up%60:02d}s · "
                    f"识别 {state('ocr')} 评分 {state('jev')} 网页 ●"
                    f"{extra} · {url}"
                    f"({'◌=已休眠,请求时自动唤醒' if idle_enabled else ''})")
            SHUTDOWN.wait(2)
    except KeyboardInterrupt:
        log("收到退出信号,正在关闭服务...")
    else:
        if SHUTDOWN.is_set():
            log("收到停止指令,正在关闭服务...")
    finally:
        with ENGINES_LOCK:
            for eng in ENGINES.values():
                if eng["proc"].poll() is None:
                    try:
                        eng["proc"].terminate()
                    except Exception:
                        pass
        if demo_proc.poll() is None:
            try:
                demo_proc.terminate()
            except Exception:
                pass
        try:
            PID_FILE.unlink(missing_ok=True)
        except Exception:
            pass
        log("已全部停止,再见")
    return 0


if __name__ == "__main__":
    sys.exit(main())
