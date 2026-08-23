"""
Language detection for unknown-language subtitle files.

When Whisper runs in generic/unknown mode (``whisper_und.srt``) or an embedded
subtitle track carries no language tag (``extracted.und.srt``), the resulting
file cannot be named with the standard ``<base>.<lang>.srt`` convention that
:func:`~app.services.scanner_service.parse_subtitle_filename` understands.

This module samples a handful of dialogue lines from the SRT and asks an
OpenAI-compatible LLM to identify the language, then best-effort renames the
file to ``<base>.<lang>.srt`` (e.g. ``whisper.fr.srt``).

Design rules:
  - Everything is *best-effort*: a failed or slow LLM call, an unreadable file
    or a rename error must never break the surrounding workflow. Every public
    entry point returns ``None`` instead of raising.
  - The LLM is reached through :class:`OpenAIProvider` from ``llm_provider``,
    which already enforces ``allow_redirects=False`` and the anti-DNS-rebinding
    destination check (``_assert_safe_llm_destination``).
  - A short timeout (~20s) bounds the whole LLM round-trip.
"""

import asyncio
import os
import re
from typing import List, Optional

from app.core.config import settings
from app.core.logging import get_logger
from app.services.llm_provider import Message, OpenAIProvider
from app.services.scanner_service import parse_subtitle_filename

logger = get_logger(__name__)

# ─── Tunables ────────────────────────────────────────────────────────────────

SAMPLE_SIZE = 10            # ~10 dialogue lines sampled for language detection
LLM_TIMEOUT_SECONDS = 20.0  # hard cap on the whole LLM round-trip

# Whisper files use an underscore separator: whisper_und.srt / whisper_fr.srt.
# This regex lets us read the real language tag even though the scanner's
# parse_subtitle_filename (dot-separated convention) would report "und" for
# every whisper_* file.
_WHISPER_FILENAME_RE = re.compile(
    r"^whisper_([a-z]{2,3}(?:-[a-zA-Z]{2,4})?)\.srt$",
    re.IGNORECASE,
)

# Trailing markers that mean "unknown / generic language" in a file base name.
# These are stripped before appending the detected tag so we land on
# <base>.<lang>.srt instead of <base>.<unknown>.<lang>.srt.
_UNKNOWN_SUFFIXES = (
    "_und", ".und",
    "_transcription", ".transcription",
    "_unknown", ".unknown",
)

# SRT structural lines to skip while sampling dialogue:
#   - integer cue indices ("1", "2", …)
#   - timestamp cue lines ("00:00:01,000 --> 00:00:04,500")
_INDEX_LINE_RE = re.compile(r"^\d+$")
_TIMESTAMP_LINE_RE = re.compile(
    r"^\d{1,2}:\d{2}:\d{2}[,.]\d{3}\s*-->\s*\d{1,2}:\d{2}:\d{2}[,.]\d{3}$"
)

_LANG_CODE_RE = re.compile(r"^([a-z]{2})$", re.IGNORECASE)


# ─── Sampling ────────────────────────────────────────────────────────────────

def sample_dialogue_lines(content: str, sample_size: int = SAMPLE_SIZE) -> List[str]:
    """Extract up to `sample_size` non-empty dialogue lines spread across content.

    Filters out SRT structural lines (cue indices and timestamp ranges) so only
    actual subtitle text is passed to the LLM. The sample is evenly spread over
    the whole file so the detected language is not biased toward the beginning
    or end of the movie. Returns an empty list when there is no dialogue at all.
    """
    if sample_size < 1:
        sample_size = SAMPLE_SIZE

    dialogue: List[str] = []
    for raw_line in content.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if _INDEX_LINE_RE.fullmatch(stripped):
            continue
        if _TIMESTAMP_LINE_RE.fullmatch(stripped) or "-->" in stripped:
            continue
        dialogue.append(stripped)

    if not dialogue:
        return []

    if len(dialogue) <= sample_size:
        return dialogue

    # Evenly spaced indices across the whole dialogue list (deterministic).
    step = len(dialogue) / sample_size
    picked: List[str] = []
    seen = set()
    for i in range(sample_size):
        idx = int(i * step)
        if idx not in seen and idx < len(dialogue):
            seen.add(idx)
            picked.append(dialogue[idx])
    return picked


# ─── Response parsing ────────────────────────────────────────────────────────

def parse_language_response(raw: Optional[str]) -> Optional[str]:
    """Parse the LLM's answer into a lowercase 2-letter ISO-639-1 code.

    Tolerates whitespace, surrounding quotes and markdown code fences, as well
    as a single trailing punctuation character (e.g. ``"fr."``). Anything that
    does not reduce to exactly two lowercase letters is rejected (returns None).
    """
    if not raw:
        return None

    text = str(raw).strip()
    # Strip optional markdown code fences: ```fr``` / ```text\nfr\n```
    if text.startswith("```"):
        text = text[3:]
        if text.endswith("```"):
            text = text[:-3]
        text = text.strip()
        # After a ```text``` label the code sits on the last non-empty line.
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if lines:
            text = lines[-1]
    # Strip surrounding quotes or backticks.
    text = text.strip().strip("'\"`").strip()
    # Tolerate a single trailing punctuation some models append ("fr." → "fr").
    text = text.rstrip(".;,!?")

    match = _LANG_CODE_RE.fullmatch(text)
    if match:
        return match.group(1).lower()
    return None


# ─── LLM call ────────────────────────────────────────────────────────────────

async def _call_llm(system_prompt: str, user_prompt: str) -> str:
    """Call the configured OpenAI-compatible LLM with a hard 20s timeout.

    Uses OpenAIProvider.chat() which already disables redirects
    (allow_redirects=False) and re-validates the destination against
    SSRF policy via _assert_safe_llm_destination before connecting.
    """
    provider = OpenAIProvider(
        base_url=settings.openai_base_url,
        api_key=settings.openai_api_key,
        model=settings.openai_model,
    )
    messages = [
        Message(role="system", content=system_prompt),
        Message(role="user", content=user_prompt),
    ]
    # Deterministic: temperature 0 for a stable single-token answer.
    return await asyncio.wait_for(
        provider.chat(messages, temperature=0.0),
        timeout=LLM_TIMEOUT_SECONDS,
    )


async def detect_language_from_subtitles(content: str) -> Optional[str]:
    """Detect the language of subtitle content via the LLM.

    Samples ~10 non-empty dialogue lines, sends them to the OpenAI-compatible
    LLM and returns a lowercase 2-letter ISO-639-1 code, or None when the
    language cannot be determined (no dialogue, invalid answer, LLM failure,
    timeout, …). Never raises — errors are logged and swallowed.
    """
    try:
        lines = sample_dialogue_lines(content, sample_size=SAMPLE_SIZE)
        if not lines:
            logger.warning("language detect: no dialogue lines to sample")
            return None

        lines_text = "\n".join(f"- {line}" for line in lines)
        user_prompt = (
            "Identify the language of the dialogue lines below, sampled from a "
            "subtitle file.\n\n"
            f"{lines_text}\n\n"
            "Reply with ONLY the ISO 639-1 two-letter language code (lowercase). "
            "No explanation, no quotes, no punctuation."
        )
        system_prompt = (
            "You are a language identification engine. You always reply with a "
            "single ISO 639-1 two-letter lowercase language code and nothing else."
        )

        raw = await _call_llm(system_prompt, user_prompt)
        return parse_language_response(raw)

    except Exception as e:  # pragma: no cover - defensive, exercised via mocks
        logger.warning("language detect: LLM call failed", error=str(e), exc_info=True)
        return None


# ─── Filename handling ───────────────────────────────────────────────────────

def _filename_language_tag(path: str) -> Optional[str]:
    """Return the language tag carried by a subtitle filename, if any.

    ``whisper_fr.srt`` → "fr", ``whisper_und.srt`` → "und",
    ``extracted.eng.srt`` → "eng", ``Movie.fr.srt`` → "fr",
    ``transcription.srt`` → "und" (unknown), ``foo.bar.srt`` → None.
    """
    name = os.path.basename(path)
    m = _WHISPER_FILENAME_RE.match(name)
    if m:
        return m.group(1).lower()
    return parse_subtitle_filename(name).get("language")


def _strip_unknown_language_suffix(base: str) -> str:
    """Remove a trailing unknown-language marker from a file base name."""
    lowered = base.lower()
    for suffix in _UNKNOWN_SUFFIXES:
        if lowered.endswith(suffix):
            return base[: -len(suffix)]
    return base


def _build_renamed_path(path: str, lang: str) -> str:
    """Build the standard ``<base>.<lang>.srt`` target path for a file."""
    directory = os.path.dirname(path) or "."
    filename = os.path.basename(path)
    base, ext = os.path.splitext(filename)
    base = _strip_unknown_language_suffix(base)
    return os.path.join(directory, f"{base}.{lang}{ext}")


def rename_subtitle_with_language(path: str, lang: str) -> Optional[str]:
    """Rename an SRT file to the standard ``<base>.<lang>.srt`` convention.

    Never overwrites an existing file and never raises: on any failure the
    current filename is kept and None is returned. Returns the new path on
    success (or `path` itself when no rename was needed).
    """
    if not lang or not re.fullmatch(r"[a-z]{2}", lang):
        return None
    if not os.path.isfile(path):
        return None
    try:
        new_path = _build_renamed_path(path, lang)
        if os.path.normpath(new_path) == os.path.normpath(path):
            return path
        if os.path.exists(new_path):
            logger.warning(
                "language detect: target already exists, keeping current name",
                src=path,
                target=new_path,
            )
            return None
        os.rename(path, new_path)
        logger.info(
            "language detect: renamed subtitle",
            src=path,
            dest=new_path,
            language=lang,
        )
        return new_path
    except OSError:
        logger.warning(
            "language detect: rename failed",
            src=path,
            language=lang,
            exc_info=True,
        )
        return None


# ─── Integration (best-effort) ───────────────────────────────────────────────

async def maybe_detect_and_rename(path: Optional[str]) -> Optional[str]:
    """Detect the language of an unknown-language SRT and rename it.

    Only files whose name does not already carry a usable language tag are
    touched (``und``/generic names). The whole operation is best-effort:
    a missing file, an unreadable file, a failed/slow LLM call or a rename
    error all resolve to None with the file left untouched. Never raises.

    Returns the new path when renamed, otherwise None.
    """
    if not path or not os.path.isfile(path):
        return None

    try:
        tag = _filename_language_tag(path)
        if tag not in (None, "", "und"):
            logger.debug(
                "language detect: subtitle already carries a language tag",
                path=path,
                language=tag,
            )
            return None

        try:
            with open(path, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
        except OSError:
            logger.warning("language detect: cannot read subtitle", path=path, exc_info=True)
            return None

        lang = await detect_language_from_subtitles(content)
        if not lang:
            logger.info("language detect: no language identified", path=path)
            return None

        return rename_subtitle_with_language(path, lang)

    except Exception as e:  # pragma: no cover - defensive, exercised via mocks
        logger.warning("language detect: skipped", path=path, error=str(e), exc_info=True)
        return None
