"""Pure, deterministic holistic charging schedule optimizer for Deye battery and EVs."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from src.config import Settings
from src.engine.diff import diff_tou_schedules
from src.engine.usage import UsageProfileState, predict_load_kwh_between
from src.models import (
    ChargingPlan,
    EvChargeRecommendation,
    InverterStatus,
    PlannedWindow,
    PriceSlot,
    SolarForecast,
    TouSlot,
    VehicleStatus,
)
from src.state import AppState

_DEFAULT_EV_GRID_HOURS = 3
_DEFAULT_EV_SOLAR_HOURS = 4
_DEFAULT_ACTIVE_EV_MINUTES = 180
_MINUTES_PER_DAY = 24 * 60
_DP_SCALE = 2  # 0.5% SoC grid -> 201 states
_DP_STATES = 100 * _DP_SCALE + 1
_DP_INF = 1e18


@dataclass(frozen=True)
class _SimStep:
    start: datetime
    end: datetime
    dt_hours: float
    price_pln_kwh: float
    pv_kwh: float
    load_kwh: float
    slot: PriceSlot | None
    eligible: bool
    in_ring: bool
    in_real_horizon: bool


@dataclass(frozen=True)
class TrajectoryResult:
    """Continuous simulation result for a Deye TOU schedule over a step sequence."""

    grid_cost_pln: float
    end_energy_kwh: float
    battery_grid_charged_kwh: float
    min_soc_pct: float


@dataclass(frozen=True)
class _DeyeDpSolution:
    windows: list[list[PriceSlot]]
    window_target_socs: list[int]
    tou_slots: list[TouSlot]
    planned_windows: list[PlannedWindow]
    grid_deficit_kwh: float
    objective_pln: float
    ring_end_energy_kwh: float
    eval_grid_cost_pln: float
    eval_end_energy_kwh: float


def _localize_slot(slot: PriceSlot, tz: ZoneInfo) -> PriceSlot:
    return PriceSlot(
        start=slot.start.astimezone(tz),
        end=slot.end.astimezone(tz),
        price_pln_kwh=slot.price_pln_kwh,
        price_net_pln_kwh=slot.price_net_pln_kwh,
        currency=slot.currency,
    )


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


def _vehicle_threshold(vehicle: VehicleStatus, settings: Settings) -> int:
    if vehicle.vehicle_key == "bmw":
        return settings.bmw_soc_threshold
    return settings.mini_soc_threshold


def _select_solar_ev_window(
    available: Sequence[PriceSlot],
    solar_forecast: SolarForecast,
    desired_hours: int = _DEFAULT_EV_SOLAR_HOURS,
) -> list[PriceSlot]:
    """Select the contiguous daytime window maximizing forecasted PV kWh."""
    if not available:
        return []

    sunny_slots = [
        s for s in available if solar_forecast.effective_kwh_between(s.start, s.end) > 0.05
    ]
    pool = sunny_slots if sunny_slots else list(available)
    runs = _contiguous_runs(pool)
    max_run_len = max(len(r) for r in runs)
    win_len = min(desired_hours, max_run_len)

    candidates: list[list[PriceSlot]] = []
    for run in runs:
        if len(run) < win_len:
            continue
        for idx in range(len(run) - win_len + 1):
            candidates.append(run[idx : idx + win_len])

    return max(
        candidates,
        key=lambda sl: (
            round(solar_forecast.effective_kwh_between(sl[0].start, sl[-1].end), 4),
            -round(sum(s.price_pln_kwh for s in sl), 6),
            -sl[0].start.timestamp(),
        ),
    )


def _candidate_ev_slices(
    available: Sequence[PriceSlot],
    desired_hours: int = _DEFAULT_EV_GRID_HOURS,
) -> list[list[PriceSlot]]:
    """Return all contiguous candidate EV charging slices from `available`."""
    if not available:
        return []

    runs = _contiguous_runs(available)
    max_run_len = max(len(r) for r in runs)
    win_len = min(desired_hours, max_run_len)

    slices: list[list[PriceSlot]] = []
    for run in runs:
        if len(run) < win_len:
            continue
        for idx in range(len(run) - win_len + 1):
            slices.append(run[idx : idx + win_len])
    return slices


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
    return []


def _window_clock_intervals(slots: Sequence[PriceSlot], tz: ZoneInfo) -> list[tuple[int, int]]:
    intervals: list[tuple[int, int]] = []
    for slot in slots:
        intervals.extend(_clock_intervals_for_slot(slot.start, slot.end, tz))
    return intervals


def _intervals_overlap(
    left: Sequence[tuple[int, int]],
    right: Sequence[tuple[int, int]],
) -> bool:
    return any(max(a0, b0) < min(a1, b1) for a0, a1 in left for b0, b1 in right)


def _select_deye_windows(
    candidates: Sequence[PriceSlot],
    hours_needed: int,
    tz: ZoneInfo | None = None,
) -> list[list[PriceSlot]]:
    """Select up to 2 contiguous windows of `hours_needed` total hours at minimum price sum."""
    if hours_needed <= 0 or not candidates:
        return []

    zone = tz or ZoneInfo("Europe/Warsaw")
    runs = _contiguous_runs(candidates)
    slices_by_len: dict[int, list[tuple[float, list[PriceSlot]]]] = {}
    for run in runs:
        run_len = len(run)
        for length in range(1, min(hours_needed, run_len) + 1):
            bucket = slices_by_len.setdefault(length, [])
            for idx in range(run_len - length + 1):
                sl = run[idx : idx + length]
                cost = sum(s.price_pln_kwh for s in sl)
                bucket.append((cost, sl))

    max_possible = min(hours_needed, len(candidates))
    for target_h in range(max_possible, 0, -1):
        best_choice: tuple[float, int, float, float, list[list[PriceSlot]]] | None = None

        for cost, sl in slices_by_len.get(target_h, ()):
            key_1 = (round(cost, 6), 1, sl[0].start.timestamp(), 0.0, [sl])
            if best_choice is None or key_1[:4] < best_choice[:4]:
                best_choice = key_1

        if target_h >= 2:
            for len1 in range(1, target_h):
                len2 = target_h - len1
                for cost1, sl1 in slices_by_len.get(len1, ()):
                    end1 = sl1[-1].end
                    t1 = sl1[0].start.timestamp()
                    iv1 = _window_clock_intervals(sl1, zone)
                    for cost2, sl2 in slices_by_len.get(len2, ()):
                        if sl2[0].start <= end1:
                            continue
                        iv2 = _window_clock_intervals(sl2, zone)
                        if _intervals_overlap(iv1, iv2):
                            continue
                        key_2 = (
                            round(cost1 + cost2, 6),
                            2,
                            t1,
                            sl2[0].start.timestamp(),
                            [sl1, sl2],
                        )
                        if best_choice is None or key_2[:4] < best_choice[:4]:
                            best_choice = key_2

        if best_choice is not None:
            return best_choice[4]

    return []


def _minutes_since_midnight(dt: datetime) -> int:
    return dt.hour * 60 + dt.minute


def _min_to_hhmm(minute_of_day: int) -> str:
    wrapped = minute_of_day % _MINUTES_PER_DAY
    hh, mm = divmod(wrapped, 60)
    return f"{hh:02d}:{mm:02d}"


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
    """Map 0, 1, or 2 grid-charging windows onto Deye's 6 contiguous 24-hour TOU slots."""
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


def _hhmm_to_minutes(hhmm: str) -> int:
    hh_str, mm_str = hhmm.strip().split(":", maxsplit=1)
    return int(hh_str) * 60 + int(mm_str)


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
    raw = [(s, e) for s, e, _ in _tou_active_target_segments(slots)]
    if not raw:
        return []
    merged: list[tuple[int, int]] = [raw[0]]
    for s_min, e_min in raw[1:]:
        prev_s, prev_e = merged[-1]
        if s_min <= prev_e:
            merged[-1] = (prev_s, max(prev_e, e_min))
        else:
            merged.append((s_min, e_min))
    return merged


def is_tou_grid_charging_at(slots: Sequence[TouSlot], local_dt: datetime) -> bool:
    """Return True if `local_dt` falls inside an active `grid_charge=ON` TOU window."""
    minute = _minutes_since_midnight(local_dt)
    return any(s_min <= minute < e_min for s_min, e_min in _tou_active_intervals(slots))


def _tou_target_soc_at(
    active_segs: Sequence[tuple[int, int, int]], local_dt: datetime
) -> int | None:
    minute = _minutes_since_midnight(local_dt)
    for s_min, e_min, target_soc in active_segs:
        if s_min <= minute < e_min:
            return target_soc
    return None


def _build_simulation_steps(
    settings: Settings,
    all_upcoming_slots: Sequence[PriceSlot],
    solar_forecast: SolarForecast,
    usage_profile: UsageProfileState | None,
    current_time: datetime,
    ring_horizon_end: datetime,
    tz: ZoneInfo,
) -> tuple[list[_SimStep], int, int]:
    """Build chronological simulation steps: 24h ring + remaining real horizon + periodic tail.

    Returns `(steps, ring_step_count, real_step_count)`.
    """
    if not all_upcoming_slots:
        return [], 0, 0

    current_hour_start = current_time.replace(minute=0, second=0, microsecond=0)
    price_by_start = {s.start: s.price_pln_kwh for s in all_upcoming_slots}
    avg_price = sum(s.price_pln_kwh for s in all_upcoming_slots) / len(all_upcoming_slots)
    max_solar_end = max((h.end.astimezone(tz) for h in solar_forecast.hours), default=None)

    steps: list[_SimStep] = []
    ring_step_count = 0
    for slot in all_upcoming_slots:
        step_start = max(current_time, slot.start)
        step_end = slot.end
        if step_end <= step_start:
            continue
        dt_hours = (step_end - step_start).total_seconds() / 3600.0
        pv_kwh = solar_forecast.effective_kwh_between(step_start, step_end)
        load_kwh = predict_load_kwh_between(
            profile=usage_profile,
            settings=settings,
            start_dt=step_start,
            end_dt=step_end,
            now_dt=current_time,
            tz=tz,
            include_buffer=True,
        )
        in_ring = slot.start < ring_horizon_end
        if in_ring:
            ring_step_count += 1
        steps.append(
            _SimStep(
                start=step_start,
                end=step_end,
                dt_hours=dt_hours,
                price_pln_kwh=slot.price_pln_kwh,
                pv_kwh=pv_kwh,
                load_kwh=load_kwh,
                slot=slot,
                eligible=in_ring,
                in_ring=in_ring,
                in_real_horizon=True,
            )
        )

    real_step_count = len(steps)
    if not steps:
        return [], 0, 0

    last_real_end = steps[-1].end
    tail_end = max(ring_horizon_end + timedelta(hours=24), last_real_end + timedelta(hours=12))
    tail_cap = current_hour_start + timedelta(hours=54)
    tail_end = min(tail_end, tail_cap)

    cursor = last_real_end
    while cursor < tail_end:
        step_end = min(cursor + timedelta(hours=1), tail_end)
        dt_hours = (step_end - cursor).total_seconds() / 3600.0

        # Look up matching clock-hour tariff from earlier days in the horizon
        lookup = cursor
        price = avg_price
        for back_days in (1, 2):
            candidate_start = lookup - timedelta(days=back_days)
            if candidate_start in price_by_start:
                price = price_by_start[candidate_start]
                break

        if max_solar_end is not None and cursor < max_solar_end:
            pv_kwh = solar_forecast.effective_kwh_between(cursor, step_end)
        else:
            pv_kwh = solar_forecast.effective_kwh_between(
                cursor - timedelta(days=1), step_end - timedelta(days=1)
            )
        load_kwh = predict_load_kwh_between(
            profile=usage_profile,
            settings=settings,
            start_dt=cursor,
            end_dt=step_end,
            now_dt=current_time,
            tz=tz,
            include_buffer=True,
        )
        steps.append(
            _SimStep(
                start=cursor,
                end=step_end,
                dt_hours=dt_hours,
                price_pln_kwh=price,
                pv_kwh=pv_kwh,
                load_kwh=load_kwh,
                slot=None,
                eligible=False,
                in_ring=False,
                in_real_horizon=False,
            )
        )
        cursor = step_end

    return steps, ring_step_count, real_step_count


def simulate_tou_trajectory(
    tou_slots: Sequence[TouSlot],
    steps: Sequence[_SimStep],
    initial_soc: int | float,
    settings: Settings,
    tz: ZoneInfo,
    apply_tou_only_in_ring: bool = True,
    post_ring_windows: Sequence[PlannedWindow] = (),
) -> TrajectoryResult:
    """Simulate continuous battery energy and grid PLN cost under `tou_slots` across `steps`."""
    capacity = settings.battery_capacity_kwh
    min_reserve_kwh = (settings.battery_min_soc / 100.0) * capacity
    energy = max(0.0, min(capacity, (float(initial_soc) / 100.0) * capacity))
    floor_kwh = min(energy, min_reserve_kwh)
    eta = settings.battery_round_trip_efficiency
    active_segs = _tou_active_target_segments(tou_slots)

    grid_cost = 0.0
    battery_grid_charged = 0.0
    min_energy_seen = energy

    for step in steps:
        step_mid = step.start + (step.end - step.start) / 2
        if step.in_ring or not apply_tou_only_in_ring:
            target_soc = (
                _tou_target_soc_at(active_segs, step_mid.astimezone(tz)) if active_segs else None
            )
        else:
            target_soc = next(
                (w.target_soc for w in post_ring_windows if w.start <= step_mid < w.end),
                None,
            )

        if target_soc is not None:
            target_kwh = (target_soc / 100.0) * capacity
            max_add = settings.battery_max_charge_kw * step.dt_hours
            if step.pv_kwh >= step.load_kwh:
                energy = min(capacity, energy + (step.pv_kwh - step.load_kwh))
                added = min(max_add, max(0.0, target_kwh - energy))
                energy += added
                battery_grid_charged += added
                grid_import = added / eta
            else:
                net_load = step.load_kwh - step.pv_kwh
                if energy > target_kwh:
                    discharged = min(max(0.0, energy - max(floor_kwh, target_kwh)), net_load)
                    energy -= discharged
                    grid_import = net_load - discharged
                else:
                    added = min(max_add, max(0.0, target_kwh - energy))
                    energy += added
                    battery_grid_charged += added
                    grid_import = net_load + (added / eta)
        else:
            net_kwh = step.pv_kwh - step.load_kwh
            if net_kwh >= 0.0:
                energy = min(capacity, energy + net_kwh)
                grid_import = 0.0
            else:
                demand = -net_kwh
                discharged = min(max(0.0, energy - floor_kwh), demand)
                energy -= discharged
                grid_import = demand - discharged

        grid_cost += grid_import * step.price_pln_kwh
        min_energy_seen = min(min_energy_seen, energy)

    return TrajectoryResult(
        grid_cost_pln=grid_cost,
        end_energy_kwh=energy,
        battery_grid_charged_kwh=battery_grid_charged,
        min_soc_pct=(min_energy_seen / capacity) * 100.0,
    )


def _compute_net_ticks(steps: Sequence[_SimStep], kwh_per_tick: float) -> list[int]:
    """Convert continuous hourly `(pv - load)` into zero-drift integer ticks."""
    net_ticks: list[int] = []
    cum_kwh = 0.0
    prev_tick = 0
    for step in steps:
        cum_kwh += step.pv_kwh - step.load_kwh
        curr_tick = round(cum_kwh / kwh_per_tick)
        net_ticks.append(curr_tick - prev_tick)
        prev_tick = curr_tick
    return net_ticks


def _dp_step_idle(
    v_next: Sequence[float],
    net_tick: int,
    price: float,
    floor_idx: int,
    kwh_per_tick: float,
) -> list[float]:
    out = [_DP_INF] * _DP_STATES
    for s in range(_DP_STATES):
        ns = s + net_tick
        if ns < floor_idx:
            imp = (floor_idx - ns) * kwh_per_tick * price
            ns = floor_idx
        elif ns >= _DP_STATES:
            imp = 0.0
            ns = _DP_STATES - 1
        else:
            imp = 0.0
        out[s] = imp + v_next[ns]
    return out


def _dp_step_charge(
    v_cont: Sequence[float],
    v_exit: Sequence[float],
    net_tick: int,
    price: float,
    dt_hours: float,
    floor_idx: int,
    max_idx: int,
    kwh_per_tick: float,
    max_charge_kw: float,
    eta: float,
) -> tuple[list[float], list[int]]:
    """O(N) sliding-window charging step picking `u in [b + 1, min(max_idx, b + max_ticks)]`."""
    max_ticks = max(1, round((max_charge_kw * dt_hours) / kwh_per_tick))
    unit_chg = (price / eta) * kwh_per_tick
    base_exit = [min(v_cont[u], v_exit[u]) for u in range(_DP_STATES)]
    g_vals = [base_exit[u] + u * unit_chg for u in range(_DP_STATES)]

    win_best = [_DP_INF] * _DP_STATES
    win_best_u = [-1] * _DP_STATES
    dq: deque[tuple[int, float]] = deque()
    for b in range(max_idx - 1, -1, -1):
        u_push = b + 1
        val = g_vals[u_push]
        while dq and dq[-1][1] >= val:
            dq.pop()
        dq.append((u_push, val))
        while dq and dq[0][0] > b + max_ticks:
            dq.popleft()
        win_best[b] = dq[0][1]
        win_best_u[b] = dq[0][0]

    out = [_DP_INF] * _DP_STATES
    best_u = [0] * _DP_STATES
    for s in range(_DP_STATES):
        rem = s + net_tick
        if rem < floor_idx:
            imp = (floor_idx - rem) * kwh_per_tick * price
            b = floor_idx
        elif rem >= _DP_STATES:
            imp = 0.0
            b = _DP_STATES - 1
        else:
            imp = 0.0
            b = rem

        if b < max_idx:
            out[s] = imp - b * unit_chg + win_best[b]
            best_u[s] = win_best_u[b]
        else:
            out[s] = imp + base_exit[b]
            best_u[s] = b
    return out, best_u


def _interp_value(table: Sequence[float], energy_kwh: float, capacity_kwh: float) -> float:
    pos = max(0.0, min(100.0, (energy_kwh / capacity_kwh) * 100.0)) * _DP_SCALE
    lo = int(math.floor(pos))
    hi = min(_DP_STATES - 1, lo + 1)
    frac = pos - lo
    return table[lo] * (1.0 - frac) + table[hi] * frac


def _compute_tail_tables(
    steps: Sequence[_SimStep],
    net_ticks: Sequence[int],
    start_idx: int,
    initial_soc: int | float,
    settings: Settings,
) -> tuple[list[list[float]], list[list[int]]]:
    """Compute unrestricted post-ring backward DP value tables down to `start_idx`."""
    capacity = settings.battery_capacity_kwh
    kwh_per_tick = capacity / (100.0 * _DP_SCALE)
    floor_idx = int(round(min(float(initial_soc), float(settings.battery_min_soc)) * _DP_SCALE))
    max_idx = int(round(float(settings.battery_target_soc) * _DP_SCALE))
    eta = settings.battery_round_trip_efficiency
    min_reserve_idx = int(round(float(settings.battery_min_soc) * _DP_SCALE))

    tail_prices = [s.price_pln_kwh for s in steps[start_idx:]] or [s.price_pln_kwh for s in steps]
    terminal_unit_val = max(0.0, min(tail_prices) * eta)
    v_term = [
        -max(0, s - min_reserve_idx) * kwh_per_tick * terminal_unit_val for s in range(_DP_STATES)
    ]

    n_tail = len(steps) - start_idx
    values: list[list[float]] = [v_term] * (n_tail + 1)
    charge_actions: list[list[int]] = [[]] * n_tail

    for offset in range(n_tail - 1, -1, -1):
        step_idx = start_idx + offset
        step = steps[step_idx]
        v_next = values[offset + 1]
        v_idle = _dp_step_idle(
            v_next, net_ticks[step_idx], step.price_pln_kwh, floor_idx, kwh_per_tick
        )
        v_chg, act_u = _dp_step_charge(
            v_cont=v_next,
            v_exit=v_next,
            net_tick=net_ticks[step_idx],
            price=step.price_pln_kwh,
            dt_hours=step.dt_hours,
            floor_idx=floor_idx,
            max_idx=max_idx,
            kwh_per_tick=kwh_per_tick,
            max_charge_kw=settings.battery_max_charge_kw,
            eta=eta,
        )
        v_cur: list[float] = [0.0] * _DP_STATES
        chosen_u: list[int] = [-1] * _DP_STATES
        for s in range(_DP_STATES):
            if v_chg[s] < v_idle[s] - 1e-6:
                v_cur[s] = v_chg[s]
                chosen_u[s] = act_u[s]
            else:
                v_cur[s] = v_idle[s]
        values[offset] = v_cur
        charge_actions[offset] = chosen_u

    return values, charge_actions


def _trace_tail_planned_windows(
    steps: Sequence[_SimStep],
    net_ticks: Sequence[int],
    start_idx: int,
    charge_actions: Sequence[Sequence[int]],
    start_energy_kwh: float,
    settings: Settings,
) -> list[PlannedWindow]:
    """Trace forward through post-24h tail DP actions to extract future planned windows."""
    if start_idx >= len(steps):
        return []
    capacity = settings.battery_capacity_kwh
    floor_idx = int(round(float(settings.battery_min_soc) * _DP_SCALE))
    s_idx = max(0, min(_DP_STATES - 1, round((start_energy_kwh / capacity) * 100.0 * _DP_SCALE)))

    active_runs: list[list[tuple[datetime, datetime, int]]] = []
    in_run = False
    for offset, step in enumerate(steps[start_idx:]):
        if not step.in_real_horizon or step.slot is None:
            break
        u = charge_actions[offset][s_idx]
        if u >= 0:
            soc_pct = max(
                settings.battery_min_soc, min(settings.battery_target_soc, round(u / _DP_SCALE))
            )
            if not in_run:
                active_runs.append([])
                in_run = True
            active_runs[-1].append((step.slot.start, step.slot.end, soc_pct))
            s_idx = u
        else:
            in_run = False
            s_idx = max(floor_idx, min(_DP_STATES - 1, s_idx + net_ticks[start_idx + offset]))

    return [
        PlannedWindow(
            start=run[0][0],
            end=run[-1][1],
            target_soc=max(item[2] for item in run),
        )
        for run in active_runs
    ]


def _extract_dp_ring_candidates(
    ring_steps: Sequence[_SimStep],
    net_ticks: Sequence[int],
    tail_at_ring: Sequence[float],
    blocked_starts: set[datetime],
    post_ev_cutoff: datetime | None,
    initial_soc: int,
    settings: Settings,
) -> tuple[list[list[PriceSlot]], list[int]]:
    """Solve 5-mode 24h ring DP (at most 2 windows) and extract windows + target SoCs."""
    n_ring = len(ring_steps)
    if n_ring == 0:
        return [], []

    capacity = settings.battery_capacity_kwh
    kwh_per_tick = capacity / (100.0 * _DP_SCALE)
    floor_idx = int(round(min(float(initial_soc), float(settings.battery_min_soc)) * _DP_SCALE))
    max_idx = int(round(float(settings.battery_target_soc) * _DP_SCALE))
    eta = settings.battery_round_trip_efficiency
    init_idx = max(0, min(_DP_STATES - 1, round(initial_soc * _DP_SCALE)))

    eligible_flags = [
        (
            step.eligible
            and step.slot is not None
            and step.slot.start not in blocked_starts
            and (post_ev_cutoff is None or step.slot.start >= post_ev_cutoff)
        )
        for step in ring_steps
    ]

    v_idle0_next = list(tail_at_ring)
    v_act1_next = list(tail_at_ring)
    v_idle1_next = list(tail_at_ring)
    v_act2_next = list(tail_at_ring)
    v_idle2_next = list(tail_at_ring)

    idle0_stay_tbl: list[list[float]] = [[]] * n_ring
    idle1_stay_tbl: list[list[float]] = [[]] * n_ring
    act1_tbl: list[list[float]] = [list(tail_at_ring)] * (n_ring + 1)
    idle1_tbl: list[list[float]] = [list(tail_at_ring)] * (n_ring + 1)
    act2_tbl: list[list[float]] = [list(tail_at_ring)] * (n_ring + 1)
    idle2_tbl: list[list[float]] = [list(tail_at_ring)] * (n_ring + 1)
    act1_u_tbl: list[list[int]] = [[]] * n_ring
    act2_u_tbl: list[list[int]] = [[]] * n_ring

    for t in range(n_ring - 1, -1, -1):
        step = ring_steps[t]
        nt = net_ticks[t]
        price = step.price_pln_kwh

        v_idle2 = _dp_step_idle(v_idle2_next, nt, price, floor_idx, kwh_per_tick)
        if eligible_flags[t]:
            v_act2, u2 = _dp_step_charge(
                v_cont=v_act2_next,
                v_exit=v_idle2_next,
                net_tick=nt,
                price=price,
                dt_hours=step.dt_hours,
                floor_idx=floor_idx,
                max_idx=max_idx,
                kwh_per_tick=kwh_per_tick,
                max_charge_kw=settings.battery_max_charge_kw,
                eta=eta,
            )
            # Slight tie-breaker against spawning a 2nd window when 1 window achieves same cost
            v_act2_pen = [val + 1e-5 for val in v_act2]
        else:
            v_act2_pen = [_DP_INF] * _DP_STATES
            u2 = [-1] * _DP_STATES

        v_idle1_stay = _dp_step_idle(v_idle1_next, nt, price, floor_idx, kwh_per_tick)
        v_idle1 = [min(v_idle1_stay[s], v_act2_pen[s]) for s in range(_DP_STATES)]

        if eligible_flags[t]:
            v_act1, u1 = _dp_step_charge(
                v_cont=v_act1_next,
                v_exit=v_idle1_next,
                net_tick=nt,
                price=price,
                dt_hours=step.dt_hours,
                floor_idx=floor_idx,
                max_idx=max_idx,
                kwh_per_tick=kwh_per_tick,
                max_charge_kw=settings.battery_max_charge_kw,
                eta=eta,
            )
        else:
            v_act1 = [_DP_INF] * _DP_STATES
            u1 = [-1] * _DP_STATES

        v_idle0_stay = _dp_step_idle(v_idle0_next, nt, price, floor_idx, kwh_per_tick)
        v_idle0 = [min(v_idle0_stay[s], v_act1[s]) for s in range(_DP_STATES)]

        idle0_stay_tbl[t] = v_idle0_stay
        idle1_stay_tbl[t] = v_idle1_stay
        act1_tbl[t] = v_act1
        idle1_tbl[t] = v_idle1
        act2_tbl[t] = v_act2_pen
        idle2_tbl[t] = v_idle2
        act1_u_tbl[t] = u1
        act2_u_tbl[t] = u2

        v_idle0_next = v_idle0
        v_act1_next = v_act1
        v_idle1_next = v_idle1
        v_act2_next = v_act2_pen
        v_idle2_next = v_idle2

    # Trace forward from (t=0, s=init_idx, mode=0)
    win1_slots: list[PriceSlot] = []
    win1_socs: list[int] = []
    win2_slots: list[PriceSlot] = []
    win2_socs: list[int] = []

    mode = 0
    s = init_idx
    for t in range(n_ring):
        step = ring_steps[t]
        nt = net_ticks[t]
        if mode == 0:
            if eligible_flags[t] and act1_tbl[t][s] < idle0_stay_tbl[t][s] - 1e-6:
                mode = 1
            else:
                s = max(floor_idx, min(_DP_STATES - 1, s + nt))
                continue
        if mode == 1:
            assert step.slot is not None
            u = act1_u_tbl[t][s]
            soc_pct = max(
                settings.battery_min_soc + 1,
                min(settings.battery_target_soc, round(u / _DP_SCALE)),
            )
            win1_slots.append(step.slot)
            win1_socs.append(soc_pct)
            s = u
            if act1_tbl[t + 1][s] <= idle1_tbl[t + 1][s] + 1e-6 and (
                t + 1 < n_ring and eligible_flags[t + 1]
            ):
                mode = 1
            else:
                mode = 2
            continue
        if mode == 2:
            if eligible_flags[t] and act2_tbl[t][s] < idle1_stay_tbl[t][s] - 1e-6:
                mode = 3
            else:
                s = max(floor_idx, min(_DP_STATES - 1, s + nt))
                continue
        if mode == 3:
            assert step.slot is not None
            u = act2_u_tbl[t][s]
            soc_pct = max(
                settings.battery_min_soc + 1,
                min(settings.battery_target_soc, round(u / _DP_SCALE)),
            )
            win2_slots.append(step.slot)
            win2_socs.append(soc_pct)
            s = u
            if act2_tbl[t + 1][s] <= idle2_tbl[t + 1][s] + 1e-6 and (
                t + 1 < n_ring and eligible_flags[t + 1]
            ):
                mode = 3
            else:
                mode = 4
            continue
        s = max(floor_idx, min(_DP_STATES - 1, s + nt))

    windows: list[list[PriceSlot]] = []
    targets: list[int] = []
    if win1_slots:
        windows.append(win1_slots)
        targets.append(max(win1_socs))
    if win2_slots:
        windows.append(win2_slots)
        targets.append(max(win2_socs))
    return windows, targets


def _candidate_variants(
    dp_windows: list[list[PriceSlot]],
    dp_targets: list[int],
    eligible_slots: Sequence[PriceSlot],
    settings: Settings,
    tz: ZoneInfo,
) -> list[tuple[list[list[PriceSlot]], list[int]]]:
    """Generate DP candidates, neighbor `target_soc` tweaks, split windows, and heuristics."""
    candidates: list[tuple[list[list[PriceSlot]], list[int]]] = [([], [])]
    min_on_soc = min(settings.battery_target_soc, settings.battery_min_soc + 1)
    max_soc = settings.battery_target_soc

    def _clamp(soc: int) -> int:
        return max(min_on_soc, min(max_soc, soc))

    if dp_windows:
        candidates.append((dp_windows, dp_targets))
        # Neighbor target_soc adjustments to resolve 0.5%-to-1% integer rounding
        if len(dp_windows) == 1:
            t0 = dp_targets[0]
            for delta in (-2, -1, 1, 2):
                candidates.append((dp_windows, [_clamp(t0 + delta)]))
            candidates.append((dp_windows, [max_soc]))
            # If a multi-hour window spans differing prices, test splitting target_soc
            w0 = dp_windows[0]
            if len(w0) >= 2 and any(
                abs(w0[i].price_pln_kwh - w0[0].price_pln_kwh) > 1e-4 for i in range(1, len(w0))
            ):
                for split_at in range(1, len(w0)):
                    for bridge_soc in range(min(max_soc, 35), max_soc, 15):
                        candidates.append(([w0[:split_at], w0[split_at:]], [bridge_soc, max_soc]))
        elif len(dp_windows) == 2:
            t0, t1 = dp_targets[0], dp_targets[1]
            for d0 in (-2, -1, 0, 1, 2):
                for d1 in (-2, -1, 0, 1, 2):
                    candidates.append((dp_windows, [_clamp(t0 + d0), _clamp(t1 + d1)]))
            candidates.append((dp_windows, [_clamp(t0), max_soc]))
            candidates.append((dp_windows, [max_soc, max_soc]))

    # Include classic price-minimum 1-2 window selections as safety net
    if eligible_slots:
        max_hours = min(
            len(eligible_slots),
            max(1, math.ceil(settings.battery_capacity_kwh / settings.battery_max_charge_kw)),
        )
        for h in range(1, min(max_hours, 6) + 1):
            wins = _select_deye_windows(eligible_slots, hours_needed=h, tz=tz)
            if wins:
                candidates.append((wins, [max_soc] * len(wins)))

    # Deduplicate by (window start timestamps, targets)
    seen: set[tuple[tuple[tuple[float, ...], ...], tuple[int, ...]]] = set()
    unique: list[tuple[list[list[PriceSlot]], list[int]]] = []
    for wins, targs in candidates:
        key = (
            tuple(tuple(s.start.timestamp() for s in w) for w in wins),
            tuple(targs),
        )
        if key not in seen:
            seen.add(key)
            unique.append((wins, targs))
    return unique


def _optimize_deye_schedule(
    settings: Settings,
    initial_soc: int,
    steps: Sequence[_SimStep],
    ring_step_count: int,
    real_step_count: int,
    net_ticks: Sequence[int],
    tail_values: Sequence[Sequence[float]],
    tail_actions: Sequence[Sequence[int]],
    blocked_starts: set[datetime],
    post_ev_cutoff: datetime | None,
    tz: ZoneInfo,
) -> _DeyeDpSolution:
    """Solve holistic DP + exact continuous refinement for one EV constraint cutoff."""
    if not steps or ring_step_count == 0:
        idle = build_idle_tou_slots(settings.battery_min_soc)
        return _DeyeDpSolution(
            windows=[],
            window_target_socs=[],
            tou_slots=idle,
            planned_windows=[],
            grid_deficit_kwh=0.0,
            objective_pln=0.0,
            ring_end_energy_kwh=(initial_soc / 100.0) * settings.battery_capacity_kwh,
            eval_grid_cost_pln=0.0,
            eval_end_energy_kwh=(initial_soc / 100.0) * settings.battery_capacity_kwh,
        )

    capacity = settings.battery_capacity_kwh
    ring_steps = steps[:ring_step_count]
    eval_steps = steps[:real_step_count]
    tail_at_ring = tail_values[0]

    dp_windows, dp_targets = _extract_dp_ring_candidates(
        ring_steps=ring_steps,
        net_ticks=net_ticks[:ring_step_count],
        tail_at_ring=tail_at_ring,
        blocked_starts=blocked_starts,
        post_ev_cutoff=post_ev_cutoff,
        initial_soc=initial_soc,
        settings=settings,
    )
    eligible_slots = [
        s.slot
        for s in ring_steps
        if s.slot is not None
        and s.eligible
        and s.slot.start not in blocked_starts
        and (post_ev_cutoff is None or s.slot.start >= post_ev_cutoff)
    ]

    variants = _candidate_variants(dp_windows, dp_targets, eligible_slots, settings, tz)

    def _eval_candidate(
        wins: list[list[PriceSlot]],
        targs: list[int],
    ) -> tuple[float, int, int, float, list[TouSlot], TrajectoryResult]:
        tou = map_windows_to_tou_slots(
            windows=wins,
            planned_soc=targs[-1] if targs else settings.battery_min_soc,
            min_soc=settings.battery_min_soc,
            tz=tz,
            window_target_socs=targs if targs else None,
        )
        ring_sim = simulate_tou_trajectory(
            tou_slots=tou,
            steps=ring_steps,
            initial_soc=initial_soc,
            settings=settings,
            tz=tz,
            apply_tou_only_in_ring=True,
        )
        total_obj = ring_sim.grid_cost_pln + _interp_value(
            tail_at_ring, ring_sim.end_energy_kwh, capacity
        )
        first_ts = wins[0][0].start.timestamp() if wins else 0.0
        total_h = sum(len(w) for w in wins)
        return (total_obj, len(wins), total_h, first_ts, tou, ring_sim)

    idle_eval = _eval_candidate([], [])
    best = idle_eval
    best_wins: list[list[PriceSlot]] = []
    best_targs: list[int] = []
    for wins, targs in variants[1:]:
        cand = _eval_candidate(wins, targs)
        cand_key = (round(cand[0], 4), cand[1], cand[2], cand[3])
        best_key = (round(best[0], 4), best[1], best[2], best[3])
        if cand_key < best_key and cand[0] < idle_eval[0] - 1e-4:
            best = cand
            best_wins, best_targs = wins, targs

    _, _, _, _, chosen_tou, ring_sim = best

    ring_planned = [
        PlannedWindow(
            start=w[0].start,
            end=w[-1].end,
            target_soc=t_soc,
        )
        for w, t_soc in zip(best_wins, best_targs, strict=True)
    ]
    tail_planned = _trace_tail_planned_windows(
        steps=steps,
        net_ticks=net_ticks,
        start_idx=ring_step_count,
        charge_actions=tail_actions,
        start_energy_kwh=ring_sim.end_energy_kwh,
        settings=settings,
    )
    eval_opt_sim = simulate_tou_trajectory(
        tou_slots=chosen_tou,
        steps=eval_steps,
        initial_soc=initial_soc,
        settings=settings,
        tz=tz,
        apply_tou_only_in_ring=True,
        post_ring_windows=tail_planned,
    )

    return _DeyeDpSolution(
        windows=best_wins,
        window_target_socs=best_targs,
        tou_slots=chosen_tou,
        planned_windows=[*ring_planned, *tail_planned],
        grid_deficit_kwh=round(ring_sim.battery_grid_charged_kwh, 3),
        objective_pln=ring_sim.grid_cost_pln
        + _interp_value(tail_at_ring, ring_sim.end_energy_kwh, capacity),
        ring_end_energy_kwh=ring_sim.end_energy_kwh,
        eval_grid_cost_pln=eval_opt_sim.grid_cost_pln,
        eval_end_energy_kwh=eval_opt_sim.end_energy_kwh,
    )


def _standalone_ev_baseline_cost(
    ev_recommendations: Sequence[EvChargeRecommendation],
    ring_slots: Sequence[PriceSlot],
    postponed_map: Mapping[str, datetime],
    current_time: datetime,
    tz: ZoneInfo,
    ev_max_charge_kw: float,
) -> float:
    """Estimate manual standalone EV charging cost selecting each EV's cheapest window."""
    grid_recs = [r for r in ev_recommendations if r.mode == "grid_cheap" and r.slots]
    if not grid_recs:
        return 0.0

    used_starts: set[datetime] = set()
    total_ev_cost = 0.0
    for rec in grid_recs:
        raw_cutoff = postponed_map.get(rec.vehicle_key)
        cutoff_local = (
            raw_cutoff.astimezone(tz)
            if raw_cutoff is not None and raw_cutoff.astimezone(tz) > current_time
            else None
        )
        avail = [
            s
            for s in ring_slots
            if s.start not in used_starts and (cutoff_local is None or s.start >= cutoff_local)
        ]
        slices = _candidate_ev_slices(avail, desired_hours=len(rec.slots))
        if slices:
            cheapest = min(
                slices,
                key=lambda sl: (
                    round(sum(s.price_pln_kwh for s in sl), 6),
                    sl[0].start.timestamp(),
                ),
            )
        else:
            cheapest = list(rec.slots)
        for s in cheapest:
            used_starts.add(s.start)
        total_ev_cost += ev_max_charge_kw * sum(s.price_pln_kwh for s in cheapest)
    return total_ev_cost


def _format_distance(distance_m: float | None) -> str:
    if distance_m is None:
        return "away"
    if distance_m < 1000.0:
        return f"{distance_m:.0f}m"
    return f"{distance_m / 1000.0:.1f}km"


def plan_charging_schedule(
    settings: Settings,
    inverter: InverterStatus,
    price_slots: Sequence[PriceSlot],
    solar_forecast: SolarForecast,
    vehicles: Sequence[VehicleStatus] = (),
    now: datetime | None = None,
    postponed_vehicles: Mapping[str, datetime] | None = None,
    active_ev_windows: Mapping[str, tuple[datetime, datetime]] | None = None,
    paused_vehicles: Collection[str] = (),
    usage_profile: UsageProfileState | None = None,
) -> ChargingPlan:
    """Generate a single-cycle holistic optimization plan for EV alerts and Deye TOU slots."""
    tz = ZoneInfo(settings.timezone)
    current_time = (now or datetime.now(tz=UTC)).astimezone(tz)
    current_hour_start = current_time.replace(minute=0, second=0, microsecond=0)
    ring_horizon_end = current_hour_start + timedelta(hours=24)
    postponed_map = postponed_vehicles or {}
    active_windows_map = active_ev_windows or {}
    paused_set = set(paused_vehicles)

    # Deduplicate and localize all future tariff slots (up to ~36h+)
    dedup_slots: dict[datetime, PriceSlot] = {}
    for raw_slot in price_slots:
        loc = _localize_slot(raw_slot, tz)
        if loc.end > current_time:
            dedup_slots[loc.start] = loc
    all_upcoming_slots = sorted(dedup_slots.values(), key=lambda s: s.start)
    ring_slots = [s for s in all_upcoming_slots if s.start < ring_horizon_end]

    expected_pv_kwh = solar_forecast.effective_kwh_between(current_time, ring_horizon_end)
    solar_sufficient = expected_pv_kwh >= settings.solar_sufficient_kwh_threshold

    steps, ring_step_count, real_step_count = _build_simulation_steps(
        settings=settings,
        all_upcoming_slots=all_upcoming_slots,
        solar_forecast=solar_forecast,
        usage_profile=usage_profile,
        current_time=current_time,
        ring_horizon_end=ring_horizon_end,
        tz=tz,
    )
    capacity = settings.battery_capacity_kwh
    kwh_per_tick = capacity / (100.0 * _DP_SCALE)
    net_ticks = _compute_net_ticks(steps, kwh_per_tick) if steps else []

    if steps and ring_step_count > 0:
        tail_values, tail_actions = _compute_tail_tables(
            steps=steps,
            net_ticks=net_ticks,
            start_idx=ring_step_count,
            initial_soc=inverter.battery_soc,
            settings=settings,
        )
        eval_tail_offset = max(0, real_step_count - ring_step_count)
        eval_tail_values = tail_values[eval_tail_offset]
    else:
        tail_values = [[0.0] * _DP_STATES]
        tail_actions = []
        eval_tail_values = [0.0] * _DP_STATES

    ev_actively_charging: list[str] = []
    ev_recommendations: list[EvChargeRecommendation] = []
    blocked_ev_hours: list[datetime] = []
    post_ev_cutoff: datetime | None = None
    rationale_parts: list[str] = [
        f"PV24h={expected_pv_kwh:.2f}kWh (sufficient={solar_sufficient}, "
        f"threshold={settings.solar_sufficient_kwh_threshold:.1f}kWh)"
    ]

    charging_vehicles = [v for v in vehicles if v.is_charging]
    active_vehicles = [v for v in charging_vehicles if v.is_at_home is not False]
    away_charging = [v for v in charging_vehicles if v.is_at_home is False]
    for away_v in away_charging:
        rationale_parts.append(
            f"{away_v.display_name} charging away from home "
            f"({_format_distance(away_v.distance_from_home_m)}); not blocking home Deye TOU"
        )

    if active_vehicles:
        ev_actively_charging = [v.vehicle_key for v in active_vehicles]
        active_ends = [
            current_time
            + timedelta(
                minutes=(
                    v.time_remaining_minutes
                    if v.time_remaining_minutes and v.time_remaining_minutes > 0
                    else _DEFAULT_ACTIVE_EV_MINUTES
                )
            )
            for v in active_vehicles
        ]
        max_active_end = max(active_ends)
        blocked_slots = [s for s in ring_slots if s.start < max_active_end]
        blocked_ev_hours = [s.start for s in blocked_slots]
        post_ev_cutoff = max((s.end for s in blocked_slots), default=max_active_end)
        names = ", ".join(v.display_name for v in active_vehicles)
        rationale_parts.append(
            f"Active EV charging ({names}); skipped EV alerts and blocked "
            f"{len(blocked_ev_hours)}h until {post_ev_cutoff.strftime('%H:%M')}"
        )
    else:
        reserved_starts: set[datetime] = set()
        reserved_slots_all: list[PriceSlot] = []
        if solar_sufficient:
            for vehicle in vehicles:
                threshold = _vehicle_threshold(vehicle, settings)
                if vehicle.soc_pct > threshold:
                    continue
                if vehicle.is_at_home is False:
                    rationale_parts.append(
                        f"{vehicle.display_name} ({vehicle.soc_pct}%<={threshold}%) "
                        f"away from home ({_format_distance(vehicle.distance_from_home_m)}); "
                        "deferred EV charging"
                    )
                    continue
                if vehicle.vehicle_key in paused_set:
                    rationale_parts.append(
                        f"{vehicle.display_name} ({vehicle.soc_pct}%<={threshold}%) "
                        "paused after max missed windows; deferred EV charging"
                    )
                    continue

                raw_cutoff = postponed_map.get(vehicle.vehicle_key)
                cutoff_local = (
                    raw_cutoff.astimezone(tz)
                    if raw_cutoff is not None and raw_cutoff.astimezone(tz) > current_time
                    else None
                )
                available_for_ev = [
                    s
                    for s in ring_slots
                    if s.start not in reserved_starts
                    and (cutoff_local is None or s.start >= cutoff_local)
                ]
                if not available_for_ev:
                    if cutoff_local is not None:
                        rationale_parts.append(
                            f"{vehicle.display_name} postponed until "
                            f"{cutoff_local.strftime('%Y-%m-%d %H:%M')}; "
                            "no eligible slots in horizon yet"
                        )
                    continue

                active_bounds = (
                    active_windows_map.get(vehicle.vehicle_key) if cutoff_local is None else None
                )
                chosen: list[PriceSlot] = []
                win_str = ""
                if active_bounds is not None:
                    w_start = active_bounds[0].astimezone(tz)
                    w_end = active_bounds[1].astimezone(tz)
                    chosen = [s for s in available_for_ev if s.start < w_end and s.end > w_start]
                    if chosen:
                        win_str = f"{w_start.strftime('%H:%M')}-{w_end.strftime('%H:%M')}"

                if not chosen:
                    chosen = _select_solar_ev_window(available_for_ev, solar_forecast)
                    if not chosen:
                        continue
                    win_str = _format_window(chosen, tz)

                ev_recommendations.append(
                    EvChargeRecommendation(
                        vehicle_key=vehicle.vehicle_key,
                        display_name=vehicle.display_name,
                        soc_pct=vehicle.soc_pct,
                        threshold_pct=threshold,
                        mode="solar_slow",
                        recommended_window=win_str,
                        slots=chosen,
                        recommended_amps=settings.ev_slow_charge_amps,
                    )
                )
                for s in chosen:
                    reserved_starts.add(s.start)
                    reserved_slots_all.append(s)
                postpone_note = (
                    f" (postponed >= {cutoff_local.strftime('%H:%M')})"
                    if cutoff_local is not None
                    else ""
                )
                rationale_parts.append(
                    f"Recommend {vehicle.display_name} ({vehicle.soc_pct}%<={threshold}%) "
                    f"solar_slow {win_str}{postpone_note}"
                )
        else:
            pinned_entries: list[
                tuple[int, VehicleStatus, int, datetime | None, list[PriceSlot], str]
            ] = []
            deferred_specs: list[tuple[int, VehicleStatus, int, datetime | None]] = []

            for idx, vehicle in enumerate(vehicles):
                threshold = _vehicle_threshold(vehicle, settings)
                if vehicle.soc_pct > threshold:
                    continue
                if vehicle.is_at_home is False:
                    rationale_parts.append(
                        f"{vehicle.display_name} ({vehicle.soc_pct}%<={threshold}%) "
                        f"away from home ({_format_distance(vehicle.distance_from_home_m)}); "
                        "deferred EV charging"
                    )
                    continue
                if vehicle.vehicle_key in paused_set:
                    rationale_parts.append(
                        f"{vehicle.display_name} ({vehicle.soc_pct}%<={threshold}%) "
                        "paused after max missed windows; deferred EV charging"
                    )
                    continue

                raw_cutoff = postponed_map.get(vehicle.vehicle_key)
                cutoff_local = (
                    raw_cutoff.astimezone(tz)
                    if raw_cutoff is not None and raw_cutoff.astimezone(tz) > current_time
                    else None
                )
                available_for_pinned = [
                    s
                    for s in ring_slots
                    if s.start not in reserved_starts
                    and (cutoff_local is None or s.start >= cutoff_local)
                ]
                active_bounds = (
                    active_windows_map.get(vehicle.vehicle_key) if cutoff_local is None else None
                )
                if active_bounds is not None and available_for_pinned:
                    w_start = active_bounds[0].astimezone(tz)
                    w_end = active_bounds[1].astimezone(tz)
                    chosen_pinned = [
                        s for s in available_for_pinned if s.start < w_end and s.end > w_start
                    ]
                    if chosen_pinned:
                        win_str = f"{w_start.strftime('%H:%M')}-{w_end.strftime('%H:%M')}"
                        for s in chosen_pinned:
                            reserved_starts.add(s.start)
                            reserved_slots_all.append(s)
                        pinned_entries.append(
                            (idx, vehicle, threshold, cutoff_local, chosen_pinned, win_str)
                        )
                        continue
                deferred_specs.append((idx, vehicle, threshold, cutoff_local))

            flexible_entries: list[
                tuple[int, VehicleStatus, int, datetime | None, list[list[PriceSlot]]]
            ] = []
            for idx, vehicle, threshold, cutoff_local in deferred_specs:
                available_for_ev = [
                    s
                    for s in ring_slots
                    if s.start not in reserved_starts
                    and (cutoff_local is None or s.start >= cutoff_local)
                ]
                if not available_for_ev:
                    if cutoff_local is not None:
                        rationale_parts.append(
                            f"{vehicle.display_name} postponed until "
                            f"{cutoff_local.strftime('%Y-%m-%d %H:%M')}; "
                            "no eligible slots in horizon yet"
                        )
                    continue
                slices = _candidate_ev_slices(available_for_ev)
                if slices:
                    flexible_entries.append((idx, vehicle, threshold, cutoff_local, slices))

            assignments: list[tuple[list[PriceSlot], ...]] = []
            if len(flexible_entries) == 1:
                assignments = [(sl,) for sl in flexible_entries[0][4]]
            elif len(flexible_entries) >= 2:
                if len(flexible_entries) > 2:
                    flexible_entries = flexible_entries[:2]
                assignments = [
                    (sl0, sl1)
                    for sl0 in flexible_entries[0][4]
                    for sl1 in flexible_entries[1][4]
                    if {s.start for s in sl0}.isdisjoint({s.start for s in sl1})
                ]
                if not assignments:
                    flexible_entries = flexible_entries[:1]
                    assignments = [(sl0,) for sl0 in flexible_entries[0][4]]

            chosen_flexible: list[
                tuple[int, VehicleStatus, int, datetime | None, list[PriceSlot], str]
            ] = []
            if assignments:
                deye_cache: dict[datetime, _DeyeDpSolution] = {}
                for combo in assignments:
                    combo_slots = [s for sl in combo for s in sl]
                    cutoff_dt = max(s.end for s in (*reserved_slots_all, *combo_slots))
                    if cutoff_dt in deye_cache:
                        continue
                    combo_blocked = {s.start for s in (*reserved_slots_all, *combo_slots)}
                    deye_cache[cutoff_dt] = _optimize_deye_schedule(
                        settings=settings,
                        initial_soc=inverter.battery_soc,
                        steps=steps,
                        ring_step_count=ring_step_count,
                        real_step_count=real_step_count,
                        net_ticks=net_ticks,
                        tail_values=tail_values,
                        tail_actions=tail_actions,
                        blocked_starts=combo_blocked,
                        post_ev_cutoff=cutoff_dt,
                        tz=tz,
                    )

                def _combo_score(
                    combo: tuple[list[PriceSlot], ...],
                ) -> tuple[float, int, tuple[tuple[float, float], ...]]:
                    cutoff_dt = max(
                        s.end for s in (*reserved_slots_all, *(s for sl in combo for s in sl))
                    )
                    d_sol = deye_cache[cutoff_dt]
                    ev_costs = [
                        settings.ev_max_charge_kw * sum(s.price_pln_kwh for s in sl) for sl in combo
                    ]
                    total_cost = round(sum(ev_costs) + d_sol.objective_pln, 6)
                    ev_tie = tuple(
                        (round(ev_costs[i], 6), combo[i][0].start.timestamp())
                        for i in range(len(combo))
                    )
                    return (total_cost, len(d_sol.windows), ev_tie)

                best_combo = min(assignments, key=_combo_score)
                for entry, chosen_slice in zip(flexible_entries, best_combo, strict=True):
                    idx, vehicle, threshold, cutoff_local, _ = entry
                    chosen_flexible.append(
                        (
                            idx,
                            vehicle,
                            threshold,
                            cutoff_local,
                            chosen_slice,
                            _format_window(chosen_slice, tz),
                        )
                    )

            all_selected = sorted((*pinned_entries, *chosen_flexible), key=lambda item: item[0])
            for _, vehicle, threshold, cutoff_local, chosen, win_str in all_selected:
                ev_recommendations.append(
                    EvChargeRecommendation(
                        vehicle_key=vehicle.vehicle_key,
                        display_name=vehicle.display_name,
                        soc_pct=vehicle.soc_pct,
                        threshold_pct=threshold,
                        mode="grid_cheap",
                        recommended_window=win_str,
                        slots=chosen,
                        recommended_amps=None,
                    )
                )
                for s in chosen:
                    reserved_starts.add(s.start)
                    reserved_slots_all.append(s)
                postpone_note = (
                    f" (postponed >= {cutoff_local.strftime('%H:%M')})"
                    if cutoff_local is not None
                    else ""
                )
                rationale_parts.append(
                    f"Recommend {vehicle.display_name} ({vehicle.soc_pct}%<={threshold}%) "
                    f"grid_cheap {win_str}{postpone_note}"
                )

        if reserved_slots_all:
            blocked_ev_hours = sorted({s.start for s in reserved_slots_all})
            post_ev_cutoff = max(s.end for s in reserved_slots_all)

    # Step 2: Holistic full-horizon optimization for Deye TOU slots
    if not ring_slots or not steps:
        target_tou_slots = build_idle_tou_slots(min_soc=settings.battery_min_soc)
        grid_deficit_kwh = 0.0
        planned_windows: list[PlannedWindow] = []
        predicted_opt_pln = 0.0
        predicted_base_pln = 0.0
        predicted_savings_pln = 0.0
        horizon_hours = 0.0
        rationale_parts.append("No upcoming tariff slots available: Deye TOU grid-charging OFF")
    else:
        blocked_set = set(blocked_ev_hours)
        sol = _optimize_deye_schedule(
            settings=settings,
            initial_soc=inverter.battery_soc,
            steps=steps,
            ring_step_count=ring_step_count,
            real_step_count=real_step_count,
            net_ticks=net_ticks,
            tail_values=tail_values,
            tail_actions=tail_actions,
            blocked_starts=blocked_set,
            post_ev_cutoff=post_ev_cutoff,
            tz=tz,
        )
        target_tou_slots = sol.tou_slots
        grid_deficit_kwh = sol.grid_deficit_kwh
        planned_windows = sol.planned_windows

        # Baseline simulation: home battery grid_charge=OFF completely
        idle_slots = build_idle_tou_slots(min_soc=settings.battery_min_soc)
        eval_steps = steps[:real_step_count]
        base_sim = simulate_tou_trajectory(
            tou_slots=idle_slots,
            steps=eval_steps,
            initial_soc=inverter.battery_soc,
            settings=settings,
            tz=tz,
            apply_tou_only_in_ring=True,
        )
        terminal_diff_pln = _interp_value(
            eval_tail_values, base_sim.end_energy_kwh, capacity
        ) - _interp_value(eval_tail_values, sol.eval_end_energy_kwh, capacity)
        if terminal_diff_pln >= 0.0:
            opt_home_cost = sol.eval_grid_cost_pln
            base_home_cost = base_sim.grid_cost_pln + terminal_diff_pln
        else:
            opt_home_cost = sol.eval_grid_cost_pln - terminal_diff_pln
            base_home_cost = base_sim.grid_cost_pln

        opt_ev_cost = sum(
            settings.ev_max_charge_kw * sum(s.price_pln_kwh for s in rec.slots)
            for rec in ev_recommendations
            if rec.mode == "grid_cheap"
        )
        base_ev_cost = _standalone_ev_baseline_cost(
            ev_recommendations=ev_recommendations,
            ring_slots=ring_slots,
            postponed_map=postponed_map,
            current_time=current_time,
            tz=tz,
            ev_max_charge_kw=settings.ev_max_charge_kw,
        )

        predicted_opt_pln = round(max(0.0, opt_home_cost + opt_ev_cost), 2)
        predicted_base_pln = round(max(0.0, base_home_cost + base_ev_cost), 2)
        predicted_savings_pln = round(predicted_base_pln - predicted_opt_pln, 2)
        horizon_hours = round((eval_steps[-1].end - current_time).total_seconds() / 3600.0, 2)

        if not sol.windows:
            if solar_sufficient:
                rationale_parts.append("Sunny/survival mode: Deye TOU grid-charging OFF")
            elif post_ev_cutoff is not None and not [
                s for s in ring_slots if s.start not in blocked_set and s.start >= post_ev_cutoff
            ]:
                rationale_parts.append(
                    "0 post-EV slots remain in 24h ring: Deye TOU grid-charging OFF"
                )
            else:
                rationale_parts.append(
                    f"Battery SoC {inverter.battery_soc}% + PV/tariffs optimal without grid "
                    "charge: Deye TOU grid-charging OFF"
                )
        else:
            win_labels = [
                f"{_format_window(w, tz)}->{t_soc}%"
                for w, t_soc in zip(sol.windows, sol.window_target_socs, strict=True)
            ]
            rationale_parts.append(
                f"Holistic plan deficit={grid_deficit_kwh:.2f}kWh "
                f"(SoC {inverter.battery_soc}%): Deye windows {', '.join(win_labels)}"
            )
        rationale_parts.append(
            f"EstCost({horizon_hours:.0f}h)={predicted_opt_pln:.2f}PLN vs "
            f"base={predicted_base_pln:.2f}PLN (save={predicted_savings_pln:+.2f}PLN)"
        )

    return ChargingPlan(
        generated_at=current_time,
        solar_sufficient=solar_sufficient,
        expected_pv_kwh=expected_pv_kwh,
        grid_deficit_kwh=grid_deficit_kwh,
        predicted_optimized_cost_pln=predicted_opt_pln,
        predicted_baseline_cost_pln=predicted_base_pln,
        predicted_savings_pln=predicted_savings_pln,
        horizon_hours=horizon_hours,
        ev_actively_charging=ev_actively_charging,
        blocked_ev_hours=blocked_ev_hours,
        ev_recommendations=ev_recommendations,
        target_tou_slots=target_tou_slots,
        planned_windows=planned_windows,
        rationale="; ".join(rationale_parts),
    )


def ev_conflicts_with_locked_tou(
    fresh_plan: ChargingPlan,
    locked_slots: Sequence[TouSlot],
    price_slots: Sequence[PriceSlot],
    now: datetime,
    tz: ZoneInfo,
) -> bool:
    """Return True if active EV charging or EV reservations conflict with `locked_slots`."""
    if not fresh_plan.ev_actively_charging and not fresh_plan.ev_recommendations:
        return False

    active_tou = _tou_active_intervals(locked_slots)
    if not active_tou:
        return False

    ev_intervals: list[tuple[int, int]] = []
    for hour_start in fresh_plan.blocked_ev_hours:
        ev_intervals.extend(
            _clock_intervals_for_slot(hour_start, hour_start + timedelta(hours=1), tz)
        )
    if not ev_intervals and fresh_plan.ev_actively_charging:
        local_now = now.astimezone(tz)
        ev_intervals.extend(
            _clock_intervals_for_slot(local_now, local_now + timedelta(hours=1), tz)
        )

    if _intervals_overlap(ev_intervals, active_tou):
        return True

    if not fresh_plan.solar_sufficient and fresh_plan.blocked_ev_hours:
        post_ev_cutoff = max(
            dt.astimezone(tz) + timedelta(hours=1) for dt in fresh_plan.blocked_ev_hours
        )
        local_now = now.astimezone(tz)
        horizon_end = local_now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=24)
        for slot in price_slots:
            s_local = _localize_slot(slot, tz)
            if (
                s_local.end > local_now
                and s_local.start < post_ev_cutoff
                and s_local.start < horizon_end
                and _intervals_overlap(
                    _clock_intervals_for_slot(s_local.start, s_local.end, tz), active_tou
                )
            ):
                return True

    return False


def extract_ev_constraints(plan: ChargingPlan) -> dict[str, str]:
    """Return per-vehicle EV constraint descriptors active in `plan`."""
    constraints: dict[str, str] = {}
    for veh_key in sorted(plan.ev_actively_charging):
        constraints[veh_key] = "charging"
    for rec in sorted(plan.ev_recommendations, key=lambda r: r.vehicle_key):
        if rec.slots:
            end_utc = rec.slots[-1].end.astimezone(UTC).isoformat()
            constraints[rec.vehicle_key] = f"window:{rec.recommended_window}@{end_utc}"
        else:
            constraints[rec.vehicle_key] = f"window:{rec.recommended_window}"
    return constraints


def should_replan_deye_schedule(
    fresh_plan: ChargingPlan,
    inverter: InverterStatus,
    price_slots: Sequence[PriceSlot],
    state: AppState,
    effective_dry_run: bool,
    now: datetime,
    tz: ZoneInfo,
    force_replan: bool = False,
    cleared_ev_vehicles: Collection[str] = (),
    degraded_vehicles: Collection[str] = (),
    settings: Settings | None = None,
    solar_forecast: SolarForecast | None = None,
    usage_profile: UsageProfileState | None = None,
) -> tuple[bool, str]:
    """Decide whether Deye TOU slots should update via high-signal triggers or rolling MPC."""
    local_now = now.astimezone(tz)
    current_price_horizon = max((s.end.astimezone(tz) for s in price_slots), default=None)
    has_persisted = len(state.last_deye_schedule) == 6
    locked_slots: list[TouSlot] | None
    if has_persisted:
        locked_slots = [TouSlot.from_record(r) for r in state.last_deye_schedule]
    elif len(inverter.tou_slots) == 6 and inverter.tou_enabled:
        locked_slots = list(inverter.tou_slots)
    else:
        locked_slots = None

    if locked_slots is None:
        return True, "initial_plan"

    if force_replan:
        return True, "manual_postpone_replan"

    if state.last_run_dry_run is True and not effective_dry_run:
        return True, "dry_run_to_live_transition"

    if ev_conflicts_with_locked_tou(fresh_plan, locked_slots, price_slots, now, tz):
        return True, "ev_conflict_override"

    if is_tou_grid_charging_at(locked_slots, local_now):
        return False, "active_charging_window_locked"

    degraded_set = set(degraded_vehicles)
    fresh_constraints = extract_ev_constraints(fresh_plan)
    prior_constraints = state.deye_plan_ev_constraints

    if any(v not in fresh_constraints for v in cleared_ev_vehicles) or any(
        veh_key not in fresh_constraints and veh_key not in degraded_set
        for veh_key in prior_constraints
    ):
        return True, "ev_constraint_cleared"

    if any(
        (prior_val := prior_constraints.get(veh_key)) is not None
        and fresh_val != "charging"
        and prior_val != fresh_val
        for veh_key, fresh_val in fresh_constraints.items()
    ):
        return True, "ev_window_changed"

    if any(
        (rec_state := state.vehicle_alerts.get(rec.vehicle_key)) is not None
        and rec_state.recommended_window is not None
        and (
            rec_state.recommended_window != rec.recommended_window
            or (
                rec.slots
                and rec_state.window_end is not None
                and rec_state.window_end != rec.slots[-1].end
            )
        )
        for rec in fresh_plan.ev_recommendations
    ):
        return True, "ev_window_changed"

    if not has_persisted or state.deye_plan_horizon_end is None:
        return True, "initial_plan"

    prev_horizon = state.deye_plan_horizon_end.astimezone(tz)
    if current_price_horizon is not None and current_price_horizon > prev_horizon:
        return True, "new_tariff_horizon"
    if local_now >= prev_horizon:
        return True, "tariff_horizon_expired"

    if (
        state.deye_plan_solar_sufficient is not None
        and state.deye_plan_solar_sufficient != fresh_plan.solar_sufficient
    ):
        return True, "solar_regime_changed"

    # Never steal a locked EV slot via MPC/rotation during a transient CarData outage
    # or while an EV with a prior reservation is actively charging at home
    if any(veh_key in degraded_set for veh_key in prior_constraints) or any(
        prior_constraints.get(veh_key, "").startswith("window:") and fresh_val == "charging"
        for veh_key, fresh_val in fresh_constraints.items()
    ):
        return False, "mpc_within_deadband"

    schedule_diff = diff_tou_schedules(locked_slots, fresh_plan.target_tou_slots)
    if not schedule_diff.has_changes:
        return False, "mpc_within_deadband"

    # Rotate off completed windows or bring post-24h planned windows into the 24h TOU clock ring
    ring_horizon_end = local_now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=24)
    locked_intervals = _tou_active_intervals(locked_slots)
    fresh_intervals = _tou_active_intervals(fresh_plan.target_tou_slots)
    completed_windows = [w for w in state.deye_planned_windows if w.end.astimezone(tz) <= local_now]
    if completed_windows:
        upcoming_unscheduled = any(
            w.end.astimezone(tz) > local_now
            and w.start.astimezone(tz) < ring_horizon_end
            and not _intervals_overlap(
                _clock_intervals_for_slot(w.start, w.end, tz), locked_intervals
            )
            for w in state.deye_planned_windows
        )
        completed_turned_off = any(
            _intervals_overlap(_clock_intervals_for_slot(w.start, w.end, tz), locked_intervals)
            and not _intervals_overlap(
                _clock_intervals_for_slot(w.start, w.end, tz), fresh_intervals
            )
            for w in completed_windows
        )
        if upcoming_unscheduled or completed_turned_off:
            return True, "window_completed_rotation"

    # Rolling MPC savings deadband check
    eff_settings = settings or Settings(_env_file=None)
    eff_solar = solar_forecast or SolarForecast(fetched_at=now)
    dedup_slots: dict[datetime, PriceSlot] = {}
    for raw_slot in price_slots:
        loc = _localize_slot(raw_slot, tz)
        if loc.end > local_now:
            dedup_slots[loc.start] = loc
    all_upcoming = sorted(dedup_slots.values(), key=lambda s: s.start)
    if all_upcoming:
        steps, ring_count, real_count = _build_simulation_steps(
            settings=eff_settings,
            all_upcoming_slots=all_upcoming,
            solar_forecast=eff_solar,
            usage_profile=usage_profile,
            current_time=local_now,
            ring_horizon_end=ring_horizon_end,
            tz=tz,
        )
        if steps and ring_count > 0:
            capacity = eff_settings.battery_capacity_kwh
            kwh_per_tick = capacity / (100.0 * _DP_SCALE)
            net_ticks = _compute_net_ticks(steps, kwh_per_tick)
            tail_values, _ = _compute_tail_tables(
                steps=steps,
                net_ticks=net_ticks,
                start_idx=ring_count,
                initial_soc=inverter.battery_soc,
                settings=eff_settings,
            )
            ring_tail = tail_values[0]
            ring_steps = steps[:ring_count]
            locked_sim = simulate_tou_trajectory(
                tou_slots=locked_slots,
                steps=ring_steps,
                initial_soc=inverter.battery_soc,
                settings=eff_settings,
                tz=tz,
                apply_tou_only_in_ring=True,
            )
            fresh_sim = simulate_tou_trajectory(
                tou_slots=fresh_plan.target_tou_slots,
                steps=ring_steps,
                initial_soc=inverter.battery_soc,
                settings=eff_settings,
                tz=tz,
                apply_tou_only_in_ring=True,
            )
            locked_net = locked_sim.grid_cost_pln + _interp_value(
                ring_tail, locked_sim.end_energy_kwh, capacity
            )
            fresh_net = fresh_sim.grid_cost_pln + _interp_value(
                ring_tail, fresh_sim.end_energy_kwh, capacity
            )
            savings_gain = locked_net - fresh_net
            if savings_gain >= eff_settings.min_replan_savings_pln:
                return True, "mpc_cost_improvement"

    return False, "mpc_within_deadband"
