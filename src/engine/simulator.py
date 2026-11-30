"""Continuous battery energy and grid-cost trajectory simulation."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from src.config import Settings
from src.engine.tou import _tou_slot_at
from src.engine.usage import UsageProfileState, predict_load_kwh_between
from src.models import PlannedWindow, PriceSlot, SolarForecast, TouSlot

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


def _localize_slot(slot: PriceSlot, tz: ZoneInfo) -> PriceSlot:
    return PriceSlot(
        start=slot.start.astimezone(tz),
        end=slot.end.astimezone(tz),
        price_pln_kwh=slot.price_pln_kwh,
        price_net_pln_kwh=slot.price_net_pln_kwh,
        currency=slot.currency,
    )


def _build_simulation_steps(
    settings: Settings,
    all_upcoming_slots: Sequence[PriceSlot],
    solar_forecast: SolarForecast,
    usage_profile: UsageProfileState | None,
    current_time: datetime,
    ring_horizon_end: datetime,
    tz: ZoneInfo,
    reference_price_slots: Sequence[PriceSlot] = (),
) -> tuple[list[_SimStep], int, int]:
    """Build chronological simulation steps: 24h ring + remaining real horizon + periodic tail.

    Uses ``reference_price_slots`` (including elapsed hours of today) when looking up matching
    clock-hour tariffs for the periodic continuation tail so pre-14:00 runs preserve night/morning
    tariff troughs and peaks. Returns ``(steps, ring_step_count, real_step_count)``.
    """
    if not all_upcoming_slots:
        return [], 0, 0

    current_hour_start = current_time.replace(minute=0, second=0, microsecond=0)
    ref_slots = list(reference_price_slots) if reference_price_slots else list(all_upcoming_slots)
    price_by_start = {s.start: s.price_pln_kwh for s in ref_slots}
    avg_price = sum(s.price_pln_kwh for s in ref_slots) / len(ref_slots)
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
    """Simulate continuous battery energy and grid PLN cost under `tou_slots` across `steps`.

    Models Deye SG04LP3 hardware semantics where each slot's `target_soc` also sets the discharge
    floor even when `grid_charge=False`.
    """
    capacity = settings.battery_capacity_kwh
    min_reserve_kwh = (settings.battery_min_soc / 100.0) * capacity
    energy = max(0.0, min(capacity, (float(initial_soc) / 100.0) * capacity))
    base_floor_kwh = min(energy, min_reserve_kwh)
    eta = settings.battery_round_trip_efficiency

    grid_cost = 0.0
    battery_grid_charged = 0.0
    min_energy_seen = energy

    for step in steps:
        step_mid = step.start + (step.end - step.start) / 2
        target_soc: int | None = None
        step_floor_kwh = min(energy, base_floor_kwh)

        if step.in_ring or not apply_tou_only_in_ring:
            slot_info = _tou_slot_at(tou_slots, step_mid.astimezone(tz)) if tou_slots else None
            if slot_info is not None:
                slot_soc, slot_gc = slot_info
                if slot_gc:
                    target_soc = slot_soc
                else:
                    step_floor_kwh = min(energy, (slot_soc / 100.0) * capacity)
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
                    discharged = min(max(0.0, energy - max(step_floor_kwh, target_kwh)), net_load)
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
                discharged = min(max(0.0, energy - step_floor_kwh), demand)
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


def _interp_value(table: Sequence[float], energy_kwh: float, capacity_kwh: float) -> float:
    pos = max(0.0, min(100.0, (energy_kwh / capacity_kwh) * 100.0)) * _DP_SCALE
    lo = int(math.floor(pos))
    hi = min(_DP_STATES - 1, lo + 1)
    frac = pos - lo
    return table[lo] * (1.0 - frac) + table[hi] * frac
