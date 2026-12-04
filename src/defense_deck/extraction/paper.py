import re
from dataclasses import dataclass, replace
from pathlib import Path

from ..domain.models import EvidenceIndex, EvidenceItem, EvidenceKind, PaperMeta

_HEADING_RE = re.compile(
    r"^\s*(第[一二三四五六七八九十百]+[章节]|[0-9]+(?:\.[0-9]+){0,3}[、.\s]|"
    r"摘要|Abstract|关键词|参考文献|References|Introduction|Background|"
    r"Related Work|Method|Methods|Approach|Experiment|Experiments|Results?|"
    r"Discussion|Conclusion|Limitations?|Future Work|Contribution|"
    r"致谢|Appendix|附录|绪论|结论)",
    re.I,
)
_FRONT_MATTER_RE = re.compile(
    r"(provided proper attribution|arxiv:|copyright|permission|license|"
    r"@|university|institute|google research|google brain|微软|大学|学院|研究所)",
    re.I,
)
_FIGURE_RE = re.compile(r"^\s*(图|Figure)\s*([0-9]+(?:[-—.][0-9]+)*)", re.I)
_TABLE_RE = re.compile(r"^\s*(表|Table)\s*([0-9]+(?:[-—.][0-9]+)*)", re.I)
_CITATION_RE = re.compile(r"\[\s*\d+(?:\s*[-,，]\s*\d+)*\s*\]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_KEYWORDS_RE = re.compile(
    r"(?:关键词|关键字|Key\s*words?)\s*[:：]\s*([^\n]{1,300})",
    re.I,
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
            raw_blocks, parsed_meta, warnings = self._parse_docx(path)
        else:
            raise ValueError("只支持 PDF 和 DOCX 论文")

        metadata = self._merge_metadata(parsed_meta, paper, path)
        blocks = self._annotate_sections(raw_blocks)
        candidates = self._candidates(blocks)

        if len(candidates) > self.max_items:
            candidates = sorted(
                candidates,
                key=lambda item: (
                    _KIND_PRIORITY[item.kind],
                    -min(len(item.text), 500),
                ),
            )[: self.max_items]
            candidates.sort(key=lambda item: item.order)
            warnings.append(f"证据超过 {self.max_items} 条，已按重要性筛选")

        items = [
            EvidenceItem(
                evidence_id=f"EV-{index:03d}",
                kind=candidate.kind,
                section=candidate.section,
                page=candidate.page,
                locator=candidate.locator,
                quote=candidate.text,
                summary=candidate.summary,
                citation=candidate.citation,
                figure_label=candidate.figure_label,
                asset_path=candidate.asset_path,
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
        document = pymupdf.open(str(path))
        try:
            for page_number, page in enumerate(document, start=1):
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
            page_rect = page.rect
            captions: list[tuple[str, EvidenceKind, tuple[float, float, float, float]]] = []
            for block in page.get_text("blocks"):
                text = self._normalize(str(block[4]))
                label, kind = self._visual_label(text)
                if label and kind:
                    captions.append((label, kind, tuple(block[:4])))
            if not captions:
                continue

            image_rects = [
                tuple(info["bbox"])
                for info in page.get_image_info(xrefs=True)
                if info.get("bbox")
                and info["bbox"][2] - info["bbox"][0] >= 60
                and info["bbox"][3] - info["bbox"][1] >= 40
            ]
            table_rects: list[tuple[float, float, float, float]] = []
            if any(kind == EvidenceKind.TABLE for _, kind, _ in captions):
                try:
                    table_rects = [
                        tuple(table.bbox)
                        for table in page.find_tables().tables
                    ]
                except Exception:
                    table_rects = []

            for label, kind, caption_bbox in captions:
                if kind == EvidenceKind.FIGURE:
                    rect = self._figure_rect(caption_bbox, image_rects)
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
                path = asset_dir / (
                    f"page-{page_number:02d}-{self._safe_asset_label(label)}.png"
                )
                try:
                    pixmap = page.get_pixmap(
                        clip=pymupdf.Rect(x0, y0, x1, y1),
                        dpi=200,
                        alpha=False,
                    )
                    pixmap.save(str(path))
                    mapping[(page_number, label)] = str(path)
                except Exception as exc:
                    warnings.append(f"图表资产导出失败：{exc}")

        for block in raw_blocks:
            label, _ = self._visual_label(block.text)
            if label:
                block.asset_path = mapping.get((block.page, label))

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

    def _parse_docx(self, path: Path) -> tuple[list[_RawBlock], PaperMeta, list[str]]:
        try:
            import docx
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
                    re.sub(r"\s+", " ", cell.text).strip()
                    for cell in row.cells
                ]
                if any(cells):
                    rows.append(" | ".join(cells))
            text = "\n".join(rows).strip()
            if len(text) < 10:
                continue
            raw_blocks.append(
                _RawBlock(
                    text=text,
                    page=None,
                    locator=f"表 {table_number}",
                    order=len(raw_blocks),
                    section="表格",
                    forced_kind=EvidenceKind.TABLE,
                    figure_label=f"表 {table_number}",
                )
            )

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

        authors = [
            part.strip()
            for part in re.split(r"[;；,，]", author)
            if part.strip()
        ]
        if not authors:
            warnings.append("没有识别到作者信息")

        institution = next(
            (
                line
                for line in lines[:40]
                if re.search(r"(大学|学院|研究院|研究所|University|Institute)", line)
            ),
            "",
        )
        degree = next(
            (
                line
                for line in lines[:40]
                if re.search(r"(学士|硕士|博士|Bachelor|Master|Doctor)", line)
            ),
            "",
        )
        language = "zh" if len(_CJK_RE.findall(text)) >= 20 else "en"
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
            if len(text) < 16:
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
                )
            )
        return candidates

    @staticmethod
    def _normalize(text: str) -> str:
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
        combined = f"{section} {text}".lower()
        rules = (
            (EvidenceKind.LIMITATION, ("局限", "不足", "未来工作", "limitation", "future work")),
            (EvidenceKind.CONTRIBUTION, ("贡献", "创新", "contribution", "novelty")),
            (EvidenceKind.RESULT, ("实验", "结果", "评估", "性能", "对比", "experiment", "result", "evaluation")),
            (EvidenceKind.METHOD, ("方法", "模型", "框架", "算法", "设计", "method", "approach", "framework", "algorithm")),
            (EvidenceKind.PROBLEM, ("问题", "挑战", "不足", "难以", "problem", "challenge", "struggle")),
            (EvidenceKind.BACKGROUND, ("背景", "绪论", "研究现状", "introduction", "background")),
        )
        for kind, keywords in rules:
            if any(keyword in combined for keyword in keywords):
                return kind
        return EvidenceKind.OTHER

    @staticmethod
    def _citations(text: str) -> str:
        matches = _CITATION_RE.findall(text)
        return ", ".join(dict.fromkeys(match.replace(" ", "") for match in matches))

    @staticmethod
    def _summary(text: str, caption: bool = False) -> str:
        text = re.sub(r"\s+", " ", text).strip()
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
        clean = re.sub(r"\s+", " ", text).strip()
        return clean[:limit] + ("…" if len(clean) > limit else "")

    @staticmethod
    def _keywords(text: str) -> list[str]:
        match = _KEYWORDS_RE.search(text)
        if not match:
            return []
        words = [
            word.strip()
            for word in re.split(r"[；;,，\s]+", match.group(1))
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
