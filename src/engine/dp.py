"""Finite-horizon Dynamic Programming optimizer and per-cycle SimulationContext."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from src.config import Settings
from src.engine.simulator import (
    _DP_INF,
    _DP_SCALE,
    _DP_STATES,
    TrajectoryResult,
    _build_simulation_steps,
    _compute_net_ticks,
    _interp_value,
    _localize_slot,
    _SimStep,
    simulate_tou_trajectory,
)
from src.engine.tou import (
    _contiguous_runs,
    _intervals_overlap,
    _window_clock_intervals,
    build_idle_tou_slots,
    map_windows_to_tou_slots,
)
from src.engine.usage import UsageProfileState
from src.models import PlannedWindow, PriceSlot, SolarForecast, TouSlot


@dataclass(frozen=True)
class SimulationContext:
    """Precomputed simulation steps, net-load ticks, and tail DP tables shared per cycle."""

    all_localized_slots: list[PriceSlot]
    all_upcoming_slots: list[PriceSlot]
    ring_slots: list[PriceSlot]
    steps: list[_SimStep]
    ring_step_count: int
    real_step_count: int
    net_ticks: list[int]
    tail_values: list[list[float]]
    tail_actions: list[list[int]]
    eval_tail_values: list[float]
    current_time: datetime
    ring_horizon_end: datetime
    tz: ZoneInfo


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
    """O(N) charging transition aligned 1:1 with `simulate_tou_trajectory`.

    Direct household `net_load` (`net_tick < 0`) is bought from grid at `1.0 * price` without
    round-trip loss, while grid-to-battery charging up to `+max_ticks` pays `price / eta`.
    """
    # Active grid_charge >= current SoC; excess above max_idx discharges toward max_idx.
    _ = floor_idx
    max_ticks = max(1, round((max_charge_kw * dt_hours) / kwh_per_tick))
    unit_chg = (price / eta) * kwh_per_tick
    base_exit = [min(v_cont[u], v_exit[u]) for u in range(_DP_STATES)]
    g_vals = [base_exit[u] + u * unit_chg for u in range(_DP_STATES)]

    out = [_DP_INF] * _DP_STATES
    best_u = [0] * _DP_STATES

    if net_tick >= 0:
        win_best = [_DP_INF] * _DP_STATES
        win_best_u = [-1] * _DP_STATES
        dq_lt: deque[tuple[int, float]] = deque()
        for b in range(max_idx - 1, -1, -1):
            u_push = b + 1
            val = g_vals[u_push]
            while dq_lt and dq_lt[-1][1] >= val:
                dq_lt.pop()
            dq_lt.append((u_push, val))
            while dq_lt and dq_lt[0][0] > b + max_ticks:
                dq_lt.popleft()
            win_best[b] = dq_lt[0][1]
            win_best_u[b] = dq_lt[0][0]

        for s in range(_DP_STATES):
            b = min(_DP_STATES - 1, s + net_tick)
            if b < max_idx:
                out[s] = -b * unit_chg + win_best[b]
                best_u[s] = win_best_u[b]
            else:
                out[s] = base_exit[b]
                best_u[s] = b
        return out, best_u

    # net_tick < 0 (pv < load): household net_load pays 1.0 * price directly,
    # while battery charges from s up to max_idx.
    direct_imp = (-net_tick) * kwh_per_tick * price
    win_ge = [_DP_INF] * _DP_STATES
    win_ge_u = [-1] * _DP_STATES
    dq_ge: deque[tuple[int, float]] = deque()
    for b in range(max_idx, -1, -1):
        val = g_vals[b]
        while dq_ge and dq_ge[-1][1] >= val:
            dq_ge.pop()
        dq_ge.append((b, val))
        while dq_ge and dq_ge[0][0] > b + max_ticks:
            dq_ge.popleft()
        win_ge[b] = dq_ge[0][1]
        win_ge_u[b] = dq_ge[0][0]

    for s in range(_DP_STATES):
        if s <= max_idx:
            out[s] = direct_imp - s * unit_chg + win_ge[s]
            best_u[s] = win_ge_u[s]
        else:
            rem = s + net_tick
            if rem >= max_idx:
                out[s] = base_exit[rem]
            else:
                out[s] = (max_idx - rem) * kwh_per_tick * price + base_exit[max_idx]
            best_u[s] = max_idx
    return out, best_u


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


def build_simulation_context(
    settings: Settings,
    inverter_soc: int | float,
    price_slots: Sequence[PriceSlot],
    solar_forecast: SolarForecast,
    usage_profile: UsageProfileState | None = None,
    now: datetime | None = None,
) -> SimulationContext:
    """Build shared trajectory steps, net-load ticks, and tail DP tables once per cycle."""
    tz = ZoneInfo(settings.timezone)
    current_time = (now or datetime.now(tz=UTC)).astimezone(tz)
    current_hour_start = current_time.replace(minute=0, second=0, microsecond=0)
    ring_horizon_end = current_hour_start + timedelta(hours=24)

    dedup_all: dict[datetime, PriceSlot] = {}
    for raw_slot in price_slots:
        loc = _localize_slot(raw_slot, tz)
        dedup_all[loc.start] = loc
    all_localized_slots = sorted(dedup_all.values(), key=lambda s: s.start)
    all_upcoming_slots = [s for s in all_localized_slots if s.end > current_time]
    ring_slots = [s for s in all_upcoming_slots if s.start < ring_horizon_end]

    steps, ring_step_count, real_step_count = _build_simulation_steps(
        settings=settings,
        all_upcoming_slots=all_upcoming_slots,
        solar_forecast=solar_forecast,
        usage_profile=usage_profile,
        current_time=current_time,
        ring_horizon_end=ring_horizon_end,
        tz=tz,
        reference_price_slots=all_localized_slots,
    )
    capacity = settings.battery_capacity_kwh
    kwh_per_tick = capacity / (100.0 * _DP_SCALE)
    net_ticks = _compute_net_ticks(steps, kwh_per_tick) if steps else []

    if steps and ring_step_count > 0:
        tail_values, tail_actions = _compute_tail_tables(
            steps=steps,
            net_ticks=net_ticks,
            start_idx=ring_step_count,
            initial_soc=inverter_soc,
            settings=settings,
        )
        eval_tail_offset = max(0, real_step_count - ring_step_count)
        eval_tail_values = tail_values[eval_tail_offset]
    else:
        tail_values = [[0.0] * _DP_STATES]
        tail_actions = []
        eval_tail_values = [0.0] * _DP_STATES

    return SimulationContext(
        all_localized_slots=all_localized_slots,
        all_upcoming_slots=all_upcoming_slots,
        ring_slots=ring_slots,
        steps=steps,
        ring_step_count=ring_step_count,
        real_step_count=real_step_count,
        net_ticks=net_ticks,
        tail_values=tail_values,
        tail_actions=tail_actions,
        eval_tail_values=eval_tail_values,
        current_time=current_time,
        ring_horizon_end=ring_horizon_end,
        tz=tz,
    )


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


def _split_stepped_ramp(
    slots: Sequence[PriceSlot],
    socs: Sequence[int],
    throttled: Sequence[bool],
) -> tuple[list[list[PriceSlot]], list[int]]:
    """Partition a contiguous DP run only where an earlier hour intentionally throttled charge."""
    if not slots:
        return [], []
    sub_wins: list[list[PriceSlot]] = [[slots[0]]]
    sub_socs: list[int] = [socs[0]]
    for slot, soc, prev_throttled in zip(slots[1:], socs[1:], throttled[:-1], strict=True):
        prev_price = sub_wins[-1][-1].price_pln_kwh
        cur_soc = sub_socs[-1]
        if prev_throttled and soc > cur_soc + 1 and abs(slot.price_pln_kwh - prev_price) > 1e-4:
            sub_wins.append([slot])
            sub_socs.append(soc)
        else:
            sub_wins[-1].append(slot)
            sub_socs[-1] = max(cur_soc, soc)
    return sub_wins, sub_socs


def _extract_dp_ring_candidates(
    ring_steps: Sequence[_SimStep],
    net_ticks: Sequence[int],
    tail_at_ring: Sequence[float],
    blocked_starts: set[datetime],
    post_ev_cutoff: datetime | None,
    initial_soc: int,
    settings: Settings,
) -> tuple[list[list[PriceSlot]], list[int], list[list[PriceSlot]], list[int]]:
    """Solve 5-mode 24h ring DP (at most 2 windows) and extract coarse & stepped-ramp windows."""
    n_ring = len(ring_steps)
    if n_ring == 0:
        return [], [], [], []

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

    win1_slots: list[PriceSlot] = []
    win1_socs: list[int] = []
    win1_throttled: list[bool] = []
    win2_slots: list[PriceSlot] = []
    win2_socs: list[int] = []
    win2_throttled: list[bool] = []

    def _is_throttled(start_idx: int, nt_val: int, dt_h: float, end_u: int) -> bool:
        step_ticks = max(1, round((settings.battery_max_charge_kw * dt_h) / kwh_per_tick))
        base_s = start_idx if nt_val < 0 else min(_DP_STATES - 1, start_idx + nt_val)
        full_u = min(max_idx, base_s + step_ticks)
        return end_u < full_u - _DP_SCALE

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
                settings.battery_min_soc,
                min(settings.battery_target_soc, round(u / _DP_SCALE)),
            )
            win1_slots.append(step.slot)
            win1_socs.append(soc_pct)
            win1_throttled.append(_is_throttled(s, nt, step.dt_hours, u))
            s = u
            if (
                t + 1 < n_ring
                and eligible_flags[t + 1]
                and act1_tbl[t + 1][s] < idle1_tbl[t + 1][s] - 1e-6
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
                settings.battery_min_soc,
                min(settings.battery_target_soc, round(u / _DP_SCALE)),
            )
            win2_slots.append(step.slot)
            win2_socs.append(soc_pct)
            win2_throttled.append(_is_throttled(s, nt, step.dt_hours, u))
            s = u
            if (
                t + 1 < n_ring
                and eligible_flags[t + 1]
                and act2_tbl[t + 1][s] < idle2_tbl[t + 1][s] - 1e-6
            ):
                mode = 3
            else:
                mode = 4
            continue
        s = max(floor_idx, min(_DP_STATES - 1, s + nt))

    windows: list[list[PriceSlot]] = []
    targets: list[int] = []
    stepped_windows: list[list[PriceSlot]] = []
    stepped_targets: list[int] = []
    for raw_slots, raw_socs, raw_throt in (
        (win1_slots, win1_socs, win1_throttled),
        (win2_slots, win2_socs, win2_throttled),
    ):
        if not raw_slots:
            continue
        windows.append(raw_slots)
        targets.append(max(raw_socs))
        sw, st = _split_stepped_ramp(raw_slots, raw_socs, raw_throt)
        stepped_windows.extend(sw)
        stepped_targets.extend(st)
    return windows, targets, stepped_windows, stepped_targets


def _coalesce_adjacent_same_target(
    wins: Sequence[list[PriceSlot]],
    targs: Sequence[int],
) -> tuple[list[list[PriceSlot]], list[int]]:
    """Merge chronological back-to-back windows that share an identical `target_soc`."""
    if not wins:
        return [], []
    merged_w: list[list[PriceSlot]] = [list(wins[0])]
    merged_t: list[int] = [targs[0]]
    for w, t in zip(wins[1:], targs[1:], strict=True):
        if merged_w[-1][-1].end == w[0].start and merged_t[-1] == t:
            merged_w[-1].extend(w)
        else:
            merged_w.append(list(w))
            merged_t.append(t)
    return merged_w, merged_t


def _candidate_variants(
    dp_windows: list[list[PriceSlot]],
    dp_targets: list[int],
    stepped_windows: list[list[PriceSlot]],
    stepped_targets: list[int],
    eligible_slots: Sequence[PriceSlot],
    settings: Settings,
    tz: ZoneInfo,
) -> list[tuple[list[list[PriceSlot]], list[int]]]:
    """Generate DP candidates, stepped ramp candidates, neighbor tweaks, and heuristics."""
    candidates: list[tuple[list[list[PriceSlot]], list[int]]] = [([], [])]
    min_on_soc = settings.battery_min_soc
    max_soc = settings.battery_target_soc

    def _clamp(soc: int) -> int:
        return max(min_on_soc, min(max_soc, soc))

    if dp_windows:
        candidates.append((dp_windows, dp_targets))
        if stepped_windows and len(stepped_windows) <= 4 and stepped_targets != dp_targets:
            candidates.append((stepped_windows, stepped_targets))
            if len(stepped_windows) == 2:
                s0, s1 = stepped_targets
                for d0 in (-2, -1, 0, 1, 2):
                    for d1 in (-2, -1, 0, 1, 2):
                        candidates.append((stepped_windows, [_clamp(s0 + d0), _clamp(s1 + d1)]))
            elif len(stepped_windows) >= 3:
                for idx in range(len(stepped_targets)):
                    for delta in (-2, -1, 1, 2):
                        tweaked = list(stepped_targets)
                        tweaked[idx] = _clamp(tweaked[idx] + delta)
                        candidates.append((stepped_windows, tweaked))

        if len(dp_windows) == 1:
            t0 = dp_targets[0]
            for delta in (-2, -1, 1, 2):
                candidates.append((dp_windows, [_clamp(t0 + delta)]))
            if stepped_targets != dp_targets:
                for s0 in range(t0, max_soc + 1, 2):
                    candidates.append((dp_windows, [_clamp(s0)]))
            candidates.append((dp_windows, [max_soc]))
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
            if stepped_targets != dp_targets:
                for s0 in range(t0, max_soc + 1, 2):
                    candidates.append((dp_windows, [_clamp(s0), _clamp(t1)]))
                for s1 in range(t1, max_soc + 1, 2):
                    candidates.append((dp_windows, [_clamp(t0), _clamp(s1)]))
            candidates.append((dp_windows, [_clamp(t0), max_soc]))
            candidates.append((dp_windows, [max_soc, _clamp(t1)]))
            candidates.append((dp_windows, [max_soc, max_soc]))

    if eligible_slots:
        max_hours = min(
            len(eligible_slots),
            max(1, math.ceil(settings.battery_capacity_kwh / settings.battery_max_charge_kw)),
        )
        for h in range(1, min(max_hours, 6) + 1):
            wins = _select_deye_windows(eligible_slots, hours_needed=h, tz=tz)
            if wins:
                candidates.append((wins, [max_soc] * len(wins)))

    seen: set[tuple[tuple[tuple[float, ...], ...], tuple[int, ...]]] = set()
    unique: list[tuple[list[list[PriceSlot]], list[int]]] = []
    for wins, targs in candidates:
        norm_wins, norm_targs = _coalesce_adjacent_same_target(wins, targs)
        key = (
            tuple(tuple(s.start.timestamp() for s in w) for w in norm_wins),
            tuple(norm_targs),
        )
        if key not in seen:
            seen.add(key)
            unique.append((norm_wins, norm_targs))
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

    dp_windows, dp_targets, stepped_windows, stepped_targets = _extract_dp_ring_candidates(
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

    variants = _candidate_variants(
        dp_windows,
        dp_targets,
        stepped_windows,
        stepped_targets,
        eligible_slots,
        settings,
        tz,
    )

    def _eval_candidate(
        wins: list[list[PriceSlot]],
        targs: list[int],
    ) -> tuple[float, int, int, int, int, float, list[TouSlot], TrajectoryResult]:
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
        stepped_splits = sum(
            1 for i in range(len(wins) - 1) if wins[i][-1].end == wins[i + 1][0].start
        )
        disjoint_blocks = len(wins) - stepped_splits
        sum_targs = sum(targs)
        return (
            total_obj,
            disjoint_blocks,
            stepped_splits,
            total_h,
            sum_targs,
            first_ts,
            tou,
            ring_sim,
        )

    idle_eval = _eval_candidate([], [])
    best = idle_eval
    best_wins: list[list[PriceSlot]] = []
    best_targs: list[int] = []
    split_hurdle = settings.min_stepped_split_savings_pln
    for wins, targs in variants[1:]:
        cand = _eval_candidate(wins, targs)
        gain_vs_idle = idle_eval[0] - cand[0]
        # Avoid turning Deye relays ON for trivial <15 grosze maintenance charge
        if cand[7].battery_grid_charged_kwh < 0.30 and gain_vs_idle < 0.15:
            continue
        # Require >= 0.03 PLN per disjoint block and >= split_hurdle per stepped split
        cand_score = round(cand[0] + 0.03 * cand[1] + split_hurdle * cand[2], 4)
        best_score = round(best[0] + 0.03 * best[1] + split_hurdle * best[2], 4)
        cand_key = (cand_score, cand[2], cand[1], cand[3], cand[4], cand[5])
        best_key = (best_score, best[2], best[1], best[3], best[4], best[5])
        if cand_key < best_key and gain_vs_idle > 1e-4:
            best = cand
            best_wins, best_targs = wins, targs

    _, _, _, _, _, _, chosen_tou, ring_sim = best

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
