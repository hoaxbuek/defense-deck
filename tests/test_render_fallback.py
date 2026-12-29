"""跨平台 PDF 导出与截图后备链路（LibreOffice + pdftoppm）单元测试，外部命令全部 Mock。"""

import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pymupdf
import pytest
from PIL import Image

from paperstage.rendering import office_cli, pdf_export, screenshots
from paperstage.rendering.office_cli import (
    convert_pptx_to_pdf_libreoffice,
    normalize_backend,
    pdf_to_pngs_pdftoppm,
)
from paperstage.rendering.pdf_export import PowerPointPDFExporter
from paperstage.rendering.screenshots import PowerPointScreenshotExporter

PDF_BYTES = b"%PDF-1.4\nfake\n"


def _make_pdf(path: Path, pages: int = 3, *, width: float = 960, height: float = 540) -> Path:
    doc = pymupdf.open()
    for index in range(pages):
        page = doc.new_page(width=width, height=height)
        page.insert_text((72, 72), f"Slide {index + 1}", fontsize=24)
    doc.save(path)
    doc.close()
    return path


def _write_png(path: Path, size: tuple[int, int] = (1280, 720)) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, "#1d4e79").save(path, format="PNG")


def test_normalize_backend_aliases_and_invalid():
    assert normalize_backend(None) == "auto"
    assert normalize_backend("COM") == "powerpoint"
    assert normalize_backend("soffice") == "libreoffice"
    with pytest.raises(ValueError, match="不支持的渲染后端"):
        normalize_backend("acrobat")


def test_find_soffice_prefers_explicit_env_override(tmp_path, monkeypatch):
    binary = tmp_path / "my-soffice"
    binary.write_bytes(b"#!/bin/sh\n")
    monkeypatch.setenv("PAPERSTAGE_SOFFICE_PATH", str(binary))
    assert office_cli.find_soffice() == str(binary.resolve())

    monkeypatch.setenv("PAPERSTAGE_SOFFICE_PATH", str(tmp_path / "missing-soffice"))
    monkeypatch.setattr(office_cli.shutil, "which", lambda name: None)
    monkeypatch.setattr(sys, "platform", "linux")
    assert office_cli.find_soffice() is None


class TestLibreOfficePdfCommand:
    def test_command_and_success_output(self, tmp_path, monkeypatch):
        source = tmp_path / "答辩.pptx"
        source.write_bytes(b"pptx")
        output = tmp_path / "out" / "deck.pdf"
        calls = []

        def fake_run(command, **kwargs):
            calls.append((command, kwargs))
            out_dir = Path(command[command.index("--outdir") + 1])
            (out_dir / "input.pdf").write_bytes(PDF_BYTES)
            return SimpleNamespace(returncode=0, stdout="convert ok", stderr="")

        monkeypatch.setattr(office_cli.subprocess, "run", fake_run)
        result = convert_pptx_to_pdf_libreoffice(source, output, soffice="/opt/lo/soffice", timeout=42)

        assert result == output.resolve()
        assert output.read_bytes() == PDF_BYTES
        assert len(calls) == 1
        command, kwargs = calls[0]
        assert command[0] == "/opt/lo/soffice"
        assert "--headless" in command and "--convert-to" in command and "pdf" in command
        assert any(arg.startswith("-env:UserInstallation=file://") for arg in command)
        assert kwargs["timeout"] == 42
        assert kwargs["env"]["SAL_USE_VCLPLUGIN"] == "svp"
        assert Path(command[-1]).name == "input.pptx"  # ASCII 临时文件名，不直接用中文原名
        assert list(output.parent.glob("soffice-pdf-*")) == []

    def test_nonzero_exit_timeout_missing_output_and_missing_binary(self, tmp_path, monkeypatch):
        source = tmp_path / "deck.pptx"
        source.write_bytes(b"pptx")
        output = tmp_path / "deck.pdf"

        def fail_run(command, **kwargs):
            return SimpleNamespace(returncode=2, stdout="", stderr="source format unsupported")

        monkeypatch.setattr(office_cli.subprocess, "run", fail_run)
        with pytest.raises(RuntimeError, match="退出码 2.*source format unsupported"):
            convert_pptx_to_pdf_libreoffice(source, output, soffice="/opt/lo/soffice")
        assert not output.exists()

        def timeout_run(command, **kwargs):
            raise subprocess.TimeoutExpired(cmd=command, timeout=1)

        monkeypatch.setattr(office_cli.subprocess, "run", timeout_run)
        with pytest.raises(RuntimeError, match="超时"):
            convert_pptx_to_pdf_libreoffice(source, output, soffice="/opt/lo/soffice")

        monkeypatch.setattr(
            office_cli.subprocess,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=0, stdout="", stderr=""),
        )
        with pytest.raises(RuntimeError, match="未生成有效 PDF"):
            convert_pptx_to_pdf_libreoffice(source, output, soffice="/opt/lo/soffice")

        monkeypatch.setattr(office_cli, "find_soffice", lambda: None)
        with pytest.raises(RuntimeError, match="libreoffice-impress"):
            convert_pptx_to_pdf_libreoffice(source, output)


class TestPdfToPpm:
    def test_padded_page_numbers_sorted_numerically_and_dpi_from_page_size(self, tmp_path, monkeypatch):
        pdf = _make_pdf(tmp_path / "deck.pdf", pages=12, width=960, height=540)
        out_dir = tmp_path / "shots"
        seen = {}

        def fake_run(command, **kwargs):
            prefix = Path(command[-1])
            seen["command"] = command
            # 模拟 pdftoppm 对 12 页输出 page-01.png .. page-12.png（故意逆序创建）
            for index in reversed(range(1, 13)):
                _write_png(prefix.parent / f"{prefix.name}-{index:02d}.png")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(office_cli.subprocess, "run", fake_run)
        images = pdf_to_pngs_pdftoppm(pdf, out_dir, width=1280, height=720, pdftoppm="/usr/bin/pdftoppm")

        assert images == [out_dir / f"slide-{i:02d}.png" for i in range(1, 13)]
        assert all(path.is_file() and path.stat().st_size > 0 for path in images)
        cmd = seen["command"]
        assert cmd[0] == "/usr/bin/pdftoppm" and "-png" in cmd
        # 960pt 宽放进 1280px 框：DPI = 1280*72/960 = 96
        assert cmd[cmd.index("-r") + 1] == "96"

    def test_incomplete_pages_nonzero_exit_and_timeout(self, tmp_path, monkeypatch):
        pdf = _make_pdf(tmp_path / "deck.pdf", pages=3)
        out_dir = tmp_path / "shots"

        monkeypatch.setattr(
            office_cli.subprocess,
            "run",
            lambda command, **k: (
                _write_png(Path(command[-1]).parent / "page-1.png"),
                SimpleNamespace(returncode=0, stdout="", stderr=""),
            )[1],
        )
        with pytest.raises(RuntimeError, match="未生成完整截图"):
            pdf_to_pngs_pdftoppm(pdf, out_dir, pdftoppm="/usr/bin/pdftoppm")

        monkeypatch.setattr(
            office_cli.subprocess,
            "run",
            lambda *a, **k: SimpleNamespace(returncode=1, stdout="", stderr="syntax error"),
        )
        with pytest.raises(RuntimeError, match="pdftoppm 转换失败"):
            pdf_to_pngs_pdftoppm(pdf, out_dir, pdftoppm="/usr/bin/pdftoppm")

        def timeout_run(*a, **k):
            raise subprocess.TimeoutExpired(cmd="pdftoppm", timeout=1)

        monkeypatch.setattr(office_cli.subprocess, "run", timeout_run)
        with pytest.raises(RuntimeError, match="超时"):
            pdf_to_pngs_pdftoppm(pdf, out_dir, pdftoppm="/usr/bin/pdftoppm")

        monkeypatch.setattr(office_cli, "find_pdftoppm", lambda: None)
        with pytest.raises(RuntimeError, match="poppler-utils"):
            pdf_to_pngs_pdftoppm(pdf, out_dir)


def _fake_lo_subprocess(monkeypatch, *, lo_pages: int = 2, fail_lo: bool = False, fail_com: bool = True):
    calls: list[list[str]] = []

    def run(command, **kwargs):
        calls.append(list(command))
        if command[0].endswith("powershell.exe") or "powershell.exe" in str(command[0]):
            assert fail_com, "COM 不应被调用"
            env = kwargs["env"]
            if "PAPERSTAGE_PDF_DIR" in env:
                (Path(env["PAPERSTAGE_PDF_DIR"]) / "pdf-error.txt").write_text(
                    "COM 启动失败", encoding="utf-8"
                )
            else:
                export_dir = Path(env["PAPERSTAGE_EXPORT_DIR"])
                (export_dir / "office-error.txt").write_text("COM 启动失败", encoding="utf-8")
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if "soffice" in str(command[0]):
            if fail_lo:
                return SimpleNamespace(returncode=1, stdout="", stderr="soffice crash")
            out_dir = Path(command[command.index("--outdir") + 1])
            _make_pdf(out_dir / "input.pdf", pages=lo_pages)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if "pdftoppm" in str(command[0]):
            prefix = Path(command[-1])
            for index in range(1, lo_pages + 1):
                _write_png(prefix.parent / f"{prefix.name}-{index}.png")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(f"未预期的外部命令：{command}")

    monkeypatch.setattr(office_cli.subprocess, "run", run)
    monkeypatch.setattr(pdf_export.subprocess, "run", run)
    monkeypatch.setattr(screenshots.subprocess, "run", run)
    return calls


class TestExporterBackendSelection:
    def test_pdf_backend_libreoffice_on_linux(self, tmp_path, monkeypatch):
        source = tmp_path / "deck.pptx"
        source.write_bytes(b"pptx")
        monkeypatch.setattr(pdf_export, "find_soffice", lambda: "/fake/soffice")
        calls = _fake_lo_subprocess(monkeypatch)
        output = PowerPointPDFExporter(backend="libreoffice").export(source, tmp_path / "o.pdf")
        assert output.read_bytes() != b"" and output.is_file()
        assert len(calls) == 1 and "soffice" in calls[0][0]

    def test_pdf_auto_non_windows_without_soffice_has_install_guide(self, tmp_path, monkeypatch):
        source = tmp_path / "deck.pptx"
        source.write_bytes(b"pptx")
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(pdf_export, "find_soffice", lambda: None)
        with pytest.raises(RuntimeError) as info:
            PowerPointPDFExporter().export(source, tmp_path / "o.pdf")
        message = str(info.value)
        assert "Windows 和 PowerPoint" in message
        assert "apt-get" in message

    def test_pdf_auto_windows_falls_back_to_libreoffice_on_com_failure(self, tmp_path, monkeypatch):
        source = tmp_path / "deck.pptx"
        source.write_bytes(b"pptx")
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(pdf_export, "find_soffice", lambda: "/fake/soffice")
        calls = _fake_lo_subprocess(monkeypatch, fail_com=True, fail_lo=False)

        output = PowerPointPDFExporter(backend="auto").export(source, tmp_path / "out" / "deck.pdf")
        assert output.is_file() and output.stat().st_size > 0
        assert any("powershell.exe" in c[0] for c in calls)
        assert any("soffice" in c[0] for c in calls)

    def test_pdf_auto_windows_reports_both_errors_when_both_fail(self, tmp_path, monkeypatch):
        source = tmp_path / "deck.pptx"
        source.write_bytes(b"pptx")
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(pdf_export, "find_soffice", lambda: "/fake/soffice")
        _fake_lo_subprocess(monkeypatch, fail_com=True, fail_lo=True)

        with pytest.raises(RuntimeError, match="COM 启动失败.*soffice crash"):
            PowerPointPDFExporter(backend="auto").export(source, tmp_path / "out" / "deck.pdf")

    def test_screenshot_libreoffice_pipeline_on_linux(self, tmp_path, monkeypatch):
        source = tmp_path / "deck.pptx"
        source.write_bytes(b"pptx")
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(screenshots, "find_soffice", lambda: "/fake/soffice")
        monkeypatch.setattr(screenshots, "find_pdftoppm", lambda: "/fake/pdftoppm")
        calls = _fake_lo_subprocess(monkeypatch, lo_pages=3)

        out_dir = tmp_path / "screenshots"
        result = PowerPointScreenshotExporter(backend="libreoffice").export(source, out_dir, 1280, 720)
        assert result == [out_dir / f"slide-{i:02d}.png" for i in range(1, 4)]
        assert all(p.is_file() for p in result)
        assert not any("powershell" in c[0].lower() for c in calls)
        # 临时工作目录已清理
        assert not list(out_dir.glob("libreoffice-shots-*")) and not list(out_dir.glob("pdftoppm-*"))

    def test_screenshot_libreoffice_missing_pdftoppm_message(self, tmp_path, monkeypatch):
        source = tmp_path / "deck.pptx"
        source.write_bytes(b"pptx")
        monkeypatch.setattr(screenshots, "find_soffice", lambda: "/fake/soffice")
        monkeypatch.setattr(screenshots, "find_pdftoppm", lambda: None)
        with pytest.raises(RuntimeError, match="poppler-utils"):
            PowerPointScreenshotExporter(backend="libreoffice").export(source, tmp_path / "s")

    def test_screenshot_auto_windows_falls_back_and_non_windows_guide(self, tmp_path, monkeypatch):
        source = tmp_path / "deck.pptx"
        source.write_bytes(b"pptx")
        monkeypatch.setattr(sys, "platform", "win32")
        monkeypatch.setattr(screenshots, "find_soffice", lambda: "/fake/soffice")
        monkeypatch.setattr(screenshots, "find_pdftoppm", lambda: "/fake/pdftoppm")
        calls = _fake_lo_subprocess(monkeypatch, lo_pages=2)

        result = PowerPointScreenshotExporter(backend="auto").export(source, tmp_path / "s1")
        assert len(result) == 2
        assert any("powershell.exe" in c[0] for c in calls)  # 先尝试了 COM

        # 非 Windows auto 模式缺工具时给出安装指引
        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(screenshots, "find_soffice", lambda: None)
        with pytest.raises(RuntimeError) as info:
            PowerPointScreenshotExporter(backend="auto").export(source, tmp_path / "s2")
        assert "Windows 和 PowerPoint" in str(info.value) and "poppler-utils" in str(info.value)
