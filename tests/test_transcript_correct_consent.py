"""Transcript correction in every edition (D-090): its consent comes only from the native dialog, per course, and it
needs nothing from the parts the public build leaves out. Synthetic names only; no model is called."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from lecturehub.transcription.consent import NOTICES, ConsentStore

A, B = "합성과목 가", "합성과목 나"


class _Window:
    def __init__(self):
        self.asked = []

    def create_confirmation_dialog(self, title, message):
        self.asked.append((title, message))
        return True


class _Backend:
    recorder = None

    def __init__(self):
        self.one, self.many = [], []

    def state(self):
        return {"state": "idle"}

    def correct_allow(self, course):
        self.one.append(course)
        return {"ok": True}

    def correct_allow_many(self, courses):
        self.many.append(list(courses))
        return {"ok": True}


def test_CORR_SEC1_allow_needs_the_native_dialogs_token(tmp_path):
    from lecturehub.ui.app import CONSENT_TITLES, Api

    backend = _Backend()
    api = Api(backend, SimpleNamespace(root=tmp_path))
    assert api.correct_allow(A)["needs_confirm"] and api.correct_allow_all([A, B])["needs_confirm"]
    api._main = _Window()
    other = api.consent_confirm("claude_note", A)["token"]
    assert api.correct_allow(A, other)["ok"] is False  # the note helper's consent does not cover correction
    q = api.consent_confirm("claude_correct", A)
    title, message = api._main.asked[-1]
    assert CONSENT_TITLES["claude_correct"] in title and "Anthropic" in message
    assert "PDF 파일 이름" in message and "소리는 보내지 않습니다" in message
    assert api.correct_allow(B, q["token"])["ok"] is False and backend.one == []  # another course
    q = api.consent_confirm("claude_correct", A)
    assert api.correct_allow(A, q["token"]) == {"ok": True} and backend.one == [A]
    assert api.correct_allow(A, q["token"])["ok"] is False  # one time only
    q = api.consent_confirm_many("claude_correct", [A, B])
    assert api.correct_allow_all([A, B], q["token"]) == {"ok": True} and backend.many == [[A, B]]


def test_CORR_SEC2_backend_lists_courses_says_what_is_missing_and_stores_per_course(tmp_path, monkeypatch):
    from lecturehub.core import claude_code, connections, settings
    from lecturehub.ui.backend import Backend

    monkeypatch.setenv("LECTUREHUB_SETTINGS", str(tmp_path / "settings.json"))
    monkeypatch.setattr(claude_code, "find_claude", lambda: None)
    monkeypatch.setattr(connections, "key_for", lambda provider: None)
    fake = SimpleNamespace(root=tmp_path, needs_setup=False,
                           courses=[SimpleNamespace(folder=A), SimpleNamespace(folder=B)], extras=lambda: ["미분류"])
    for name in ("_ai_link_courses", "_grant_many", "correct_backend_get", "correct_allow", "correct_allow_many",
                 "consent_list"):
        setattr(fake, name, getattr(Backend, name).__get__(fake))
    fake.CONSENT_LABELS = Backend.CONSENT_LABELS

    seen = fake.correct_backend_get()
    assert seen["courses"] == [{"course": A, "allowed": False}, {"course": B, "allowed": False}]
    assert seen["backend"] == "cli" and "Claude Code" in seen["problem"]
    settings.set_correct_backend("api")
    assert "API 키" in fake.correct_backend_get()["problem"]
    assert fake.correct_allow("미분류")["ok"] is False and fake.correct_allow("없는 과목")["ok"] is False
    assert fake.correct_allow(B)["courses"][1] == {"course": B, "allowed": True}
    store = ConsentStore(tmp_path / "_lecturehub" / "consent.json")
    assert store.granted("claude_correct", B) and not store.granted("claude_correct", A)
    assert not store.granted("claude_note", B)
    assert fake.correct_allow_many([A, B])["courses"][0]["allowed"] is True
    assert {r["label"] for r in fake.consent_list()["rows"]} == {"Anthropic · 전사 교정"}
    assert fake.correct_backend_get()["standing"] is False


def test_CORR_SEC3_the_public_edition_offers_it_without_the_booking_code(monkeypatch):
    from lecturehub.core import claude_code
    from lecturehub.transcription import correct
    from lecturehub.ui.app import Api

    monkeypatch.setenv("LECTUREHUB_EDITION", "public")
    assert Api._consent_notice(None, "claude_correct") == NOTICES["claude_correct"]
    for module in (correct, claude_code):
        assert "lecturehub.booking" not in Path(module.__file__).read_text(encoding="utf-8")


def test_CORR_SEC4_claude_code_is_never_started_by_a_test_unless_it_names_one(monkeypatch):
    from lecturehub.core import claude_code

    monkeypatch.delenv("LECTUREHUB_CLAUDE_EXE", raising=False)
    assert claude_code.find_claude() is None
    monkeypatch.setenv("LECTUREHUB_CLAUDE_EXE", "synthetic-claude.exe")
    assert claude_code.find_claude() == "synthetic-claude.exe"
