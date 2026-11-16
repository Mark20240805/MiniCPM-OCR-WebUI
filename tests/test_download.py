#!/usr/bin/env python3
"""下载层测试:多源挑选、分段下载、慢源切换。全部在本机起服务,不联网。

运行:
    runtime\\python.exe -m unittest discover -s tests -v
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import tempfile
import threading
import time
import unittest
import warnings
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

import setup_download as sd  # noqa: E402

DATA = os.urandom(2 * 1024 * 1024)      # 2 MB
# 测试自建的 http.server 在收尾时会残留监听套接字,与本项目代码无关
warnings.simplefilter("ignore", ResourceWarning)


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _sha_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def serve(data: bytes, rate: float | None = None):
    """起一个支持 Range 的临时服务;rate 为每秒字节数(限速)。"""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def handle_one_request(self):
            try:
                super().handle_one_request()
            except (ConnectionAbortedError, ConnectionResetError, OSError):
                self.close_connection = True

        def do_GET(self):
            start, end = 0, len(data) - 1
            m = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or "")
            if m:
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else end
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(data)}")
            else:
                self.send_response(200)
            self.send_header("Content-Length", str(end - start + 1))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            pos = start
            try:
                while pos <= end:
                    piece = data[pos:min(pos + 32 * 1024, end + 1)]
                    self.wfile.write(piece)
                    pos += len(piece)
                    if rate:
                        time.sleep(len(piece) / rate)
            except (BrokenPipeError, ConnectionResetError):
                pass

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    srv.handle_error = lambda *a: None
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}/f.bin"


class DownloadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.saved = (sd.DL_WORKERS, sd.RANGE_MIN_SIZE, sd.MIN_SPEED,
                      sd.SLOW_GRACE, sd.SLOW_MIN_REMAIN, sd.SPEED_SAMPLE)
        sd.SPEED_SAMPLE = 0.5
        sd.RANGE_MIN_SIZE = 64 * 1024       # 测试文件很小,放开门槛
        sd.DL_WORKERS = 4

    def tearDown(self):
        (sd.DL_WORKERS, sd.RANGE_MIN_SIZE, sd.MIN_SPEED,
         sd.SLOW_GRACE, sd.SLOW_MIN_REMAIN, sd.SPEED_SAMPLE) = self.saved
        for name in os.listdir(self.tmp):
            try:
                os.remove(os.path.join(self.tmp, name))
            except OSError:
                pass
        os.rmdir(self.tmp)

    def test_ranged_download_is_intact(self):
        srv, url = serve(DATA)
        try:
            dest = os.path.join(self.tmp, "ranged.bin")
            self.assertTrue(sd._download_ranged(url, dest, "测试"))
            self.assertEqual(_sha_file(dest), _sha(DATA))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_single_stream_download_is_intact(self):
        srv, url = serve(DATA)
        try:
            dest = os.path.join(self.tmp, "single.bin")
            sd._download_one(url, dest, "测试", allow_ranged=False)
            self.assertEqual(_sha_file(dest), _sha(DATA))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_pick_source_prefers_fast_one(self):
        slow_srv, slow = serve(DATA, rate=1024 * 1024)
        fast_srv, fast = serve(DATA)
        try:
            picked = sd._pick_source([slow, "http://127.0.0.1:9/none", fast], "测试")
            self.assertEqual(picked, fast)
        finally:
            slow_srv.shutdown()
            fast_srv.shutdown()

    def test_slow_source_raises_and_keeps_partial(self):
        srv, url = serve(DATA, rate=32 * 1024)      # 32 KB/s
        sd.MIN_SPEED, sd.SLOW_GRACE, sd.SLOW_MIN_REMAIN = 256 * 1024, 1, 0
        dest = os.path.join(self.tmp, "slow.bin")
        try:
            with self.assertRaises(sd.SlowSource):
                sd._download_one(url, dest, "测试", allow_ranged=False)
            self.assertGreater(os.path.getsize(dest), 0)   # 已下载部分保留
        finally:
            srv.shutdown()
            srv.server_close()

    def test_download_falls_back_to_next_source(self):
        """第一源过慢 → 切到第二源 → 续传后哈希仍正确。"""
        slow_srv, slow = serve(DATA, rate=64 * 1024)
        fast_srv, fast = serve(DATA)
        sd.MIN_SPEED, sd.SLOW_GRACE, sd.SLOW_MIN_REMAIN = 1024 * 1024, 1, 0
        orig_pick = sd._pick_source
        sd._pick_source = lambda urls, desc: urls[0]     # 强制先走慢源
        dest = os.path.join(self.tmp, "fallback.bin")
        try:
            sd.download(slow, dest, "测试", [fast], expected=_sha(DATA))
            self.assertEqual(_sha_file(dest), _sha(DATA))
        finally:
            sd._pick_source = orig_pick
            slow_srv.shutdown()
            fast_srv.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)
