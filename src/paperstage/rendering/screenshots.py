import logging
import os
import re
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory, gettempdir
from typing import Iterator, Protocol

from ..workflow.store import ProjectStore
from .office_cli import (
    POPPLER_INSTALL_GUIDE,
    SOFFICE_INSTALL_GUIDE,
    convert_pptx_to_pdf_libreoffice,
    find_pdftoppm,
    find_soffice,
    normalize_backend,
    pdf_to_pngs_pdftoppm,
)

logger = logging.getLogger(__name__)


# PowerPoint COM 可能被多个服务进程同时驱动，用跨进程文件锁串行化。
_POWERPOINT_LOCK_PATH = Path(gettempdir()) / "paperstage-powerpoint.lock"
_POWERPOINT_LOCK_TIMEOUT = 300.0
_EXPORT_TIMEOUT = 120
@contextmanager
def powerpoint_lock() -> Iterator[None]:
    with ProjectStore(_POWERPOINT_LOCK_PATH, lock_timeout=_POWERPOINT_LOCK_TIMEOUT).lock():
        yield


_EXPORT_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
trap {
    [IO.File]::WriteAllText((Join-Path $env:PAPERSTAGE_EXPORT_DIR 'office-error.txt'), $_.Exception.Message)
    exit 1
}
$app = New-Object -ComObject PowerPoint.Application
$presentation = $null
try {
    $presentation = $app.Presentations.Open($env:PAPERSTAGE_EXPORT_INPUT, -1, 0, 0)
    $count = $presentation.Slides.Count
    $presentation.Export($env:PAPERSTAGE_EXPORT_DIR, 'PNG', [int]$env:PAPERSTAGE_EXPORT_WIDTH, [int]$env:PAPERSTAGE_EXPORT_HEIGHT)
} finally {
    try {
        if ($null -ne $presentation) {
            try { $presentation.Close() }
            finally { [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($presentation) }
        }
    } finally {
        [void][Runtime.InteropServices.Marshal]::FinalReleaseComObject($app)
    }
}
[IO.File]::WriteAllText((Join-Path $env:PAPERSTAGE_EXPORT_DIR 'office-count.txt'), [string]$count)
[Environment]::Exit(0)
"""


class ScreenshotExporter(Protocol):
    def export(
        self,
        pptx_path: Path,
        output_dir: Path,
        width: int = 1280,
        height: int = 720,
    ) -> list[Path]: ...


class PowerPointScreenshotExporter:
    """导出每页 PNG：Windows 优先 PowerPoint COM，可回退 LibreOffice + pdftoppm。"""

    def __init__(self, timeout: int = _EXPORT_TIMEOUT, *, backend: str | None = None) -> None:
        self.timeout = timeout
        self.backend = normalize_backend(
            backend if backend is not None else os.getenv("PAPERSTAGE_SCREENSHOT_BACKEND")
        )

    def export(
        self,
        pptx_path: Path,
        output_dir: Path,
        width: int = 1280,
        height: int = 720,
    ) -> list[Path]:
        if width < 320 or height < 180:
            raise ValueError("截图尺寸过小")
        pptx_path = Path(pptx_path).resolve()
        output_dir = Path(output_dir).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)

        if self.backend == "libreoffice":
            return self._export_libreoffice(pptx_path, output_dir, width, height)
        if self.backend == "powerpoint":
            if sys.platform != "win32":
                raise RuntimeError("PAPERSTAGE_SCREENSHOT_BACKEND=powerpoint 需要 Windows 和 PowerPoint")
            return self._export_powerpoint(pptx_path, output_dir, width, height)

        if sys.platform == "win32":
            try:
                return self._export_powerpoint(pptx_path, output_dir, width, height)
            except RuntimeError as com_error:
                if find_soffice() is None or find_pdftoppm() is None:
                    raise
                logger.warning("PowerPoint 截图导出失败，回退 LibreOffice + pdftoppm：%s", com_error)
                try:
                    return self._export_libreoffice(pptx_path, output_dir, width, height)
                except RuntimeError as lo_error:
                    raise RuntimeError(
                        f"PowerPoint 截图失败（{com_error}）；LibreOffice 回退也失败：{lo_error}"
                    ) from lo_error

        if find_soffice() is None or find_pdftoppm() is None:
            raise RuntimeError(
                f"截图导出需要 Windows 和 PowerPoint，或安装 LibreOffice 与 Poppler。"
                f"{SOFFICE_INSTALL_GUIDE} {POPPLER_INSTALL_GUIDE}"
            )
        return self._export_libreoffice(pptx_path, output_dir, width, height)

    def _export_powerpoint(
        self,
        pptx_path: Path,
        output_dir: Path,
        width: int,
        height: int,
    ) -> list[Path]:
        # Give the copy a unique filename as PowerPoint can match an open deck by name.
        with TemporaryDirectory(prefix="powerpoint-", dir=output_dir) as directory:
            temporary = Path(directory)
            copy_path = temporary / (temporary.name + pptx_path.suffix)
            copyfile(pptx_path, copy_path)
            images = temporary / "images"
            images.mkdir()
            count = self._export_copy(copy_path, images, width, height)
            # Office uses localized names such as Slide1.PNG and 幻灯片1.PNG.
            by_number = {}
            for path in images.iterdir():
                match = re.search(r"([0-9]+)\.png$", path.name, re.IGNORECASE)
                if match and path.is_file() and path.stat().st_size:
                    by_number[int(match[1])] = path
            if count < 1 or by_number.keys() != set(range(1, count + 1)):
                raise RuntimeError("PowerPoint 没有导出完整的截图")
            return [by_number[index].replace(output_dir / f"slide-{index:02d}.png") for index in range(1, count + 1)]

    def _export_libreoffice(
        self,
        pptx_path: Path,
        output_dir: Path,
        width: int,
        height: int,
    ) -> list[Path]:
        soffice = find_soffice()
        if soffice is None:
            raise RuntimeError(f"截图导出不可用：{SOFFICE_INSTALL_GUIDE}")
        pdftoppm = find_pdftoppm()
        if pdftoppm is None:
            raise RuntimeError(f"截图导出不可用：{POPPLER_INSTALL_GUIDE}")
        with TemporaryDirectory(prefix="libreoffice-shots-", dir=output_dir) as directory:
            pdf_path = convert_pptx_to_pdf_libreoffice(
                pptx_path,
                Path(directory) / "slides.pdf",
                soffice=soffice,
                timeout=self.timeout,
            )
            return pdf_to_pngs_pdftoppm(
                pdf_path,
                output_dir,
                width=width,
                height=height,
                pdftoppm=pdftoppm,
                timeout=self.timeout,
            )

    def _export_copy(
        self, pptx_path: Path, output_dir: Path, width: int, height: int,
    ) -> int:
        if sys.platform != "win32":
            raise RuntimeError("截图导出需要 Windows 和 PowerPoint")
        env = {
            **os.environ,
            "PAPERSTAGE_EXPORT_INPUT": str(pptx_path),
            "PAPERSTAGE_EXPORT_DIR": str(output_dir),
            "PAPERSTAGE_EXPORT_WIDTH": str(width),
            "PAPERSTAGE_EXPORT_HEIGHT": str(height),
        }
        # PowerPoint can share an instance with open user presentations. Serialize
        # exports and keep COM cleanup inside the child process.
        with powerpoint_lock():
            try:
                result = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command", _EXPORT_SCRIPT],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    timeout=self.timeout,
                )
            except FileNotFoundError as exc:
                raise RuntimeError("截图导出需要 Windows PowerShell") from exc
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError("等待 PowerPoint 截图超时") from exc
        if result.returncode:
            error_path = output_dir / "office-error.txt"
            detail = error_path.read_text(encoding="utf-8").strip() if error_path.is_file() else ""
            detail = detail or f"进程退出码 {result.returncode}"
            raise RuntimeError(f"PowerPoint 截图失败：{detail}")
        try:
            return int((output_dir / "office-count.txt").read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RuntimeError("PowerPoint 未返回截图页数") from exc
