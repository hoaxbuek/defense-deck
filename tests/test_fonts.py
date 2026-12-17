"""字体回退检测：确定性检查、依赖注入与非阻塞 QA 警告。"""

from paperstage.domain.models import (
    IssueSeverity,
    QACategory,
    RenderReceipt,
    SlideReceipt,
    TextFrameReceipt,
)
from paperstage.fixtures.demo import build_demo_project
from paperstage.rendering.fonts import (
    FontFallbackChecker,
    check_font_fallback,
    local_font_names,
    normalize_font_name,
)
from paperstage.rendering.qa import RenderQA


def _receipt(*font_names: str, fallback: bool = False) -> RenderReceipt:
    frames = [
        TextFrameReceipt(
            slot_name="body",
            text="内容",
            x_pt=40,
            y_pt=140,
            width_pt=800,
            height_pt=100,
            font_name=name,
            font_size_pt=18,
            fallback_font=fallback,
        )
        for name in font_names
    ]
    return RenderReceipt(
        renderer="test",
        pptx_path="deck.pptx",
        slide_count=3,
        slides=[
            SlideReceipt(slide_id=f"S{index:02d}", text_frames=frames)
            for index in range(1, 4)
        ],
    )


def test_missing_fonts_are_deterministic_and_normalized():
    deck = build_demo_project().require_deck()
    deck.design.title_font = "Missing Display Font"
    deck.design.body_font = "Microsoft YaHei"
    receipt = _receipt("Missing Body Font", "Microsoft YaHei", "Missing Display Font")

    checker = FontFallbackChecker(available=["  microsoft   yahei "])

    assert checker.missing_fonts(deck, receipt) == ["Missing Display Font", "Missing Body Font"]
    assert normalize_font_name("  Microsoft   YaHei ") == "microsoft yahei"
    assert checker.missing_fonts(deck, _receipt("Microsoft YaHei")) == ["Missing Display Font"]


def test_available_fonts_produce_no_warnings():
    deck = build_demo_project().require_deck()
    checker = FontFallbackChecker(available=["Microsoft YaHei"])

    assert checker.missing_fonts(deck, _receipt("Microsoft YaHei")) == []
    assert check_font_fallback(deck, _receipt("Microsoft YaHei"), checker) == []


def test_empty_availability_skips_detection():
    deck = build_demo_project().require_deck()
    deck.design.title_font = "Definitely Missing"

    checker = FontFallbackChecker(available=[])

    assert checker.missing_fonts(deck, _receipt()) == []
    assert check_font_fallback(deck, _receipt(), checker) == []


def test_render_qa_emits_non_blocking_font_warning():
    deck = build_demo_project().require_deck()
    deck.design.title_font = "Missing Display Font"
    receipt = _receipt("Microsoft YaHei")

    report = RenderQA(
        require_screenshots=False,
        font_checker=FontFallbackChecker(available=["Microsoft YaHei"]),
    ).review(deck, receipt)

    assert report.passed is True
    assert report.blocking == []
    issue = next(issue for issue in report.issues if "Missing Display Font" in issue.message)
    assert issue.category == QACategory.RENDER
    assert issue.severity == IssueSeverity.WARNING
    assert issue.slide_id is None
    assert "字体回退" in issue.message
    assert issue.suggestion
    findings = check_font_fallback(
        deck, receipt, FontFallbackChecker(available=["Microsoft YaHei"])
    )
    assert findings[0]["font"] == "Missing Display Font"
    assert findings[0]["severity"] == "warning"
    assert findings[0]["category"] == "render"


def test_font_check_can_be_disabled_and_existing_fallback_warning_remains():
    deck = build_demo_project().require_deck()
    deck.design.title_font = "Missing Display Font"
    checker = FontFallbackChecker(available=["Microsoft YaHei"])

    disabled = RenderQA(require_screenshots=False, font_checker=checker, check_fonts=False).review(
        deck, _receipt("Microsoft YaHei")
    )
    assert not any("Missing Display Font" in issue.message for issue in disabled.issues)

    fallback = RenderQA(require_screenshots=False, font_checker=checker).review(
        deck, _receipt("Microsoft YaHei", fallback=True)
    )
    assert any("使用了字体回退" in issue.message for issue in fallback.issues)
    assert fallback.passed is True


def test_available_fonts_env_override(monkeypatch):
    monkeypatch.setenv("PAPERSTAGE_AVAILABLE_FONTS", " Alpha Sans , Beta Serif ")

    assert local_font_names() == {"Alpha Sans", "Beta Serif"}
    checker = FontFallbackChecker()
    assert checker.available_fonts() == {"alpha sans", "beta serif"}


def test_default_render_qa_uses_env_font_configuration(monkeypatch):
    monkeypatch.setenv("PAPERSTAGE_AVAILABLE_FONTS", "Only Another Font")
    deck = build_demo_project().require_deck()

    report = RenderQA(require_screenshots=False).review(deck, _receipt())

    assert report.passed is True
    assert any("Microsoft YaHei" in issue.message for issue in report.issues)
    assert all(issue.severity == IssueSeverity.WARNING for issue in report.issues)
