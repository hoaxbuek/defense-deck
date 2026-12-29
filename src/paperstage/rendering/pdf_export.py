"""Injectable PDF export service: PowerPoint COM on Windows with LibreOffice fallback.

在 Windows 上 ``auto`` 模式优先使用 PowerPoint COM 导出 PDF，失败时若本机装有
LibreOffice 则回退 ``soffice --headless --convert-to pdf``；非 Windows 直接使用
LibreOffice。``PAPERSTAGE_PDF_BACKEND``（或构造参数 ``backend``）可设为
``auto`` / ``powerpoint`` / ``libreoffice``。测试仍可注入任意实现 ``export`` 的对象。
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from typing import Protocol

from .office_cli import (
    SOFFICE_INSTALL_GUIDE,
    convert_pptx_to_pdf_libreoffice,
    find_soffice,
    normalize_backend,
)
from .screenshots import powerpoint_lock

logger = logging.getLogger(__name__)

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
    # ppSaveAsPDF = 32 avoids ExportAsFixedFormat optional-argument COM binding failures.
    $presentation.SaveAs($env:PAPERSTAGE_PDF_OUTPUT, 32)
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
    """Export a PPTX to PDF via PowerPoint COM (preferred) or LibreOffice fallback."""

    def __init__(self, timeout: int = _PDF_EXPORT_TIMEOUT, *, backend: str | None = None) -> None:
        self.timeout = timeout
        self.backend = normalize_backend(backend if backend is not None else os.getenv("PAPERSTAGE_PDF_BACKEND"))

    def export(self, pptx_path: Path, output_path: Path | None = None) -> Path:
        pptx_path = Path(pptx_path).resolve()
        if not pptx_path.is_file():
            raise RuntimeError(f"PPTX 不存在：{pptx_path}")
        output = Path(output_path).resolve() if output_path is not None else pptx_path.with_suffix(".pdf")
        if output.suffix.lower() != ".pdf":
            raise ValueError("PDF 输出路径必须以 .pdf 结尾")
        output.parent.mkdir(parents=True, exist_ok=True)

        if self.backend == "libreoffice":
            soffice = find_soffice()
            if soffice is None:
                raise RuntimeError(f"PDF 导出不可用：{SOFFICE_INSTALL_GUIDE}")
            return convert_pptx_to_pdf_libreoffice(
                pptx_path, output, soffice=soffice, timeout=self.timeout
            )

        if self.backend == "powerpoint":
            if sys.platform != "win32":
                raise RuntimeError("PAPERSTAGE_PDF_BACKEND=powerpoint 需要 Windows 和 PowerPoint COM")
            return self._export_powerpoint(pptx_path, output)

        # backend == "auto"
        if sys.platform == "win32":
            try:
                return self._export_powerpoint(pptx_path, output)
            except RuntimeError as com_error:
                soffice = find_soffice()
                if soffice is None:
                    raise
                logger.warning("PowerPoint PDF 导出失败，回退 LibreOffice：%s", com_error)
                try:
                    return convert_pptx_to_pdf_libreoffice(
                        pptx_path, output, soffice=soffice, timeout=self.timeout
                    )
                except RuntimeError as lo_error:
                    raise RuntimeError(
                        f"PowerPoint PDF 导出失败（{com_error}）；LibreOffice 回退也失败：{lo_error}"
                    ) from lo_error

        soffice = find_soffice()
        if soffice is None:
            raise RuntimeError(
                f"PDF 导出需要 Windows 和 PowerPoint，或在当前平台安装 LibreOffice：{SOFFICE_INSTALL_GUIDE}"
            )
        return convert_pptx_to_pdf_libreoffice(
            pptx_path, output, soffice=soffice, timeout=self.timeout
        )

    def _export_powerpoint(self, pptx_path: Path, output: Path) -> Path:
        if sys.platform != "win32":
            raise RuntimeError("PDF 导出需要 Windows 和 PowerPoint")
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
        with powerpoint_lock():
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
