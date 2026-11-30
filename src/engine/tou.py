"""Deye 6-slot 24-hour TOU clock-ring interval and slot-mapping helpers."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from src.models import PriceSlot, TouSlot

_MINUTES_PER_DAY = 24 * 60


def _minutes_since_midnight(dt: datetime) -> int:
    return dt.hour * 60 + dt.minute


def _min_to_hhmm(minute_of_day: int) -> str:
    wrapped = minute_of_day % _MINUTES_PER_DAY
    hh, mm = divmod(wrapped, 60)
    return f"{hh:02d}:{mm:02d}"


def _hhmm_to_minutes(hhmm: str) -> int:
    hh_str, mm_str = hhmm.strip().split(":", maxsplit=1)
    return int(hh_str) * 60 + int(mm_str)


def _format_window(slots: Sequence[PriceSlot], tz: ZoneInfo) -> str:
    start_str = slots[0].start.astimezone(tz).strftime("%H:%M")
    end_str = slots[-1].end.astimezone(tz).strftime("%H:%M")
    return f"{start_str}-{end_str}"


def _contiguous_runs(slots: Sequence[PriceSlot]) -> list[list[PriceSlot]]:
    """Group chronologically ordered PriceSlots into contiguous time runs."""
    if not slots:
        return []
    ordered = sorted(slots, key=lambda s: s.start)
    runs: list[list[PriceSlot]] = [[ordered[0]]]
    for slot in ordered[1:]:
        if slot.start == runs[-1][-1].end:
            runs[-1].append(slot)
        elif slot.start > runs[-1][-1].end:
            runs.append([slot])
    return runs


def _clock_intervals_for_slot(
    slot_start: datetime,
    slot_end: datetime,
    tz: ZoneInfo,
) -> list[tuple[int, int]]:
    local_start = slot_start.astimezone(tz)
    local_end = slot_end.astimezone(tz)
    s_min = _minutes_since_midnight(local_start)
    e_min = _minutes_since_midnight(local_end)
    if e_min == 0 and local_end > local_start:
        e_min = _MINUTES_PER_DAY

    if s_min < e_min:
        return [(s_min, e_min)]
    if s_min > e_min:
        intervals = [(s_min, _MINUTES_PER_DAY)]
        if e_min > 0:
            intervals.append((0, e_min))
        return intervals
    if local_end - local_start >= timedelta(hours=23):
        return [(0, _MINUTES_PER_DAY)]
    return []


def _window_clock_intervals(slots: Sequence[PriceSlot], tz: ZoneInfo) -> list[tuple[int, int]]:
    intervals: list[tuple[int, int]] = []
    for slot in slots:
        intervals.extend(_clock_intervals_for_slot(slot.start, slot.end, tz))
    return intervals


def _merge_minute_intervals(intervals: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    cleaned = sorted((s, e) for s, e in intervals if s < e)
    if not cleaned:
        return []
    merged: list[tuple[int, int]] = [cleaned[0]]
    for s_min, e_min in cleaned[1:]:
        prev_s, prev_e = merged[-1]
        if s_min <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e_min))
        else:
            merged.append((s_min, e_min))
    return merged


def _intervals_overlap(
    left: Sequence[tuple[int, int]],
    right: Sequence[tuple[int, int]],
) -> bool:
    return any(max(a0, b0) < min(a1, b1) for a0, a1 in left for b0, b1 in right)


def _interval_is_covered(
    target: Sequence[tuple[int, int]],
    covering: Sequence[tuple[int, int]],
) -> bool:
    """Return True iff `target` is non-empty and every minute in it lies inside `covering`."""
    valid_target = [(t0, t1) for t0, t1 in target if t0 < t1]
    if not valid_target:
        return False
    merged_cov = _merge_minute_intervals(covering)
    if not merged_cov:
        return False
    return all(any(c0 <= t0 and t1 <= c1 for c0, c1 in merged_cov) for t0, t1 in valid_target)


def _has_uncovered_overlap(
    window_ivs: Sequence[tuple[int, int]],
    locked: Sequence[tuple[int, int]],
    fresh: Sequence[tuple[int, int]],
) -> bool:
    """Return True if any sub-interval in `window_ivs ∩ locked` is no longer covered by `fresh`."""
    for w0, w1 in window_ivs:
        for l0, l1 in locked:
            o0 = max(w0, l0)
            o1 = min(w1, l1)
            if o0 < o1 and not _interval_is_covered([(o0, o1)], fresh):
                return True
    return False


def build_idle_tou_slots(min_soc: int) -> list[TouSlot]:
    """Return the canonical 6-slot all-OFF Deye TOU schedule covering 00:00..24:00."""
    boundaries = (0, 240, 480, 720, 960, 1200, 1440)
    return [
        TouSlot(
            slot_index=idx + 1,
            start_time=_min_to_hhmm(boundaries[idx]),
            end_time=_min_to_hhmm(boundaries[idx + 1]),
            target_soc=min_soc,
            grid_charge=False,
            sell=False,
        )
        for idx in range(6)
    ]


def map_windows_to_tou_slots(
    windows: Sequence[Sequence[PriceSlot]],
    planned_soc: int,
    min_soc: int,
    tz: ZoneInfo,
    window_target_socs: Sequence[int] | None = None,
) -> list[TouSlot]:
    """Map grid-charging windows onto Deye's 6 contiguous 24-hour TOU slots."""
    if not windows:
        return build_idle_tou_slots(min_soc=min_soc)

    raw_active: list[tuple[int, int, int]] = []
    for idx, window in enumerate(windows):
        win_soc = (
            window_target_socs[idx]
            if window_target_socs is not None and idx < len(window_target_socs)
            else planned_soc
        )
        for slot in window:
            for s_min, e_min in _clock_intervals_for_slot(slot.start, slot.end, tz):
                raw_active.append((s_min, e_min, win_soc))

    if not raw_active:
        return build_idle_tou_slots(min_soc=min_soc)

    raw_active.sort(key=lambda seg: (seg[0], seg[1]))
    merged_active: list[tuple[int, int, int]] = [raw_active[0]]
    for s_min, e_min, win_soc in raw_active[1:]:
        prev_s, prev_e, prev_soc = merged_active[-1]
        if s_min < prev_e or (s_min == prev_e and win_soc == prev_soc):
            merged_active[-1] = (prev_s, max(prev_e, e_min), max(prev_soc, win_soc))
        else:
            merged_active.append((s_min, e_min, win_soc))

    def _build_segments(
        active_list: Sequence[tuple[int, int, int]],
    ) -> list[tuple[int, int, int, bool]]:
        segs: list[tuple[int, int, int, bool]] = []
        cursor = 0
        for s_min, e_min, win_soc in active_list:
            if cursor < s_min:
                segs.append((cursor, s_min, min_soc, False))
            segs.append((s_min, e_min, win_soc, True))
            cursor = e_min
        if cursor < _MINUTES_PER_DAY:
            segs.append((cursor, _MINUTES_PER_DAY, min_soc, False))
        return segs

    segments = _build_segments(merged_active)
    while len(segments) > 6 and len(merged_active) >= 2:
        # Collapse shortest adjacent active intervals when distinct targets exceed 6 slots.
        merged_idx = min(
            range(len(merged_active) - 1),
            key=lambda i: (
                merged_active[i + 1][0] - merged_active[i][1],
                (merged_active[i][1] - merged_active[i][0])
                + (merged_active[i + 1][1] - merged_active[i + 1][0]),
            ),
        )
        left_s, _, left_soc = merged_active[merged_idx]
        _, right_e, right_soc = merged_active[merged_idx + 1]
        merged_active[merged_idx : merged_idx + 2] = [(left_s, right_e, max(left_soc, right_soc))]
        segments = _build_segments(merged_active)

    while len(segments) < 6:
        splittable_idle = [
            (idx, seg[1] - seg[0])
            for idx, seg in enumerate(segments)
            if not seg[3] and (seg[1] - seg[0]) >= 2
        ]
        if splittable_idle:
            split_idx = max(splittable_idle, key=lambda item: item[1])[0]
        else:
            splittable_any = [
                (idx, seg[1] - seg[0]) for idx, seg in enumerate(segments) if (seg[1] - seg[0]) >= 2
            ]
            split_idx = max(splittable_any, key=lambda item: item[1])[0]

        seg_start, seg_end, seg_soc, seg_gc = segments[split_idx]
        hour_aligned_mid = (((seg_start + seg_end) // 2) // 60) * 60
        if seg_start < hour_aligned_mid < seg_end:
            mid = hour_aligned_mid
        else:
            mid = (seg_start + seg_end) // 2

        segments[split_idx : split_idx + 1] = [
            (seg_start, mid, seg_soc, seg_gc),
            (mid, seg_end, seg_soc, seg_gc),
        ]

    return [
        TouSlot(
            slot_index=idx + 1,
            start_time=_min_to_hhmm(s_min),
            end_time=_min_to_hhmm(e_min),
            target_soc=soc,
            grid_charge=gc,
            sell=False,
        )
        for idx, (s_min, e_min, soc, gc) in enumerate(segments[:6])
    ]


def _tou_active_target_segments(slots: Sequence[TouSlot]) -> list[tuple[int, int, int]]:
    """Return sorted `[0, 1440)` `(start_min, end_min, target_soc)` slots with grid charge ON."""
    raw: list[tuple[int, int, int]] = []
    for slot in sorted(slots, key=lambda s: s.slot_index):
        if not slot.grid_charge:
            continue
        s_min = _hhmm_to_minutes(slot.start_time)
        e_min = _hhmm_to_minutes(slot.end_time)
        if e_min == 0 and s_min > 0:
            e_min = _MINUTES_PER_DAY
        if s_min < e_min:
            raw.append((s_min, e_min, slot.target_soc))
        elif s_min > e_min:
            raw.append((s_min, _MINUTES_PER_DAY, slot.target_soc))
            if e_min > 0:
                raw.append((0, e_min, slot.target_soc))

    if not raw:
        return []
    raw.sort()
    merged: list[tuple[int, int, int]] = [raw[0]]
    for s_min, e_min, soc in raw[1:]:
        prev_s, prev_e, prev_soc = merged[-1]
        if s_min < prev_e or (s_min == prev_e and soc == prev_soc):
            merged[-1] = (prev_s, max(prev_e, e_min), max(prev_soc, soc))
        else:
            merged.append((s_min, e_min, soc))
    return merged


def _tou_active_intervals(slots: Sequence[TouSlot]) -> list[tuple[int, int]]:
    """Return sorted, merged `[0, 1440)` minute intervals where `grid_charge` is ON."""
    return _merge_minute_intervals((s, e) for s, e, _ in _tou_active_target_segments(slots))


def is_tou_grid_charging_at(slots: Sequence[TouSlot], local_dt: datetime) -> bool:
    """Return True if `local_dt` falls inside an active `grid_charge=ON` TOU window."""
    minute = _minutes_since_midnight(local_dt)
    return any(s_min <= minute < e_min for s_min, e_min in _tou_active_intervals(slots))


def _tou_slot_at(slots: Sequence[TouSlot], local_dt: datetime) -> tuple[int, bool] | None:
    """Return `(target_soc, grid_charge)` of the TOU slot covering `local_dt`."""
    minute = _minutes_since_midnight(local_dt)
    for slot in sorted(slots, key=lambda s: s.slot_index):
        s_min = _hhmm_to_minutes(slot.start_time)
        e_min = _hhmm_to_minutes(slot.end_time)
        if e_min == 0 and s_min > 0:
            e_min = _MINUTES_PER_DAY
        if s_min < e_min and s_min <= minute < e_min:
            return slot.target_soc, slot.grid_charge
        if s_min > e_min and (minute >= s_min or minute < e_min):
            return slot.target_soc, slot.grid_charge
    return None
