"""
Tests for LLM-based subtitle language detection and best-effort renaming.

Covers:
  - dialogue sampling (non-empty lines, no SRT index/timestamp noise, spread)
  - response parsing (tolerates quotes/code fences/punctuation, else None)
  - LLM mocked: "fr" → renamed to .fr.srt ; invalid/error → name kept, no crash
  - filename tag detection for whisper_*/extracted.* conventions
"""

import os

import pytest

from app.services import language_detect_service as lds


# ─── Fixtures / helpers ─────────────────────────────────────────────────────

def _make_srt(text_lines):
    """Build a small SRT string from dialogue lines (interleaved with noise)."""
    lines = []
    for i, text in enumerate(text_lines, 1):
        lines.append(str(i))
        lines.append(f"00:00:{i:02d},000 --> 00:00:{i:02d},500")
        lines.append(text)
        lines.append("")
    return "\n".join(lines)


def _fake_llm(result):
    async def _fake(system_prompt: str, user_prompt: str) -> str:
        if isinstance(result, Exception):
            raise result
        return result
    return _fake


@pytest.mark.asyncio
async def test_detect_returns_fr_when_llm_says_fr(tmp_path, monkeypatch):
    """Mocked LLM answering 'fr' → detection returns 'fr'."""
    monkeypatch.setattr(lds, "_call_llm", _fake_llm("fr"))
    content = _make_srt(["Bonjour tout le monde", "Comment ça va ?", "À bientôt !"])
    assert await lds.detect_language_from_subtitles(content) == "fr"


@pytest.mark.asyncio
async def test_detect_returns_none_on_invalid_answer(tmp_path, monkeypatch):
    monkeypatch.setattr(lds, "_call_llm", _fake_llm("français"))
    content = _make_srt(["Bonjour tout le monde"])
    assert await lds.detect_language_from_subtitles(content) is None


@pytest.mark.asyncio
async def test_detect_returns_none_on_llm_error(tmp_path, monkeypatch):
    """A raising LLM must never propagate — detection degrades to None."""
    monkeypatch.setattr(lds, "_call_llm", _fake_llm(RuntimeError("boom")))
    content = _make_srt(["Bonjour tout le monde"])
    assert await lds.detect_language_from_subtitles(content) is None


@pytest.mark.asyncio
async def test_detect_returns_none_without_dialogue(monkeypatch):
    """No dialogue lines → no LLM call, returns None."""
    called = []
    async def _fake(system_prompt, user_prompt):
        called.append(True)
        return "fr"
    monkeypatch.setattr(lds, "_call_llm", _fake)
    content = "1\n00:00:01,000 --> 00:00:02,000\n\n2\n00:00:02,000 --> 00:00:03,000\n\n"
    assert await lds.detect_language_from_subtitles(content) is None
    assert called == []


# ─── Sampling ───────────────────────────────────────────────────────────────

def test_sample_dialogue_lines_excludes_index_and_timestamps():
    content = _make_srt(["One", "Two", "Three", "Four"])
    sampled = lds.sample_dialogue_lines(content)
    assert sampled == ["One", "Two", "Three", "Four"]


def test_sample_dialogue_lines_skips_empty_and_noise_lines():
    content = (
        "1\n00:00:01,000 --> 00:00:02,000\nHello\n\n"
        "2\n00:00:02,000 --> 00:00:03,000\n\n"          # empty dialogue line
        "3\n00:00:03,000 --> 00:00:04,000\nWorld\n"
    )
    sampled = lds.sample_dialogue_lines(content)
    assert sampled == ["Hello", "World"]


def test_sample_dialogue_lines_spreads_sample_across_text():
    content = _make_srt([f"Line {i}" for i in range(100)])
    sampled = lds.sample_dialogue_lines(content, sample_size=10)
    assert len(sampled) == 10
    assert sampled[0] == "Line 0"
    assert sampled[-1] == "Line 90"  # evenly spread, not the last line
    # The sample must be spread over the whole file, not all from the start.
    assert any("9" in s for s in sampled)


def test_sample_dialogue_lines_returns_empty_when_no_dialogue():
    assert lds.sample_dialogue_lines("1\n00:00:01,000 --> 00:00:02,000\n\n") == []
    assert lds.sample_dialogue_lines("") == []


def test_sample_dialogue_lines_respects_small_sample_size():
    content = _make_srt([f"Line {i}" for i in range(50)])
    sampled = lds.sample_dialogue_lines(content, sample_size=5)
    assert len(sampled) == 5


# ─── Response parsing ───────────────────────────────────────────────────────

def test_parse_language_response_accepts_plain_code():
    assert lds.parse_language_response("fr") == "fr"
    assert lds.parse_language_response("EN") == "en"


def test_parse_language_response_tolerates_whitespace_quotes_fences():
    assert lds.parse_language_response("  fr  ") == "fr"
    assert lds.parse_language_response('"fr"') == "fr"
    assert lds.parse_language_response("'es'") == "es"
    assert lds.parse_language_response("```fr```") == "fr"
    assert lds.parse_language_response("```text\nfr\n```") == "fr"
    assert lds.parse_language_response("fr.") == "fr"


def test_parse_language_response_rejects_non_codes():
    assert lds.parse_language_response("français") is None
    assert lds.parse_language_response("") is None
    assert lds.parse_language_response(None) is None
    assert lds.parse_language_response("the language is french") is None
    assert lds.parse_language_response("fr en") is None
    assert lds.parse_language_response("f") is None
    assert lds.parse_language_response("frr") is None


# ─── Filename tag detection ─────────────────────────────────────────────────

def test_filename_language_tag_whisper_convention():
    assert lds._filename_language_tag("/x/whisper_fr.srt") == "fr"
    assert lds._filename_language_tag("/x/whisper_und.srt") == "und"
    assert lds._filename_language_tag("whisper_ENG.srt") == "eng"


def test_filename_language_tag_dot_convention():
    assert lds._filename_language_tag("/x/extracted.eng.srt") == "eng"
    assert lds._filename_language_tag("/x/extracted.und.srt") == "und"
    assert lds._filename_language_tag("/x/Movie.Name.fr.srt") == "fr"
    assert lds._filename_language_tag("/x/transcription.srt") == "und"
    # The scanner treats any 2-3 letter token before .srt as a language tag,
    # so foo.bar.srt is seen as tagged "bar" (existing project behavior).
    assert lds._filename_language_tag("/x/foo.bar.srt") == "bar"


# ─── Renaming ───────────────────────────────────────────────────────────────

def test_rename_whisper_unknown_to_detected(tmp_path):
    src = tmp_path / "whisper_und.srt"
    src.write_text("1\n00:00:01,000 --> 00:00:02,000\nBonjour\n", encoding="utf-8")
    new_path = lds.rename_subtitle_with_language(str(src), "fr")
    assert new_path == str(tmp_path / "whisper.fr.srt")
    assert not src.exists()
    assert os.path.isfile(new_path)


def test_rename_extracted_unknown_to_detected(tmp_path):
    src = tmp_path / "extracted.und.srt"
    src.write_text("1\n00:00:01,000 --> 00:00:02,000\nHola\n", encoding="utf-8")
    new_path = lds.rename_subtitle_with_language(str(src), "es")
    assert new_path == str(tmp_path / "extracted.es.srt")
    assert not src.exists()
    assert os.path.isfile(new_path)


def test_rename_does_not_overwrite_existing(tmp_path):
    src = tmp_path / "whisper_und.srt"
    src.write_text("bonjour", encoding="utf-8")
    target = tmp_path / "whisper.fr.srt"
    target.write_text("already here", encoding="utf-8")
    new_path = lds.rename_subtitle_with_language(str(src), "fr")
    assert new_path is None
    assert src.exists()
    assert target.read_text(encoding="utf-8") == "already here"


def test_rename_rejects_invalid_language(tmp_path):
    src = tmp_path / "whisper_und.srt"
    src.write_text("bonjour", encoding="utf-8")
    assert lds.rename_subtitle_with_language(str(src), "frr") is None
    assert lds.rename_subtitle_with_language(str(src), "") is None
    assert src.exists()


# ─── Integration: maybe_detect_and_rename ───────────────────────────────────

@pytest.mark.asyncio
async def test_maybe_detect_and_rename_renames_to_dot_fr(tmp_path, monkeypatch):
    """LLM says 'fr' → whisper_und.srt becomes whisper.fr.srt."""
    monkeypatch.setattr(lds, "_call_llm", _fake_llm("fr"))
    src = tmp_path / "whisper_und.srt"
    src.write_text("1\n00:00:01,000 --> 00:00:02,000\nBonjour le monde\n", encoding="utf-8")

    new_path = await lds.maybe_detect_and_rename(str(src))
    assert new_path == str(tmp_path / "whisper.fr.srt")
    assert not src.exists()
    assert os.path.isfile(new_path)


@pytest.mark.asyncio
async def test_maybe_detect_and_rename_invalid_keeps_name(tmp_path, monkeypatch):
    """LLM returns an invalid answer → the file keeps its current name."""
    monkeypatch.setattr(lds, "_call_llm", _fake_llm("not-a-language"))
    src = tmp_path / "extracted.und.srt"
    src.write_text("1\n00:00:01,000 --> 00:00:02,000\nHola\n", encoding="utf-8")

    new_path = await lds.maybe_detect_and_rename(str(src))
    assert new_path is None
    assert src.exists()
    assert os.path.basename(str(src)) == "extracted.und.srt"


@pytest.mark.asyncio
async def test_maybe_detect_and_rename_llm_error_keeps_name(tmp_path, monkeypatch):
    """A failing LLM must not crash nor rename — best-effort contract."""
    monkeypatch.setattr(lds, "_call_llm", _fake_llm(RuntimeError("timeout")))
    src = tmp_path / "whisper_und.srt"
    src.write_text("1\n00:00:01,000 --> 00:00:02,000\nBonjour\n", encoding="utf-8")

    new_path = await lds.maybe_detect_and_rename(str(src))
    assert new_path is None
    assert src.exists()
    assert os.path.basename(str(src)) == "whisper_und.srt"


@pytest.mark.asyncio
async def test_maybe_detect_and_rename_skips_known_language(tmp_path, monkeypatch):
    """A file already carrying a language tag is left untouched."""
    called = []
    async def _fake(system_prompt, user_prompt):
        called.append(True)
        return "en"
    monkeypatch.setattr(lds, "_call_llm", _fake)
    src = tmp_path / "extracted.eng.srt"
    src.write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n", encoding="utf-8")

    new_path = await lds.maybe_detect_and_rename(str(src))
    assert new_path is None
    assert src.exists()
    assert called == []  # no LLM call at all for a known-tag file


@pytest.mark.asyncio
async def test_maybe_detect_and_rename_missing_file_returns_none(monkeypatch):
    called = []
    async def _fake(system_prompt, user_prompt):
        called.append(True)
        return "fr"
    monkeypatch.setattr(lds, "_call_llm", _fake)
    assert await lds.maybe_detect_and_rename("/no/such/file.srt") is None
    assert await lds.maybe_detect_and_rename(None) is None
    assert called == []
