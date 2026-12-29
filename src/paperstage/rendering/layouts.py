from ..domain.models import LayoutSpec, SlideLayout, SlotKind, SlotSpec


def _title_slots() -> list[SlotSpec]:
    """标题左对齐，下方是核心结论 Callout（subtitle 在 Callout 内留白区）。"""
    return [
        SlotSpec(name="title", kind=SlotKind.TEXT, x_pt=40, y_pt=34, width_pt=880, height_pt=54),
        SlotSpec(name="subtitle", kind=SlotKind.TEXT, x_pt=56, y_pt=108, width_pt=852, height_pt=44),
    ]


def _footer_slot() -> SlotSpec:
    return SlotSpec(name="footer", kind=SlotKind.FOOTER, x_pt=40, y_pt=500, width_pt=880, height_pt=28)


def academic_layouts() -> list[LayoutSpec]:
    """内容布局统一：顶部色条 + 左对齐标题 + 核心结论 Callout + 正文区(y=172..470)。"""
    return [
        LayoutSpec(
            layout_id="L01",
            name="封面",
            kind=SlideLayout.TITLE,
            slots=[
                SlotSpec(name="title", kind=SlotKind.TEXT, x_pt=96, y_pt=176, width_pt=800, height_pt=120),
                SlotSpec(name="subtitle", kind=SlotKind.TEXT, x_pt=96, y_pt=340, width_pt=760, height_pt=90),
                _footer_slot(),
            ],
        ),
        LayoutSpec(
            layout_id="L02",
            name="要点页",
            kind=SlideLayout.BULLETS,
            slots=[
                *_title_slots(),
                SlotSpec(name="body", kind=SlotKind.BULLETS, x_pt=40, y_pt=172, width_pt=880, height_pt=298),
                _footer_slot(),
            ],
        ),
        LayoutSpec(
            layout_id="L03",
            name="双栏页",
            kind=SlideLayout.TWO_COLUMN,
            slots=[
                *_title_slots(),
                SlotSpec(name="left_body", kind=SlotKind.BULLETS, x_pt=48, y_pt=184, width_pt=404, height_pt=274),
                SlotSpec(name="right_body", kind=SlotKind.BULLETS, x_pt=508, y_pt=184, width_pt=404, height_pt=274),
                _footer_slot(),
            ],
        ),
        LayoutSpec(
            layout_id="L04",
            name="图表页",
            kind=SlideLayout.FIGURE,
            slots=[
                *_title_slots(),
                SlotSpec(name="visual", kind=SlotKind.IMAGE, x_pt=40, y_pt=172, width_pt=566, height_pt=298),
                SlotSpec(name="caption", kind=SlotKind.TEXT, x_pt=644, y_pt=194, width_pt=264, height_pt=74),
                _footer_slot(),
            ],
        ),
        # 总结页与要点页槽位区分：右侧留一条要点清单区，左侧由渲染器放结论强调卡
        LayoutSpec(
            layout_id="L05",
            name="总结页",
            kind=SlideLayout.SUMMARY,
            slots=[
                *_title_slots(),
                SlotSpec(name="summary_points", kind=SlotKind.BULLETS, x_pt=40, y_pt=172, width_pt=880, height_pt=298),
                _footer_slot(),
            ],
        ),
        LayoutSpec(
            layout_id="L06",
            name="表格页",
            kind=SlideLayout.TABLE,
            slots=[
                *_title_slots(),
                SlotSpec(name="table", kind=SlotKind.TABLE, x_pt=40, y_pt=172, width_pt=880, height_pt=298),
                _footer_slot(),
            ],
        ),
        LayoutSpec(
            layout_id="L07",
            name="时间线页",
            kind=SlideLayout.TIMELINE,
            slots=[
                *_title_slots(),
                SlotSpec(name="timeline", kind=SlotKind.TIMELINE, x_pt=40, y_pt=172, width_pt=880, height_pt=298),
                _footer_slot(),
            ],
        ),
    ]


def layout_id_for(kind: SlideLayout, layouts: list[LayoutSpec]) -> str | None:
    for layout in layouts:
        if layout.kind == kind:
            return layout.layout_id
    return None
