"""讲稿手册：把答辩稿导成可打印的逐页讲稿（Markdown / 可打印 HTML）。

不引入新的排版依赖：Markdown 直接下载，HTML 用浏览器「打印为 PDF」即可得到 PDF。
每页包含建议时长、预计口播时长、关键结论、要点、演讲备注和证据出处。
"""

from __future__ import annotations

from html import escape

from ..domain.models import DeckProject, DeckSpec, EvidenceItem
from ..features.slide_review import pacing
from ..language import is_english

PAGE_BREAK = "<!-- pagebreak -->"

_COPY = {
    "zh": {
        "suffix": "答辩讲稿",
        "filename_suffix": "答辩讲稿",
        "authors": "作者",
        "institution": "单位",
        "degree": "学位",
        "pages": "页数",
        "pages_value": "{count} 页",
        "target": "目标时长：{clock}（{seconds} 秒）",
        "estimated": "预计口播：{clock}",
        "audience": "受众：{audience}",
        "timing": "建议时长 {planned} · 预计口播 {estimated}",
        "key_message": "关键结论",
        "bullets": "要点",
        "notes": "演讲备注",
        "empty_notes": "（这一页还没有演讲备注）",
        "evidence": "证据出处",
        "questions": "可能被问到",
        "page": "第 {page} 页",
        "author_join": "、",
        "colon": "：",
        "meta_join": " · ",
        "download_markdown": "下载 Markdown 版本",
        "print_hint": "浏览器「打印」可直接存成 PDF",
        "html_lang": "zh-CN",
    },
    "en": {
        "suffix": "Defense speaker handout",
        "filename_suffix": "speaker-handout",
        "authors": "Authors",
        "institution": "Institution",
        "degree": "Degree",
        "pages": "Slides",
        "pages_value": "{count} pages",
        "target": "Target duration: {clock} ({seconds} s)",
        "estimated": "Estimated delivery: {clock}",
        "audience": "Audience: {audience}",
        "timing": "Suggested {planned} · Estimated {estimated}",
        "key_message": "Key message",
        "bullets": "Key points",
        "notes": "Speaker notes",
        "empty_notes": "(No speaker notes on this slide yet.)",
        "evidence": "Evidence",
        "questions": "Likely questions",
        "page": "Page {page}",
        "author_join": ", ",
        "colon": ": ",
        "meta_join": " · ",
        "download_markdown": "Download Markdown",
        "print_hint": "Print in your browser to save as PDF",
        "html_lang": "en",
    },
}


def _language(project: DeckProject) -> str:
    deck = project.require_deck()
    return "en" if is_english(deck.output_language) or is_english(project.output_language) else "zh"


def _copy(project: DeckProject) -> dict:
    return _COPY[_language(project)]


def _clock(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    total = max(0, round(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


def _evidence_index(project: DeckProject) -> dict[str, EvidenceItem]:
    if project.evidence is None:
        return {}
    return {item.evidence_id: item for item in project.evidence.items}


def _evidence_line(item: EvidenceItem, copy: dict) -> str:
    where = item.section or item.kind.value
    page = copy["page"].format(page=item.page) if item.page else ""
    quote = (item.quote or item.summary or "").strip().replace("\n", " ")
    if len(quote) > 120:
        quote = quote[:120].rstrip() + "…"
    label = copy["meta_join"].join(part for part in (page, where) if part)
    return f"[{item.evidence_id}] {label} —— {quote}" if label else f"[{item.evidence_id}] {quote}"


def _slide_rows(project: DeckProject) -> list[dict]:
    deck: DeckSpec = project.require_deck()
    report = pacing.pacing_report(deck, project.outline)
    pacing_by_id = {slide["slide_id"]: slide for slide in report["slides"]}
    evidence = _evidence_index(project)
    questions: dict[str, list[str]] = {}
    if project.examiner:
        for question in project.examiner.questions:
            for slide_id in question.related_slide_ids:
                questions.setdefault(slide_id, []).append(question.question)
    rows = []
    for number, slide in enumerate(deck.slides, start=1):
        row = pacing_by_id.get(slide.slide_id, {})
        rows.append(
            {
                "number": number,
                "slide": slide,
                "planned": row.get("planned_seconds"),
                "estimated": row.get("estimated_seconds"),
                "evidence": [evidence[item] for item in slide.evidence_ids if item in evidence],
                "questions": questions.get(slide.slide_id, []),
            }
        )
    return rows


def _summary_lines(project: DeckProject, copy: dict) -> list[str]:
    deck = project.require_deck()
    paper = deck.paper
    rows = _slide_rows(project)
    total = sum((row["estimated"] or 0) for row in rows)
    target = project.outline.target_duration_seconds if project.outline else None
    lines = []
    if paper.authors:
        lines.append(f"{copy['authors']}{copy['colon']}{copy['author_join'].join(paper.authors)}")
    if paper.institution:
        lines.append(f"{copy['institution']}{copy['colon']}{paper.institution}")
    if paper.degree:
        lines.append(f"{copy['degree']}{copy['colon']}{paper.degree}")
    lines.append(f"{copy['pages']}{copy['colon']}{copy['pages_value'].format(count=len(rows))}")
    if target:
        lines.append(copy["target"].format(clock=_clock(target), seconds=target))
    lines.append(copy["estimated"].format(clock=_clock(total)))
    if project.outline and project.outline.audience:
        lines.append(copy["audience"].format(audience=project.outline.audience))
    return lines


def handout_markdown(project: DeckProject) -> str:
    """逐页讲稿的 Markdown 版本。"""
    deck = project.require_deck()
    copy = _copy(project)
    parts = [f"# {deck.paper.title} · {copy['suffix']}", ""]
    parts.extend(f"- {line}" for line in _summary_lines(project, copy))
    parts.append("")
    for row in _slide_rows(project):
        slide = row["slide"]
        heading = f"## S{row['number']:02d} · {slide.title}"
        parts.append(heading)
        parts.append("")
        parts.append(copy["timing"].format(
            planned=_clock(row["planned"]), estimated=_clock(row["estimated"])
        ))
        parts.append("")
        parts.append(f"**{copy['key_message']}** {slide.key_message}")
        parts.append("")
        if slide.bullets:
            parts.append(f"**{copy['bullets']}**")
            parts.extend(f"{index}. {bullet}" for index, bullet in enumerate(slide.bullets, start=1))
            parts.append("")
        parts.append(f"**{copy['notes']}**")
        parts.append("")
        parts.append(f"> {slide.speaker_notes.strip() or copy['empty_notes']}")
        parts.append("")
        if row["evidence"]:
            parts.append(f"**{copy['evidence']}**")
            parts.extend(f"- {_evidence_line(item, copy)}" for item in row["evidence"])
            parts.append("")
        if row["questions"]:
            parts.append(f"**{copy['questions']}**")
            parts.extend(f"- {question}" for question in row["questions"])
            parts.append("")
        parts.append(PAGE_BREAK)
        parts.append("")
    return "\n".join(parts).rstrip() + "\n"


_HANDOUT_CSS = """
:root { color-scheme: light; }
* { box-sizing: border-box; }
body {
  margin: 0 auto;
  padding: 2.2rem 2rem 3rem;
  max-width: 46rem;
  background: #fff;
  color: #16191b;
  font-family: ui-serif, Georgia, "Songti SC", "Noto Serif CJK SC", serif;
  font-size: 11pt;
  line-height: 1.65;
}
header.cover { border-bottom: 2px solid #16191b; padding-bottom: 1rem; margin-bottom: 1.6rem; }
h1 { margin: 0 0 0.4rem; font-size: 20pt; line-height: 1.25; }
.meta { margin: 0; padding: 0; list-style: none; color: #3b4347; font-size: 9.5pt; }
.meta li { display: inline-block; margin-right: 1.1rem; }
section.slide { padding-top: 0.2rem; page-break-inside: avoid; }
section.slide + section.slide { border-top: 1px solid #dcd8ce; margin-top: 1.4rem; padding-top: 1.2rem; }
h2 { margin: 0 0 0.3rem; font-size: 13pt; }
.timing { margin: 0 0 0.7rem; color: #5b6469; font-size: 9pt; font-variant-numeric: tabular-nums; }
.takeaway { margin: 0 0 0.7rem; font-weight: 600; }
h3 { margin: 0.9rem 0 0.3rem; font-size: 9pt; letter-spacing: 0.06em; text-transform: uppercase; color: #0e5b57; }
ol.bullets { margin: 0; padding-left: 1.3rem; }
blockquote { margin: 0; padding: 0.15rem 0 0.15rem 0.9rem; border-left: 2px solid #9cc0bc; color: #26313a; }
ul.evidence, ul.questions { margin: 0; padding-left: 1.1rem; font-size: 9.5pt; color: #3b4347; }
.slide-no { font-variant-numeric: tabular-nums; color: #5b6469; }
.download { margin: 0.6rem 0 0; font-size: 9pt; color: #5b6469; }
.download a { color: #0e5b57; }
@media print {
  body { max-width: none; padding: 0; font-size: 10.5pt; }
  section.slide { page-break-inside: avoid; }
  a { color: inherit; text-decoration: none; }
}
"""


def handout_html(project: DeckProject, *, markdown_url: str | None = None) -> str:
    """逐页讲稿的 HTML 版本：直接在浏览器里打印成 PDF。"""
    deck = project.require_deck()
    copy = _copy(project)
    rows = _slide_rows(project)
    out = [
        "<!doctype html>",
        f'<html lang="{copy["html_lang"]}">',
        "<head>",
        '<meta charset="utf-8">',
        f"<title>{escape(deck.paper.title)} · {copy['suffix']}</title>",
        f"<style>{_HANDOUT_CSS}</style>",
        "</head>",
        "<body>",
        "<header class=\"cover\">",
        f"<h1>{escape(deck.paper.title)}</h1>",
        '<ul class="meta">',
    ]
    out.extend(f"<li>{escape(line)}</li>" for line in _summary_lines(project, copy))
    out.extend(["</ul>"])
    if markdown_url:
        out.append(
            f'<p class="download"><a href="{escape(markdown_url, quote=True)}" download>'
            f"{copy['download_markdown']}</a> · {copy['print_hint']}</p>"
        )
    out.extend(["</header>"])
    for row in rows:
        slide = row["slide"]
        out.append('<section class="slide">')
        out.append(
            f'<h2><span class="slide-no">S{row["number"]:02d}</span> · {escape(slide.title)}</h2>'
        )
        out.append(
            f'<p class="timing">{copy["timing"].format(planned=_clock(row["planned"]), estimated=_clock(row["estimated"]))}</p>'
        )
        out.append(f'<p class="takeaway">{escape(slide.key_message)}</p>')
        if slide.bullets:
            out.append(f"<h3>{copy['bullets']}</h3>")
            out.append('<ol class="bullets">')
            out.extend(f"<li>{escape(bullet)}</li>" for bullet in slide.bullets)
            out.append("</ol>")
        out.append(f"<h3>{copy['notes']}</h3>")
        out.append(f"<blockquote>{escape(slide.speaker_notes.strip() or copy['empty_notes'])}</blockquote>")
        if row["evidence"]:
            out.append(f"<h3>{copy['evidence']}</h3>")
            out.append('<ul class="evidence">')
            out.extend(f"<li>{escape(_evidence_line(item, copy))}</li>" for item in row["evidence"])
            out.append("</ul>")
        if row["questions"]:
            out.append(f"<h3>{copy['questions']}</h3>")
            out.append('<ul class="questions">')
            out.extend(f"<li>{escape(question)}</li>" for question in row["questions"])
            out.append("</ul>")
        out.append("</section>")
    out.extend(["</body>", "</html>"])
    return "\n".join(out) + "\n"


def handout_filename(project: DeckProject) -> str:
    title = project.require_deck().paper.title.strip() or "paperstage"
    safe = "".join("_" if char in '\\/:*?"<>|' else char for char in title)[:60]
    return f"{safe}-{_copy(project)['filename_suffix']}"
