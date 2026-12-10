# GameArchiveManager

> **📦 最新正式版 / Latest Release: [v0.4.0 · Windows + Linux](https://github.com/HypnosysNyx/GameArchiveManager/releases/tag/v0.4.0)**（2026-12-10）。

| 平台 / Platform | 最新下载 / Download | SHA-256 |
| --- | --- | --- |
| Windows x64 | [v0.4.0 GUI + CLI ZIP](https://github.com/HypnosysNyx/GameArchiveManager/releases/download/v0.4.0/GameArchiveManager-0.4.0-windows-x64.zip) | [校验文件](https://github.com/HypnosysNyx/GameArchiveManager/releases/download/v0.4.0/GameArchiveManager-0.4.0-windows-x64.zip.sha256) |
| Linux | [v0.4.0 Python wheel](https://github.com/HypnosysNyx/GameArchiveManager/releases/download/v0.4.0/game_archive_manager-0.4.0-py3-none-any.whl) | [校验文件](https://github.com/HypnosysNyx/GameArchiveManager/releases/download/v0.4.0/SHA256SUMS) |

**Windows:** 完整解压 ZIP 后，双击 `GameArchiveManager.exe` 打开全新 PySide6 Fluent 图形界面；`GameArchiveManager-CLI.exe` 是命令行版（另行安装 7-Zip）。**Linux:** 参阅 [安装与更新步骤](docs/LINUX.md)；建议安装官方完整版 `7zz`（完整支持 RAR5）与 `PySide6` 获得最佳体验。

[English](#english) · [中文说明](#gamearchivemanager-中文)

## English

A Windows and Linux desktop/CLI tool for sorting out messy game-resource archives.

Downloaded resource packs are often wrapped in tricky layers: fake extensions, nested archives, split volumes, or a RAR/ZIP64 hidden inside an `.mp4` or `.jpg`. GameArchiveManager inspects real file headers, extracts archives layer by layer (automatically trying empty-folder names as passwords), verifies delivered files with SHA-256, and places the **unwrapped content folder directly in the task directory**—no extra wrapper output folder.

It is not a save-game manager. It ships with a modern **PySide6 (Qt6) Fluent desktop UI** (with Tk fallback) and a CLI. The newest cross-platform release is [v0.4.0](https://github.com/HypnosysNyx/GameArchiveManager/releases/tag/v0.4.0), offering a Windows x64 GUI/CLI portable ZIP and a Linux Python wheel.

## What's new in v0.4.0

- **Container recognition & zero-copy split assembly**:
  - **STEGO PNG AES-256-GCM preprocessor**: Detects PNG `IEND` trailing `STEGO` encrypted payloads (as well as plain PNG trailer volumes), decrypts and validates `.7z.001` headers via `cryptography` (or built-in zero-dependency pure-Python AES-256-GCM fallback) using configured/discovered password candidates without logging plaintext.
  - **Cross-subdirectory disguised split-volume symlink assembly**: Recursively pairs disguised first volumes (e.g. `1/pack.7z.001.pdf`, `.001.mp4`) with sibling-directory followers (`2/pack.7z.002..00N`) in a temporary symlink staging area (zero extra disk copy).
  - **Sibling empty-folder password prefix stripping**: Optional toggle (`auto_empty_folder_passwords`) strips common prefixes (`解压码`, `密码`, `pw:`, `pwd:`, etc.) while keeping logs strictly redacted.
- **Safety inspection & deterministic error classification**:
  - **Value-based `7zz l -slt` safety checks + default `-sns-`**: Eliminates RAR5 false positives from empty link keys and `Alternate Stream = -`; passes `-sns-` by default to ignore harmless Windows NTFS alternate streams (`Zone.Identifier`) while still blocking real symlinks, hardlinks, FIFOs, devices, and path traversal.
  - **`ContentBlocked` vs `TransientFailure` classification**: Machine JSON / JSONL outputs include `error_class`, `retryable`, and `error_reason_code` with standardized exit codes (`0` OK, `20` deterministic `content_blocked`, `10` retryable `transient_failure`).
- **Large-archive disk control & observability**:
  - **Dry-run capacity preflight & member-subset batching**: `--dry-run`, `--members-file`, and `--batch-max-bytes` report uncompressed byte totals, free-space safety margin, and suggested extraction batches.
  - **JSONL streaming progress & anti-missed-shell verification**: `--progress-jsonl <path|->` streams real-time progress events (including `7zz -bsp1` percentages); `--verify-no-wrapped-media` and optional `--verify-ffprobe` check delivered media files for still-wrapped archives or unplayable decoy videos.

## Previous release: v0.3.0

- **Brand-new PySide6 (Qt6) Fluent UI**: Light/Dark/Auto theme, instant Chinese/English toggle, native drag-and-drop zone, compact resizable window (`760×480` default, down to `520×380`), read-only empty-folder password badge, 5-stage live progress, real Cancel button, one-click Open Output Folder, and collapsible diagnostics log drawer.
- **Disguised `.mp4` & nested archive fixes**:
  - Added ZIP64 EOCD validation for >4 GiB archives embedded in media files.
  - Recursively discovers empty-folder passwords inside newly extracted subdirectories.
  - Recognizes disguised numbered split volumes (e.g. `.mp4.001`, `.rar.001`) verified by file header signatures.
  - Passes explicit `-t<format>` flags for disguised extensions, supports multi-volume `.zip.001` inspection, propagates `extraction_timeout_seconds` to embedded validation, prefers standalone `7zz` on Linux (full RAR5 support), and surfaces clear `Unsupported Method` messages instead of false password prompts.
- **Direct unwrapped output delivery**: Removed the extra `GameArchive_Output` folder. Extracted content folders are delivered directly into the task directory (with `_2`, `_3` collision suffixes), preserving unique outer user files and verifying every copied file with streaming SHA-256 before cleaning temporary directories.
- **Reliability & machine interface**: Lazy-loaded optional password store (corrupted store never blocks passwordless tasks), real subprocess `kill/wait` cancellation, pre-copy free-space checks, concurrent `flock` history persistence, sibling split-volume cache invalidation, and hardened `--machine-json` interface (`pan_machine.py`).

Full changelog: [`docs/RELEASE_NOTES_v0.3.0.md`](docs/RELEASE_NOTES_v0.3.0.md).

## Before you start

Linux and Windows share the same source code. For native Linux setup, see [Linux setup](docs/LINUX.md).

**Windows requirements:**
- Windows 10 or 11 (x64)
- 64-bit [7-Zip](https://www.7-zip.org/) installed in its default location
- `lz4.exe` if you need `.lz4` archives; WinRAR as an optional RAR fallback

**Linux tip for RAR5:** Distro `7z` (`+dfsg`) often omits RAR5 support. Installing the official standalone `7zz` binary in `~/.local/bin/7zz` or `PATH` is automatically preferred by GameArchiveManager.

## Usage

- **Desktop GUI**: Launch `GameArchiveManager.exe` (Windows ZIP) or `python gui/app.py` (install `PySide6>=6.7` for the Fluent UI; falls back to Tk if absent). Drag and drop any archive, disguised `.mp4`, or folder onto the drop zone, then click **Start Smart Extraction**.
- **Command line**: Launch `GameArchiveManager-CLI.exe` or `python main.py`.
  1. Drag in a folder or archive (or paste a path) and press Enter.
  2. Review the preview, type `Y` to confirm or `N` to cancel.
  3. Unwrapped content folders are placed directly inside the task directory (using `_2`, `_3` if a folder with the same name already exists).

### Password-protected archives

Create an empty folder beside the archive (or inside an outer archive) and name it with the password. GameArchiveManager automatically detects empty folders and tries them as password candidates—regular file names are never used as passwords.

If automatic attempts fail, you can enter a password manually (masked by default with a Show/Hide toggle). Passwords are never written to logs, reports, or history. Verified passwords can optionally be saved in the local OS-encrypted library (Windows DPAPI / Linux Secret Service).

For noninteractive RAR, 7z, or ZIP extraction, pass `--password-file <path>` or `--password-env <variable-name>`.

```bash
python main.py --input archive.7z --output extracted --result result.json --password-env GAM_ARCHIVE_PASSWORDS --progress-jsonl -
```

- Use one password per LF or CRLF line. Password files accept UTF-8 with or without a BOM. Empty lines are skipped and spaces and punctuation are preserved. Pass only the path or variable name on the command line.
- File candidates precede environment candidates, followed by automatic sources such as the saved local library (if enabled) and empty folders. Exact duplicates are tried once per archive. `--no-auto-empty-folder-passwords` disables folder candidates independently. STEGO authentication gives `--stego-password` and `GAM_STEGO_PASSWORDS` priority at its outer layer.
- `password_stats` reports distinct candidates for the request, actual password trials, and both counts for each source. Trying the same password against two archives, or against the STEGO layer and its inner archive, counts as two trials. JSONL ends with `COMPLETED` / `completed` or `FAILED` / `failed`.
- The machine CLI stages inputs and intermediate files privately and publishes verified content to a new output directory. An existing output directory triggers a conflict and is preserved.
- Stdout contains a compact JSON summary with status, output and result paths, file count, total bytes, and verification mode. Use `--result` for the full file manifest, individual SHA-256 values, and detailed dry-run plans. An existing regular result or progress file can be replaced. An identical, already verified delivery can be reused without modifying the output.
- `--fast-verify` (alias `--skip-file-hashes`) verifies delivered paths, file counts and sizes and reports how many per-file hashes it skipped. Input archive checks and archive extraction checks still run. Fast verification cannot detect content edits that preserve a file's size. It also retains separate deliveries that would require content hashes to prove they are duplicates.
- Full-archive delivery removes the staging wrapper and can collapse a sole archive-stem wrapper and consecutive same-name folders. A sibling file or a case-insensitive destination collision preserves the wrapper. Member selection retains the requested relative paths.

**Full-delivery directory layout.** The machine CLI enables
`--flatten-nested-dirs` by default. Use `--no-flatten-nested-dirs`
to retain repeated single-child directories supplied by the archive.
GAM's own staging directories are not part of either delivery, and
member selection still preserves the requested relative paths.
关闭拍平请用 `--no-flatten-nested-dirs`，不会保留 GAM 暂存外壳。

## Running from source

Python 3.10+ is required. CLI runs with standard library only; install `PySide6` for the modern Fluent GUI:

```bash
pip install -r requirements.txt
python gui/app.py   # Desktop Fluent UI
python main.py      # Interactive CLI
```

## License

MIT License ([LICENSE](LICENSE)). 7-Zip, WinRAR, and LZ4 remain under their own licenses and are never bundled in this repository.

For more details, see [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md), [`docs/CONFIGURATION.md`](docs/CONFIGURATION.md), and [`docs/SECURITY.md`](docs/SECURITY.md).

---

# GameArchiveManager (中文)

[English](#english)

面向 Windows 和 Linux 的游戏资源智能解压工具，提供全新 **PySide6 Fluent 现代桌面界面** 与命令行入口。

网上下载的资源包经常套路很深：伪装扩展名、多层套娃、分卷压缩，或者 `.mp4` / `.jpg` 里藏着 RAR/ZIP64。GameArchiveManager 会检查真实文件头，按层递归解压，**自动把空文件夹名作为密码尝试**，用流式 SHA-256 校验输出后，**直接把排除外包装的真实内容目录输出到任务目录中**（不再多套一层 `GameArchive_Output` 文件夹）。

最新跨平台正式版是 **[v0.4.0](https://github.com/HypnosysNyx/GameArchiveManager/releases/tag/v0.4.0)**（提供 Windows x64 便携包与 Linux Python wheel）。

## v0.4.0 更新内容

- **识别与拼卷增强**：
  - **STEGO PNG 图种 AES-256-GCM 预处理**：自动定位 PNG `IEND` 后的 `STEGO` 加密首卷（及明文 PNG 尾包），优先使用 `cryptography`（缺失时自动回退零依赖纯 Python AES-256-GCM）结合密码候选池还原并校验 `.7z.001`，全程绝不打印明文密码。
  - **跨子目录 + 伪装首卷零拷贝软链拼卷**：递归扫描任务根目录，按文件头魔数识别 `.7z.001.pdf` / `.7z.001.mp4` 等伪装首卷并与同级子目录中的 `.002`–`.00N` 通过临时符号链接（symlink）零拷贝拼齐再解压。
  - **同级空目录密码前缀剥离与开关**：新增 `auto_empty_folder_passwords` 可选开关，自动剥离 `解压码`、`密码`、`pw:` 等常见前缀并注入候选池，日志严格脱敏。
- **安全解析与错误分级**：
  - **`7zz l -slt` 按值不按键校验 + 默认 `-sns-`**：彻底消除正常 RAR5 因空链接字段和 `Alternate Stream = -` 导致的误拦截；解压默认加 `-sns-` 忽略无害 Windows `Zone.Identifier` 副流，同时继续严格拦截真实软/硬链接、FIFO、设备文件与路径穿越。
  - **明确区分 `ContentBlocked` 与 `TransientFailure`**：机器 JSON 与 JSONL 终态输出 `error_class`、`retryable`、`error_reason_code` 与标准退出码（`0` 成功、`20` 确定性内容阻塞不重试、`10` 瞬时故障可重试），防止上层自动化脚本空转死循环。
- **超大包控盘与可观测性**：
  - **解压前 dry-run 容量预判 + 成员子集分批提取**：提供 `--dry-run`、`--members-file`、`--batch-max-bytes`，返回总解压字节、目标盘安全余量与建议批次，配合大包边解边传边删。
  - **JSONL 流式进度 + 防漏解套壳魔数 / `ffprobe` 终检**：`--progress-jsonl <path|->` 实时推送解压阶段与 `7zz -bsp1` 百分比；`--verify-no-wrapped-media` 与 `--verify-ffprobe` 对交付媒体做只读魔数与容器可播放性复核。

## 历史版本：v0.3.0

- **全新 PySide6 (Qt6) Fluent 现代桌面界面**：
  - 浅色 / 深色 / 自动外观与 `中/EN` 实时切换，清爽紧凑布局（默认 `760×480`，可自由缩小至 `520×380`）。
  - **原生拖拽投放区**：支持直接拖入压缩包、伪装 `.mp4` 或整个文件夹；预览栏直接亮出只读徽章 `🔑 空目录密码×N`。
  - 5 阶段可视化进度条、运行中红色**取消任务**按钮、完成后一键**打开输出目录**、可折叠黑色终端风**运行明细与诊断抽屉**。
  - 全新密码弹窗（默认遮罩 + 显隐切换）、独立本机加密密码库管理、分组设置弹窗与多目录选择弹窗（未装 `PySide6` 时自动回退 Tk）。
- **彻底修复伪装 `.mp4` 与多层嵌套解压停止**：
  - 新增 **ZIP64** 内嵌 EOCD 校验，修复 >4GB ZIP64 伪装 `.mp4` 识别失败的问题。
  - **递归收集外层解压目录中的空文件夹密码**，解锁内层加密压缩包/伪装 `.mp4`。
  - 支持 `.mp4.001` / `.rar.001` 等伪装分卷（经文件头签名确认）及多卷 `.zip.001` 预检。
  - 伪装后缀自动传 `-t<format>`，内嵌超时透传用户设置；Linux 下优先选用官方完整版 `7zz`（完整支持 RAR5），遇到不支持算法明确提示而不再误弹密码框；融合内嵌 RAR5 阶段诊断。
- **直接无壳目录交付 + 交付防丢防篡改**：
  - 取消专门的 `GameArchive_Output` 壳目录，直接输出排除外包装后的真实内容目录（重名自动 `_2`/`_3` 绝不覆盖）。
  - 保留嵌套归档中的外层独有用户文件（攻略/补丁/说明等），复制校验升级为流式 **SHA-256** 哈希比对。
- **核心稳定性与机器 JSON 接口**：
  - 损坏的可选密码库按需延迟加载，不再阻断普通无密码解压；取消信号真实中断并回收外部 `7z`/`WinRAR`/`LZ4` 子进程；交付前检查目标盘剩余空间；历史文件 `flock` 并发保护与异常隔离；合入加固版 `--machine-json` 接口（`pan_machine.py`）。

完整发行说明见 [`docs/RELEASE_NOTES_v0.3.0.md`](docs/RELEASE_NOTES_v0.3.0.md)。

## 先准备好

- **Windows**：Windows 10/11 (x64)，另行安装 64 位 [7-Zip](https://www.7-zip.org/)；如需 `.lz4` 可选装 `lz4.exe`，WinRAR 作为 RAR 备用。
- **Linux**：参考 [`docs/LINUX.md`](docs/LINUX.md)。Debian/Ubuntu 仓库默认 `7z`（`+dfsg`）通常去掉了 RAR5 支持，建议安装官方独立版 `7zz` 到 `~/.local/bin/7zz` 或 `PATH`，程序会自动优先使用。

## 怎么用

- **图形界面**：Windows 解压 ZIP 后双击 `GameArchiveManager.exe`，或源码运行 `python gui/app.py`。把压缩包、伪装 `.mp4` 或文件夹拖进窗口，点「开始智能解压」即可。
- **命令行**：运行 `GameArchiveManager-CLI.exe` 或 `python main.py`，拖入路径回车确认。
- **空文件夹密码**：在压缩包同级（或外层包内）放一个以密码命名的空文件夹，程序会自动识别并尝试；密码绝不写入日志、报告或历史记录。
- **输出位置**：直接输出在任务目录下（排除外包装后的真实目录名，同名自动 `_2`/`_3` 不覆盖），源文件永不修改。

非交互解压 RAR、7z 和 ZIP 时，给 `--password-file <路径>` 传文件路径，或给 `--password-env <变量名>` 传环境变量名。两者均按 LF 或 CRLF 一行一个密码，跳过空行，保留空格和标点。文件支持 UTF-8 BOM。普通归档依次尝试文件、环境变量和自动候选，同一归档内精确去重。`--no-auto-empty-folder-passwords` 独立控制空文件夹来源，STEGO 外层优先尝试自己的候选。结果 JSON 的 `password_stats` 记录去重后的候选数、实际尝试数与各来源计数。JSONL 成功终帧为 `COMPLETED` / `completed`，失败为 `FAILED` / `failed`。机器接口在独立暂存区解压，只向新输出目录发布已校验文件。已有输出目录会原样保留并返回冲突。

标准输出只写精简 JSON，包含状态、产出路径、结果路径、总文件数、总字节数及校验模式。逐文件清单、SHA-256 与详细预检计划由 `--result` 保存。已有普通结果文件和进度文件可替换，已验证的同一份交付可原样复用。全包解压可移除仅含一个子目录的归档名外壳，并折叠连续同名目录。遇到同级文件或大小写不敏感的命名冲突时保留原结构。

`--fast-verify`（别名 `--skip-file-hashes`）校验交付文件的路径、数量和大小，并记录跳过逐文件哈希的数量。归档源文件校验与解压器自身校验继续执行。同大小内容改动无法通过快速模式检出，需要内容哈希才能确认重复的数据会分别交付。

## 从源码运行

需要 Python 3.10+。命令行零第三方依赖；桌面 Fluent 界面需安装 `PySide6`：

```bash
pip install -r requirements.txt
python gui/app.py   # 全新 Fluent 桌面界面
python main.py      # 命令行模式
```

## 许可

源码采用 [MIT License](LICENSE)。7-Zip、WinRAR、LZ4 遵循各自许可协议，本仓库不捆绑第三方解压二进制。

更多详情见 [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md)、[`docs/CONFIGURATION.md`](docs/CONFIGURATION.md)、[`docs/SECURITY.md`](docs/SECURITY.md)。
