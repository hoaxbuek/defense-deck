import os
import re
import subprocess
import sys
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from threading import Lock
from typing import Protocol


_powerpoint_lock = Lock()
_EXPORT_TIMEOUT = 120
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
    """使用 PowerPoint 打开临时副本并导出每页 PNG。"""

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
        with _powerpoint_lock:
            try:
                result = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command", _EXPORT_SCRIPT],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                    timeout=_EXPORT_TIMEOUT,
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
