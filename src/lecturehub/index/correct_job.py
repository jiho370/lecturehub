"""Correct one registered transcript with Sonnet and register the corrected copy (user 2026-11-28).

Lives in ``index`` because it reads the library; the text work is ``transcription.correct``, which never opens
the database (D-050).
"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from lecturehub.transcription.correct import (
    API_MODEL,
    CLI_MODEL,
    CorrectionError,
    ask_api,
    ask_cli,
    correct_text,
    document,
    job_state,
    material_text,
    write,
    write_state,
)


def _done_before(root: Path, transcript_id: str) -> dict | None:
    from lecturehub.transcription.providers import provider
    from lecturehub.transcription.store import app_dir, read_json

    base = app_dir(root) / provider("claude_correct").job_folder
    for folder in sorted(base.iterdir(), reverse=True) if base.is_dir() else []:
        state = read_json(folder / "state.json", {}) or {}
        if (state.get("source_transcript") or {}).get("id") == transcript_id and state.get("state") == "done":
            return state
    return None


def run(connection, root: Path, transcript_id: str, *, backend: str = "cli", model: str | None = None,
        ask: Callable[[str], str] | None = None, log: Callable[[str], None] = lambda _m: None,
        again: bool = False) -> dict:
    """Correct one registered transcript and register the corrected copy (the caller commits)."""
    from lecturehub.core.ids import new_ulid
    from lecturehub.transcription.providers import provider
    from lecturehub.transcription.store import app_dir

    from . import app_ingest, note_pack

    row = connection.execute(
        "SELECT t.id, t.lecture_id, t.engine, t.source_file, m.path FROM Transcript t "
        "LEFT JOIN MediaAsset m ON m.id = t.media_id WHERE t.id = ?", (transcript_id,)).fetchone()
    if row is None:
        raise CorrectionError("없는 전사본입니다")
    _tid, lecture_id, engine, source_file, audio = row
    if engine == "corrected":
        raise CorrectionError("교정본을 다시 교정하지 않습니다")
    if not source_file or not Path(source_file).is_file():
        raise CorrectionError("전사본 파일이 없습니다")
    if not audio:
        raise CorrectionError("녹음과 연결되지 않은 전사본은 아직 교정본으로 등록할 수 없습니다")
    previous = None if again else _done_before(root, transcript_id)
    if previous:
        return {"state": "already", "output": previous.get("output"), "job_id": previous.get("job_id")}
    pack = note_pack.pack(connection, root, lecture_id)
    text = Path(source_file).read_text(encoding="utf-8-sig")
    if backend not in ("cli", "api"):
        raise CorrectionError("교정 방식은 cli 또는 api입니다")
    model = model or (CLI_MODEL if backend == "cli" else API_MODEL)
    if ask is None:
        ask = (lambda p: ask_cli(p, model)) if backend == "cli" else (lambda p: ask_api(p, model))
    slides, used = material_text(pack, text, ask=ask)
    result = correct_text(text, pack["course"], pack["date"], slides, ask, log)
    if result.chunks and len(result.kept_raw) == result.chunks:  # a copy equal to the raw one would replace it in use
        raise CorrectionError("교정하지 못했습니다. " + result.kept_raw[0].rsplit("|", 1)[-1].strip())
    out_dir = app_dir(root) / "out"
    output, n = out_dir / f"{Path(source_file).stem} (교정).txt", 2
    while output.exists():
        output, n = out_dir / f"{Path(source_file).stem} (교정 {n}).txt", n + 1
    label = f"{backend}:{model}"
    write(output, document(result, model=label, slides_used=used, source_name=Path(source_file).name))
    job_id = new_ulid()
    folder = app_dir(root) / provider("claude_correct").job_folder / job_id
    state = job_state(job_id, audio=audio, output=output, model=label,
                      source={"id": transcript_id, "engine": engine, "path": source_file},
                      result=result, slides_used=used)
    write_state(folder, state)
    registered = app_ingest.register_job_transcript(connection, state)
    if state.pop("_paths_changed", False):
        write_state(folder, state)
    return {"state": "done", "job_id": job_id, "output": state["output"], "chunks": result.chunks,
            "notes": len(result.notes), "kept_raw": result.kept_raw, "materials": used, "model": label,
            "registered": registered}
