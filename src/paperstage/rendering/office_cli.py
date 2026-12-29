"""跨平台 LibreOffice（soffice）与 Poppler（pdftoppm）命令行探测与调用。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory

SOFFICE_INSTALL_GUIDE = (
    "安装 LibreOffice 后重试（Debian/Ubuntu：apt-get install -y libreoffice-impress；"
    "macOS：brew install --cask libreoffice；Windows：安装 LibreOffice），"
    "或将 soffice 加入 PATH / 设置 PAPERSTAGE_SOFFICE_PATH 指向 soffice 可执行文件。"
)
POPPLER_INSTALL_GUIDE = (
    "安装 Poppler 工具集后重试（Debian/Ubuntu：apt-get install -y poppler-utils；"
    "macOS：brew install poppler），或将 pdftoppm 加入 PATH / 设置 PAPERSTAGE_PDFTOPPM_PATH。"
)


def normalize_backend(value: str | None) -> str:
    raw = (value or "auto").strip().lower() or "auto"
    aliases = {
        "auto": "auto",
        "powerpoint": "powerpoint",
        "com": "powerpoint",
        "libreoffice": "libreoffice",
        "soffice": "libreoffice",
    }
    if raw not in aliases:
        raise ValueError(f"不支持的渲染后端 {value!r}（可选：auto、powerpoint、libreoffice）")
    return aliases[raw]


def _usable_binary(candidate: str | None) -> str | None:
    if not candidate:
        return None
    path = Path(candidate)
    return str(path.resolve()) if path.is_file() else None


def find_soffice() -> str | None:
    """按环境变量覆盖 -> PATH -> 平台常见安装目录的顺序查找 soffice。"""
    override = _usable_binary(os.getenv("PAPERSTAGE_SOFFICE_PATH", "").strip())
    if override:
        return override
    for name in ("soffice", "libreoffice"):
        found = _usable_binary(shutil.which(name))
        if found:
            return found
    candidates: list[Path] = []
    if sys.platform == "win32":
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)"):
            base = os.getenv(env_key)
            if base:
                candidates.append(Path(base) / "LibreOffice" / "program" / "soffice.exe")
        candidates.append(Path(r"C:\Program Files\LibreOffice\program\soffice.exe"))
    elif sys.platform == "darwin":
        candidates.append(Path("/Applications/LibreOffice.app/Contents/MacOS/soffice"))
    else:
        candidates.extend(
            [Path("/usr/bin/soffice"), Path("/usr/local/bin/soffice"), Path("/snap/bin/libreoffice")]
        )
    for path in candidates:
        found = _usable_binary(str(path))
        if found:
            return found
    return None


def find_pdftoppm() -> str | None:
    override = _usable_binary(os.getenv("PAPERSTAGE_PDFTOPPM_PATH", "").strip())
    if override:
        return override
    found = _usable_binary(shutil.which("pdftoppm"))
    if found:
        return found
    for path in (Path("/opt/homebrew/bin/pdftoppm"), Path("/usr/local/bin/pdftoppm")):
        candidate = _usable_binary(str(path))
        if candidate:
            return candidate
    return None


def libreoffice_pdf_command(
    soffice: str,
    input_pptx: Path,
    out_dir: Path,
    profile_dir: Path,
) -> list[str]:
    # 独立 UserInstallation 防止附着到已打开的 LibreOffice 桌面进程导致无头转换挂起或静默失败。
    profile_uri = profile_dir.resolve().as_uri()
    return [
        soffice,
        f"-env:UserInstallation={profile_uri}",
        "--headless",
        "--norestore",
        "--nolockcheck",
        "--nodefault",
        "--convert-to",
        "pdf",
        "--outdir",
        str(out_dir),
        str(input_pptx),
    ]


def convert_pptx_to_pdf_libreoffice(
    pptx_path: Path,
    output_pdf: Path,
    *,
    soffice: str | None = None,
    timeout: float = 180,
) -> Path:
    binary = soffice or find_soffice()
    if not binary:
        raise RuntimeError(f"PDF 导出不可用：{SOFFICE_INSTALL_GUIDE}")
    pptx_path = Path(pptx_path).resolve()
    if not pptx_path.is_file():
        raise RuntimeError(f"PPTX 不存在：{pptx_path}")
    output_pdf = Path(output_pdf).resolve()
    output_pdf.parent.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(prefix="soffice-pdf-", dir=output_pdf.parent) as directory:
        temporary = Path(directory)
        # 复制为纯 ASCII 临时文件名，规避部分平台 LibreOffice 对中文路径处理不一致的问题。
        copy_path = temporary / "input.pptx"
        copyfile(pptx_path, copy_path)
        out_dir = temporary / "out"
        out_dir.mkdir()
        profile_dir = temporary / "profile"
        command = libreoffice_pdf_command(binary, copy_path, out_dir, profile_dir)
        env = {**os.environ, "SAL_USE_VCLPLUGIN": "svp"}
        try:
            result = subprocess.run(
                command,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except FileNotFoundError as exc:
            raise RuntimeError(f"PDF 导出不可用：{SOFFICE_INSTALL_GUIDE}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"LibreOffice 导出 PDF 超时（超过 {timeout} 秒）") from exc

        if result.returncode != 0:
            detail = (
                getattr(result, "stderr", None) or getattr(result, "stdout", None) or ""
            ).strip()[-600:]
            raise RuntimeError(
                f"LibreOffice 导出 PDF 失败（退出码 {result.returncode}）：{detail or '无错误输出'}"
            )
        produced = out_dir / f"{copy_path.stem}.pdf"
        if not produced.is_file():
            matches = sorted(out_dir.glob("*.pdf"))
            produced = matches[0] if matches else produced
        if not produced.is_file() or produced.stat().st_size == 0:
            raise RuntimeError("LibreOffice 未生成有效 PDF 文件（退出码为 0 但输出缺失或为空）")
        os.replace(produced, output_pdf)
    return output_pdf.resolve()


def pdftoppm_command(
    pdftoppm: str,
    pdf_path: Path,
    prefix: Path,
    *,
    dpi: int,
) -> list[str]:
    return [pdftoppm, "-png", "-r", str(dpi), str(pdf_path), str(prefix)]


def pdf_to_pngs_pdftoppm(
    pdf_path: Path,
    output_dir: Path,
    *,
    width: int = 1280,
    height: int = 720,
    pdftoppm: str | None = None,
    timeout: float = 120,
) -> list[Path]:
    binary = pdftoppm or find_pdftoppm()
    if not binary:
        raise RuntimeError(f"PDF 转截图不可用：{POPPLER_INSTALL_GUIDE}")
    pdf_path = Path(pdf_path).resolve()
    if not pdf_path.is_file():
        raise RuntimeError(f"PDF 不存在：{pdf_path}")
    output_dir = Path(output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)

    import pymupdf

    with pymupdf.open(pdf_path) as document:
        page_count = document.page_count
        if page_count < 1:
            raise RuntimeError("PDF 没有可转换的页面")
        page_width_pt = document[0].rect.width
        page_height_pt = document[0].rect.height
    # 按 PDF 实际页尺寸反推 DPI，使输出放进目标宽高框内且保持原始画布宽高比。
    if page_width_pt > 0 and page_height_pt > 0:
        dpi = max(36, min(round(width * 72.0 / page_width_pt), round(height * 72.0 / page_height_pt)))
    else:
        dpi = 144

    with TemporaryDirectory(prefix="pdftoppm-", dir=output_dir) as directory:
        temporary = Path(directory)
        prefix = temporary / "page"
        command = pdftoppm_command(binary, pdf_path, prefix, dpi=dpi)
        try:
            result = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except FileNotFoundError as exc:
            raise RuntimeError(f"PDF 转截图不可用：{POPPLER_INSTALL_GUIDE}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"pdftoppm 转换截图超时（超过 {timeout} 秒）") from exc

        if result.returncode != 0:
            detail = (
                getattr(result, "stderr", None) or getattr(result, "stdout", None) or ""
            ).strip()[-600:]
            raise RuntimeError(
                f"pdftoppm 转换失败（退出码 {result.returncode}）：{detail or '无错误输出'}"
            )

        by_number: dict[int, Path] = {}
        for path in temporary.glob("page-*.png"):
            suffix = path.stem.removeprefix("page-")
            if suffix.isdigit() and path.is_file() and path.stat().st_size > 0:
                by_number[int(suffix)] = path
        if by_number.keys() != set(range(1, page_count + 1)):
            raise RuntimeError(
                f"pdftoppm 未生成完整截图（期望 {page_count} 页，实际 {len(by_number)} 页）"
            )
        return [
            by_number[index].replace(output_dir / f"slide-{index:02d}.png")
            for index in range(1, page_count + 1)
        ]
