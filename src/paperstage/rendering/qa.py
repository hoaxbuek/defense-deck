from pathlib import Path

from PIL import Image, ImageChops

from ..domain.models import (
    DeckSpec,
    IssueSeverity,
    QACategory,
    QAIssue,
    QAReport,
    RenderReceipt,
    SlideReceipt,
    TableCellLocation,
    TextFrameReceipt,
)
from .fonts import FontFallbackChecker


class RenderQA:
    def __init__(
        self,
        require_screenshots: bool = True,
        overlap_tolerance_pt: float = 2,
        *,
        font_checker: FontFallbackChecker | None = None,
        check_fonts: bool = True,
    ) -> None:
        self.require_screenshots = require_screenshots
        self.overlap_tolerance_pt = overlap_tolerance_pt
        self.font_checker = font_checker
        self.check_fonts = check_fonts

    def review(self, deck: DeckSpec, receipt: RenderReceipt) -> QAReport:
        issues: list[QAIssue] = []
        next_id = 1

        def add(
            slide_id: str | None,
            category: QACategory,
            severity: IssueSeverity,
            message: str,
            suggestion: str = "",
            *,
            page_number: int | None = None,
            table_cells: list[TableCellLocation] | None = None,
        ) -> None:
            nonlocal next_id
            issues.append(
                QAIssue(
                    issue_id=f"QA-{next_id:03d}",
                    slide_id=slide_id,
                    category=category,
                    severity=severity,
                    message=message,
                    suggestion=suggestion,
                    page_number=page_number,
                    table_cells=table_cells or [],
                )
            )
            next_id += 1

        if receipt.logical_slide_ids != [slide.slide_id for slide in deck.slides]:
            add(
                None,
                QACategory.RENDER,
                IssueSeverity.ERROR,
                "渲染回执页数与 Deck 不一致",
                "重新渲染整个 Deck，避免回执错位。",
            )

        by_id = {slide.slide_id: slide for slide in deck.slides}
        for page_number, rendered in enumerate(receipt.slides, start=1):
            slide = by_id.get(rendered.slide_id)
            if slide is None:
                continue
            if cells := rendered.overflowing_table_cells:
                positions = "、".join(f"第 {cell.row} 行第 {cell.column} 列" for cell in cells)
                add(
                    slide.slide_id, QACategory.LAYOUT, IssueSeverity.ERROR,
                    f"PPTX 第 {page_number} 页表格溢出（原表{positions}）",
                    "在单页审阅中精简这些单元格，再保存并重新质检。",
                    page_number=page_number, table_cells=cells,
                )
            for error in rendered.errors:
                add(
                    slide.slide_id,
                    QACategory.LAYOUT,
                    IssueSeverity.ERROR,
                    error,
                    "检查表格列宽或拆分内容过长的单元格。",
                    page_number=page_number,
                )

            self._check_frames(deck, slide.slide_id, rendered, add)
            self._check_overlaps(slide.slide_id, rendered, add)
            if self.require_screenshots:
                self._check_screenshot(deck, slide.slide_id, rendered, add)

        if self.check_fonts:
            checker = self.font_checker or FontFallbackChecker()
            for font in checker.missing_fonts(deck, receipt):
                add(
                    None,
                    QACategory.RENDER,
                    IssueSeverity.WARNING,
                    f"字体 {font} 在本机不可用，演示时可能发生字体回退",
                    "安装该字体，或改用本机可用字体；可用 PAPERSTAGE_AVAILABLE_FONTS 显式声明可用字体。",
                )

        return QAReport(issues=issues)

    def _check_frames(
        self,
        deck: DeckSpec,
        slide_id: str,
        rendered: SlideReceipt,
        add,
    ) -> None:
        for frame in rendered.text_frames:
            if frame.overflow:
                add(
                    slide_id,
                    QACategory.LAYOUT,
                    IssueSeverity.ERROR,
                    f"槽位 {frame.slot_name} 文字溢出",
                    "缩短文案、降低字号或调整布局槽位。",
                )
            if (
                frame.x_pt < 0
                or frame.y_pt < 0
                or frame.x_pt + frame.width_pt > deck.design.slide_width_pt + 1
                or frame.y_pt + frame.height_pt > deck.design.slide_height_pt + 1
            ):
                add(
                    slide_id,
                    QACategory.LAYOUT,
                    IssueSeverity.ERROR,
                    f"槽位 {frame.slot_name} 超出画布边界",
                    "检查布局坐标和画布尺寸。",
                )
            if frame.fallback_font:
                add(
                    slide_id,
                    QACategory.RENDER,
                    IssueSeverity.WARNING,
                    f"槽位 {frame.slot_name} 使用了字体回退",
                    "确认目标机器安装了主题字体。",
                )

    def _check_overlaps(self, slide_id: str, rendered: SlideReceipt, add) -> None:
        frames = [
            frame
            for frame in rendered.text_frames
            if frame.slot_name != "footer"
        ]
        for index, first in enumerate(frames):
            for second in frames[index + 1 :]:
                if self._overlaps(first, second):
                    add(
                        slide_id,
                        QACategory.LAYOUT,
                        IssueSeverity.ERROR,
                        f"槽位 {first.slot_name} 与 {second.slot_name} 重叠",
                        "调整槽位坐标或缩短内容。",
                    )

    def _overlaps(self, first: TextFrameReceipt, second: TextFrameReceipt) -> bool:
        left = max(first.x_pt, second.x_pt)
        top = max(first.y_pt, second.y_pt)
        right = min(
            first.x_pt + first.width_pt,
            second.x_pt + second.width_pt,
        )
        bottom = min(
            first.y_pt + first.height_pt,
            second.y_pt + second.height_pt,
        )
        return (
            right - left > self.overlap_tolerance_pt
            and bottom - top > self.overlap_tolerance_pt
        )

    def _check_screenshot(
        self,
        deck: DeckSpec,
        slide_id: str,
        rendered: SlideReceipt,
        add,
    ) -> None:
        if not rendered.image_path:
            add(
                slide_id,
                QACategory.RENDER,
                IssueSeverity.ERROR,
                "缺少页面截图",
                "检查截图导出后端是否可用。",
            )
            return

        path = Path(rendered.image_path)
        if not path.is_file():
            add(
                slide_id,
                QACategory.RENDER,
                IssueSeverity.ERROR,
                "截图文件不存在",
                f"检查截图路径：{path}",
            )
            return

        try:
            image = Image.open(path).convert("RGB")
        except Exception as exc:
            add(
                slide_id,
                QACategory.RENDER,
                IssueSeverity.ERROR,
                f"截图无法读取：{exc}",
                "重新导出 PNG。",
            )
            return

        expected_ratio = deck.design.slide_width_pt / deck.design.slide_height_pt
        actual_ratio = image.width / image.height
        if abs(actual_ratio - expected_ratio) > 0.02:
            add(
                slide_id,
                QACategory.LAYOUT,
                IssueSeverity.WARNING,
                "截图宽高比与画布不一致",
                "检查渲染尺寸和画布比例。",
            )

        background = image.getpixel((0, 0))
        difference = ImageChops.difference(
            image,
            Image.new("RGB", image.size, background),
        )
        bounding_box = difference.getbbox()
        if bounding_box is None:
            add(
                slide_id,
                QACategory.LAYOUT,
                IssueSeverity.ERROR,
                "页面截图几乎是空白",
                "检查文本框、占位对象和背景设置。",
            )
            return

        left, top, right, bottom = bounding_box
        margin = max(1, int(min(image.width, image.height) * 0.005))
        if (
            left <= margin
            or top <= margin
            or right >= image.width - margin
            or bottom >= image.height - margin
        ):
            add(
                slide_id,
                QACategory.LAYOUT,
                IssueSeverity.WARNING,
                "截图内容贴近页面边缘，可能被裁切",
                "检查文本框和视觉占位是否超出安全边距。",
            )
