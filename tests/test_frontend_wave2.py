"""Wave 2 前端契约：模板库、批量上传入口与模拟答辩语音辅助的标记、词条与无障碍约束。

这些测试不启动浏览器，只检查静态资源和词条契约，防止标签、接口或降级说明丢失。
"""

import json
import re
from pathlib import Path

from paperstage.app import web

WEB_DIR = Path(web.__file__).resolve().parent / "web"


def _script() -> str:
    return (WEB_DIR / "app.js").read_text(encoding="utf-8")


def _html() -> str:
    return (WEB_DIR / "index.html").read_text(encoding="utf-8")


def _css() -> str:
    return (WEB_DIR / "styles.css").read_text(encoding="utf-8")


def _ui(lang: str) -> dict:
    return json.loads((WEB_DIR / "locales" / f"{lang}.json").read_text(encoding="utf-8"))["ui"]


def test_template_library_ui_contract():
    html = _html()
    script = _script()
    for marker in (
        'id="templateInput"',
        'id="templateUploadButton"',
        'id="templateList"',
        'id="templateSelect"',
        'id="clearTemplateButton"',
        'id="templateError"',
        'id="templateProjectStatus"',
        'accept=".pptx',
    ):
        assert marker in html, f"index.html 缺少模板库控件：{marker}"
    assert "/api/templates" in script
    assert "/template`" in script, "模板应用应调用项目模板接口"
    assert "template_id" in script
    assert "data-use-template" in script
    assert "data-delete-template" in script
    for key in (
        "template.uploading",
        "template.uploaded",
        "template.deleted",
        "template.use_project",
        "template.in_use",
        "template.apply_confirm",
        "template.current",
        "template.missing",
        "template.load_failed",
    ):
        assert f't("{key}"' in script, f"脚本未使用模板词条 {key}"


def test_batch_upload_ui_contract():
    html = _html()
    script = _script()
    assert re.search(r'id="paperInput"[^>]*\bmultiple\b', html, re.S)
    assert "/api/projects/batch" in script
    assert 'body.append("papers", file)' in script
    for key in (
        "batch.created",
        "batch.partial",
        "batch.all_failed",
        "batch.all_failed_generic",
        "upload.multi_selected",
    ):
        assert f't("{key}"' in script, f"脚本未使用批量上传词条 {key}"


def test_voice_rehearsal_feature_detection_and_fallback():
    script = _script()
    assert "window.speechSynthesis" in script
    assert "SpeechSynthesisUtterance" in script
    assert "window.SpeechRecognition" in script and "window.webkitSpeechRecognition" in script
    assert 'data-rehearsal="speak"' in script
    assert 'data-rehearsal="dictate"' in script
    assert 'id="rehearsalVoiceStatus"' in script
    assert 'role="status"' in script and 'aria-live="polite"' in script
    assert "aria-pressed" in script
    # 不支持语音时仍保留原文字输入，并继续走原练习接口提交文本。
    assert 'id="rehearsalAnswerInput"' in script
    assert 'requestRehearsal("/answer"' in script
    assert 'recognition.lang = language === "en" ? "en-US" : "zh-CN"' in script
    assert 'utterance.lang = language === "en" ? "en-US" : "zh-CN"' in script
    for key in (
        "rehearsal.voice_aria",
        "rehearsal.speak_question",
        "rehearsal.stop_speaking",
        "rehearsal.dictate",
        "rehearsal.stop_dictating",
        "rehearsal.speaking",
        "rehearsal.listening",
        "rehearsal.speak_failed",
        "rehearsal.dictate_denied",
        "rehearsal.dictate_failed",
        "rehearsal.voice_speak_unsupported",
        "rehearsal.voice_dictate_unsupported",
        "rehearsal.voice_both_unsupported",
    ):
        assert f't("{key}"' in script, f"脚本未使用语音词条 {key}"
        assert t_key_exists(key)


def t_key_exists(key: str) -> bool:
    return key in _ui("zh") and key in _ui("en")


def test_voice_and_template_labels_are_localized_in_en_and_zh():
    zh = _ui("zh")
    en = _ui("en")
    voice_keys = [
        "rehearsal.voice_aria",
        "rehearsal.speak_question",
        "rehearsal.stop_speaking",
        "rehearsal.dictate",
        "rehearsal.stop_dictating",
        "rehearsal.speaking",
        "rehearsal.listening",
        "rehearsal.speak_failed",
        "rehearsal.dictate_denied",
        "rehearsal.dictate_failed",
        "rehearsal.voice_speak_unsupported",
        "rehearsal.voice_dictate_unsupported",
        "rehearsal.voice_both_unsupported",
    ]
    template_batch_keys = [
        "template.none",
        "template.use_project",
        "template.in_use",
        "template.missing",
        "template.error_extension",
        "template.error_too_large",
        "batch.created",
        "batch.partial",
        "upload.multi_selected",
    ]
    for key in voice_keys + template_batch_keys:
        assert key in zh and key in en, f"缺少词条 {key}"
        assert re.search(r"[\u4e00-\u9fff]", zh[key]), f"{key} 缺少中文文案"
        assert not re.search(r"[\u4e00-\u9fff]", en[key]), f"{key} 英文文案含中文"
        assert zh[key] != en[key], f"{key} 中英文相同"


def test_voice_controls_respect_light_theme_and_reduced_motion():
    html = _html()
    css = _css()
    assert 'name="color-scheme" content="light"' in html
    assert "@media (prefers-reduced-motion: reduce)" in css
    assert ".rehearsal-voice" in css and ".rehearsal-voice-status" in css
    assert ".template-list" in css and ".template-item" in css
    marker = "模拟答辩语音辅助"
    assert marker in css
    voice_block = css.split(marker, 1)[1]
    assert "var(--" in voice_block, "语音控件应使用主题变量保持浅色主题一致"
    assert not re.search(r"#[0-1][0-9a-fA-F]{5}\b", voice_block), "语音控件不应引入深色硬编码背景"
