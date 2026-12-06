# GameArchiveManager v0.3.0 (Windows + Linux)

Cross-platform release featuring a brand-new **PySide6 (Qt6) Fluent UI**, full **disguised `.mp4` / ZIP64 / nested archive** fixes, **direct unwrapped output delivery**, and comprehensive P0/P1 reliability hardening.

## Highlights / 更新亮点

### 1. Disguised `.mp4` & Nested Archive Reliability / 伪装 `.mp4` 与多层嵌套彻底修复
- **ZIP64 embedded detection**: Validates ZIP64 EOCD Locator/Record inside media hosts (fixes >4 GiB ZIP64 archives disguised as `.mp4`).
- **Recursive empty-folder passwords**: Automatically collects empty non-symlink folder names inside newly extracted subdirectories as password candidates for inner encrypted archives.
- **Disguised split volumes**: Recognizes `.mp4.001` / `.rar.001` numbered split volumes when volume `.001` begins with a verified archive signature.
- **Explicit 7-Zip `-t<format>` & full RAR5 on Linux**: Passes explicit format flags for disguised extensions, inspects multi-volume `.zip.001` via 7-Zip, propagates `extraction_timeout_seconds` to embedded validation budgets, prefers standalone `7zz` on Linux for full RAR5 support, and clearly reports `Unsupported Method` instead of misleading password prompts.
- **Embedded RAR5 diagnostics**: Separates `LISTING`, `DATA_EXTRACTION`, and `CANDIDATE_SAFETY` failure stages without leaking tool output or passwords.

### 2. Brand-New PySide6 (Qt6) Fluent Desktop UI / 全新 PySide6 Fluent 现代桌面界面
- Modern light / dark / auto Fluent design with instant `中/EN` language switching.
- Native **drag-and-drop zone** for archives, disguised `.mp4` files, and folders; compact resizable layout (`760×480` default, resizable down to `520×380`).
- Read-only empty-folder password indicator badge (`🔑 空目录密码×N`), 5-stage live progress bar, real **Cancel** button, one-click **Open Output Folder**, and collapsible diagnostics log drawer.
- Modern dialogs for masked password entry, local encrypted password library, grouped settings, and multi-root content selection. Falls back to Tk if `PySide6` is not installed.

### 3. Direct Unwrapped Output Delivery / 直接输出排除外包装后的目录
- **No more `GameArchive_Output` wrapper folder**: Extracted game/content folders are delivered directly into the task directory under their unwrapped content folder name (with collision-safe `_2`, `_3` suffixes if a folder already exists).
- **Nested delivery safety & SHA-256 verification**: Preserves unique outer user files alongside nested archive outputs and verifies delivered copies using streaming SHA-256 digests before cleaning temporary directories.

### 4. Core P0/P1 Reliability & Machine JSON Interface / 核心稳定性与机器接口
- Corrupted optional password stores are lazy-loaded and no longer block passwordless extractions.
- Real subprocess cancellation (`Popen` + `kill/wait`) wired across 7-Zip, WinRAR, and LZ4 extractors.
- Pre-copy free-space check, concurrent `flock` history persistence with failure isolation, accurate mixed-failure / zero-archive reporting, and sibling split-volume cache invalidation.
- Integrated hardened `--machine-json` interface (`pan_machine.py`) with `--result` path isolation and manifest consistency verification.

## Verification / 验证说明
- GitHub Actions CI: Windows Python 3.10, Windows Python 3.12, Native Ubuntu tests + installed wheel smoke, CodeQL — **all PASS**.
- Windows x64 portable GUI+CLI ZIP built natively on GitHub Actions `windows-2022` and verified with SHA-256.
- Real nested sample (RAR → disguised `.mp4` → encrypted RAR5 with empty-folder password): **COMPLETED / DELIVERED** with official `7zz` 25.01.
- Note: fresh clean Windows 11 VM manual desktop GUI click-through was not re-run for this release; historical VM gate carried forward.
