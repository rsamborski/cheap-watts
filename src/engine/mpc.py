"""Rolling MPC replan gating, EV constraint state tracking, and held-plan reconciliation."""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

from src.config import Settings
from src.engine.diff import diff_tou_schedules
from src.engine.dp import SimulationContext, build_simulation_context
from src.engine.simulator import _interp_value, _localize_slot, simulate_tou_trajectory
from src.engine.tou import (
    _clock_intervals_for_slot,
    _has_uncovered_overlap,
    _interval_is_covered,
    _intervals_overlap,
    _tou_active_intervals,
    build_idle_tou_slots,
    is_tou_grid_charging_at,
)
from src.engine.usage import UsageProfileState
from src.models import (
    ChargingPlan,
    InverterStatus,
    PlannedWindow,
    PriceSlot,
    SolarForecast,
    TouSlot,
)
from src.state import AppState, PlannedWindowRecord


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


def merge_persisted_ev_constraints(
    prior: Mapping[str, str],
    fresh_plan: ChargingPlan,
    degraded_vehicles: Collection[str],
    replan_deye: bool,
) -> dict[str, str]:
    """Keep persisted EV constraints current even when `replan_deye=False`."""
    fresh = extract_ev_constraints(fresh_plan)
    degraded = set(degraded_vehicles)
    if replan_deye:
        merged = {k: v for k, v in prior.items() if k in degraded}
        merged.update(fresh)
        return merged

    merged = dict(prior)
    for veh_key, fresh_val in fresh.items():
        if veh_key not in merged or fresh_val != "charging":
            merged[veh_key] = fresh_val
    return merged


def reconcile_held_plan(
    fresh_plan: ChargingPlan,
    locked_slots: Sequence[TouSlot],
    persisted_windows: Sequence[PlannedWindowRecord | PlannedWindow],
    deye_plan_reason: str,
    inverter: InverterStatus,
    settings: Settings,
    sim_context: SimulationContext,
) -> ChargingPlan:
    """Recompute deficit, horizon costs, windows, and rationale for held `locked_slots`."""
    held_all = [
        PlannedWindow(start=w.start, end=w.end, target_soc=w.target_soc)
        for w in persisted_windows
        if w.end > sim_context.current_time
    ]
    held_post_ring = [w for w in held_all if w.end > sim_context.ring_horizon_end]

    held_deficit = fresh_plan.grid_deficit_kwh
    held_opt_pln = fresh_plan.predicted_optimized_cost_pln
    held_savings_pln = fresh_plan.predicted_savings_pln

    if sim_context.steps and sim_context.ring_step_count > 0:
        ring_steps = sim_context.steps[: sim_context.ring_step_count]
        eval_steps = sim_context.steps[: sim_context.real_step_count]
        ring_sim = simulate_tou_trajectory(
            tou_slots=locked_slots,
            steps=ring_steps,
            initial_soc=inverter.battery_soc,
            settings=settings,
            tz=sim_context.tz,
            apply_tou_only_in_ring=True,
        )
        held_eval_sim = simulate_tou_trajectory(
            tou_slots=locked_slots,
            steps=eval_steps,
            initial_soc=inverter.battery_soc,
            settings=settings,
            tz=sim_context.tz,
            apply_tou_only_in_ring=True,
            post_ring_windows=held_post_ring,
        )
        base_eval_sim = simulate_tou_trajectory(
            tou_slots=build_idle_tou_slots(settings.battery_min_soc),
            steps=eval_steps,
            initial_soc=inverter.battery_soc,
            settings=settings,
            tz=sim_context.tz,
            apply_tou_only_in_ring=True,
        )
        capacity = settings.battery_capacity_kwh
        terminal_diff_pln = _interp_value(
            sim_context.eval_tail_values, base_eval_sim.end_energy_kwh, capacity
        ) - _interp_value(sim_context.eval_tail_values, held_eval_sim.end_energy_kwh, capacity)
        opt_home_cost = held_eval_sim.grid_cost_pln - terminal_diff_pln
        opt_ev_cost = sum(
            settings.ev_max_charge_kw * sum(s.price_pln_kwh for s in rec.slots)
            for rec in fresh_plan.ev_recommendations
            if rec.mode == "grid_cheap"
        )
        held_deficit = round(ring_sim.battery_grid_charged_kwh, 3)
        held_opt_pln = round(max(0.0, opt_home_cost + opt_ev_cost), 2)
        held_savings_pln = round(fresh_plan.predicted_baseline_cost_pln - held_opt_pln, 2)

    deye_prefixes = (
        "Holistic plan",
        "Sunny/survival mode",
        "0 post-EV slots",
        "Battery SoC",
        "No upcoming tariff slots",
        "EstCost(",
    )
    leading_parts = [
        part.strip()
        for part in fresh_plan.rationale.split(";")
        if part.strip() and not part.strip().startswith(deye_prefixes)
    ]
    active_labels = [
        f"{s.start_time}-{s.end_time}->{s.target_soc}%" for s in locked_slots if s.grid_charge
    ]
    deye_summary = (
        f"Held Deye TOU deficit={held_deficit:.2f}kWh "
        f"(SoC {inverter.battery_soc}%): {', '.join(active_labels) or 'grid-charging OFF'}"
    )
    leading_parts.append(deye_summary)
    if (
        fresh_plan.horizon_hours > 0.0
        or held_opt_pln > 0.0
        or fresh_plan.predicted_baseline_cost_pln > 0.0
    ):
        leading_parts.append(
            f"EstCost({fresh_plan.horizon_hours:.0f}h)={held_opt_pln:.2f}PLN vs "
            f"base={fresh_plan.predicted_baseline_cost_pln:.2f}PLN "
            f"(save={held_savings_pln:+.2f}PLN)"
        )
    leading_parts.append(f"Deye TOU schedule held ({deye_plan_reason})")

    return fresh_plan.model_copy(
        update={
            "target_tou_slots": list(locked_slots),
            "planned_windows": held_all,
            "grid_deficit_kwh": held_deficit,
            "predicted_optimized_cost_pln": held_opt_pln,
            "predicted_savings_pln": held_savings_pln,
            "rationale": "; ".join(leading_parts),
        }
    )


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
    sim_context: SimulationContext | None = None,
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
    current_hour_start = local_now.replace(minute=0, second=0, microsecond=0)
    ring_horizon_end = current_hour_start + timedelta(hours=24)
    locked_intervals = _tou_active_intervals(locked_slots)
    fresh_intervals = _tou_active_intervals(fresh_plan.target_tou_slots)

    upcoming_unscheduled = False
    for planned_w in state.deye_planned_windows:
        w_start = max(planned_w.start.astimezone(tz), current_hour_start)
        w_end = min(planned_w.end.astimezone(tz), ring_horizon_end)
        if w_end <= w_start or w_end <= local_now:
            continue
        req_ivs = _clock_intervals_for_slot(w_start, w_end, tz)
        if not _interval_is_covered(req_ivs, locked_intervals) and _intervals_overlap(
            req_ivs, fresh_intervals
        ):
            upcoming_unscheduled = True
            break

    completed_windows = [w for w in state.deye_planned_windows if w.end.astimezone(tz) <= local_now]
    completed_turned_off = any(
        _has_uncovered_overlap(
            _clock_intervals_for_slot(w.start, w.end, tz),
            locked_intervals,
            fresh_intervals,
        )
        for w in completed_windows
    )
    if upcoming_unscheduled or completed_turned_off:
        return True, "window_completed_rotation"

    # Rolling MPC savings deadband check
    eff_settings = settings or Settings(_env_file=None)
    eff_solar = solar_forecast or SolarForecast(fetched_at=now)
    ctx = sim_context or build_simulation_context(
        settings=eff_settings,
        inverter_soc=inverter.battery_soc,
        price_slots=price_slots,
        solar_forecast=eff_solar,
        usage_profile=usage_profile,
        now=local_now,
    )
    if ctx.steps and ctx.ring_step_count > 0:
        capacity = eff_settings.battery_capacity_kwh
        ring_tail = ctx.tail_values[0]
        ring_steps = ctx.steps[: ctx.ring_step_count]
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
