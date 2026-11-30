"""High-level holistic EV + Deye battery optimization coordinator."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from src.config import Settings
from src.engine.dp import (
    SimulationContext,
    _DeyeDpSolution,
    _optimize_deye_schedule,
    build_simulation_context,
)
from src.engine.mpc import (
    ev_conflicts_with_locked_tou,
    extract_ev_constraints,
    merge_persisted_ev_constraints,
    reconcile_held_plan,
    should_replan_deye_schedule,
)
from src.engine.simulator import TrajectoryResult, _interp_value, simulate_tou_trajectory
from src.engine.tou import (
    _contiguous_runs,
    _format_window,
    build_idle_tou_slots,
    is_tou_grid_charging_at,
    map_windows_to_tou_slots,
)
from src.engine.usage import UsageProfileState
from src.models import (
    ChargingPlan,
    EvChargeRecommendation,
    InverterStatus,
    PlannedWindow,
    PriceSlot,
    SolarForecast,
    VehicleStatus,
)

__all__ = [
    "SimulationContext",
    "TrajectoryResult",
    "build_idle_tou_slots",
    "build_simulation_context",
    "ev_conflicts_with_locked_tou",
    "extract_ev_constraints",
    "is_tou_grid_charging_at",
    "map_windows_to_tou_slots",
    "merge_persisted_ev_constraints",
    "plan_charging_schedule",
    "reconcile_held_plan",
    "should_replan_deye_schedule",
    "simulate_tou_trajectory",
]

_DEFAULT_EV_GRID_HOURS = 3
_DEFAULT_EV_SOLAR_HOURS = 4
_DEFAULT_ACTIVE_EV_MINUTES = 180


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
    sim_context: SimulationContext | None = None,
) -> ChargingPlan:
    """Generate a single-cycle holistic optimization plan for EV alerts and Deye TOU slots."""
    ctx = sim_context or build_simulation_context(
        settings=settings,
        inverter_soc=inverter.battery_soc,
        price_slots=price_slots,
        solar_forecast=solar_forecast,
        usage_profile=usage_profile,
        now=now,
    )
    tz = ctx.tz
    current_time = ctx.current_time
    ring_horizon_end = ctx.ring_horizon_end
    ring_slots = ctx.ring_slots
    steps = ctx.steps
    ring_step_count = ctx.ring_step_count
    real_step_count = ctx.real_step_count
    net_ticks = ctx.net_ticks
    tail_values = ctx.tail_values
    tail_actions = ctx.tail_actions
    eval_tail_values = ctx.eval_tail_values
    capacity = settings.battery_capacity_kwh

    postponed_map = postponed_vehicles or {}
    active_windows_map = active_ev_windows or {}
    paused_set = set(paused_vehicles)

    expected_pv_kwh = solar_forecast.effective_kwh_between(current_time, ring_horizon_end)
    solar_sufficient = expected_pv_kwh >= settings.solar_sufficient_kwh_threshold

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
            # In solar_sufficient mode EV uses daytime PV slow-charge;
            # allow overnight micro-bridges.
            post_ev_cutoff = (
                max(s.end for s in reserved_slots_all) if not solar_sufficient else None
            )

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

        # Baseline: home battery grid_charge=OFF completely over horizon_hours; credit terminal
        # energy strictly against opt_home_cost so baseline reflects real horizon cash cost.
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
        base_home_cost = base_sim.grid_cost_pln
        opt_home_cost = sol.eval_grid_cost_pln - terminal_diff_pln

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
