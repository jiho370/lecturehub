"""Transcript correction with Claude Sonnet, slides beside it (user 2026-11-28).

User: "전사된거 그대로 저장하는게 아니라, 강의자료 보고 sonnet으로 한번 교정하고 저장" — "다 고쳐도됨. 다만 밑에
주석으로 애매한건 기록해두는걸로" — "api cli둘다 가능하게 선택할 수 있게".

The raw transcript is never changed (AGENTS §2.2): the corrected text is a new transcript of the same recording,
engine ``corrected``, saved as ``yy.M.d 과목 (교정).txt`` in 전사본\\<과목> and registered like a job output, so it
becomes the transcript in use (lectures.ENGINE_RANK) and the raw one stays beside it.

Anything may be corrected (terms, numbers, names, spacing); what the model was unsure of goes under
``NOTES_MARKER`` at the bottom (the parser stops there). Guards against a model that rewrites instead of
correcting: every time line must come back unchanged and in order, and a chunk's length must stay near the
original — otherwise that chunk keeps the raw words and a note says so.

Backends: ``cli`` (Claude Code ``claude -p``, the user's subscription, no tools) or ``api`` (Anthropic Messages
API with the key in the credential store). Text only; no sound leaves the machine.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from lecturehub.core.claude_code import find_claude, parse_envelope
from lecturehub.parsers._blocks import NOTES_MARKER

NOTES_SPLIT = "<<<주석>>>"
CHUNK_CHARS = 4500   # 9000 Korean characters overran 16k output tokens (2026-11-29, a full lecture)
MATERIAL_CHARS = 30000
LENGTH_RANGE = (0.75, 1.3)
CLI_MODEL = "sonnet"
API_MODEL = "claude-sonnet-5-5"
API_URL = "https://api.anthropic.com/v1/messages"
API_MAX_TOKENS = 32000
TIMEOUT_S = 900
_STAMP = re.compile(r"^\s*(?:\d{1,2}:)?\d{1,2}:\d{2}\s*$")
CREATE_NO_WINDOW = 0x08000000
BELOW_NORMAL_PRIORITY = 0x00004000


class CorrectionError(RuntimeError):
    pass


# ------------------------------------------------------------------ text pieces
def blocks(text: str) -> list[tuple[str, list[str]]]:
    """[(time line, body lines)] of a timed transcript; text before the first time line is kept as ("", lines)."""
    out: list[tuple[str, list[str]]] = []
    for line in text.lstrip("﻿").splitlines():
        if line.strip() == NOTES_MARKER:
            break
        if _STAMP.match(line):
            out.append((line.strip(), []))
        elif out:
            out[-1][1].append(line)
        elif line.strip():
            out.append(("", [line]))
    return out


def chunks(text: str, size: int = CHUNK_CHARS) -> list[list[tuple[str, list[str]]]]:
    groups, current, length = [], [], 0
    for block in blocks(text):
        block_len = len(block[0]) + sum(len(x) + 1 for x in block[1])
        if current and length + block_len > size:
            groups.append(current)
            current, length = [], 0
        current.append(block)
        length += block_len
    if current:
        groups.append(current)
    return groups


def render(group: list[tuple[str, list[str]]]) -> str:
    lines = []
    for stamp, body in group:
        if stamp:
            lines.append(stamp)
        lines.extend(body)
    return "\n".join(lines).strip("\n")


def stamps(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if _STAMP.match(line)]


def _letters(text: str) -> int:
    return len(re.sub(r"\s+", "", "\n".join(line for line in text.splitlines() if not _STAMP.match(line))))


# ------------------------------------------------------------------ slides
def _pdf_pages(path: Path, first: int | None = None, last: int | None = None) -> list[str]:
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(str(path))
    try:
        count = len(pdf)
        lo = max(1, first or 1)
        hi = min(count, last or count)
        out = []
        for number in range(lo, hi + 1):
            page = pdf[number - 1]
            textpage = page.get_textpage()
            out.append(textpage.get_text_range().replace("\r\n", "\n").replace("\r", "\n"))
            textpage.close()
            page.close()
        return out
    finally:
        pdf.close()


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[가-힣A-Za-z]{2,}", text)}


_NOT_SLIDES = re.compile(r"정리본|강의노트|실습노트")


def _excerpt(transcript: str, size: int = 2500) -> str:
    """The start is roll call and notices: take a piece from the start and one from the middle."""
    middle = len(transcript) // 2
    return transcript[:size] + "\n…\n" + transcript[middle:middle + size]


def _titles(pages: list[str], size: int = 700) -> str:
    """Each page's first line, repeats dropped: what the deck covers, cheaper than its text."""
    seen: list[str] = []
    for page in pages:
        line = next((x.strip() for x in page.splitlines() if x.strip()), "")[:60]
        if line and line not in seen:
            seen.append(line)
    return " / ".join(seen)[:size]


def pick_prompt(course: str, day: str, transcript: str, candidates: list[tuple[Path, str]]) -> str:
    listing = "\n".join(f"{n}. {path.name}\n   쪽 제목: {head}" for n, (path, head) in enumerate(candidates, 1))
    return (f"{course} {day} 수업 전사의 일부와, 이 과목 폴더에 있는 PDF 목록(파일마다 앞부분)이다.\n"
            "이 수업에서 교수가 보며 설명한 강의자료(슬라이드)를 최대 2개 골라라. 슬라이드가 영어여도 내용으로 판단한다.\n"
            "맞는 것이 없으면 0. 마지막 줄에 번호만 쉼표로 쓴다(예: 3 또는 3,4 또는 0).\n\n"
            f"[전사 일부]\n{_excerpt(transcript)}\n\n[PDF 목록]\n{listing}\n")


def material_text(pack: dict, transcript: str, limit: int = MATERIAL_CHARS,
                  ask: Callable[[str], str] | None = None) -> tuple[str, list[str]]:
    """Slide text for the prompt and the files it came from. Linked materials (with their pages) first; else the
    model picks up to two course-folder PDFs from their names and page titles (slides are often English while the
    transcript is Korean, so word overlap picked an exam answer sheet: 2026-11-29); without a model, word overlap.
    Empty when there is none."""
    used, parts = [], []
    for item in pack.get("materials_linked") or []:
        path = Path(item.get("path") or "")
        if path.suffix.lower() != ".pdf" or not path.is_file():
            continue
        first, last = (item.get("pages") or [None, None])[:2]
        try:
            pages = _pdf_pages(path, first, last)
        except Exception:  # noqa: BLE001, S112 - an unreadable PDF is simply not used
            continue
        parts.append(f"[{path.name}]\n" + "\n".join(pages))
        used.append(str(path))
    if not parts:
        texts = []
        for name in pack.get("materials_in_course_folder") or []:
            path = Path(name)
            if path.suffix.lower() != ".pdf" or not path.is_file() or _NOT_SLIDES.search(path.name):
                continue
            try:
                texts.append((path, _pdf_pages(path)))
            except Exception:  # noqa: BLE001, S112 - an unreadable PDF is not a candidate
                continue
        chosen = []
        if ask is not None and texts:
            try:
                answer = ask(pick_prompt(pack.get("course", ""), pack.get("date", ""), transcript,
                                         [(path, _titles(pages)) for path, pages in texts]))
                last = next((x for x in reversed(answer.strip().splitlines()) if x.strip()), "")  # it may explain first
                numbers = [int(n) for n in re.findall(r"\d+", last)[:2]]
                chosen = [texts[n - 1] for n in numbers if 1 <= n <= len(texts)]
            except (CorrectionError, ValueError):
                chosen = []
        else:
            spoken = _words(transcript)
            scored = sorted(((len(_words("\n".join(pages)) & spoken), path, pages) for path, pages in texts),
                            key=lambda item: -item[0])
            chosen = [(path, pages) for score, path, pages in scored[:1] if score > 0]
        for path, pages in chosen:
            parts.append(f"[{path.name}]\n" + "\n".join(pages))
            used.append(str(path))
    text = "\n\n".join(parts)
    return text[:limit], used


# ------------------------------------------------------------------ prompt and answer
def prompt_for(course: str, day: str, slides: str, piece: str) -> str:
    slides_part = slides.strip() or "(이 수업에 연결된 강의자료가 없습니다. 문맥만으로 교정하세요.)"
    return f"""너는 대학 강의 녹음 전사본의 교정자다. 과목: {course}, 수업 날짜: {day}.
[강의자료]는 이 수업의 슬라이드 글이다. [전사 조각]은 음성 인식 결과라 잘못 들린 말이 섞여 있다.

할 일: [전사 조각]의 잘못 들린 말을 바로잡는다. 용어·숫자·이름·띄어쓰기·문장 부호 무엇이든 고쳐도 된다.
강의자료와 앞뒤 문맥을 근거로 삼는다.

지킬 것:
1. 시각 줄(예: 01:03:28)은 한 글자도 바꾸지 않고, 개수와 순서도 그대로 둔다. 각 시각 아래 말은 그 자리에서만 고친다.
2. 요약하거나 빼거나 하지 않은 말을 보태지 않는다. 구어체(어, 그렇지?, 자 등)와 말한 순서는 그대로 둔다.
3. 강의자료와 말한 내용이 달라도 교수가 그렇게 말했으면 말한 대로 둔다(잘못 들린 것만 고친다).
4. 확신이 없는 교정은 가장 그럴듯하게 고치되 주석에 적는다. 전혀 알아들을 수 없는 곳은 원문 그대로 두고 주석에 적는다.

출력: 교정한 전사 조각 전체를 그대로 쓰고, 마지막에 `{NOTES_SPLIT}` 한 줄을 쓴 뒤
한 줄에 하나씩 `- 시각 | 원문 → 교정 | 왜 애매한지` 를 적는다. 애매한 곳이 없으면 `{NOTES_SPLIT}` 뒤를 비운다.
다른 말(설명·인사·코드펜스)은 쓰지 않는다.

[강의자료]
{slides_part}

[전사 조각]
{piece}
"""


def split_answer(answer: str) -> tuple[str, list[str]]:
    text = answer.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-z]*\n?|\n?```$", "", text).strip()
    body, _, notes = text.partition(NOTES_SPLIT)
    lines = [ln.strip() for ln in notes.splitlines() if ln.strip()]
    return body.strip("\n"), [ln if ln.startswith("- ") else f"- {ln.lstrip('-* ')}" for ln in lines]


def check(original: str, corrected: str) -> str | None:
    """Why this corrected chunk cannot be used, or None."""
    if stamps(original) != stamps(corrected):
        return "시각 줄이 원문과 달라짐"
    before, after = _letters(original), _letters(corrected)
    if before and not (LENGTH_RANGE[0] <= after / before <= LENGTH_RANGE[1]):
        return f"글자 수가 원문의 {after / before:.0%}로 바뀜(요약·덧붙임 의심)"
    return None


# ------------------------------------------------------------------ backends
def ask_cli(prompt: str, model: str = CLI_MODEL, timeout: int = TIMEOUT_S) -> str:
    """Claude Code without tools, MCP or a saved session; the prompt goes in on stdin (too long for a command line)."""
    exe = find_claude()
    if not exe:
        raise CorrectionError("Claude Code(claude.exe)를 찾지 못했습니다. LECTUREHUB_CLAUDE_EXE로 경로를 지정하세요")
    args = [exe, "-p", "--model", model, "--output-format", "json", "--tools", "", "--no-session-persistence",
            "--strict-mcp-config"]
    flags = CREATE_NO_WINDOW | BELOW_NORMAL_PRIORITY if os.name == "nt" else 0
    try:
        done = subprocess.run(args, input=prompt, capture_output=True, encoding="utf-8", errors="replace",
                              timeout=timeout, creationflags=flags, check=False)
    except subprocess.TimeoutExpired as exc:
        raise CorrectionError(f"Claude가 {timeout // 60}분 안에 끝내지 못했습니다") from exc
    except OSError as exc:
        raise CorrectionError(f"Claude를 실행하지 못했습니다: {exc}") from exc
    envelope = parse_envelope(done.stdout)
    if not envelope.get("ok"):
        raise CorrectionError(envelope.get("error") or (done.stderr or "").strip()[-200:] or "Claude 실행 실패")
    return envelope["text"]


def load_api_key() -> str:
    from lecturehub.core import connections

    key = connections.key_for("anthropic")
    if not key:
        raise CorrectionError("Anthropic API 키가 없습니다. 설정 → 연결에서 Anthropic 키를 넣어 주세요")
    return key


def ask_api(prompt: str, model: str = API_MODEL, timeout: int = TIMEOUT_S, key: str | None = None) -> str:
    import httpx

    key = key or load_api_key()
    try:
        response = httpx.post(API_URL, timeout=timeout, headers={
            "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": model, "max_tokens": API_MAX_TOKENS, "messages": [{"role": "user", "content": prompt}]})
    except httpx.HTTPError as exc:
        raise CorrectionError(f"Anthropic API에 연결하지 못했습니다: {type(exc).__name__}") from exc
    if response.status_code != 200:
        try:
            message = response.json().get("error", {}).get("message", "")
        except ValueError:
            message = ""
        raise CorrectionError(f"Anthropic API 오류 {response.status_code}: {message[:200]}")
    data = response.json()
    if data.get("stop_reason") == "max_tokens":
        raise CorrectionError("답이 길이 한도에서 잘렸습니다")
    return "".join(part.get("text", "") for part in data.get("content", []) if part.get("type") == "text")


# ------------------------------------------------------------------ the whole transcript
@dataclass
class Result:
    text: str
    notes: list[str] = field(default_factory=list)
    kept_raw: list[str] = field(default_factory=list)   # time ranges left as they were, with the reason
    chunks: int = 0


def correct_text(text: str, course: str, day: str, slides: str, ask: Callable[[str], str],
                 log: Callable[[str], None] = lambda _m: None) -> Result:
    groups = chunks(text)
    out, notes, kept = [], [], []
    for number, group in enumerate(groups, 1):
        original = render(group)
        span = f"{group[0][0] or '처음'}~{group[-1][0] or ''}".rstrip("~")
        log(f"교정 {number}/{len(groups)} ({span})")
        reason = None
        for _attempt in range(2):
            try:
                body, piece_notes = split_answer(ask(prompt_for(course, day, slides, original)))
            except CorrectionError as exc:
                reason = str(exc)
                continue
            reason = check(original, body)
            if reason is None:
                out.append(body)
                notes += piece_notes
                break
        else:
            out.append(original)
            kept.append(f"- {span} | 교정하지 못해 원문 그대로 둠 | {reason}")
    return Result("\n".join(out), notes, kept, len(groups))


def document(result: Result, *, model: str, slides_used: list[str], source_name: str) -> str:
    """The corrected transcript as written to disk (Google's layout: BOM + CRLF is added by ``write``)."""
    lines = [result.text.rstrip(), "", NOTES_MARKER,
             f"원본: {source_name} · 교정: {model} · 강의자료: "
             + (", ".join(Path(p).name for p in slides_used) or "없음(문맥만으로 교정)"),
             "애매해서 짐작으로 고친 곳(시각 | 원문 → 교정 | 이유):"]
    lines += result.notes or ["- 없음"]
    if result.kept_raw:
        lines += ["교정하지 못하고 원문으로 남긴 구간:", *result.kept_raw]
    return "\n".join(lines) + "\n"


def write(path: Path, content: str) -> None:
    """UTF-8 with BOM and CRLF: what the Google transcript files look like, so the parser reads it the same way."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(b"\xef\xbb\xbf" + content.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8"))
    tmp.replace(path)


def job_state(job_id: str, *, audio: str, output: Path, model: str, source: dict, result: Result,
              slides_used: list[str]) -> dict:
    return {"job_id": job_id, "provider": "claude_correct", "state": "done", "audio": audio,
            "outputs": [str(output)], "output": str(output), "created_at": int(time.time() * 1000),
            "preset": {"model": model}, "source_transcript": source, "materials": slides_used,
            "notes": len(result.notes), "kept_raw": result.kept_raw, "chunks": []}


def write_state(folder: Path, state: dict) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / "state.tmp"
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(folder / "state.json")

