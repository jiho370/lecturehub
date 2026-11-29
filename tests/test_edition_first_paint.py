"""What the public edition does not have is never drawn, not even before the first bridge call returns.

Seen 2026-11-29 on a real launch of the public build: for about half a second the window showed 질의응답, 자막 and
the MAI hint, because index.html drew them and app.js hid them only after api.init() had answered.
"""
from __future__ import annotations

import json
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

import lecturehub
from lecturehub.core import edition

WEB = Path(lecturehub.__file__).parent / "ui" / "web"
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
EDITION_IDS = ("roomBtn", "qaBtn", "capBtn", "maiHint")  # the public export cuts roomBtn out of the page


class FirstPaint(HTMLParser):
    """index.html as the window draws it before any script has answered: text and tooltips outside ``hidden``."""

    def __init__(self):
        super().__init__()
        self.stack: list[tuple[str, bool]] = []
        self.hidden_by_id: dict[str, bool] = {}
        self.shown: list[str] = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        hidden = "hidden" in attrs or tag in ("script", "style") or bool(self.stack and self.stack[-1][1])
        if attrs.get("id"):
            self.hidden_by_id[attrs["id"]] = "hidden" in attrs
        if not hidden:
            self.shown += [attrs[name] for name in ("title", "placeholder", "aria-label") if attrs.get(name)]
        if tag not in VOID:
            self.stack.append((tag, hidden))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if data.strip() and not (self.stack and self.stack[-1][1]):
            self.shown.append(data.strip())


def first_paint() -> FirstPaint:
    page = FirstPaint()
    page.feed((WEB / "index.html").read_text(encoding="utf-8"))
    return page


def test_the_page_starts_with_edition_features_hidden():
    page = first_paint()
    present = [i for i in EDITION_IDS if i in page.hidden_by_id]
    assert {"qaBtn", "capBtn", "maiHint"} <= set(present)
    assert [i for i in present if not page.hidden_by_id[i]] == []


def test_nothing_drawn_at_startup_names_a_feature_the_public_edition_lacks():
    shown = first_paint().shown
    assert any("녹음 시작" in text for text in shown)  # the parser does see the page
    words = ("MAI", "질의응답", "그스룸", "암기장", "게시판")
    assert [text for text in shown if any(word in text for word in words) or text == "자막"] == []


@pytest.mark.skipif(not shutil.which("node"), reason="node is not installed: the page logic cannot be run")
def test_info_reveals_what_the_build_has_and_nothing_else(tmp_path):
    source = (WEB / "app.js").read_text(encoding="utf-8")
    body = source[source.index("  const ed ="):source.index("  function applyAppearance(")]
    hidden = first_paint().hidden_by_id
    start = {i: hidden[i] for i in EDITION_IDS if i in hidden}
    full, public = {k: True for k in edition.PUBLIC_OFF}, {k: False for k in edition.PUBLIC_OFF}
    labs = {"gsr": True}
    cases = {"full": {"edition": full, "labs": labs}, "lab_off": {"edition": full, "labs": {}},
             "public": {"edition": public, "labs": labs}}
    script = tmp_path / "run.js"
    script.write_text(
        f"const body = {json.dumps(body)}, start = {json.dumps(start)}, cases = {json.dumps(cases)};\n"
        "const out = {};\n"
        "for (const [name, info] of Object.entries(cases)) {\n"
        "  const els = {};\n"
        "  for (const [id, hidden] of Object.entries(start)) els[id] = { hidden, title: '', classList: { toggle() {} } };\n"
        "  new Function('ui', '$', body + '\\n applyLabs();')({ info }, (id) => els[id] || null);\n"
        "  out[name] = Object.keys(els).filter((id) => !els[id].hidden).sort();\n"
        "}\n"
        "console.log(JSON.stringify(out));\n", encoding="utf-8")
    done = subprocess.run(["node", str(script)], capture_output=True, text=True, encoding="utf-8", check=True)
    shown = json.loads(done.stdout)
    assert shown["public"] == []
    assert shown["full"] == sorted(start)
    assert shown["lab_off"] == sorted(i for i in start if i != "roomBtn")
