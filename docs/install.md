[← 返回 README](../README.md)

# 安装与配置

## 方式一：双击安装（推荐，无需预装 Python）

1. 下载本仓库并**完整解压到硬盘**（例如 `D:\MiniCPM-OCR`）。
   > 不要在 ZIP 预览窗口里直接双击 bat —— 文件会被解压到临时目录，装完就消失。
2. 双击 **`install.bat`**，它会依次完成：
   - 用 Windows 自带的 curl（老系统回退 PowerShell）下载便携 Python 3.12.10；
   - 用 `Get-FileHash` 校验 SHA256，不符则拒绝安装；
   - 解压到 `runtime\`（不写注册表、不改系统 PATH）；
   - 调用 `setup_download.py` 安装依赖、下载模型与引擎。
3. 按提示选择显存档位（直接回车 = 8 GB 推荐的 Q8_0 + Q8_0），下载量约 3~6 GB。
4. 完成后双击 **`启动MiniCPM-OCR.bat`**。

重复运行 `install.bat` 是安全的：已完成的步骤会跳过，`runtime` 存在时不再重复下载 Python。

## 方式二：命令行安装（已有 Python 3.8+）

在仓库目录打开命令行（资源管理器地址栏输入 `cmd` 回车），运行：

```bash
python setup_download.py
```

### 命令行参数

| 参数 | 说明 |
|---|---|
| `--vram 4/6/8/12/16` | 按显存档位自动选精度 |
| `--ocr Q8_0 --jev Q6_K` | 手动指定两个模型的精度 |
| `--source modelscope/hf` | 模型源，默认 ModelScope（国内快） |
| `--cuda 12.4/13.5` | 引擎 CUDA 版本，默认 12.4（兼容面更广） |
| `--yes` | 跳过确认直接下载 |
| `--verify-only` | 不下载，只校验已安装文件的哈希与运行环境 |
| `--no-verify` | 跳过 SHA256 校验（不推荐） |

```bash
python setup_download.py --vram 8                 # 按显存自动推荐
python setup_download.py --ocr Q8_0 --jev Q6_K    # 手动指定精度
python setup_download.py --vram 8 --yes           # 无人值守
python setup_download.py --verify-only            # 体检
```

可选精度：

- 识别模型：`F16 / Q8_0 / Q6_K / Q5_K_M / Q4_K_M / Q4_0`
- 评分模型：`F16 / Q8_0 / Q6_K / Q5_K_M / Q4_K_M / IQ4_XS`

> 识别模型不建议低于 Q4_K_M：官方说明 Q4/Q3 在密集文本、代码页会丢闭合标签斜杠。

### 通过代理下载

脚本默认直连（国内源更快）。公司网络必须走代理时：

```bat
set MINICPM_USE_SYSTEM_PROXY=1
python setup_download.py
```

`install.bat` 里的 curl 读取 `HTTP_PROXY` / `HTTPS_PROXY` 环境变量；注意它**不读** Windows「Internet 选项」里的代理设置，需要另设环境变量。

## 下载内容与来源

| 组件 | 来源 | 说明 |
|---|---|---|
| MiniCPM-OCR-1.0 模型 + 投影器 | ModelScope / HuggingFace 官方源 | 识别模型 |
| MiniCPM-OCR-Jev 模型 + 投影器 | ModelScope / HuggingFace 官方源 | 评分模型 |
| llama.cpp 推理引擎 | llama.cpp GitHub 官方 release | 国内经 gh-proxy 镜像加速 |
| 便携 Python | python.org / 华为云镜像 | embeddable 免安装版 |
| Python 依赖 | PyPI（清华镜像） | Pillow/numpy/pypdfium2/openpyxl/python-docx |

## 断点续传与自检

- 中途中断后重新运行即可续传，已下载部分不会重复。
- 重跑会自检已装组件（Python 依赖、引擎关键文件、模型哈希），缺什么补什么。
- `config.json` 只更新模型文件名，你改过的其他设置会保留。

## 下载加速

GitHub Release 在国内经常只有几十 KB/s，引擎那两个包（约 0.6 GB）能拖一两个小时。下载器为此做了四件事：

1. **多镜像并发测速**：5 个国内镜像 + 官方直连同时探 256 KB，选实测最快的那个，而不是按固定顺序死等；
2. **大文件分段并发**：超过 40 MB 的文件切成 4 段并行拉取，单连接被限速时能明显提速；
3. **低速自动换源**：单流或分段合计速度连续 20 秒低于 60 KB/s，就判为慢源并切到下一个，已下载字节保留续传；
4. **手动兜底**：把文件自己下好放进目录，脚本校验 SHA256 后直接使用。

可调环境变量：

| 变量 | 默认 | 说明 |
|---|---|---|
| `MINICPM_DL_WORKERS` | 4 | 分段并发数，1 表示关闭分段（只走单流） |
| `MINICPM_USE_SYSTEM_PROXY` | 未设置 | 设为 `1` 时走系统代理 |

**手动下载兜底**（网络实在不行时最快）：

1. 用浏览器 / IDM 下载下面两个文件（`--cuda 13.5` 请把 `12.4` 换成 `13.5`）：
   - `https://github.com/ggml-org/llama.cpp/releases/download/b12359/llama-b12359-bin-win-cuda-12.4-x64.zip`
   - `https://github.com/ggml-org/llama.cpp/releases/download/b12359/cudart-llama-bin-win-cuda-12.4-x64.zip`
2. 放进整合包根目录，**分别改名**为 `_llama.zip`、`_cudart.zip`；
3. 重新运行 `install.bat`（或 `python setup_download.py`）——脚本会先校验 SHA256，通过就跳过下载直接解压。

> 文件名必须完全一致，哈希对不上会被判为损坏并重新下载。

### 卡住时怎么判断

| 现象 | 多半是 | 怎么办 |
|---|---|---|
| 测速阶段每个镜像都显示「不可用」 | 出口被限、代理拦截或 DNS 污染 | 设 `MINICPM_USE_SYSTEM_PROXY=1`；仍不行就手动下载 |
| 速度长期 20~50 KB/s 却不切源 | 已达 60 KB/s 阈值以上，或剩余不足 16 MB | 等它下完，或 `Ctrl+C` 后重跑（会续传并重新测速） |
| 进度停在某个百分比不动 | 连接被中间设备掐断 | `Ctrl+C` 后重跑，从断点继续 |
| 反复「校验失败」后自动换源 | 镜像返回了错误内容或文件被截断 | 换时间再试；连续失败请手动下载 |
| 提示「端口候选被占用」 | 与下载无关，是启动阶段 | 见 [常见问题](faq.md) |

`Ctrl+C` 是安全的：已写入的字节会保留，下次运行时用 `Range` 从断点续传，不会从头再来。

### 镜像为什么可以不担心

这些镜像都不是官方服务，理论上可以返回任意内容。脚本的防线是 **SHA256 强制校验**：哈希值分别取自 ModelScope 仓库元数据（模型）和 GitHub Releases 的 asset digest（引擎），校验不通过就删掉重下、换源重试，不会留下损坏文件。所以用第三方镜像加速本身不降低安全性，**前提是不要用 `--no-verify` 跳过校验**。

镜像的顺序不重要，测速会决定实际用哪个；某个镜像当天挂掉也不影响，会自动跳过。

## 完整性校验（SHA256）

每个下载文件都会与官方公布的 SHA256 比对；不通过则删除重下、换源重试，全部失败即报错退出，不会留下损坏文件。

| 文件 | 哈希来源 |
|---|---|
| 模型与投影器 | ModelScope 仓库元数据（与 HuggingFace 同源同文件） |
| llama.cpp 引擎 / CUDA 运行库 | GitHub Releases API 的 asset digest |
| 便携 Python | python.org 与华为云镜像双源交叉校验 |

- 已存在的模型也会先校验再决定是否跳过，损坏会自动重下。
- `--verify-only` 可随时体检（逐个大文件比对哈希 + 检查运行环境）。
- `get-pip.py` 由 PyPA 持续更新、无固定哈希，是唯一跳过校验的文件（只用于安装 pip）。
- 哈希表在 `setup_download.py` 顶部的 `SHA256` 字典；修改 `LLAMA_TAG` / `PY_VER` 时需同步更新。

## config.json 可调项

| 键 | 默认 | 说明 |
|---|---|---|
| `ocr.ctx_size` | 8192 | 识别模型上下文长度 |
| `jev.ctx_size` | 16384 | 评分模型上下文长度 |
| `ngl` | 999 | 卸载到 GPU 的层数（999 = 全部） |
| `webui.port_candidates` | 18800 起 | WebUI 端口候选，被占则顺延 |
| `webui.lan` | `false` | 设为 `true` 监听 `0.0.0.0`，局域网可访问（**无密码**，仅在可信网络开启） |
| `idle_unload.enabled` | `true` | 空闲自动卸载模型释放显存 |
| `idle_unload.idle_seconds` | 300 | 空闲多少秒后卸载（10~3600） |
| `idle_unload.targets` | `["ocr","jev"]` | 卸载哪些引擎 |

改完需重启整合包生效。

## 目录结构

```
MiniCPM-OCR-OpenSource/
├── app/
│   ├── server.py          # WebUI 后端（纯标准库）
│   └── index.html         # 前端界面
├── docs/                  # 文档
├── tests/                 # 无需模型的核心逻辑测试
├── launcher.py            # 启动器（编排双模型 + 空闲省显存）
├── watchdog.py            # 看门狗
├── config.json            # 配置（脚本生成；重跑只更新模型文件名）
├── setup_download.py      # 下载脚本（需系统 Python 3.8+）
├── install.bat            # 双击安装（自带便携 Python）
├── 启动MiniCPM-OCR.bat     # 启动入口
├── 卸载.bat                # 停止服务 / 清理 / 完整卸载
├── 使用说明.txt
├── models/                # （下载后生成）模型文件
├── llamacpp/              # （下载后生成）推理引擎
└── runtime/               # （下载后生成）便携 Python
```

## 卸载

整合包是「绿色」的：不写注册表、不改系统 PATH、不注册系统服务、也不往系统 Python 里装包。模型、引擎、便携 Python、日志和导出结果全部在安装目录内，所以**删除文件夹就等于卸载干净**。

**一键卸载**：双击 **`卸载.bat`** → 选 `[3] Full uninstall` → 按提示输入 `DELETE`。

> 删除不会进回收站，`outputs\` 里导出的结果也会一起删掉，删之前先拷出来。

脚本会先让运行中的实例优雅退出（控制通道 `/shutdown`，无响应则回退到按 `logs\pids.json` 强制结束），再删除整个目录。它自身运行在目录里无法自删，所以会生成一个临时小脚本在窗口关闭后完成删除。

**手动卸载**：

1. 停止服务：控制台里按 `Ctrl+C`，或直接关掉那个控制台窗口（两者都会带走全部子进程）；
2. 删除整个文件夹；
3. pip 的 wheel 缓存放在包内 `_pipcache`，安装完成后自动清理；系统目录 `%LOCALAPPDATA%\pip\Cache` 不属于本包，可自行清理。

**只想重装运行环境、保留模型**：删掉 `runtime\` 与 `llamacpp\` 后重跑 `install.bat`，模型不会重新下载。

**只想清理运行痕迹**：`卸载.bat` 的 `[2] Clean runtime artifacts` 会删除 `logs\`、`outputs\`、pip 缓存与下载临时文件，模型和引擎不动。`[1] Stop running services only` 则只停服务、不碰任何文件。
