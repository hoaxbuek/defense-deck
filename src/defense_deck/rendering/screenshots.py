from pathlib import Path
from typing import Protocol


class ScreenshotExporter(Protocol):
    def export(
        self,
        pptx_path: Path,
        output_dir: Path,
        width: int = 1280,
        height: int = 720,
    ) -> list[Path]: ...


class PowerPointScreenshotExporter:
    """使用独立 PowerPoint COM 实例导出每页 PNG。"""

    def export(
        self,
        pptx_path: Path,
        output_dir: Path,
        width: int = 1280,
        height: int = 720,
    ) -> list[Path]:
        if width < 320 or height < 180:
            raise ValueError("截图尺寸过小")
        try:
            import pythoncom
            import win32com.client
        except ImportError as exc:
            raise RuntimeError("截图导出需要 pywin32") from exc

        pptx_path = Path(pptx_path).resolve()
        output_dir = Path(output_dir).resolve()
        output_dir.mkdir(parents=True, exist_ok=True)
        pythoncom.CoInitialize()
        app = None
        presentation = None
        paths: list[Path] = []
        try:
            app = win32com.client.DispatchEx("PowerPoint.Application")
            app.DisplayAlerts = 1
            presentation = app.Presentations.Open(
                str(pptx_path),
                ReadOnly=True,
                WithWindow=False,
            )
            for index in range(1, presentation.Slides.Count + 1):
                path = output_dir / f"slide-{index:02d}.png"
                presentation.Slides(index).Export(
                    str(path),
                    "PNG",
                    width,
                    height,
                )
                paths.append(path)
            return paths
        finally:
            if presentation is not None:
                try:
                    presentation.Close()
                except Exception:
                    pass
            if app is not None:
                try:
                    app.Quit()
                except Exception:
                    pass
            pythoncom.CoUninitialize()
