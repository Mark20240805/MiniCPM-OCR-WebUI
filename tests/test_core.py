#!/usr/bin/env python3
"""核心逻辑测试:不需要显卡、不需要模型权重。

运行方式(任选其一):

    runtime\\python.exe -m unittest discover -s tests -v
    python tests\\test_core.py

覆盖范围:页码解析、Word 表格转 Markdown、配置合并、zip slip 防护、
控制通道的跨站拦截、图片体积上限。这些都是最容易改坏、又最难靠手工
点击发现的逻辑,所以优先做成自动化测试。
"""

from __future__ import annotations

import base64
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import ThreadingHTTPServer

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "app"))

import launcher                      # noqa: E402
import setup_download as sd          # noqa: E402

try:
    import server as srv             # noqa: E402
    _SRV_ERR = None
except ImportError as exc:           # 缺 Pillow / pypdfium2 等依赖时跳过相关用例
    srv = None
    _SRV_ERR = exc
# 其他异常(NameError / SyntaxError 等)不捕获:那是真 bug,应该让测试直接失败,
# 而不是悄无声息地跳过 8 个用例。


class PageSpecTest(unittest.TestCase):
    """PDF 页码范围解析。"""

    def setUp(self):
        if srv is None:
            self.skipTest(f"app/server.py 无法导入: {_SRV_ERR}")

    def test_all_forms_mean_every_page(self):
        for spec in ("", None, "all", "ALL", "全部", "*"):
            self.assertIsNone(srv.parse_page_spec(spec, 10), spec)

    def test_range_and_list(self):
        self.assertEqual(srv.parse_page_spec("1-3", 10), [1, 2, 3])
        self.assertEqual(srv.parse_page_spec("5,2", 10), [2, 5])
        self.assertEqual(srv.parse_page_spec("1-3,8", 10), [1, 2, 3, 8])

    def test_reversed_and_fullwidth(self):
        self.assertEqual(srv.parse_page_spec("3-1", 10), [1, 2, 3])
        self.assertEqual(srv.parse_page_spec("1；2，3", 10), [1, 2, 3])

    def test_out_of_range_is_filtered(self):
        self.assertEqual(srv.parse_page_spec("0,1,99", 5), [1])

    def test_limit_stops_runaway_range(self):
        # 1-999999999 这种输入必须在收集到 limit 个后立刻停下
        got = srv.parse_page_spec("0-999999999", 500, limit=20)
        self.assertEqual(len(got), 20)

    def test_bad_syntax_raises(self):
        with self.assertRaises(RuntimeError):
            srv.parse_page_spec("abc", 10)


class DocxTableTest(unittest.TestCase):
    """Word 表格转 Markdown:竖线转义与列数。"""

    def setUp(self):
        if srv is None:
            self.skipTest(f"app/server.py 无法导入: {_SRV_ERR}")

    def test_table_becomes_contiguous_markdown(self):
        try:
            from docx import Document
        except ImportError:
            self.skipTest("未安装 python-docx")

        doc = Document()
        doc.add_paragraph("说明")
        t = doc.add_table(rows=2, cols=2)
        t.cell(0, 0).text = "A|B"
        t.cell(0, 1).text = "C"
        t.cell(1, 0).text = "1"
        t.cell(1, 1).text = "2"
        doc.add_paragraph("结尾")
        buf = io.BytesIO()
        doc.save(buf)

        md, _ = srv.docx_to_markdown(buf.getvalue(), ocr_embedded=False)
        lines = md.splitlines()
        idx = [i for i, ln in enumerate(lines) if ln.startswith("|")]
        self.assertEqual(len(idx), 3, md)          # 表头 + 分隔 + 1 行
        self.assertEqual(idx, list(range(idx[0], idx[0] + 3)),
                         "表格行必须连续,不能被空行拆开")
        self.assertEqual(lines[idx[0]].replace("\\|", "").count("|"), 3)  # 2 列
        self.assertIn("A\\|B", lines[idx[0]])           # 单元格内竖线被转义


class ConfigMergeTest(unittest.TestCase):
    """config.json 只更新模型名,用户改过的其他项要保留。"""

    def test_nested_merge_keeps_untouched_keys(self):
        base = {"ocr": {"model": "old.gguf", "ctx_size": 4096},
                "webui": {"lan": True, "port_candidates": [18800]}}
        new = {"ocr": {"model": "new.gguf"}}
        out = sd._merge_cfg(base, new)
        self.assertEqual(out["ocr"]["model"], "new.gguf")
        self.assertEqual(out["ocr"]["ctx_size"], 4096)
        self.assertTrue(out["webui"]["lan"])
        self.assertEqual(base["ocr"]["model"], "old.gguf")   # 不改原对象


class ZipSlipTest(unittest.TestCase):
    """解压前必须挡住写到目标目录之外的条目。"""

    def test_normal_zip_extracts(self):
        with tempfile.TemporaryDirectory() as tmp:
            z = os.path.join(tmp, "ok.zip")
            with zipfile.ZipFile(z, "w") as f:
                f.writestr("a/b.txt", "hi")
            out = os.path.join(tmp, "out")
            sd.extract_zip(z, out)
            with open(os.path.join(out, "a", "b.txt"), encoding="utf-8") as fp:
                self.assertEqual(fp.read(), "hi")

    def test_parent_traversal_is_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            z = os.path.join(tmp, "bad.zip")
            with zipfile.ZipFile(z, "w") as f:
                f.writestr("../evil.txt", "x")
            with self.assertRaises(RuntimeError):
                sd.extract_zip(z, os.path.join(tmp, "out"))


class ControlChannelAuthTest(unittest.TestCase):
    """控制通道只服务本机 WebUI:拒绝跨站与表单请求。"""

    def setUp(self):
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), launcher.CtlHandler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        launcher.SHUTDOWN.clear()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        launcher.SHUTDOWN.clear()

    def _post(self, path, body=b"{}", ctype="application/json", origin=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Content-Type": ctype, "Content-Length": str(len(body))}
        if origin:
            headers["Origin"] = origin
        conn.request("POST", path, body, headers)
        resp = conn.getresponse()
        data = resp.read().decode()
        conn.close()
        return resp.status, data

    def test_cross_origin_rejected(self):
        code, _ = self._post("/unload", b'{"name":"ocr"}', origin="http://evil.com")
        self.assertEqual(code, 403)
        self.assertFalse(launcher.SHUTDOWN.is_set())

    def test_plain_text_rejected(self):
        code, _ = self._post("/unload", b'{"name":"ocr"}', ctype="text/plain")
        self.assertEqual(code, 403)

    def test_shutdown_sets_flag(self):
        code, data = self._post("/shutdown")
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(data)["ok"])
        self.assertTrue(launcher.SHUTDOWN.is_set())


class ImageGuardTest(unittest.TestCase):
    """图片要先验尺寸,避免解压炸弹把内存打满。"""

    def setUp(self):
        if srv is None:
            self.skipTest(f"app/server.py 无法导入: {_SRV_ERR}")

    def test_oversized_image_is_rejected(self):
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (32, 32), "white").save(buf, "PNG")
        b64 = base64.b64encode(buf.getvalue()).decode()

        srv._validate_image_b64(b64)                 # 正常图应通过
        old = srv.MAX_IMAGE_PIXELS
        srv.MAX_IMAGE_PIXELS = 10                    # 人为压低上限
        try:
            with self.assertRaises(RuntimeError):
                srv._validate_image_b64(b64)
        finally:
            srv.MAX_IMAGE_PIXELS = old


class ExportTest(unittest.TestCase):
    """多页 PDF 导出:正文与 OTSL 表格必须同时保留。"""

    TEXT = (
        "<!-- 第 1 页 -->\n\n第一页正文 A\n\n表格前的说明：\n"
        "<otsl><fcel>姓名<fcel>年龄<nl><fcel>张三<fcel>28</otsl>\n\n"
        "表格后的说明 B\n\n---\n\n"
        "<!-- 第 2 页 -->\n\n第二页正文 C\n\n---\n\n"
        "<!-- 第 3 页 -->\n第三页正文 D"
    )

    @classmethod
    def setUpClass(cls):
        if srv is None:
            raise unittest.SkipTest(f"app/server.py 无法导入: {_SRV_ERR}")

    def test_docx_keeps_prose_from_every_page(self):
        from docx import Document
        doc = Document(io.BytesIO(srv.export_docx(self.TEXT, "text")))
        paras = [p.text for p in doc.paragraphs]
        for want in ("第 1 页", "第 2 页", "第 3 页", "第一页正文 A",
                     "表格前的说明：", "表格后的说明 B", "第二页正文 C", "第三页正文 D"):
            self.assertIn(want, paras)
        self.assertTrue(doc.tables, "表格未被导出")
        flat = [c.text for row in doc.tables[0].rows for c in row.cells]
        self.assertIn("张三", flat)
        self.assertIn("28", flat)

    def test_docx_single_page_prose_only(self):
        from docx import Document
        doc = Document(io.BytesIO(srv.export_docx("只有一段文字\n\n另一段", "text")))
        self.assertIn("只有一段文字", [p.text for p in doc.paragraphs])
        self.assertEqual(len(doc.tables), 0)

    def test_xlsx_keeps_both_text_and_table(self):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(srv.export_xlsx(self.TEXT, "text")))
        self.assertIn("识别结果", wb.sheetnames)
        text = "\n".join(str(c.value or "") for row in wb["识别结果"].iter_rows()
                         for c in row)
        for want in ("第一页正文 A", "表格后的说明 B", "第二页正文 C", "第三页正文 D"):
            self.assertIn(want, text)
        if "表格" in wb.sheetnames:
            cells = [str(c.value or "") for row in wb["表格"].iter_rows()
                     for c in row]
            self.assertIn("张三", cells)

    def test_split_otsl_blocks_preserves_order(self):
        parts = srv._split_otsl_blocks("正文一\n<fcel>A<nl>\n正文二")
        self.assertEqual([flag for flag, _ in parts], [False, True, False])
        self.assertIn("正文一", parts[0][1])
        self.assertIn("正文二", parts[2][1])


class DropZoneTest(unittest.TestCase):
    """拖放区的类型过滤守卫。

    资源管理器拖入走 webkitGetAsEntry(),点击选文件走 dataTransfer.files。
    两条路径必须用同一个过滤函数:曾经只有前者放行图片,导致 PDF / Word
    拖入后没有任何反应,而点击选文件却正常。
    """

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(ROOT, "app", "index.html"), encoding="utf-8") as f:
            cls.html = f.read()

    def test_both_drop_paths_share_one_filter(self):
        self.assertIn("const ACCEPT_OCR", self.html)
        self.assertIn("const ACCEPT_IMG", self.html)
        # 识别页必须放行 PDF 与 Word,评分/质检页只收图片
        ocr = self.html.split("const ACCEPT_OCR", 1)[1].split("\n", 1)[0]
        img = self.html.split("const ACCEPT_IMG", 1)[1].split("\n", 1)[0]
        for ext in ("png", "pdf", "docx"):
            self.assertIn(ext, ocr)
        self.assertIn("png", img)
        self.assertNotIn("pdf", img)

    def test_entry_path_uses_same_accept_argument(self):
        self.assertIn("async function readEntry(entry, out, accept)", self.html)
        self.assertIn("async function filesFromDrop(e, accept)", self.html)
        self.assertNotIn("ondragover =", self.html)   # 旧的分散实现已移除
        self.assertNotIn("ondrop =", self.html)
        self.assertIn("addEventListener(\"dragenter\"", self.html)
        self.assertIn("addEventListener(\"drop\"", self.html)

    def test_all_four_drop_zones_are_wired(self):
        for selector in ("#drop-ocr", "#drop-score", "#drop-pipe", "#drop-qa"):
            self.assertIn(selector, self.html)
        # 定义 1 + 识别页 / 质检页 / 通用单图组件各 1(评分与流水线共用后者)
        self.assertEqual(self.html.count("wireDrop("), 4)


class _FakePdfium:
    """只提供 _start_pdf_job 需要的页数接口,避免测试依赖真实 PDF。"""

    class _Doc:
        def __init__(self, data):
            pass

        def __len__(self):
            return 1

        def close(self):
            pass

    PdfDocument = _Doc


class PdfJobLimitTest(unittest.TestCase):
    """PDF 任务并发上限:满了拒绝新任务(429),而不是无限起后台线程。"""

    def setUp(self):
        if srv is None:
            self.skipTest(f"app/server.py 无法导入: {_SRV_ERR}")
        self._old_pdfium = srv.pdfium
        self._old_jobs = dict(srv.JOBS)
        srv.pdfium = _FakePdfium()
        with srv.JOBS_LOCK:
            srv.JOBS.clear()
            for i in range(srv.MAX_RUNNING_JOBS):
                srv.JOBS[f"running-{i}"] = {"status": "running", "t0": 0.0}

    def tearDown(self):
        srv.pdfium = self._old_pdfium
        with srv.JOBS_LOCK:
            srv.JOBS.clear()
            srv.JOBS.update(self._old_jobs)

    def test_start_job_raises_when_full(self):
        with self.assertRaises(srv.JobBusy):
            srv._start_pdf_job(b"%PDF-1.4", "识别", 150, 5)

    def test_http_returns_429_when_full(self):
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), srv.Handler)
        port = httpd.server_address[1]
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        try:
            body = json.dumps({"file_b64": base64.b64encode(b"%PDF-1.4").decode(),
                               "task": "text"}).encode()
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/api/pdf/start", body,
                         {"Content-Type": "application/json",
                          "Content-Length": str(len(body))})
            resp = conn.getresponse()
            data = json.loads(resp.read().decode())
            conn.close()
            self.assertEqual(resp.status, 429)
            self.assertIn("PDF 任务", data["error"])
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
