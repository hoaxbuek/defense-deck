"""Injectable PDF export service backed by PowerPoint COM.

The exporter opens a temporary copy of the PPTX in PowerPoint and calls
``ExportAsFixedFormat`` to produce a PDF. Tests can inject any object that
implements ``export(pptx_path, output_path) -> Path``; no real PowerPoint is
required for unit tests.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import Protocol

from .screenshots import _powerpoint_lock

_PDF_EXPORT_TIMEOUT = 180
_PDF_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
trap {
    [IO.File]::WriteAllText((Join-Path $env:PAPERSTAGE_PDF_DIR 'pdf-error.txt'), $_.Exception.Message)
    exit 1
}
$app = New-Object -ComObject PowerPoint.Application
$presentation = $null
try {
    $presentation = $app.Presentations.Open($env:PAPERSTAGE_PDF_INPUT, -1, 0, 0)
    # ppFixedFormatTypePDF = 2
    $presentation.ExportAsFixedFormat($env:PAPERSTAGE_PDF_OUTPUT, 2)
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
[Environment]::Exit(0)
"""


class PDFExporter(Protocol):
    def export(self, pptx_path: Path, output_path: Path | None = None) -> Path: ...


class PowerPointPDFExporter:
    """Export a PPTX to PDF using PowerPoint COM ``ExportAsFixedFormat``."""

    def __init__(self, timeout: int = _PDF_EXPORT_TIMEOUT) -> None:
        self.timeout = timeout

    def export(self, pptx_path: Path, output_path: Path | None = None) -> Path:
        pptx_path = Path(pptx_path).resolve()
        if not pptx_path.is_file():
            raise RuntimeError(f"PPTX 不存在：{pptx_path}")
        output = Path(output_path).resolve() if output_path is not None else pptx_path.with_suffix(".pdf")
        if output.suffix.lower() != ".pdf":
            raise ValueError("PDF 输出路径必须以 .pdf 结尾")
        if sys.platform != "win32":
            raise RuntimeError("PDF 导出需要 Windows 和 PowerPoint")
        output.parent.mkdir(parents=True, exist_ok=True)
        # Give the copy a unique filename; PowerPoint can match open decks by name.
        with TemporaryDirectory(prefix="powerpoint-pdf-", dir=output.parent) as directory:
            temporary = Path(directory)
            copy_path = temporary / (temporary.name + pptx_path.suffix)
            copyfile(pptx_path, copy_path)
            exported = temporary / "export.pdf"
            self._export_copy(copy_path, exported, temporary)
            if not exported.is_file() or exported.stat().st_size == 0:
                raise RuntimeError("PowerPoint 没有生成 PDF 文件")
            os.replace(exported, output)
        return output

    def _export_copy(self, pptx_path: Path, output_path: Path, work_dir: Path) -> None:
        env = {
            **os.environ,
            "PAPERSTAGE_PDF_INPUT": str(pptx_path),
            "PAPERSTAGE_PDF_OUTPUT": str(output_path),
            "PAPERSTAGE_PDF_DIR": str(work_dir),
        }
        # PowerPoint can share an instance with open user presentations; reuse
        # the global lock and keep COM cleanup inside the child process.
        with _powerpoint_lock:
            try:
                result = subprocess.run(
                    ["powershell.exe", "-NoProfile", "-NonInteractive", "-STA", "-Command", _PDF_SCRIPT],
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    timeout=self.timeout,
                )
            except FileNotFoundError as exc:
                raise RuntimeError("PDF 导出需要 Windows PowerShell") from exc
            except subprocess.TimeoutExpired as exc:
                raise RuntimeError("等待 PowerPoint 导出 PDF 超时") from exc
        if result.returncode:
            error_path = work_dir / "pdf-error.txt"
            detail = error_path.read_text(encoding="utf-8").strip() if error_path.is_file() else ""
            detail = detail or f"进程退出码 {result.returncode}"
            raise RuntimeError(f"PowerPoint PDF 导出失败：{detail}")
