# MiniCPM-OCR 整合包（Windows 离线版）

[![tests](https://github.com/Mark20240805/MiniCPM-OCR-WebUI/actions/workflows/tests.yml/badge.svg)](https://github.com/Mark20240805/MiniCPM-OCR-WebUI/actions/workflows/tests.yml)

把 **MiniCPM-OCR-1.0**（文档识别）和 **MiniCPM-OCR-Jev**（识别质量评分）打包成 Windows 上开箱即用的本地服务：自带中文 WebUI，模型与推理引擎一次下载，之后**完全离线**运行。

> Windows offline all-in-one for MiniCPM-OCR-1.0 + Jev (OCR + quality scoring), with a local WebUI. Code only — a one-shot installer fetches everything from official sources.

<p align="center">
  <img src="docs/screenshot.png" alt="MiniCPM-OCR WebUI 文字识别页" width="1000">
</p>

仓库只含代码与安装脚本，模型和推理引擎在安装时从官方源下载，不随仓库分发。

> **非官方项目**：这是第三方整合包，与 OpenBMB / 面壁智能无隶属关系，也未获得其背书；模型权重与 llama.cpp 分别遵循 Apache-2.0 与 MIT。

## 功能

- **文档识别**：图片 / PDF / Word(.docx) → 文字、表格、公式、印章、图表转表格、关键信息抽取（KIE）
- **质量评分**：Jev 对「原图 + 识别文本」打 0~1 一致性分，自动筛出可疑结果，支持多候选对比
- **效率工具**：批量质检汇总、识别+评分流水线、图像预处理（倾斜矫正/去噪/增强）、导出 md/txt/json/docx/xlsx
- **本地优先**：数据零上传、默认只监听 `127.0.0.1`、空闲自动释放显存、GPU 实时监控

## 快速开始

> 需要 Windows 10/11 64 位 + NVIDIA 显卡（6 GB 显存以上更稳）+ 约 8 GB 磁盘（F16 档约 10 GB）。

1. 下载本仓库。**ZIP 请先完整解压到硬盘**，不要在压缩包预览窗口里直接双击。
2. 双击 **`install.bat`** —— 自动准备便携 Python、运行依赖、模型与推理引擎，**无需预装任何环境**（下载约 3~7 GB）。
3. 装完后双击 **`启动MiniCPM-OCR.bat`**，浏览器会自动打开 WebUI（首次启动约 20~60 秒）。

> 下载慢？引擎那两个包在国内常只有几十 KB/s —— 见 [下载加速](docs/install.md#下载加速)（镜像测速 / 分段并发 / 手动放置）。

> 退出：在控制台按 `Ctrl+C`（直接关窗口也会带走全部子进程，不留后台残留）；卸载：双击 `卸载.bat`，或直接删除整个文件夹。

已有 Python 3.8+？也可以直接 `python setup_download.py`，两种方式结果相同。

## 按显存选精度

| 显存 | 识别模型 | 评分模型 | 预计占用 |
|---|---|---|---|
| 4 GB | Q4_K_M | IQ4_XS | ~3.5 GB |
| 6 GB | Q8_0 | Q6_K | ~4.5 GB |
| **8 GB（默认）** | **Q8_0** | **Q8_0** | **~5.8 GB** |
| 12 GB | F16 | Q8_0 | ~7 GB |
| 16 GB+ | F16 | F16 | ~9 GB |

安装时按提示选择档位即可，脚本会自动匹配精度。

## 文档

| 文档 | 内容 |
|---|---|
| [安装与配置](docs/install.md) | 两种安装方式、命令行参数、`config.json` 可调项、目录结构、代理与完整性校验 |
| [常见问题](docs/faq.md) | 硬件要求、性能预期、OOM / 驱动 / 端口 / 评分偏低等排错 |
| [技术细节](docs/technical.md) | 架构与数据流、下载来源、SHA256 校验、安全说明、许可证 |
| [tests/](tests/) | 不依赖模型的核心逻辑测试（页码解析、Word 表格、zip slip、控制通道鉴权） |
| [更新日志](CHANGELOG.md) | 版本变更记录（当前 v1.0.0） |

## 已知限制

- **仅 Windows 10/11 + NVIDIA 显卡**。依赖 Job Object、CUDA DLL 与批处理，macOS / Linux 需自行改造。
- **实测环境有限**：RTX 4060 Laptop（8 GB，默认 Q8_0 / Q8_0）与 4 GB 档（Q4_K_M / IQ4_XS，已验证文字识别，含 40 页以上 PDF）。其余显存档位按官方量化表配置，未逐档实测。
- **4 GB 显存偏紧**：「批量质检」会同时加载两个模型，可能 OOM，建议只用文字识别。
- **局域网模式无认证**：`webui.lan=true` 后同网段可直接访问 WebUI 与 API，仅在可信网络开启。
- **PDF 有硬上限**：单任务最多 500 页；取消只在页与页之间生效。
- **首次安装需下载 3~7 GB**，带宽不足时要等较久；下载器会测速换源，但突破不了物理带宽。
- **手写体准确率明显低于印刷体**，未做针对性优化。
- **表格与公式的评分绝对值天然偏低**，请以候选之间的相对高低判断。

## 许可证

代码 [GPL-3.0](LICENSE)（© 2026 Mark20240805），分发衍生作品需同样以 GPL-3.0 开源；模型权重 [Apache-2.0](https://www.apache.org/licenses/LICENSE-2.0)（© OpenBMB / 面壁智能）；推理引擎 llama.cpp（MIT）。详见 [技术细节](docs/technical.md#许可证)。

## 致谢

[MiniCPM-OCR](https://github.com/OpenBMB/MiniCPM-OCR) · [llama.cpp](https://github.com/ggml-org/llama.cpp) · [pypdfium2](https://github.com/pypdfium2-team/pypdfium2)
