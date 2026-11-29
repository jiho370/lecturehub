"""Sonnet transcript correction (user 2026-11-28): "강의자료 보고 sonnet으로 한번 교정하고 저장" — "다 고쳐도됨.
다만 밑에 주석으로 애매한건 기록" — "api cli둘다 가능하게 선택". Synthetic text only; no model is called."""
from __future__ import annotations

import codecs
import json
import shutil
from contextlib import closing
from pathlib import Path

import pytest

from lecturehub.parsers._blocks import NOTES_MARKER
from lecturehub.transcription import correct

RAW = "00:00 \n감가상각 비가 발생합니다.\n\n01:02 \n유형 자산 처분 이익은 50원입니다.\n"


def _fixed(prompt: str) -> str:
    return ("00:00 \n감가상각비가 발생합니다.\n\n01:02 \n유형자산처분이익은 50원입니다.\n"
            "<<<주석>>>\n- 01:02 | 50원 → 50원 | 숫자가 잘 안 들림\n")


def test_CORR1_time_lines_and_notes_are_split_from_the_answer():
    body, notes = correct.split_answer(_fixed(""))
    assert correct.stamps(body) == ["00:00", "01:02"]
    assert notes == ["- 01:02 | 50원 → 50원 | 숫자가 잘 안 들림"]
    assert correct.check(RAW.rstrip(), body) is None


def test_CORR2_check_refuses_changed_time_lines_or_a_rewrite():
    assert correct.check(RAW, RAW.replace("01:02", "01:03")) is not None
    assert correct.check(RAW, "00:00 \n요약.\n\n01:02 \n끝.\n") is not None  # too short: a summary, not a correction


def test_CORR3_a_chunk_the_model_keeps_breaking_stays_raw_with_a_note():
    calls = []

    def bad(prompt):
        calls.append(prompt)
        return "00:00 \n요약했습니다.\n"

    result = correct.correct_text(RAW, "수문학", "2026-11-27", "", bad)
    assert len(calls) == 2 and result.kept_raw and "감가상각 비" in result.text


def test_CORR4_the_parser_stops_at_the_notes_and_still_reads_googles_layout(tmp_path):
    from lecturehub.parsers import parse_file

    result = correct.correct_text(RAW, "수문학", "2026-11-27", "", _fixed)
    path = tmp_path / "x (교정).txt"
    correct.write(path, correct.document(result, model="cli:sonnet", slides_used=[], source_name="x.txt"))
    data = path.read_bytes()
    assert data.startswith(codecs.BOM_UTF8) and b"\r\n" in data
    text = data.decode("utf-8-sig")
    assert NOTES_MARKER in text and "숫자가 잘 안 들림" in text
    parsed = parse_file(path)
    assert parsed.engine == "gemini_transcribe"
    words = " ".join(s.text for s in parsed.segments)
    assert "유형자산처분이익" in words and "숫자가 잘 안 들림" not in words and "교정" not in words


def test_CORR5_settings_default_to_claude_code_and_reject_unknown(monkeypatch, tmp_path):
    from lecturehub.core import settings

    monkeypatch.setattr(settings, "load", dict)
    assert settings.correct_backend() == "cli"
    with pytest.raises(ValueError):
        settings.set_correct_backend("gpt")
    assert {"cli", "api", "off"} <= set(settings.CORRECT_BACKENDS)


def test_CORR6_anthropic_key_is_a_connection():
    from lecturehub.core import connections

    assert connections.PROVIDERS["anthropic"]["env"] == "ANTHROPIC_API_KEY"


@pytest.mark.skipif(not shutil.which("ffprobe"), reason="ffprobe required")
def test_CORR7_corrected_copy_is_registered_beside_the_raw_one_and_used(tmp_path):
    from test_app_ingest import make_session

    from lecturehub.core import db
    from lecturehub.index import app_ingest, correct_job, lectures

    root = tmp_path
    (root / "_lecturehub" / "out").mkdir(parents=True)
    with closing(db.connect(root / "_lecturehub" / "lecturehub.sqlite")) as connection:
        db.migrate(connection)
        connection.execute("INSERT INTO Course VALUES ('su','SU','구조역학','구조역학','26-2')")
        connection.execute("INSERT INTO Schedule (course_id,weekday,start,end,id) VALUES ('su',1,?,?,'s1')",
                           (10 * 3_600_000, 12 * 3_600_000))
        linked = app_ingest.link_recording(connection, make_session(tmp_path, "구조역학", "2026-09-29T10:05:00+09:00"))
        raw = root / "_lecturehub" / "out" / "합성.txt"
        raw.write_bytes(codecs.BOM_UTF8 + RAW.replace("\n", "\r\n").encode("utf-8"))
        google = app_ingest.register_job_transcript(connection, {
            "job_id": "g", "state": "done", "audio": linked["master"], "provider": "gemini_transcribe",
            "output": str(raw)})
        raw_path = connection.execute("SELECT source_file FROM Transcript WHERE id=?",
                                      (google["transcript_id"],)).fetchone()[0]
        before = Path(raw_path).read_bytes()
        with pytest.raises(correct.CorrectionError):  # nothing could be corrected: no "(교정)" copy is made
            correct_job.run(connection, root, google["transcript_id"], ask=lambda _p: "")
        assert not list(root.rglob("*(교정)*"))
        out = correct_job.run(connection, root, google["transcript_id"], ask=_fixed)
        connection.commit()
        assert out["state"] == "done" and out["registered"]["engine"] == "corrected"
        assert Path(raw_path).read_bytes() == before  # AGENTS §2.2: the raw transcript is untouched
        used = lectures.in_use(connection, linked["lecture_id"])
        assert used["transcript_id"] == out["registered"]["transcript_id"]
        corrected = out["output"]
        assert corrected.endswith("(교정).txt") and "전사본" in corrected
        assert correct_job.run(connection, root, google["transcript_id"], ask=_fixed)["state"] == "already"
        with pytest.raises(correct.CorrectionError):
            correct_job.run(connection, root, out["registered"]["transcript_id"], ask=_fixed)
        state = json.loads(next((root / "_lecturehub" / "jobs_correct").glob("*/state.json")).read_text("utf-8"))
        assert state["output"] == corrected and state["source_transcript"]["id"] == google["transcript_id"]
