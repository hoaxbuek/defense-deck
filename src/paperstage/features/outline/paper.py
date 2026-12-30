import re
from dataclasses import dataclass, replace
from pathlib import Path

from ...domain.models import EvidenceIndex, EvidenceItem, EvidenceKind, PaperMeta
from ...language import detect_paper_language, english_source_label, is_english
from ...rendering.tables import infer_header_depth

_HEADING_RE = re.compile(
    r"^\s*(第[一二三四五六七八九十百]+[章节]|[0-9]+(?:\.[0-9]+){0,3}[、.\s]|"
    r"摘要|Abstract|关键词|参考文献|References|Introduction|Background|"
    r"Related Work|Method|Methods|Approach|Experiment|Experiments|Results?|"
    r"Discussion|Conclusion|Limitations?|Future Work|Contribution|"
    r"致谢|Appendix|附录|绪论|结论)",
    re.I,
)
# XML 1.0 非法 C0 控制字符（排除 \t \n \r）及 DEL：若残留进文本，python-pptx 会落盘成 _x0003_ 等字面乱码。
_XML_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]+")
_FRONT_MATTER_RE = re.compile(
    r"(provided proper attribution|arxiv:|copyright|permission|license|"
    r"@|university|institute|google research|google brain|微软|大学|学院|研究所)",
    re.I,
)
_AFFIL_KEYWORDS_RE = re.compile(
    r"(University|College|Institute|Institution|School of|Faculty of|Academy|DeepMind|OpenAI|"
    r"NVIDIA|Microsoft|Google|Meta|Amazon|Apple|Research|Brain|Laboratory|Labs?\b|"
    r"大学|学院|研究院|研究所|实验室|微软|谷歌|华为|腾讯|阿里|百度)",
    re.I,
)
_STRONG_AFFIL_RE = re.compile(
    r"(大学|学院|研究院|研究所|University|Institute|College|Institution)", re.I
)
_AUTHOR_BLOCK_END_RE = re.compile(
    r"^\s*(abstract\b|摘\s*要|keywords?\b|key words\b|index terms\b|关\s*键\s*词|"
    r"1\.?\s+introduction\b|i\.?\s+introduction\b)",
    re.I,
)
_FOOTNOTE_NOTE_RE = re.compile(
    r"^\s*(equal contribution|work done|currently|present address|these authors contributed|"
    r"contributed equally|\*\s*equal|∗\s*equal)",
    re.I,
)
_ROLE_ONLY_RE = re.compile(
    r"^(Professor|Assistant Professor|Associate Professor|Ph\.?D\.?|PhD Candidate|Student|"
    r"Researcher|Engineer|博士后|博士生|硕士生|研究生|导师)\b",
    re.I,
)
_FIGURE_RE = re.compile(r"^\s*(图|Figure)\s*([0-9]+(?:[-—.][0-9]+)*)", re.I)
_TABLE_RE = re.compile(r"^\s*(表|Table)\s*([0-9]+(?:[-—.][0-9]+)*)", re.I)
_CITATION_RE = re.compile(r"\[\s*\d+(?:\s*[-,，]\s*\d+)*\s*\]")
_KEYWORDS_RE = re.compile(
    r"(?:^|\n)\s*(?:关键词|关键字)\s*[:：]\s*([^\n]{1,300})|"
    r"(?:^|\n)\s*(?:关键词|关键字)[ \t]+([^\n]{1,300})|"
    r"Key\s*words?\s*[:：]?\s*([^\n]{1,300})",
    re.I,
)
_CN_KEYWORDS_RE = re.compile(r"(?:^|\n)\s*(?:关键词|关键字)(?:[:：]\s*|\s+)([^\n]{1,300})")
_SOFTWARE_AUTHOR_RE = re.compile(
    r"^\s*(sowise|latex2e?|pdftex|pdf-latex|tex|microsoft word|word|creator|unknown)\s*$",
    re.I,
)
_CN_REF_PREFIXES = (
    "展示", "给出", "列出", "显示", "表明", "总结", "比较", "描述",
    "反映", "呈现", "说明", "列举", "统计", "所示", "（", "(",
)
_SKIP_SECTIONS = ("参考文献", "references", "致谢", "acknowledg")

_KIND_PRIORITY = {
    EvidenceKind.CONTRIBUTION: 0,
    EvidenceKind.RESULT: 1,
    EvidenceKind.METHOD: 2,
    EvidenceKind.LIMITATION: 3,
    EvidenceKind.PROBLEM: 4,
    EvidenceKind.FIGURE: 5,
    EvidenceKind.TABLE: 6,
    EvidenceKind.BACKGROUND: 7,
    EvidenceKind.OTHER: 8,
}


@dataclass
class _RawBlock:
    text: str
    page: int | None
    locator: str
    order: int
    section: str = ""
    is_heading: bool = False
    forced_kind: EvidenceKind | None = None
    figure_label: str | None = None
    asset_path: str | None = None
    table_rows: list[list[str]] | None = None
    table_header_rows: int | None = None


@dataclass
class _Candidate:
    text: str
    page: int | None
    locator: str
    section: str
    kind: EvidenceKind
    order: int
    figure_label: str | None = None
    asset_path: str | None = None
    summary: str = ""
    citation: str = ""
    table_rows: list[list[str]] | None = None
    table_header_rows: int | None = None


class LocalPaperExtractor:
    """从 PDF/DOCX 抽取可引用的论文证据，不依赖模型。"""

    def __init__(self, max_items: int = 300) -> None:
        if max_items < 1:
            raise ValueError("max_items 至少为 1")
        self.max_items = max_items

    def extract(
        self,
        source_path: Path,
        paper: PaperMeta | None = None,
        asset_dir: Path | None = None,
    ) -> EvidenceIndex:
        path = Path(source_path)
        if not path.is_file():
            raise FileNotFoundError(f"论文文件不存在：{path}")

        suffix = path.suffix.lower()
        if suffix == ".pdf":
            raw_blocks, parsed_meta, warnings = self._parse_pdf(path, asset_dir)
        elif suffix == ".docx":
            raw_blocks, parsed_meta, warnings = self._parse_docx(path, asset_dir)
        else:
            raise ValueError("只支持 PDF 和 DOCX 论文")

        blocks = self._annotate_sections(raw_blocks)
        body = " ".join(block.text for block in blocks if block.forced_kind is None)
        if body:
            parsed_meta = parsed_meta.model_copy(update={"language": detect_paper_language(body)})
        metadata = self._merge_metadata(parsed_meta, paper, path)
        english = is_english(metadata.language)
        candidates = self._candidates(blocks)

        if len(candidates) > self.max_items:
            by_kind: dict[EvidenceKind, list[_Candidate]] = {}
            for candidate in candidates:
                by_kind.setdefault(candidate.kind, []).append(candidate)
            for group in by_kind.values():
                group.sort(key=lambda item: (-min(len(item.text), 500), item.order))
            kinds_order = sorted(by_kind, key=lambda kind: _KIND_PRIORITY[kind])
            picked: list[_Candidate] = []
            round_index = 0
            while len(picked) < self.max_items:
                added = False
                for kind in kinds_order:
                    group = by_kind[kind]
                    if round_index < len(group):
                        picked.append(group[round_index])
                        added = True
                        if len(picked) >= self.max_items:
                            break
                if not added:
                    break
                round_index += 1
            picked.sort(key=lambda item: item.order)
            candidates = picked
            warnings.append(f"证据超过 {self.max_items} 条，已按类型均衡与重要性筛选")

        items = [
            EvidenceItem(
                evidence_id=f"EV-{index:03d}",
                kind=candidate.kind,
                section={"前置部分": "Front matter", "表格": "Tables"}.get(candidate.section, candidate.section) if english else candidate.section,
                page=candidate.page,
                locator=(english_source_label(candidate.locator) or "") if english else candidate.locator,
                quote=candidate.text,
                summary=candidate.summary,
                citation=candidate.citation,
                figure_label=candidate.figure_label,
                asset_path=candidate.asset_path,
                table_rows=candidate.table_rows,
                table_header_rows=candidate.table_header_rows,
            )
            for index, candidate in enumerate(candidates, start=1)
        ]
        if not items:
            warnings.append("没有抽取到可用证据，请检查论文字体或文本层")
        return EvidenceIndex(paper=metadata, items=items, warnings=warnings)

    def _parse_pdf(
        self,
        path: Path,
        asset_dir: Path | None = None,
    ) -> tuple[list[_RawBlock], PaperMeta, list[str]]:
        try:
            import pymupdf
        except ImportError as exc:
            raise RuntimeError("解析 PDF 需要安装 pymupdf") from exc

        warnings: list[str] = []
        raw_blocks: list[_RawBlock] = []
        first_page_blocks: list[str] = []
        title_hint = ""
        try:
            document = pymupdf.open(str(path))
        except Exception as exc:
            raise ValueError(f"无法打开 PDF：{exc}") from exc
        if getattr(document, "needs_pass", False):
            document.close()
            raise ValueError("PDF 已加密，请先移除打开密码后再上传")
        try:
            for page_number, page in enumerate(document, start=1):
                if page_number > 300:
                    warnings.append("PDF 页数超过 300，只解析前 300 页")
                    break
                if page_number == 1:
                    title_hint = self._pdf_title_hint(page)
                blocks = page.get_text("blocks", sort=True)
                for block in sorted(blocks, key=lambda item: (round(item[1], 1), item[0])):
                    text = self._normalize(str(block[4]))
                    if not text or self._is_noise(text):
                        continue
                    if page_number == 1:
                        first_page_blocks.append(text)
                    raw_blocks.append(
                        _RawBlock(
                            text=text,
                            page=page_number,
                            locator=f"p.{page_number}",
                            order=len(raw_blocks),
                        )
                    )
            if asset_dir is not None:
                self._extract_pdf_assets(
                    document,
                    raw_blocks,
                    Path(asset_dir),
                    warnings,
                )
            else:
                warnings.append("未启用图表资产导出")
            metadata = document.metadata or {}
            page_count = document.page_count
        finally:
            document.close()

        if not raw_blocks:
            warnings.append("PDF 没有可提取的文本层，可能是扫描件")
        first_text = "\n".join(first_page_blocks)
        paper = self._metadata_from_text(
            first_text,
            title=str(metadata.get("title") or "").strip(),
            author=str(metadata.get("author") or "").strip(),
            title_hint=title_hint,
            source_name=path.name,
            page_count=page_count,
            warnings=warnings,
        )
        return raw_blocks, paper, warnings

    def _extract_pdf_assets(
        self,
        document,
        raw_blocks: list[_RawBlock],
        asset_dir: Path,
        warnings: list[str],
    ) -> None:
        try:
            import pymupdf
        except ImportError:
            return
        asset_dir.mkdir(parents=True, exist_ok=True)
        mapping: dict[tuple[int, str], str] = {}
        caption_pages = sorted(
            {
                block.page
                for block in raw_blocks
                if block.page is not None and self._visual_label(block.text)[0]
            }
        )

        for page_number in caption_pages:
            page = document[page_number - 1]
            page_rect = page.mediabox
            captions: list[tuple[str, EvidenceKind, tuple[float, float, float, float], bool]] = []
            for block in page.get_text("blocks"):
                text = self._normalize(str(block[4]))
                label, kind = self._visual_label(text)
                if label and kind:
                    native = text.lstrip().startswith(label.split()[0])
                    captions.append((label, kind, tuple(block[:4]), native))
            if not captions:
                continue
            # 中英双图注（Table 1 与 表 1）共享编号时优先中文标签块，同一编号每页只导一次。
            captions.sort(key=lambda item: (0 if item[3] else 1, item[2][1]))
            done_labels: set[str] = set()

            image_rects = [
                tuple(info["bbox"])
                for info in page.get_image_info(xrefs=True)
                if info.get("bbox")
                and info["bbox"][2] - info["bbox"][0] >= 60
                and info["bbox"][3] - info["bbox"][1] >= 40
            ]
            table_rects: list[tuple[float, float, float, float]] = []
            if any(kind == EvidenceKind.TABLE for _, kind, _, _ in captions):
                try:
                    table_rects = [
                        tuple(table.bbox)
                        for table in page.find_tables().tables
                    ]
                except Exception:
                    table_rects = []

            used_names: dict[str, int] = {}
            for label, kind, caption_bbox, _native in captions:
                if label in done_labels:
                    continue
                if kind == EvidenceKind.FIGURE:
                    rect = self._figure_rect(caption_bbox, image_rects)
                    if rect is None:
                        rect = self._vector_figure_clip(page, caption_bbox)
                    if rect is None:
                        rect = self._drawing_rect(page, caption_bbox)
                    if rect is None:
                        warnings.append(f"第 {page_number} 页的「{label}」未能定位图形区域")
                        continue
                else:
                    rect = self._table_rect(page, caption_bbox, table_rects)
                if rect is None:
                    continue
                x0 = max(0.0, rect[0] - 3)
                y0 = max(0.0, rect[1] - 3)
                x1 = min(page_rect.width, rect[2] + 3)
                y1 = min(page_rect.height, rect[3] + 3)
                if x1 - x0 < 60 or y1 - y0 < 40:
                    continue
                stem = self._safe_asset_label(label)
                seen_count = used_names.get(stem, 0) + 1
                used_names[stem] = seen_count
                suffix = "" if seen_count == 1 else f"-{seen_count}"
                path = asset_dir / f"page-{page_number:02d}-{stem}{suffix}.png"
                try:
                    # Text and image bboxes use the unrotated space; pixmaps use the rotated one.
                    clip = pymupdf.Rect(x0, y0, x1, y1) * page.rotation_matrix
                    dpi = 200
                    widest = max(clip.width, clip.height) * dpi / 72
                    if widest > 4000:
                        dpi = max(72, int(dpi * 4000 / widest))
                    pixmap = page.get_pixmap(clip=clip, dpi=dpi, alpha=False)
                    pixmap.save(str(path))
                    mapping[(page_number, label)] = str(path)
                    done_labels.add(label)
                except Exception as exc:
                    warnings.append(f"图表资产导出失败：{exc}")

        for block in raw_blocks:
            label, _ = self._visual_label(block.text)
            if label:
                block.asset_path = mapping.get((block.page, label))

    @staticmethod
    def _drawing_rect(
        page,
        caption_bbox: tuple[float, float, float, float],
    ) -> tuple[float, float, float, float] | None:
        """Fallback for vector figures: union of drawings just above the caption."""
        try:
            drawings = page.get_drawings()
        except Exception:
            return None
        caption_x0, caption_y0, caption_x1, _ = caption_bbox
        candidates = [
            tuple(item["rect"])
            for item in drawings
            if item.get("rect")
            and item["rect"].y1 <= caption_y0 + 6
            and item["rect"].width >= 40
            and item["rect"].height >= 20
        ]
        if not candidates:
            return None
        near = [
            rect for rect in candidates
            if rect[2] >= caption_x0 - 40 and rect[0] <= caption_x1 + 40
        ]
        pool = near or candidates
        return (
            min(rect[0] for rect in pool),
            min(rect[1] for rect in pool),
            max(rect[2] for rect in pool),
            max(rect[3] for rect in pool),
        )

    @staticmethod
    def _vector_figure_clip(
        page,
        caption_bbox: tuple[float, float, float, float],
    ) -> tuple[float, float, float, float] | None:
        """矢量/多图元图形兜底：聚类图注上方的绘制矩形簇，并入短标签文本行，裁到英文图注上方。"""
        cw = page.rect.width
        cap_x0, cap_y0, cap_x1, _ = caption_bbox
        bottom = cap_y0 - 2.0
        blocks = sorted(page.get_text("blocks"), key=lambda b: b[1])
        for b in blocks:
            t = " ".join(str(b[4]).split())
            if b[3] <= cap_y0 + 3 and b[3] >= cap_y0 - 40 and t.lower().startswith(("fig.", "fig ", "figure")):
                bottom = min(bottom, b[1] - 3.0)

        def is_body(b) -> bool:
            t = " ".join(str(b[4]).split())
            w = b[2] - b[0]
            h = b[3] - b[1]
            return (w >= 180 and len(t) >= 30) or (len(t) >= 45 and h >= 22)

        cand: list[tuple[float, float, float, float]] = []
        try:
            drawings = page.get_drawings()
        except Exception:
            return None
        for d in drawings:
            r = d.get("rect")
            if not r:
                continue
            x0, y0, x1, y1 = r[0], r[1], r[2], r[3]
            if x1 - x0 < 1.5 or y1 - y0 < 1.0 or x1 < 20 or x0 > cw - 20 or y0 < 40:
                continue
            if y1 <= bottom and bottom - y1 <= 460 and x1 >= cap_x0 - 150 and x0 <= cap_x1 + 150:
                cand.append((x0, y0, x1, y1))
        if not cand:
            return None

        nearest_bottom = max(r[3] for r in cand)
        init_seed = [r for r in cand if r[3] >= nearest_bottom - 20]
        init_w = max(r[2] for r in init_seed) - min(r[0] for r in init_seed)
        col_min_x, col_max_x = 20.0, cw - 20.0
        if init_w < cw * 0.45:
            if (cap_x0 + cap_x1) / 2 >= cw * 0.5:
                col_min_x = cw * 0.44
            else:
                col_max_x = cw * 0.56
        cand = [
            r for r in cand
            if not (col_min_x > 20 and r[0] < col_min_x - 5)
            and not (col_max_x < cw - 20 and r[2] > col_max_x + 5)
        ]
        if not cand:
            return None

        selected = [r for r in cand if r[3] >= max(x[3] for x in cand) - 20]
        ux0 = min(r[0] for r in selected); uy0 = min(r[1] for r in selected)
        ux1 = max(r[2] for r in selected); uy1 = max(r[3] for r in selected)
        in_col = lambda b: not (col_min_x > 20 and b[0] < col_min_x - 2) and not (col_max_x < cw - 20 and b[2] > col_max_x + 2)
        body_above = [b for b in blocks if b[3] <= cap_y0 - 5 and is_body(b) and in_col(b)]
        body_floor = max([b[3] for b in body_above if b[3] <= uy0 + 10], default=40.0)

        changed = True
        while changed:
            changed = False
            for r in cand:
                if any(abs(r[0] - s[0]) < 0.5 and abs(r[1] - s[1]) < 0.5 for s in selected):
                    continue
                v_gap = uy0 - r[3] if r[3] <= uy0 else (r[1] - uy1 if r[1] >= uy1 else 0)
                h_gap = max(0.0, max(ux0 - r[2], r[0] - ux1))
                if v_gap <= 40 and h_gap <= 110 and r[3] >= body_floor + 2:
                    selected.append(r)
                    ux0, uy0 = min(ux0, r[0]), min(uy0, r[1])
                    ux1, uy1 = max(ux1, r[2]), max(uy1, r[3])
                    changed = True

        labels = []
        for b in blocks:
            if b[1] < uy0 - 8 or b[3] > bottom - 1 or is_body(b) or not in_col(b):
                continue
            t = " ".join(str(b[4]).split())
            if not t or t.lower().startswith(("fig.", "fig ", "figure")) or len(t) > 40:
                continue
            cx = (b[0] + b[2]) / 2
            if ux0 - 85 <= cx <= ux1 + 85:
                labels.append((b[0], b[1], b[2], b[3]))

        x0 = min([ux0] + [r[0] for r in labels])
        y0 = min([uy0] + [r[1] for r in labels])
        x1 = max([ux1] + [r[2] for r in labels])
        top_limit = max([b[3] for b in body_above if b[3] <= y0 + 4], default=40.0)
        y0 = max(y0, top_limit + 3.5)
        x0 = max(x0, col_min_x - 6)
        x1 = min(x1, col_max_x + 6)
        if x1 - x0 < 60 or bottom - y0 < 40:
            return None
        return (max(20.0, x0 - 8.0), max(36.0, y0 - 4.0), min(cw - 20.0, x1 + 8.0), bottom)

    @staticmethod
    def _figure_rect(
        caption_bbox: tuple[float, float, float, float],
        image_rects: list[tuple[float, float, float, float]],
    ) -> tuple[float, float, float, float] | None:
        above = [
            rect
            for rect in image_rects
            if rect[3] <= caption_bbox[1] + 8
            and caption_bbox[1] - rect[3] <= 260
        ]
        below = [
            rect
            for rect in image_rects
            if rect[1] >= caption_bbox[3] - 8
            and rect[1] - caption_bbox[3] <= 260
        ]
        candidates = above or below
        if not candidates:
            return None
        nearest = min(
            candidates,
            key=lambda rect: min(
                abs(caption_bbox[1] - rect[3]),
                abs(rect[1] - caption_bbox[3]),
            ),
        )
        if candidates is above:
            selected = [
                rect
                for rect in candidates
                if caption_bbox[1] - rect[3] <= caption_bbox[1] - nearest[3] + 50
            ]
        else:
            selected = [
                rect
                for rect in candidates
                if rect[1] - caption_bbox[3] <= nearest[1] - caption_bbox[3] + 50
            ]
        return (
            min(rect[0] for rect in selected),
            min(rect[1] for rect in selected),
            max(rect[2] for rect in selected),
            max(rect[3] for rect in selected),
        )

    def _table_rect(
        self,
        page,
        caption_bbox: tuple[float, float, float, float],
        table_rects: list[tuple[float, float, float, float]],
    ) -> tuple[float, float, float, float] | None:
        candidates: list[tuple[float, tuple[float, float, float, float]]] = []
        for rect in table_rects:
            if rect[1] >= caption_bbox[3] - 5:
                gap = rect[1] - caption_bbox[3]
            elif rect[3] <= caption_bbox[1] + 5:
                gap = caption_bbox[1] - rect[3]
            else:
                continue
            if gap <= 100:
                candidates.append((gap, rect))
        if candidates:
            return min(candidates, key=lambda item: item[0])[1]
        return self._fallback_table_rect(page, caption_bbox)

    def _fallback_table_rect(
        self,
        page,
        caption_bbox: tuple[float, float, float, float],
    ) -> tuple[float, float, float, float] | None:
        blocks = sorted(
            (
                tuple(block[:4])
                for block in page.get_text("blocks")
                if str(block[4]).strip()
                and block[1] >= caption_bbox[3] - 3
            ),
            key=lambda rect: rect[1],
        )
        selected: list[tuple[float, float, float, float]] = []
        cursor = caption_bbox[3]
        for rect in blocks:
            if rect[1] - cursor > 25:
                break
            text = self._normalize(
                page.get_textbox(
                    (rect[0], rect[1], rect[2], rect[3])
                )
            )
            if selected and self._is_heading(text.splitlines()[0]):
                break
            selected.append(rect)
            cursor = max(cursor, rect[3])
            if len(selected) >= 30:
                break
        if not selected:
            return None
        return (
            min(rect[0] for rect in selected),
            min(rect[1] for rect in selected),
            max(rect[2] for rect in selected),
            max(rect[3] for rect in selected),
        )

    @staticmethod
    def _safe_asset_label(label: str) -> str:
        cleaned = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "_", label).strip("_")
        return cleaned or "asset"

    def _parse_docx(
        self, path: Path, asset_dir: Path | None = None,
    ) -> tuple[list[_RawBlock], PaperMeta, list[str]]:
        try:
            import docx
            from docx.oxml.ns import qn
        except ImportError as exc:
            raise RuntimeError("解析 DOCX 需要安装 python-docx") from exc

        warnings = ["DOCX 不提供可靠页码，已使用段落/表格位置"]
        document = docx.Document(str(path))
        raw_blocks: list[_RawBlock] = []
        first_paragraphs: list[str] = []

        for index, paragraph in enumerate(document.paragraphs):
            text = self._normalize(paragraph.text or "")
            if not text:
                continue
            if len(first_paragraphs) < 30:
                first_paragraphs.append(text)
            style = (getattr(paragraph.style, "name", "") or "").lower()
            is_heading = "heading" in style or "标题" in style or self._is_heading(text)
            raw_blocks.append(
                _RawBlock(
                    text=text,
                    page=None,
                    locator=f"段落 {index + 1}",
                    order=len(raw_blocks),
                    is_heading=is_heading,
                )
            )

        for table_number, table in enumerate(document.tables, start=1):
            rows = []
            for row in table.rows:
                cells = [
                    re.sub(r"\s+", " ", self._strip_control_chars(cell.text)).strip()
                    for cell in row.cells
                ]
                rows.append(cells)
            text = "\n".join(" | ".join(cells) for cells in rows if any(cells)).strip()
            if len(text) < 10:
                continue
            header_depth = 0
            for row in table.rows:
                properties = row._tr.trPr
                marker = properties.find(qn("w:tblHeader")) if properties is not None else None
                if marker is None or marker.get(qn("w:val")) in {"0", "false", "off"}:
                    break
                header_depth += 1
            if not header_depth and len(rows) > 1:
                first_cells = table.rows[0]._tr.tc_lst
                if any(cell.vMerge == "continue" for cell in table.rows[1]._tr.tc_lst):
                    header_depth = 2
                elif any(cell.grid_span > 1 for cell in first_cells):
                    width = max(map(len, rows))
                    header_depth = infer_header_depth([row + [""] * (width - len(row)) for row in rows])
            raw_blocks.append(
                _RawBlock(
                    text=text,
                    page=None,
                    locator=f"表 {table_number}",
                    order=len(raw_blocks),
                    section="表格",
                    forced_kind=EvidenceKind.TABLE,
                    figure_label=f"表 {table_number}",
                    table_rows=rows,
                    table_header_rows=header_depth or None,
                )
            )

        if asset_dir is not None:
            self._extract_docx_assets(document, raw_blocks, Path(asset_dir), warnings)

        core = document.core_properties
        first_text = "\n".join(first_paragraphs)
        paper = self._metadata_from_text(
            first_text,
            title=str(core.title or "").strip(),
            author=str(core.author or "").strip(),
            source_name=path.name,
            page_count=None,
            warnings=warnings,
        )
        if not raw_blocks:
            warnings.append("DOCX 没有可提取的正文段落")
        return raw_blocks, paper, warnings

    def _extract_docx_assets(
        self,
        document,
        blocks: list[_RawBlock],
        asset_dir: Path,
        warnings: list[str],
    ) -> None:
        """Export inline DOCX images and bind each figure caption to its nearest image."""
        from docx.oxml.ns import qn

        suffixes = {
            "image/png": ".png",
            "image/jpeg": ".jpg",
            "image/gif": ".gif",
            "image/bmp": ".bmp",
            "image/tiff": ".tif",
        }
        images: list[tuple[int, str]] = []
        for index, paragraph in enumerate(document.paragraphs):
            for blip in paragraph._p.iter(qn("a:blip")):
                rid = blip.get(qn("r:embed"))
                if rid:
                    images.append((index, rid))
        if not images:
            return
        captions = [
            (index, block)
            for block in blocks
            if block.page is None and self._visual_label(block.text)[1] == EvidenceKind.FIGURE
            for index in [self._docx_paragraph_index(block.locator)]
            if index is not None
        ]
        captions.sort(key=lambda item: item[0])
        if not captions:
            return
        parts = document.part.related_parts
        asset_dir.mkdir(parents=True, exist_ok=True)
        used: set[int] = set()
        assigned = 0
        for order, (caption_index, block) in enumerate(captions):
            candidates = [
                (abs(image_index - caption_index), image_index >= caption_index, position)
                for position, (image_index, _) in enumerate(images)
                if position not in used
            ]
            if not candidates:
                break
            distance, _, position = min(candidates)
            if distance > 12:
                continue
            _, rid = images[position]
            part = parts.get(rid)
            suffix = suffixes.get(getattr(part, "content_type", ""))
            if part is None or suffix is None:
                warnings.append(
                    f"第 {caption_index + 1} 段的图片格式暂不支持导出"
                    f"（{getattr(part, 'content_type', '未知')}）"
                )
                continue
            used.add(position)
            label = block.figure_label or self._visual_label(block.text)[0] or f"图 {order + 1}"
            path = asset_dir / f"docx-{self._safe_asset_label(label)}{order + 1:02d}{suffix}"
            try:
                path.write_bytes(part.blob)
            except OSError as exc:
                warnings.append(f"DOCX 图片导出失败：{exc}")
                continue
            block.asset_path = str(path)
            assigned += 1
        missing = len(captions) - assigned
        if missing > 0:
            warnings.append(f"DOCX 有 {missing} 个图注没有匹配到可直接使用的图片")

    @staticmethod
    def _docx_paragraph_index(locator: str) -> int | None:
        match = re.fullmatch(r"段落 (\d+)", locator or "")
        return int(match.group(1)) - 1 if match else None

    @classmethod
    def _clean_institution_label(cls, raw: str) -> str:
        label = cls._strip_affil_marker(raw)
        if (label.startswith("（") and label.endswith("）")) or (label.startswith("(") and label.endswith(")")):
            label = label[1:-1].strip()
        m = re.match(r"^(.+?(?:学院|大学|研究所|研究院|实验室|系))\s+\S{2,10}\s+\d{5,6}$", label)
        if m:
            return m.group(1)
        return re.sub(r"\s+\d{5,6}$", "", label).strip(" ,;；，")

    @staticmethod
    def _strip_affil_marker(line: str) -> str:
        text = re.sub(r"^[\s\*∗†‡§¶]+", "", line.strip())
        return re.sub(r"^\d{1,2}\s+(?=[A-Za-z\u4e00-\u9fff])", "", text).strip(" ,;；")

    @classmethod
    def _looks_like_affiliation(cls, line: str) -> bool:
        text = cls._strip_affil_marker(line)
        if not text or "@" in text or len(text) > 120:
            return False
        if _FOOTNOTE_NOTE_RE.search(text) or _ROLE_ONLY_RE.match(text):
            return False
        if re.search(r"\b(abstract|introduction)\b", text, re.I):
            return False
        return bool(_AFFIL_KEYWORDS_RE.search(text))

    @staticmethod
    def _clean_person_name(raw: str) -> str:
        text = raw.strip()
        text = re.sub(r"^[\*∗†‡§¶]+\s*", "", text)
        text = re.sub(r"^\d{1,2}\s+(?=[A-Za-z\u4e00-\u9fff])", "", text)
        text = re.sub(r"\s+\d{1,2}$", "", text)
        return re.sub(r"[\s\*∗†‡§¶,，;；]+$", "", text).strip()

    @classmethod
    def _looks_like_person_name(cls, s: str) -> bool:
        if not (2 <= len(s) <= 50) or "@" in s or "|" in s:
            return False
        if re.search(r"\d", s) or re.search(r"[。！？!?]", s):
            return False
        if _AFFIL_KEYWORDS_RE.search(s) or _ROLE_ONLY_RE.match(s) or _FOOTNOTE_NOTE_RE.search(s):
            return False
        if re.fullmatch(r"[\u4e00-\u9fff]{2,4}", s):
            return True
        words = s.split()
        if not (2 <= len(words) <= 5):
            return False
        if not re.search(r"[A-Za-z\u00C0-\u024F]", s):
            return False
        return all(w and (w[0].isalpha() or w[0] in ".'-") for w in words)

    @classmethod
    def _author_block_people(cls, lines: list[str], title: str) -> tuple[list[str], list[str], bool]:
        start = -1
        for idx, line in enumerate(lines[:45]):
            if title and (line == title or title[:22] in line or (len(line) >= 22 and line[:22] in title)):
                start = idx
                break
        end = min(len(lines), 60)
        search_from = start + 1 if start >= 0 else 0
        for idx in range(search_from, min(len(lines), 60)):
            if _AUTHOR_BLOCK_END_RE.search(lines[idx].strip()):
                end = idx
                break

        if start >= 0:
            block = lines[start + 1 : end]
        else:
            block = [
                line for line in lines[search_from:end][:25]
                if "@" not in line
                and not re.search(r"(provided proper attribution|copyright|permission|arxiv:|license)", line, re.I)
            ]
        found = bool(block)

        title_is_zh = bool(re.search(r"[\u4e00-\u9fff]", title or ""))
        institutions = []
        authors = []
        for raw in block:
            if title_is_zh and not re.search(r"[\u4e00-\u9fff]", raw):
                # 中文期刊双语首页：跳过英文译名行，避免同一批作者和机构中英混成两份。
                continue
            label = cls._strip_affil_marker(raw)
            if cls._looks_like_affiliation(raw):
                inst_label = cls._clean_institution_label(raw)
                if inst_label and inst_label not in institutions:
                    institutions.append(inst_label)
                continue
            if not label or "@" in label or _FOOTNOTE_NOTE_RE.search(label):
                continue
            if re.search(r"(provided proper attribution|copyright|permission|arxiv:|license|abstract|摘要)", label, re.I):
                continue
            cleaned = cls._clean_person_name(label)
            tokens = [tok for tok in re.split(r"[\s,，、;；]+", cleaned) if tok]
            if len(tokens) >= 2 and all(re.fullmatch(r"[\u4e00-\u9fff]{2,4}", tok) for tok in tokens):
                parts = tokens
            else:
                parts = re.split(r"[,，]", cleaned)
            for part in parts:
                part = cls._clean_person_name(part)
                if cls._looks_like_person_name(part) and part not in authors:
                    authors.append(part)
        return authors, institutions, found

    def _metadata_from_text(
        self,
        text: str,
        title: str,
        author: str,
        source_name: str,
        page_count: int | None,
        warnings: list[str],
        title_hint: str = "",
    ) -> PaperMeta:
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        if title_hint and (not title or self._bad_title(title)):
            title = title_hint
        if not title or self._bad_title(title):
            title = self._guess_title(lines)
            if title:
                warnings.append("标题来自首页文本推断，可能不准确")
        if not title:
            title = Path(source_name).stem or "未命名论文"
            warnings.append("没有识别到论文标题，使用文件名代替")

        block_authors, block_institutions, block_found = self._author_block_people(lines, title)
        clean_author = "" if _SOFTWARE_AUTHOR_RE.match(author or "") else (author or "")
        authors = [
            part.strip()
            for part in re.split(r"[;；,，]", clean_author)
            if part.strip()
        ] or block_authors
        if not authors:
            warnings.append("没有识别到作者信息")

        if block_institutions:
            institution = "; ".join(block_institutions)
        elif block_found:
            # 找到作者块但没有可靠机构时留空，不拿别处碰巧匹配到的次要机构顶替。
            institution = ""
        else:
            fallback_inst = list(dict.fromkeys(
                self._clean_institution_label(line) for line in lines[:30]
                if self._looks_like_affiliation(line) and _STRONG_AFFIL_RE.search(line) and line != title
            ))
            institution = "; ".join(filter(None, fallback_inst))
        degree = next(
            (
                line
                for line in lines[:40]
                if re.search(r"(学士|硕士|博士|Bachelor|Master|Doctor)", line)
            ),
            "",
        )
        language = detect_paper_language(text)
        return PaperMeta(
            title=title,
            authors=authors,
            institution=institution,
            degree=degree,
            language=language,
            source_name=source_name,
            page_count=page_count,
            keywords=self._keywords(text),
        )

    def _merge_metadata(
        self,
        parsed: PaperMeta,
        provided: PaperMeta | None,
        path: Path,
    ) -> PaperMeta:
        if provided is None:
            return parsed

        merged = parsed.model_dump()
        for key, value in provided.model_dump(exclude_unset=True).items():
            merged[key] = value
        if not merged.get("source_name"):
            merged["source_name"] = path.name
        return PaperMeta(**merged)

    def _annotate_sections(self, blocks: list[_RawBlock]) -> list[_RawBlock]:
        section = "前置部分"
        skip = False
        result: list[_RawBlock] = []
        for block in blocks:
            if block.forced_kind and block.table_rows:
                result.append(block)
                continue
            lines = [line.strip() for line in block.text.splitlines() if line.strip()]
            if not lines:
                continue
            first = lines[0]
            if block.is_heading or self._is_heading(first):
                section = first
                skip = self._skip_section(section)
                rest = " ".join(lines[1:]).strip()
                if rest and not skip and len(rest) >= 16:
                    result.append(replace(block, text=rest, section=section))
                continue
            if skip:
                continue
            text = " ".join(lines).strip()
            if len(text) < 16 and not self._visual_label(text)[0]:
                continue
            if section == "前置部分" and _FRONT_MATTER_RE.search(text):
                continue
            result.append(replace(block, text=text, section=section))
        return result

    def _candidates(self, blocks: list[_RawBlock]) -> list[_Candidate]:
        seen: set[str] = set()
        candidates: list[_Candidate] = []
        for block in blocks:
            key = re.sub(r"\W+", "", block.text.lower())[:200]
            if not key or key in seen:
                continue
            seen.add(key)

            visual_label, visual_kind = self._visual_label(block.text)
            kind = block.forced_kind or visual_kind or self._classify(
                block.section, block.text
            )
            text = self._clip(block.text)
            candidates.append(
                _Candidate(
                    text=text,
                    page=block.page,
                    locator=block.locator,
                    section=block.section,
                    kind=kind,
                    order=block.order,
                    figure_label=block.figure_label or visual_label,
                    asset_path=block.asset_path,
                    summary=self._summary(text, caption=visual_label is not None),
                    citation=self._citations(block.text),
                    table_rows=block.table_rows,
                    table_header_rows=block.table_header_rows,
                )
            )
        return candidates

    @staticmethod
    def _strip_control_chars(text: str) -> str:
        return _XML_CONTROL_RE.sub(" ", text)

    @staticmethod
    def _normalize(text: str) -> str:
        text = _XML_CONTROL_RE.sub(" ", text)
        text = text.replace("\u3000", " ").replace("\xa0", " ")
        text = re.sub(r"[ \t]+", " ", text)
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        return "\n".join(lines)

    @staticmethod
    def _is_noise(text: str) -> bool:
        if len(text) < 6:
            return True
        return bool(re.fullmatch(r"[\d\s\-—.第页]+", text))

    @staticmethod
    def _is_heading(text: str) -> bool:
        line = text.strip()
        if not 2 <= len(line) <= 60:
            return False
        if "|" in line or "\t" in line:
            return False
        if line.endswith(("。", "！", "？", ".", "；", ";")):
            return False
        if _HEADING_RE.match(line):
            return True
        return any(
            keyword in line
            for keyword in (
                "研究背景",
                "相关工作",
                "方法",
                "实验",
                "结果",
                "结论",
                "创新",
                "局限",
                "贡献",
            )
        ) and len(line) <= 30

    @staticmethod
    def _skip_section(section: str) -> bool:
        lowered = section.lower()
        return any(keyword in lowered for keyword in _SKIP_SECTIONS)

    @staticmethod
    def _visual_label(text: str) -> tuple[str | None, EvidenceKind | None]:
        figure = _FIGURE_RE.match(text)
        if figure:
            rest = text[figure.end() :].lstrip()
            if rest.startswith(_CN_REF_PREFIXES):
                return None, None
            if (
                rest
                and rest[0] not in ":：.-—–"
                and rest[0].isascii()
                and rest[0].isalpha()
                and not rest[0].isupper()
            ):
                return None, None
            return f"图 {figure.group(2)}", EvidenceKind.FIGURE
        table = _TABLE_RE.match(text)
        if table:
            rest = text[table.end() :].lstrip()
            if rest.startswith(_CN_REF_PREFIXES):
                return None, None
            if (
                rest
                and rest[0] not in ":：.-—–"
                and rest[0].isascii()
                and rest[0].isalpha()
                and not rest[0].isupper()
            ):
                return None, None
            return f"表 {table.group(2)}", EvidenceKind.TABLE
        return None, None

    def _classify(self, section: str, text: str) -> EvidenceKind:
        text_l = text.lower()
        section_l = section.lower()
        rules = (
            (EvidenceKind.LIMITATION, ("局限", "不足", "未来工作", "limitation", "future work")),
            (EvidenceKind.CONTRIBUTION, ("贡献", "创新", "contribution", "novelty")),
            (EvidenceKind.RESULT, ("实验", "结果", "评估", "性能", "experiment", "result", "evaluation")),
            (EvidenceKind.METHOD, ("方法", "模型", "框架", "算法", "设计", "method", "approach", "framework", "algorithm")),
            (EvidenceKind.PROBLEM, ("问题", "挑战", "不足", "难以", "problem", "challenge", "struggle")),
            (EvidenceKind.BACKGROUND, ("背景", "绪论", "研究现状", "introduction", "background")),
        )
        for kind, keywords in rules:
            if any(keyword in text_l for keyword in keywords):
                return kind
        for kind, keywords in rules:
            if any(keyword in section_l for keyword in keywords):
                return kind
        return EvidenceKind.OTHER

    @staticmethod
    def _citations(text: str) -> str:
        matches = _CITATION_RE.findall(text)
        return ", ".join(dict.fromkeys(match.replace(" ", "") for match in matches))

    @staticmethod
    def _summary(text: str, caption: bool = False) -> str:
        text = re.sub(r"\s+", " ", _XML_CONTROL_RE.sub(" ", text)).strip()
        if caption:
            summary = text
        else:
            sentences = re.split(r"(?<=[。！？])|(?<=[.!?])(?=\s)", text)
            summary = " ".join(sentence for sentence in sentences[:2] if sentence).strip()
        limit = 360 if caption else 180
        if len(summary) <= limit:
            return summary
        clipped = summary[:limit]
        boundary = clipped.rfind(" ")
        if boundary >= int(limit * 0.6):
            clipped = clipped[:boundary]
        return clipped.rstrip(" ,;:") + "…"

    @staticmethod
    def _clip(text: str, limit: int = 1200) -> str:
        clean = re.sub(r"\s+", " ", _XML_CONTROL_RE.sub(" ", text)).strip()
        return clean[:limit] + ("…" if len(clean) > limit else "")

    @staticmethod
    def _keywords(text: str) -> list[str]:
        match = _CN_KEYWORDS_RE.search(text) or _KEYWORDS_RE.search(text)
        if not match:
            return []
        raw_words = next((g for g in match.groups() if g), "")
        words = [
            word.strip()
            for word in re.split(r"[；;,，\s]+", raw_words)
            if 1 < len(word.strip()) <= 30
        ]
        return list(dict.fromkeys(words))[:10]

    @staticmethod
    def _pdf_title_hint(page) -> str:
        try:
            data = page.get_text("dict", sort=True)
        except Exception:
            return ""
        candidates: list[tuple[float, float, str]] = []
        for block in data.get("blocks", []):
            if block.get("type") != 0:
                continue
            for line in block.get("lines", []):
                spans = line.get("spans", [])
                text = "".join(span.get("text", "") for span in spans).strip()
                if not 4 <= len(text) <= 120:
                    continue
                if _FRONT_MATTER_RE.search(text):
                    continue
                size = max(
                    (float(span.get("size", 0)) for span in spans),
                    default=0,
                )
                if size < 12:
                    continue
                bbox = line.get("bbox", (0, 0, 0, 0))
                candidates.append((size, float(bbox[1]), text))
        if not candidates:
            return ""
        largest = max(size for size, _, _ in candidates)
        title_lines = [item for item in candidates if item[0] >= largest - 0.5]
        title_lines.sort(key=lambda item: item[1])
        title = " ".join(item[2] for item in title_lines[:3]).strip()
        return title[:119] + "…" if len(title) > 120 else title

    @staticmethod
    def _bad_title(title: str) -> bool:
        return bool(
            re.search(
                r"(provided proper attribution|arxiv:|copyright|permission|license|"
                r"microsoft word|untitled)",
                title,
                re.I,
            )
        )

    @staticmethod
    def _guess_title(lines: list[str]) -> str:
        for line in lines[:30]:
            if not 4 <= len(line) <= 80:
                continue
            if re.search(
                r"(大学|学院|研究所|学位论文|毕业论文|摘要|关键词|作者|学号|专业|导师|University|Institute)",
                line,
                re.I,
            ):
                continue
            if _FRONT_MATTER_RE.search(line):
                continue
            if LocalPaperExtractor._is_heading(line):
                continue
            if re.search(r"[A-Za-z\u4e00-\u9fff]", line):
                return line
        return ""
