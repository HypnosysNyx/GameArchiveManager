"""发现并管理外部工具，不执行任何解压命令。"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import replace
from pathlib import Path
from urllib.parse import urljoin, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from config.settings import Settings
from application.runtime_paths import application_directory
from tools.models import ToolInfo, ToolName


class ToolManager:
    """保存 7-Zip、WinRAR 和 LZ4 的工具信息。"""

    VERSION_TIMEOUT_SECONDS = 5
    VERSION_ARGUMENTS = {
        ToolName.SEVEN_ZIP: ("i",),
        ToolName.WINRAR: ("-iver",),
        ToolName.LZ4: ("--version",),
    }
    PROJECT_TOOL_NAMES = {
        ToolName.SEVEN_ZIP: "7z.exe",
        ToolName.WINRAR: "Rar.exe",
        ToolName.LZ4: "lz4.exe",
    }
    SEVEN_ZIP_WEBSITE = "https://www.7-zip.org/"
    LZ4_RELEASES_URL = "https://github.com/lz4/lz4/releases/latest"
    LZ4_RELEASES_PREFIX = "https://github.com/lz4/lz4/releases/download/"
    LZ4_INSTALL_PATH = Path(r"C:\Tools\LZ4\lz4.exe")
    LZ4_DOWNLOAD_HOSTS = {
        "github.com",
        "release-assets.githubusercontent.com",
        "objects.githubusercontent.com",
        "github-releases.githubusercontent.com",
    }
    WINGET_INSTALL_COMMAND = (
        "winget",
        "install",
        "--id",
        "7zip.7zip",
        "-e",
        "--accept-source-agreements",
        "--accept-package-agreements",
    )
    _verification_cache: dict[
        tuple[ToolName, Path, int, int], tuple[bool, str]
    ] = {}

    def __init__(
        self,
        tool_paths: dict[ToolName | str, str | Path | None] | None = None,
        settings: Settings | None = None,
        project_root: str | Path | None = None,
    ) -> None:
        self._tools: dict[ToolName, ToolInfo] = {
            tool_name: ToolInfo(tool_name=tool_name) for tool_name in ToolName
        }
        self.project_root = (
            Path(project_root).expanduser().resolve()
            if project_root is not None
            else application_directory()
        )

        configured_paths: dict[ToolName | str, str | Path | None] = {}
        if settings is not None:
            configured_paths.update(
                {
                    ToolName.SEVEN_ZIP: settings.seven_zip_path,
                    ToolName.WINRAR: settings.winrar_path,
                    ToolName.LZ4: settings.lz4_path,
                }
            )
        # 显式 tool_paths 比 Settings 优先，便于测试或调用方临时覆盖。
        configured_paths.update(tool_paths or {})
        self._configured_paths = {
            ToolName(tool_name): configured_path
            for tool_name, configured_path in configured_paths.items()
        }
        for tool_name in ToolName:
            self._tools[tool_name].path = self._discover_tool_path(
                tool_name,
                self._configured_paths.get(tool_name),
            )
        self.check_all_tools()

    def _discover_tool_path(
        self,
        tool_name: ToolName,
        configured_path: str | Path | None,
    ) -> Path | None:
        """按手动配置、项目目录、常见目录和 PATH 的顺序发现工具。"""
        if sys.platform.startswith("linux"):
            if tool_name is ToolName.WINRAR:
                return None
            if configured_path is not None:
                return Path(configured_path).expanduser().resolve()
            # Prefer official standalone 7zz (full RAR5 support) over distro 7z (+dfsg).
            names = ("7zz", "7z", "7za") if tool_name is ToolName.SEVEN_ZIP else ("lz4",)
            for executable in names:
                candidates = self._project_candidates(executable)
                local_bin = Path.home() / ".local" / "bin" / executable
                if local_bin.is_file():
                    candidates.append(local_bin)
                match = shutil.which(executable)
                if match:
                    candidates.append(Path(match))
                for candidate in candidates:
                    self._tools[tool_name].path = candidate.expanduser().resolve()
                    if self.check_tool(tool_name):
                        return self._tools[tool_name].path
            self._tools[tool_name].path = None
            return None
        if configured_path is not None:
            manual_path = Path(configured_path).expanduser().resolve()
            # 手动配置始终优先；即使无效也保留路径供状态和错误诊断使用。
            return manual_path

        executable_name = self.PROJECT_TOOL_NAMES[tool_name]
        candidates = [
            *self._project_candidates(executable_name),
            *self._common_candidates(tool_name),
        ]
        for candidate in candidates:
            resolved = candidate.expanduser().resolve()
            if resolved.is_file():
                return resolved

        path_match = shutil.which(executable_name)
        if path_match:
            return Path(path_match).expanduser().resolve()
        return None

    def _project_candidates(self, executable_name: str) -> list[Path]:
        """检查 tools 根目录和一级子目录，不进行递归或磁盘扫描。"""
        tools_directory = self.project_root / "tools"
        candidates = [tools_directory / executable_name]
        if not tools_directory.is_dir():
            return candidates

        try:
            child_candidates = sorted(
                tools_directory.glob(f"*/{executable_name}"),
                key=lambda path: str(path).casefold(),
            )
        except OSError:
            return candidates
        candidates.extend(child_candidates)
        return candidates

    @staticmethod
    def _common_candidates(tool_name: ToolName) -> list[Path]:
        """返回 Windows 常见安装位置，不下载或安装任何工具。"""
        program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        candidates = {
            ToolName.SEVEN_ZIP: [program_files / "7-Zip" / "7z.exe"],
            ToolName.WINRAR: [program_files / "WinRAR" / "Rar.exe"],
            ToolName.LZ4: [
                program_files / "LZ4" / "lz4.exe",
                Path(r"C:\Tools\LZ4\lz4.exe"),
            ],
        }
        return candidates[tool_name]

    def set_tool_path(
        self, tool_name: ToolName | str, path: str | Path
    ) -> ToolInfo:
        """设置工具路径并更新它的可用状态。"""
        name = ToolName(tool_name)
        tool_path = Path(path).expanduser().resolve()
        info = self._tools[name]
        info.path = tool_path
        self.check_tool(name, force=True)
        return replace(info)

    def check_tool(
        self, tool_name: ToolName | str, force: bool = False
    ) -> bool:
        """检查工具文件是否存在，并通过版本命令确认它可以启动。"""
        name = ToolName(tool_name)
        info = self._tools[name]
        info.available = info.path is not None and info.path.is_file()
        info.version = ""
        info.verified = False
        if not info.available or info.path is None:
            return False
        if sys.platform.startswith("linux"):
            # WSL can execute PE files through interop. Reject those even when
            # renamed or reached through a symlink; WinRAR is Windows-only here.
            try:
                if name is ToolName.WINRAR or info.path.suffix.lower() in {".exe", ".com", ".bat", ".cmd"} or not os.access(info.path, os.X_OK):
                    info.available = False
                    return False
                with info.path.open("rb") as executable:
                    if executable.read(2) == b"MZ":
                        info.available = False
                        return False
            except OSError:
                info.available = False
                return False

        try:
            file_status = info.path.stat()
        except OSError:
            info.available = False
            return False
        cache_key = (
            name,
            info.path,
            file_status.st_mtime_ns,
            file_status.st_size,
        )
        if not force and cache_key in self._verification_cache:
            info.verified, info.version = self._verification_cache[cache_key]
            return info.verified

        command = [str(info.path), *self.VERSION_ARGUMENTS[name]]
        try:
            completed = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                errors="replace",
                check=False,
                timeout=self.VERSION_TIMEOUT_SECONDS,
                creationflags=0 if sys.platform.startswith("linux") else getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (OSError, subprocess.TimeoutExpired):
            self._verification_cache[cache_key] = (False, "")
            return False

        if completed.returncode != 0:
            self._verification_cache[cache_key] = (False, "")
            return False

        version_output = "\n".join(
            part
            for part in (completed.stdout.strip(), completed.stderr.strip())
            if part
        )
        info.version = self._extract_version(version_output)
        if sys.platform.startswith("linux"):
            signature = r"7-Zip|7z[az]?\s" if name is ToolName.SEVEN_ZIP else r"\bLZ4\b"
            if not re.search(signature, version_output, re.IGNORECASE) or not info.version:
                self._verification_cache[cache_key] = (False, "")
                info.version = ""
                return False
        info.verified = True
        self._verification_cache[cache_key] = (True, info.version)
        return True

    def check_all_tools(self, force: bool = False) -> None:
        """刷新所有工具的可用状态。"""
        for tool_name in self._tools:
            self.check_tool(tool_name, force=force)

    def install_seven_zip(self) -> bool:
        """Install 64-bit 7-Zip only after the CLI has received consent."""
        if sys.platform.startswith("linux"):
            return False
        if shutil.which("winget"):
            completed = subprocess.run(
                self.WINGET_INSTALL_COMMAND,
                check=False,
            )
            if completed.returncode == 0:
                return self.refresh_tool(ToolName.SEVEN_ZIP)
        self._download_and_run_7zip_installer()
        return self.refresh_tool(ToolName.SEVEN_ZIP)

    def install_lz4(self) -> bool:
        """Place only lz4.exe from an official LZ4 Windows release archive."""
        if sys.platform.startswith("linux"):
            return False
        opener = build_opener(_OfficialLZ4RedirectHandler())
        page = self._open_official_lz4_url(opener, self.LZ4_RELEASES_URL)
        with page:
            latest_url = page.geturl()
        latest_path = urlparse(latest_url).path
        tag_prefix = "/lz4/lz4/releases/tag/"
        if not latest_path.startswith(tag_prefix) or not latest_path[len(tag_prefix) :]:
            raise RuntimeError("Official LZ4 release tag was not found")
        tag = latest_path[len(tag_prefix) :]
        assets_url = f"https://github.com/lz4/lz4/releases/expanded_assets/{tag}"
        page = self._open_official_lz4_url(opener, assets_url)
        with page:
            html = page.read().decode("utf-8", errors="replace")
        match = re.search(
            r'''href=["'](/lz4/lz4/releases/download/[^"']*?/[^"']*win64[^"']*\.zip)["']''',
            html,
            re.IGNORECASE,
        )
        if match is None:
            raise RuntimeError("Official LZ4 Windows release archive was not found")
        archive_url = urljoin("https://github.com", match.group(1))
        if not archive_url.startswith(self.LZ4_RELEASES_PREFIX):
            raise RuntimeError("LZ4 download left the official repository")
        with tempfile.TemporaryDirectory(prefix="GameArchiveManager-lz4-") as temp_dir:
            archive_path = Path(temp_dir) / Path(urlparse(archive_url).path).name
            response = self._open_official_lz4_url(opener, archive_url)
            with response, archive_path.open("wb") as archive_file:
                shutil.copyfileobj(response, archive_file)
            with zipfile.ZipFile(archive_path) as archive:
                member = next(
                    (
                        name
                        for name in archive.namelist()
                        if Path(name).name.lower() == "lz4.exe"
                    ),
                    None,
                )
                if member is None:
                    raise RuntimeError("Official LZ4 archive did not contain lz4.exe")
                self.LZ4_INSTALL_PATH.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, self.LZ4_INSTALL_PATH.open("wb") as target:
                    shutil.copyfileobj(source, target)
        return self.refresh_tool(ToolName.LZ4)

    def refresh_tool(self, tool_name: ToolName | str) -> bool:
        """Rediscover one tool after an external installer has completed."""
        name = ToolName(tool_name)
        self._tools[name].path = self._discover_tool_path(
            name, self._configured_paths.get(name)
        )
        return self.check_tool(name, force=True)

    def _download_and_run_7zip_installer(self) -> None:
        """Download the current x64 installer from 7-zip.org and wait for it."""
        if sys.platform.startswith("linux"):
            return
        opener = build_opener(_Official7ZipRedirectHandler())
        page = self._open_official_7zip_url(opener, self.SEVEN_ZIP_WEBSITE)
        with page:
            html = page.read().decode("utf-8", errors="replace")
        match = re.search(
            r'''href=["']([^"']*7z\d+-x64\.exe)["']''', html, re.IGNORECASE
        )
        if match is None:
            raise RuntimeError("7-Zip official x64 installer was not found")
        installer_url = urljoin(self.SEVEN_ZIP_WEBSITE, match.group(1))
        installer_name = Path(urlparse(installer_url).path).name
        with tempfile.TemporaryDirectory(prefix="GameArchiveManager-7zip-") as temp_dir:
            installer_path = Path(temp_dir) / installer_name
            response = self._open_official_7zip_url(opener, installer_url)
            with response, installer_path.open("wb") as installer_file:
                shutil.copyfileobj(response, installer_file)
            subprocess.run(
                [str(installer_path)],
                check=False,
            )

    @staticmethod
    def _open_official_7zip_url(opener, url: str):
        """Open a 7-zip.org HTTPS URL and reject redirected third parties."""
        response = opener.open(Request(url, headers={"User-Agent": "GameArchiveManager"}))
        parsed = urlparse(response.geturl())
        if parsed.scheme != "https" or parsed.hostname != "www.7-zip.org":
            response.close()
            raise RuntimeError("7-Zip download left the official website")
        return response

    @staticmethod
    def _open_official_lz4_url(opener, url: str):
        """Open only HTTPS URLs rooted at the official lz4/lz4 repository."""
        parsed_url = urlparse(url)
        if (
            parsed_url.scheme != "https"
            or parsed_url.hostname != "github.com"
            or not parsed_url.path.startswith("/lz4/lz4/")
        ):
            raise RuntimeError("LZ4 download left the official repository")
        response = opener.open(Request(url, headers={"User-Agent": "GameArchiveManager"}))
        parsed = urlparse(response.geturl())
        if parsed.scheme != "https" or parsed.hostname not in ToolManager.LZ4_DOWNLOAD_HOSTS:
            response.close()
            raise RuntimeError("LZ4 download left the official repository")
        return response

    def get_tool_status(self, tool_name: ToolName | str) -> ToolInfo:
        """返回指定工具的状态副本。"""
        return replace(self._tools[ToolName(tool_name)])

    def get_tool_path(self, tool_name: ToolName | str) -> Path | None:
        """统一返回工具路径；尚未配置路径时返回 None。"""
        return self._tools[ToolName(tool_name)].path

    def get_all_tool_statuses(self) -> list[ToolInfo]:
        """返回所有工具的状态副本。"""
        return [replace(info) for info in self._tools.values()]

    @staticmethod
    def _extract_version(output: str) -> str:
        """从版本命令输出提取版本号，不保存完整的外部工具输出。"""
        match = re.search(r"(?<!\d)(\d+(?:\.\d+)+)(?!\d)", output)
        if match:
            return match.group(1)
        return ""


class _Official7ZipRedirectHandler(HTTPRedirectHandler):
    """Allow HTTPS redirects only while they remain on www.7-zip.org."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlparse(urljoin(req.full_url, newurl))
        if parsed.scheme != "https" or parsed.hostname != "www.7-zip.org":
            raise RuntimeError("7-Zip download left the official website")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _OfficialLZ4RedirectHandler(HTTPRedirectHandler):
    """Allow official LZ4 redirects to GitHub's release-file hosts only."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlparse(urljoin(req.full_url, newurl))
        if (
            parsed.scheme != "https"
            or parsed.hostname not in ToolManager.LZ4_DOWNLOAD_HOSTS
        ):
            raise RuntimeError("LZ4 download left the official repository")
        return super().redirect_request(req, fp, code, msg, headers, newurl)
