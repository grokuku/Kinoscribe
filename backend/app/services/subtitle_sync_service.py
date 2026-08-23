"""
Reference-based subtitle resynchronization.

Re-align the timings of a *target* subtitle onto those of a *reference*
subtitle whose timings are validated / known-good. This is the reference
counterpart to :func:`whisper_service.sync_with_whisper`: instead of
transcribing audio, we align one subtitle file to another so that a desynced
translation can be corrected without ever touching its text.

Two alignment strategies are selected automatically:

* **1:1 index mapping** — when both files expose the same number of lines
  *and* their start times track each other coherently (the typical case: a
  translation of the same source, even when globally shifted), every target
  line adopts the start/end of the corresponding reference line.
* **Two-pointer proximity matching** — otherwise, target lines are matched to
  the nearest reference line by start-time proximity (configurable tolerance,
  2 s by default). Matched lines adopt the reference timing; unmatched
  ("orphan") lines keep their original timings. As a bonus, when a consistent
  global offset is detected across the matched pairs, that offset is applied
  uniformly to the orphan lines so they too are pulled back into sync.

Text is never modified — only ``start`` / ``end`` timings are touched while
index and text are preserved. The output keeps the target's original order.
"""

from statistics import median
from typing import List, Optional, Sequence

from app.core.logging import get_logger
from app.services.subtitle_service import SubtitleLine

logger = get_logger(__name__)

# Default proximity tolerance for two-pointer matching (milliseconds).
DEFAULT_TOLERANCE_MS = 2000
# Minimum number of matched pairs needed to infer a global offset.
MIN_OFFSET_PAIRS = 3
# An inferred offset smaller than this (ms) is just jitter — do not shift.
MIN_OFFSET_MS = 200
# If the spread of the 1:1 start-offsets exceeds this (ms), the two files do
# not track each other line-for-line → fall back to two-pointer matching.
MAX_ONE_TO_ONE_SPREAD_MS = 2000


class SyncResult(list):
    """The resynced entries (a plain list of ``SubtitleLine``) plus stats.

    Subclasses :class:`list` so the return value is usable exactly as the
    public ``-> list`` contract while still carrying the alignment statistics
    needed by callers (matched / offset / retained counts, strategy, offset).
    """

    def __init__(
        self,
        entries: Sequence[SubtitleLine],
        *,
        strategy: str = "1:1",
        matched_count: int = 0,
        offset_count: int = 0,
        retained_count: int = 0,
        offset_ms: int = 0,
    ) -> None:
        super().__init__(entries)
        self.strategy = strategy            # "1:1" | "two_pointer"
        self.matched_count = matched_count  # lines adopting a reference timing
        self.offset_count = offset_count    # orphan lines shifted by the global offset
        self.retained_count = retained_count  # lines kept byte-for-byte unchanged
        self.offset_ms = offset_ms          # inferred global offset (0 = none)

    @property
    def entries_count(self) -> int:
        return len(self)


# ─── Helpers ──────────────────────────────────────────────────────────────

def _reline(entry: SubtitleLine, start_ms: int, end_ms: int) -> SubtitleLine:
    """Copy ``entry`` with new timings; index/text/style are preserved."""
    return SubtitleLine(
        index=entry.index,
        start_ms=start_ms,
        end_ms=end_ms,
        text=entry.text,
        raw_text=entry.raw_text,
        style=entry.style,
    )


def _is_chronological(entries: Sequence[SubtitleLine]) -> bool:
    """True when start times are non-decreasing (a sane subtitle file)."""
    return all(
        entries[i].start_ms <= entries[i + 1].start_ms
        for i in range(len(entries) - 1)
    )


def _one_to_one_median_offset(
    target: Sequence[SubtitleLine],
    reference: Sequence[SubtitleLine],
) -> Optional[int]:
    """Return the median per-line offset when a 1:1 mapping is warranted.

    A 1:1 mapping is used when both files have the same line count, are
    chronological, and the per-line start-time offsets track each other with a
    low spread (i.e. the two files are the same content, possibly shifted).
    Returns ``None`` when the 1:1 hypothesis should be rejected.
    """
    n = len(target)
    if n == 0 or n != len(reference):
        return None
    if not _is_chronological(target) or not _is_chronological(reference):
        return None
    diffs = [t.start_ms - r.start_ms for t, r in zip(target, reference)]
    if max(diffs) - min(diffs) > MAX_ONE_TO_ONE_SPREAD_MS:
        return None
    return round(median(diffs))


def _align_two_pointer(
    target: List[SubtitleLine],
    reference: List[SubtitleLine],
    tolerance_ms: int,
) -> "tuple[List[SubtitleLine], List[int], List[int]]":
    """
    Two-pointer alignment by start-time proximity (mirrors the side-by-side
    comparator): matched lines adopt the reference timing, orphans keep their
    original timings. Returns ``(result, orphan_indices, matched_diffs)``.
    """
    ref = sorted(reference, key=lambda e: e.start_ms)
    result: List[SubtitleLine] = []
    orphan_indices: List[int] = []
    matched_diffs: List[int] = []
    i = j = 0
    n, m = len(target), len(ref)
    while i < n and j < m:
        t = target[i]
        r = ref[j]
        if abs(t.start_ms - r.start_ms) <= tolerance_ms:
            result.append(_reline(t, r.start_ms, r.end_ms))
            matched_diffs.append(t.start_ms - r.start_ms)
            i += 1
            j += 1
        elif t.start_ms < r.start_ms:
            # Target line precedes every remaining reference line → orphan.
            orphan_indices.append(i)
            result.append(t)
            i += 1
        else:
            # Reference line has no target counterpart → skip it.
            j += 1
    while i < n:
        orphan_indices.append(i)
        result.append(target[i])
        i += 1
    return result, orphan_indices, matched_diffs


def _infer_global_offset(matched_diffs: List[int]) -> int:
    """Median matched offset, or 0 when not confident enough to apply one."""
    if len(matched_diffs) < MIN_OFFSET_PAIRS:
        return 0
    offset = round(median(matched_diffs))
    return offset if abs(offset) >= MIN_OFFSET_MS else 0


def _apply_offset_to_orphans(
    result: List[SubtitleLine],
    orphan_indices: Sequence[int],
    offset_ms: int,
) -> None:
    """Shift orphan lines by ``-offset_ms`` so they join the detected global
    drift (a positive ``target - reference`` offset means the target is late,
    so we move its orphans earlier). Timings are clamped to sane bounds."""
    shift = -offset_ms
    for k in orphan_indices:
        orig = result[k]
        new_start = max(0, orig.start_ms + shift)
        new_end = max(new_start + 1, orig.end_ms + shift)
        result[k] = _reline(orig, new_start, new_end)


# ─── Public API ────────────────────────────────────────────────────────────

def sync_to_reference(
    target_entries: List[SubtitleLine],
    reference_entries: List[SubtitleLine],
    tolerance_ms: int = DEFAULT_TOLERANCE_MS,
) -> SyncResult:
    """
    Resync ``target_entries`` onto the timings of ``reference_entries``.

    :param target_entries: the subtitle to fix (text is preserved verbatim).
    :param reference_entries: the validated subtitle to derive timings from.
    :param tolerance_ms: proximity tolerance for two-pointer matching (default 2 s).
    :return: a :class:`SyncResult` — a list of resynced :class:`SubtitleLine`
        (same order and indices as the target) with alignment statistics.
    """
    if not target_entries:
        return SyncResult([])

    if not reference_entries:
        # Nothing to align against → keep every line untouched.
        return SyncResult(
            list(target_entries),
            strategy="two_pointer",
            matched_count=0,
            retained_count=len(target_entries),
        )

    tolerance_ms = max(tolerance_ms, 0)

    # 1:1 index mapping — a translation of the same source (even if shifted).
    median_offset = _one_to_one_median_offset(target_entries, reference_entries)
    if median_offset is not None:
        aligned = [
            _reline(t, r.start_ms, r.end_ms)
            for t, r in zip(target_entries, reference_entries)
        ]
        logger.info(
            "Reference subtitle sync",
            strategy="1:1",
            target=len(target_entries),
            reference=len(reference_entries),
            matched=len(aligned),
            offset_ms=median_offset,
        )
        return SyncResult(
            aligned,
            strategy="1:1",
            matched_count=len(aligned),
            retained_count=0,
            offset_ms=median_offset,
        )

    # Two-pointer proximity matching with optional uniform-offset bonus.
    result, orphan_indices, matched_diffs = _align_two_pointer(
        target_entries, reference_entries, tolerance_ms
    )
    offset_ms = _infer_global_offset(matched_diffs)
    offset_count = 0
    if offset_ms and orphan_indices:
        _apply_offset_to_orphans(result, orphan_indices, offset_ms)
        offset_count = len(orphan_indices)

    matched_count = len(matched_diffs)
    retained_count = len(result) - matched_count - offset_count
    logger.info(
        "Reference subtitle sync",
        strategy="two_pointer",
        target=len(target_entries),
        reference=len(reference_entries),
        matched=matched_count,
        offset_ms=offset_ms,
        offset_count=offset_count,
        retained=retained_count,
    )
    return SyncResult(
        result,
        strategy="two_pointer",
        matched_count=matched_count,
        offset_count=offset_count,
        retained_count=retained_count,
        offset_ms=offset_ms,
    )
