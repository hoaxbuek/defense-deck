"""界面 i18n：词条文件完整、静态文案全覆盖、可被静态服务访问。"""

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from paperstage.app import web

WEB_DIR = Path(web.__file__).resolve().parent / "web"
LOCALES = WEB_DIR / "locales"


def _locale(lang: str) -> dict:
    return json.loads((LOCALES / f"{lang}.json").read_text(encoding="utf-8"))


def _html_strings() -> tuple[set[str], set[str]]:
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    body = re.sub(r"<!--.*?-->", "", html, flags=re.S)
    texts = {
        raw.strip()
        for raw in re.findall(r">([^<>]+)<", body)
        if re.search(r"[\u4e00-\u9fff]", raw.strip())
    }
    attrs = {
        value
        for _attr, value in re.findall(r'(placeholder|aria-label|title|alt)="([^"]+)"', body)
        if re.search(r"[\u4e00-\u9fff]", value)
    }
    return texts, attrs


def test_locale_files_are_valid_json():
    for lang in ("zh", "en"):
        data = _locale(lang)
        assert data["lang"] == lang
        assert data["ui"], f"{lang} 缺少 ui 词条"


def test_english_covers_every_chinese_ui_key():
    zh = set(_locale("zh")["ui"])
    en = set(_locale("en")["ui"])
    assert zh - en == set(), "英文词条缺少键"
    assert en - zh == set(), "英文词条有中文没有的键"


def test_english_static_table_covers_the_whole_shell():
    texts, attrs = _html_strings()
    table = set(_locale("en")["static"])
    assert not (texts | attrs) - table, "index.html 有未翻译的静态文案"


def test_static_table_has_no_dead_entries():
    texts, attrs = _html_strings()
    table = set(_locale("en")["static"])
    dead = table - (texts | attrs)
    # 动态改写的文案（例如抽屉的展开/收起）可以不在 HTML 里出现。
    assert dead <= {"展开"}, f"多余的静态词条：{dead}"


def test_placeholders_are_consistent_between_languages():
    zh = _locale("zh")["ui"]
    en = _locale("en")["ui"]
    for key, value in zh.items():
        expected = set(re.findall(r"\{(\w+)\}", value))
        actual = set(re.findall(r"\{(\w+)\}", en[key]))
        assert actual == expected, f"{key} 的占位符不一致：{expected} vs {actual}"


def test_shell_marks_the_language_toggle_and_ambiguous_close_button():
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="langButton"' in html
    assert 'data-i18n="close"' in html


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "PROJECTS_ROOT", tmp_path)
    with TestClient(web.app) as http:
        yield http


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_locales_are_served_as_static_files(client, lang):
    response = client.get(f"/static/locales/{lang}.json")

    assert response.status_code == 200
    assert response.json()["lang"] == lang


def test_script_uses_the_translation_helper():
    script = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    assert "function t(key, params)" in script
    assert "applyStaticText" in script
    assert "/static/locales/" in script


def test_script_translation_keys_exist_in_both_locales():
    script = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    keys = set(re.findall(r'\bt\(\s*["\']([^"\']+)["\']', script))
    assert keys, "脚本应使用 t() 词条"
    for lang in ("zh", "en"):
        missing = keys - set(_locale(lang)["ui"])
        assert not missing, f"{lang}.json 缺少脚本使用的键：{sorted(missing)}"


def test_dynamic_ui_labels_use_locale_keys():
    script = (WEB_DIR / "app.js").read_text(encoding="utf-8")

    for key in (
        "duration.seconds",
        "duration.minutes",
        "error.request_failed",
        "topbar.processing_paper",
        "job.metrics_queue",
        "role.director",
        "slide.field_title",
        "rehearsal.intro",
    ):
        assert f't("{key}"' in script, f"动态文案应改用词条 {key}"
    for hardcoded in ("请求失败（", "选择或拖入论文", "正在读取单页", "第 {round} 轮"):
        assert hardcoded not in script
