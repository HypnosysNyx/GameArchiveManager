# GameArchiveManager

> **📦 最新可下载版本 / Newest downloadable build: [v0.3.0 RC2 · Windows + Linux](https://github.com/HypnosysNyx/GameArchiveManager/releases/tag/v0.3.0-rc.2)**（2026-12-06，预发布 / Pre-release）。
>
> **注意：GitHub 显示的“Latest”目前指向旧的 v0.2.0 源码版，不是最新安装包。** GitHub 不会把 RC 预发布标记为 Latest。要下载最新 Windows/Linux 程序，请使用上面的 **v0.3.0 RC2**。
>
> **Note:** GitHub's “Latest” badge still points to the older source-only v0.2.0. The newest packaged builds are in the **v0.3.0 RC2** prerelease linked above.

| 平台 / Platform | 最新下载 / Download | SHA-256 |
| --- | --- | --- |
| Windows x64 | [v0.3.0 RC2 GUI + CLI ZIP](https://github.com/HypnosysNyx/GameArchiveManager/releases/download/v0.3.0-rc.2/GameArchiveManager-0.3.0rc2-windows-x64.zip) | [校验文件](https://github.com/HypnosysNyx/GameArchiveManager/releases/download/v0.3.0-rc.2/GameArchiveManager-0.3.0rc2-windows-x64.zip.sha256) |
| Linux | [v0.3.0 RC2 Python wheel](https://github.com/HypnosysNyx/GameArchiveManager/releases/download/v0.3.0-rc.2/game_archive_manager-0.3.0rc2-py3-none-any.whl) | [校验文件](https://github.com/HypnosysNyx/GameArchiveManager/releases/download/v0.3.0-rc.2/SHA256SUMS) |

**Windows:** 完整解压 ZIP 后，双击 `GameArchiveManager.exe` 打开全新 PySide6 Fluent 图形界面；`GameArchiveManager-CLI.exe` 是命令行版（另行安装 7-Zip）。**Linux:** 参阅 [安装与更新步骤](docs/LINUX.md)；建议安装官方完整版 `7zz`（完整支持 RAR5）与 `PySide6` 获得最佳体验。干净 Windows 11 虚拟机桌面验收仍待完成。

[English](#english) · [中文说明](#gamearchivemanager-中文)

## English

A Windows and Linux desktop/CLI tool for sorting out messy game-resource archives.

Downloaded resource packs are often wrapped in tricky layers: fake extensions, nested archives, split volumes, or a RAR/ZIP64 hidden inside an `.mp4` or `.jpg`. GameArchiveManager inspects real file headers, extracts archives layer by layer (automatically trying empty-folder names as passwords), verifies delivered files with SHA-256, and places the **unwrapped content folder directly in the task directory**—no extra wrapper output folder.

It is not a save-game manager. It ships with a modern **PySide6 (Qt6) Fluent desktop UI** (with Tk fallback) and a CLI. The newest cross-platform preview is [v0.3.0-rc.2](https://github.com/HypnosysNyx/GameArchiveManager/releases/tag/v0.3.0-rc.2), offering a Windows x64 GUI/CLI portable ZIP and a Linux Python wheel.

## What's new in v0.3.0 RC2

- **Brand-new PySide6 (Qt6) Fluent UI**: Light/Dark/Auto theme, instant Chinese/English toggle, native drag-and-drop zone, compact resizable window (`760×480` default, down to `520×380`), read-only empty-folder password badge, 5-stage live progress, real Cancel button, one-click Open Output Folder, and collapsible diagnostics log drawer.
- **Disguised `.mp4` & nested archive fixes**:
  - Added ZIP64 EOCD validation for >4 GiB archives embedded in media files.
  - Recursively discovers empty-folder passwords inside newly extracted subdirectories.
  - Recognizes disguised numbered split volumes (e.g. `.mp4.001`, `.rar.001`) verified by file header signatures.
  - Passes explicit `-t<format>` flags for disguised extensions, supports multi-volume `.zip.001` inspection, propagates `extraction_timeout_seconds` to embedded validation, prefers standalone `7zz` on Linux (full RAR5 support), and surfaces clear `Unsupported Method` messages instead of false password prompts.
- **Direct unwrapped output delivery**: Removed the extra `GameArchive_Output` folder. Extracted content folders are delivered directly into the task directory (with `_2`, `_3` collision suffixes), preserving unique outer user files and verifying every copied file with streaming SHA-256 before cleaning temporary directories.
- **Reliability & machine interface**: Lazy-loaded optional password store (corrupted store never blocks passwordless tasks), real subprocess `kill/wait` cancellation, pre-copy free-space checks, concurrent `flock` history persistence, sibling split-volume cache invalidation, and hardened `--machine-json` interface (`pan_machine.py`).

Full changelog: [`docs/RELEASE_NOTES_v0.3.0-rc.2.md`](docs/RELEASE_NOTES_v0.3.0-rc.2.md).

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

最新跨平台预发布是 **[v0.3.0-rc.2](https://github.com/HypnosysNyx/GameArchiveManager/releases/tag/v0.3.0-rc.2)**（提供 Windows x64 便携包与 Linux Python wheel）。

## v0.3.0 RC2 更新内容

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

完整发行说明见 [`docs/RELEASE_NOTES_v0.3.0-rc.2.md`](docs/RELEASE_NOTES_v0.3.0-rc.2.md)。

## 先准备好

- **Windows**：Windows 10/11 (x64)，另行安装 64 位 [7-Zip](https://www.7-zip.org/)；如需 `.lz4` 可选装 `lz4.exe`，WinRAR 作为 RAR 备用。
- **Linux**：参考 [`docs/LINUX.md`](docs/LINUX.md)。Debian/Ubuntu 仓库默认 `7z`（`+dfsg`）通常去掉了 RAR5 支持，建议安装官方独立版 `7zz` 到 `~/.local/bin/7zz` 或 `PATH`，程序会自动优先使用。

## 怎么用

- **图形界面**：Windows 解压 ZIP 后双击 `GameArchiveManager.exe`，或源码运行 `python gui/app.py`。把压缩包、伪装 `.mp4` 或文件夹拖进窗口，点「开始智能解压」即可。
- **命令行**：运行 `GameArchiveManager-CLI.exe` 或 `python main.py`，拖入路径回车确认。
- **空文件夹密码**：在压缩包同级（或外层包内）放一个以密码命名的空文件夹，程序会自动识别并尝试；密码绝不写入日志、报告或历史记录。
- **输出位置**：直接输出在任务目录下（排除外包装后的真实目录名，同名自动 `_2`/`_3` 不覆盖），源文件永不修改。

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
