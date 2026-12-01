"""Comprehensive offline unit tests for the Phase 3 schedule planner."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from src.config import Settings
from src.engine.dp import _coalesce_adjacent_same_target
from src.engine.planner import (
    build_idle_tou_slots,
    build_simulation_context,
    ev_conflicts_with_locked_tou,
    extract_ev_constraints,
    is_tou_grid_charging_at,
    map_windows_to_tou_slots,
    plan_charging_schedule,
    should_replan_deye_schedule,
    simulate_tou_trajectory,
)
from src.engine.usage import UsageProfileState
from src.models import (
    ChargingPlan,
    DaylightWindow,
    EvChargeRecommendation,
    InverterStatus,
    PriceSlot,
    SolarForecast,
    SolarHour,
    TouSlot,
    VehicleStatus,
)
from src.state import AppState, PlannedWindowRecord, VehicleAlertRecord

WARSAW = ZoneInfo("Europe/Warsaw")


def _make_hourly_prices(
    base_start: datetime,
    prices: list[float],
) -> list[PriceSlot]:
    return [
        PriceSlot(
            start=base_start + timedelta(hours=idx),
            end=base_start + timedelta(hours=idx + 1),
            price_pln_kwh=price,
        )
        for idx, price in enumerate(prices)
    ]


def _make_solar_forecast(
    base_start: datetime,
    hourly_kwh: list[float],
) -> SolarForecast:
    hours = [
        SolarHour(
            start=base_start + timedelta(hours=idx),
            end=base_start + timedelta(hours=idx + 1),
            irradiance_wm2=kwh * 120.0,
            estimated_kwh=kwh,
        )
        for idx, kwh in enumerate(hourly_kwh)
    ]
    return SolarForecast(hours=hours, fetched_at=base_start)


def _make_inverter(soc: int = 30, tou_slots: list[TouSlot] | None = None) -> InverterStatus:
    return InverterStatus(
        device_sn="2700012345",
        battery_soc=soc,
        pv_power_w=0.0,
        tou_enabled=True,
        tou_slots=tou_slots if tou_slots is not None else build_idle_tou_slots(20),
        fetched_at=datetime(2026, 7, 15, 8, 0, tzinfo=WARSAW),
    )


def _assert_valid_deye_6_slot_ring(slots: list[TouSlot]) -> None:
    assert len(slots) == 6
    assert [s.slot_index for s in slots] == [1, 2, 3, 4, 5, 6]
    assert slots[0].start_time == "00:00"
    assert slots[-1].end_time == "00:00"
    for idx in range(6):
        assert slots[idx].end_time == slots[(idx + 1) % 6].start_time


def _count_grid_charge_windows(slots: list[TouSlot]) -> int:
    flags = [s.grid_charge for s in slots]
    if not any(flags):
        return 0
    if all(flags):
        return 1
    transitions = sum(1 for i in range(6) if not flags[i - 1] and flags[i])
    return transitions


def test_sunny_summer_disables_deye_grid_charge_and_recommends_solar_slow_ev() -> None:
    now = datetime(2026, 7, 15, 7, 0, tzinfo=WARSAW)
    day_start = datetime(2026, 7, 15, 0, 0, tzinfo=WARSAW)

    prices = _make_hourly_prices(day_start, [0.60] * 24)
    # Peak PV generation 10:00-14:00 (4.0 kWh/h -> 16 kWh in that 4h window, 26 kWh total)
    pv_profile = [
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.2,
        0.8,
        1.5,
        2.5,
        3.2,
        4.0,
        4.2,
        4.1,
        3.9,
        2.5,
        1.2,
        0.4,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
        0.0,
    ]
    forecast = _make_solar_forecast(day_start, pv_profile)

    bmw = VehicleStatus(
        vehicle_key="bmw",
        display_name="BMW",
        soc_pct=18,  # <= 20% threshold
        is_plugged_in=True,
        is_charging=False,
        fetched_at=now,
    )
    mini = VehicleStatus(
        vehicle_key="mini",
        display_name="MINI",
        soc_pct=65,  # > 40% threshold
        is_plugged_in=False,
        is_charging=False,
        fetched_at=now,
    )

    settings = Settings(
        _env_file=None,
        solar_sufficient_kwh_threshold=12.0,
        ev_slow_charge_amps=8,
    )
    plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=25),
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[bmw, mini],
        now=now,
    )

    assert plan.solar_sufficient is True
    assert plan.grid_deficit_kwh == 0.0
    _assert_valid_deye_6_slot_ring(plan.target_tou_slots)
    assert all(not slot.grid_charge for slot in plan.target_tou_slots)

    assert len(plan.ev_recommendations) == 1
    rec = plan.ev_recommendations[0]
    assert rec.vehicle_key == "bmw"
    assert rec.mode == "solar_slow"
    assert rec.recommended_amps == 8
    assert rec.recommended_window == "10:00-14:00"


def test_cloudy_winter_post_ev_ordering_and_both_evs_below_threshold() -> None:
    now = datetime(2026, 11, 15, 22, 0, tzinfo=WARSAW)
    base = datetime(2026, 11, 15, 22, 0, tzinfo=WARSAW)

    # 24h starting at 22:00:
    # 00:00-03:00 (idx 2..4) = 0.25 PLN/kWh (cheapest 3h -> BMW)
    # 03:00-06:00 (idx 5..7) = 0.30 PLN/kWh (next cheapest 3h -> MINI)
    # 06:00-08:00 (idx 8..9) = 0.38 PLN/kWh (cheapest post-EV 2h -> Deye battery!)
    hourly_rates = [0.95] * 24
    for i in (2, 3, 4):
        hourly_rates[i] = 0.25
    for i in (5, 6, 7):
        hourly_rates[i] = 0.30
    for i in (8, 9):
        hourly_rates[i] = 0.38

    prices = _make_hourly_prices(base, hourly_rates)
    forecast = _make_solar_forecast(base, [0.05] * 24)  # 1.2 kWh cloudy day

    bmw = VehicleStatus(
        vehicle_key="bmw",
        display_name="BMW",
        soc_pct=15,
        fetched_at=now,
    )
    mini = VehicleStatus(
        vehicle_key="mini",
        display_name="MINI",
        soc_pct=35,
        fetched_at=now,
    )
    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=20,
        battery_target_soc=95,
        battery_max_charge_kw=5.0,
        typical_daily_usage_kwh=12.0,
        solar_sufficient_kwh_threshold=12.0,
    )

    plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=20),
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[bmw, mini],
        now=now,
    )

    assert plan.solar_sufficient is False
    assert len(plan.ev_recommendations) == 2
    assert plan.ev_recommendations[0].vehicle_key == "bmw"
    assert plan.ev_recommendations[0].mode == "grid_cheap"
    assert plan.ev_recommendations[0].recommended_window == "00:00-03:00"
    assert plan.ev_recommendations[1].vehicle_key == "mini"
    assert plan.ev_recommendations[1].recommended_window == "03:00-06:00"

    # Buffered demand = 12.0 * 1.10 = 13.2 kWh; usable battery at 20% floor = 0.0 kWh; PV = 1.2 kWh
    # Raw shortfall = 12.0 kWh -> clamped to headroom (9.5 - 2.0 = 7.5 kWh) -> 2h at 5 kW -> 95%
    assert plan.grid_deficit_kwh == 7.5
    _assert_valid_deye_6_slot_ring(plan.target_tou_slots)
    active_slots = [s for s in plan.target_tou_slots if s.grid_charge]
    assert len(active_slots) == 1
    assert active_slots[0].start_time == "06:00"
    assert active_slots[0].end_time == "08:00"
    assert active_slots[0].target_soc == 95


def test_active_ev_charging_skips_ev_alerts_and_schedules_deye_strictly_after() -> None:
    now = datetime(2026, 11, 16, 1, 0, tzinfo=WARSAW)
    day_start = datetime(2026, 11, 16, 0, 0, tzinfo=WARSAW)

    # 01:00-03:00 is cheapest (0.20 PLN), but MINI is actively charging for 120m (until 03:00)
    hourly_rates = [0.85] * 24
    hourly_rates[1] = 0.20  # 01:00-02:00 (blocked by active EV)
    hourly_rates[2] = 0.20  # 02:00-03:00 (blocked by active EV)
    hourly_rates[4] = 0.35  # 04:00-05:00 (post-EV cheap hour)
    prices = _make_hourly_prices(day_start, hourly_rates)
    forecast = _make_solar_forecast(day_start, [0.0] * 24)

    # BMW is <= 20% AND MINI is actively charging -> must skip ALL EV threshold alerts!
    bmw_low = VehicleStatus(
        vehicle_key="bmw",
        display_name="BMW",
        soc_pct=12,
        is_charging=False,
        fetched_at=now,
    )
    mini_active = VehicleStatus(
        vehicle_key="mini",
        display_name="MINI",
        soc_pct=30,
        is_plugged_in=True,
        is_charging=True,
        time_remaining_minutes=120,
        fetched_at=now,
    )

    settings = Settings(_env_file=None, battery_max_charge_kw=5.0)
    plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=60),  # 9.5 - 6.0 = 3.5 kWh -> 1 hour needed
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[bmw_low, mini_active],
        now=now,
    )

    assert plan.ev_actively_charging == ["mini"]
    assert plan.ev_recommendations == []
    assert len(plan.blocked_ev_hours) == 2

    active_tou = [s for s in plan.target_tou_slots if s.grid_charge]
    assert len(active_tou) == 1
    assert active_tou[0].start_time == "04:00"
    assert active_tou[0].end_time == "05:00"


def test_deye_consolidates_scattered_cheap_hours_into_at_most_two_windows() -> None:
    now = datetime(2026, 11, 16, 0, 0, tzinfo=WARSAW)
    # 4 isolated cheap single hours at 01:00, 05:00, 11:00, 16:00, while battery needs 3 hours!
    # Planner must NOT create 3 separate 1-hour windows; it must consolidate into <= 2 windows!
    hourly_rates = [0.90] * 24
    hourly_rates[1] = 0.20  # 01:00-02:00
    hourly_rates[2] = 0.45  # 02:00-03:00 (adjacent to 01:00 -> 2h window costs 0.65)
    hourly_rates[5] = 0.21  # 05:00-06:00
    hourly_rates[11] = 0.22  # 11:00-12:00
    hourly_rates[16] = 0.23  # 16:00-17:00

    prices = _make_hourly_prices(now, hourly_rates)
    forecast = _make_solar_forecast(now, [0.0] * 24)

    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=15.0,
        battery_min_soc=20,
        battery_target_soc=95,
        battery_max_charge_kw=3.5,
        typical_daily_usage_kwh=15.0,
    )
    # Current 30% (4.5 kWh), target 95% (14.25 kWh) -> deficit 9.75 kWh -> ceil(9.75/3.5) = 3h
    plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=30),
        price_slots=prices,
        solar_forecast=forecast,
        now=now,
    )

    _assert_valid_deye_6_slot_ring(plan.target_tou_slots)
    window_count = _count_grid_charge_windows(plan.target_tou_slots)
    assert window_count == 2

    # DP consolidates cheapest hours (01:00, 05:00, 11:00) into 2 contiguous relay blocks
    # via stepped pass-through (01-05->56%, 05-06->80%, 11-12->80%), beating 01-03+05-06 by 1.77 PLN
    active_tou = [(s.start_time, s.end_time) for s in plan.target_tou_slots if s.grid_charge]
    assert active_tou == [("01:00", "05:00"), ("05:00", "06:00"), ("11:00", "12:00")]


def test_daily_usage_cap_limits_grid_charging_below_battery_target_soc() -> None:
    now = datetime(2026, 11, 16, 0, 0, tzinfo=WARSAW)
    hourly_rates = [0.70] * 24
    hourly_rates[2] = 0.30
    prices = _make_hourly_prices(now, hourly_rates)
    forecast = _make_solar_forecast(now, [0.0] * 24)
    # 0.5 kWh total PV across the day
    forecast = _make_solar_forecast(now, [0.5] + [0.0] * 23)

    # Battery is 10 kWh, min_soc=20% (2.0 kWh), target_soc=95% (9.5 kWh),
    # BUT typical_daily_usage_kwh is only 4.0 kWh -> usage cap = 2.0 + 4.0 = 6.0 kWh (60% SoC)!
    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=20,
        battery_target_soc=95,
        battery_max_charge_kw=5.0,
        typical_daily_usage_kwh=4.0,
    )
    plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=25),  # 2.5 kWh current
        price_slots=prices,
        solar_forecast=forecast,
        now=now,
    )

    # Buffered demand = 4.0 * 1.10 = 4.4 kWh/day; 02:00-03:00 caps charge strictly below 95%!
    assert 3.0 <= plan.grid_deficit_kwh <= 3.8
    active_slots = [s for s in plan.target_tou_slots if s.grid_charge]
    assert len(active_slots) == 1
    assert active_slots[0].start_time == "02:00"
    assert active_slots[0].end_time == "03:00"
    assert 55 <= active_slots[0].target_soc <= 65


def test_min_soc_15pct_reserve_excluded_and_10pct_usage_buffer() -> None:
    now = datetime(2026, 11, 16, 0, 0, tzinfo=WARSAW)
    hourly_rates = [0.80] * 24
    hourly_rates[2] = 0.22
    hourly_rates[3] = 0.24
    prices = _make_hourly_prices(now, hourly_rates)
    # 5.22 kWh expected PV across 24h
    forecast = _make_solar_forecast(now, [0.0] * 10 + [2.61, 2.61] + [0.0] * 12)

    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=15,
        battery_target_soc=95,
        battery_max_charge_kw=5.0,
        typical_daily_usage_kwh=12.0,
        usage_buffer_pct=10.0,
        solar_sufficient_kwh_threshold=12.0,
    )
    # Battery starts at 15% floor (0 usable kWh); 10:00-12:00 adds 5.22 kWh PV -> caps below 95%
    # so free midday PV is absorbed without spilling while covering 13.2 kWh buffered daily usage!
    plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=15),
        price_slots=prices,
        solar_forecast=forecast,
        now=now,
    )

    assert plan.grid_deficit_kwh == 6.9
    active_slots = [s for s in plan.target_tou_slots if s.grid_charge]
    assert len(active_slots) == 1
    assert active_slots[0].start_time == "02:00"
    assert active_slots[0].end_time == "04:00"
    assert active_slots[0].target_soc == 84


def test_missing_tomorrow_prices_before_1400_and_midnight_wrap_mapping() -> None:
    # 11:00 CET before tomorrow's Day-Ahead prices are published (only today 00:00..24:00 exists)
    day_start = datetime(2026, 11, 15, 0, 0, tzinfo=WARSAW)
    now = datetime(2026, 11, 15, 11, 0, tzinfo=WARSAW)

    hourly_rates = [0.80] * 24
    hourly_rates[13] = 0.32  # 13:00-14:00 today
    hourly_rates[23] = 0.28  # 23:00-00:00 tonight
    today_only_prices = _make_hourly_prices(day_start, hourly_rates)
    forecast = _make_solar_forecast(day_start, [0.0] * 24)

    settings = Settings(_env_file=None, battery_max_charge_kw=4.0)
    plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=35),  # 9.5 - 3.5 = 6.0 kWh -> 2 hours needed
        price_slots=today_only_prices,
        solar_forecast=forecast,
        now=now,
    )

    _assert_valid_deye_6_slot_ring(plan.target_tou_slots)
    active = [(s.start_time, s.end_time) for s in plan.target_tou_slots if s.grid_charge]
    assert active == [("13:00", "14:00"), ("23:00", "00:00")]

    # Midnight-wrapping window (23:00 -> 01:00) maps cleanly onto 00:00-01:00 & 23:00-00:00
    wrap_slots = [
        PriceSlot(
            start=datetime(2026, 11, 15, 23, 0, tzinfo=WARSAW),
            end=datetime(2026, 11, 16, 0, 0, tzinfo=WARSAW),
            price_pln_kwh=0.20,
        ),
        PriceSlot(
            start=datetime(2026, 11, 16, 0, 0, tzinfo=WARSAW),
            end=datetime(2026, 11, 16, 1, 0, tzinfo=WARSAW),
            price_pln_kwh=0.20,
        ),
    ]
    mapped = map_windows_to_tou_slots([wrap_slots], planned_soc=85, min_soc=20, tz=WARSAW)
    _assert_valid_deye_6_slot_ring(mapped)
    assert (
        mapped[0].start_time == "00:00" and mapped[0].end_time == "01:00" and mapped[0].grid_charge
    )
    assert (
        mapped[-1].start_time == "23:00"
        and mapped[-1].end_time == "00:00"
        and mapped[-1].grid_charge
    )

    # Empty upcoming price horizon degrades safely to grid-charge OFF
    empty_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=30),
        price_slots=[],
        solar_forecast=forecast,
        now=now,
    )
    assert empty_plan.grid_deficit_kwh == 0.0
    assert all(not s.grid_charge for s in empty_plan.target_tou_slots)

    # Low-sun day where battery SoC (95%) already covers daily target -> 0 deficit, grid-charge OFF
    already_full_plan = plan_charging_schedule(
        settings=settings.model_copy(update={"typical_daily_usage_kwh": 4.0}),
        inverter=_make_inverter(soc=95),
        price_slots=today_only_prices,
        solar_forecast=forecast,
        now=now,
    )
    assert already_full_plan.solar_sufficient is False
    assert already_full_plan.grid_deficit_kwh == 0.0
    assert all(not s.grid_charge for s in already_full_plan.target_tou_slots)

    # Active EV session covering the entire remaining horizon -> 0 post-EV slots -> grid-charge OFF
    late_now = datetime(2026, 11, 15, 22, 0, tzinfo=WARSAW)
    ev_until_midnight = VehicleStatus(
        vehicle_key="bmw",
        display_name="BMW",
        soc_pct=30,
        is_plugged_in=True,
        is_charging=True,
        time_remaining_minutes=120,
        fetched_at=late_now,
    )
    blocked_horizon_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=30),
        price_slots=today_only_prices,
        solar_forecast=forecast,
        vehicles=[ev_until_midnight],
        now=late_now,
    )
    assert all(not s.grid_charge for s in blocked_horizon_plan.target_tou_slots)


def test_mid_hour_24h_horizon_prevents_duplicate_clock_hour_collision() -> None:
    """Reproduces 23:35 CET bug where now+24h included tonight & tomorrow 23:00-00:00."""
    now = datetime(2026, 11, 16, 23, 35, tzinfo=WARSAW)
    base = datetime(2026, 11, 16, 0, 0, tzinfo=WARSAW)

    hourly_rates = [0.90] * 48
    hourly_rates[23] = 0.20  # Nov 16 23:00-00:00 (in-progress hour)
    hourly_rates[24] = 0.20  # Nov 17 00:00-01:00
    hourly_rates[29] = 0.28  # Nov 17 05:00-06:00
    hourly_rates[47] = 0.19  # Nov 17 23:00-00:00 (outside current_hour_start+24h!)
    prices = _make_hourly_prices(base, hourly_rates)
    forecast = _make_solar_forecast(base, [0.0] * 48)

    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=15,
        battery_target_soc=95,
        battery_max_charge_kw=2.0,
        typical_daily_usage_kwh=12.0,
        usage_buffer_pct=10.0,
    )
    plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=44),  # 5.10 kWh deficit -> ceil(5.1/2.0) = 3 hours
        price_slots=prices,
        solar_forecast=forecast,
        now=now,
    )

    _assert_valid_deye_6_slot_ring(plan.target_tou_slots)
    active_tou = [(s.start_time, s.end_time) for s in plan.target_tou_slots if s.grid_charge]
    assert active_tou == [("00:00", "01:00"), ("05:00", "06:00"), ("23:00", "00:00")]


def test_should_replan_deye_schedule_sticky_lock_and_overrides() -> None:
    mon_00 = datetime(2026, 11, 16, 0, 0, tzinfo=WARSAW)
    t_1856 = datetime(2026, 11, 16, 18, 56, tzinfo=WARSAW)
    t_2335 = datetime(2026, 11, 16, 23, 35, tzinfo=WARSAW)
    t_0105 = datetime(2026, 11, 17, 1, 5, tzinfo=WARSAW)
    t_1430 = datetime(2026, 11, 17, 14, 30, tzinfo=WARSAW)

    # Mon+Tue tariffs (48h) with cheap Mon 22:00-01:00 and Tue 05:00-06:00
    mon_tue_rates = [0.90] * 48
    for idx in (22, 23, 24, 29):
        mon_tue_rates[idx] = 0.22
    mon_tue_prices = _make_hourly_prices(mon_00, mon_tue_rates)

    # Mon+Tue+Wed tariffs (72h) simulating Day-Ahead publish
    mon_wed_rates = list(mon_tue_rates) + [0.90] * 24
    for idx in (48, 49, 50, 51):
        mon_wed_rates[idx] = 0.15
    mon_wed_prices = _make_hourly_prices(mon_00, mon_wed_rates)

    forecast_dry = _make_solar_forecast(mon_00, [0.0] * 72)
    forecast_sunny = _make_solar_forecast(mon_00, [1.5] * 72)
    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=15,
        battery_target_soc=95,
        battery_max_charge_kw=2.0,
        typical_daily_usage_kwh=12.0,
        solar_sufficient_kwh_threshold=12.0,
    )

    plan_1856 = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=15),
        price_slots=mon_tue_prices,
        solar_forecast=forecast_dry,
        now=t_1856,
    )
    assert is_tou_grid_charging_at(plan_1856.target_tou_slots, t_2335) is True
    assert is_tou_grid_charging_at(plan_1856.target_tou_slots, t_0105) is False

    # 1. Empty state + TOU disabled -> initial_plan
    empty_state = AppState()
    inv_disabled = InverterStatus(
        device_sn="2700012345",
        battery_soc=15,
        tou_enabled=False,
        tou_slots=build_idle_tou_slots(15),
        fetched_at=t_1856,
    )
    replan, reason = should_replan_deye_schedule(
        plan_1856, inv_disabled, mon_tue_prices, empty_state, False, t_1856, WARSAW
    )
    assert (replan, reason) == (True, "initial_plan")

    # Save committed 18:56 plan
    locked_inv = _make_inverter(soc=44, tou_slots=plan_1856.target_tou_slots)
    state = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in plan_1856.target_tou_slots],
        deye_plan_horizon_end=mon_tue_prices[-1].end,
        deye_plan_solar_sufficient=False,
    )

    # 2. Switching dry-run -> live must force replan so hardware receives real schedule
    state.last_run_dry_run = True
    assert should_replan_deye_schedule(
        plan_1856, locked_inv, mon_tue_prices, state, False, t_2335, WARSAW
    ) == (True, "dry_run_to_live_transition")
    state.last_run_dry_run = False

    # 3. Mid-charge at 23:35 with SAME or even NEW tariffs -> stays locked during active window
    assert should_replan_deye_schedule(
        plan_1856, locked_inv, mon_tue_prices, state, False, t_2335, WARSAW
    ) == (False, "active_charging_window_locked")
    assert should_replan_deye_schedule(
        plan_1856, locked_inv, mon_wed_prices, state, False, t_2335, WARSAW
    ) == (False, "active_charging_window_locked")

    # 4. Gap at 01:05: holds within MPC deadband; replans on new tariffs or horizon expiry
    assert should_replan_deye_schedule(
        plan_1856, locked_inv, mon_tue_prices, state, False, t_0105, WARSAW
    ) == (False, "mpc_within_deadband")
    assert should_replan_deye_schedule(
        plan_1856, locked_inv, mon_wed_prices, state, False, t_0105, WARSAW
    ) == (True, "new_tariff_horizon")

    expired_now = mon_tue_prices[-1].end + timedelta(hours=1, minutes=5)
    assert should_replan_deye_schedule(
        plan_1856, locked_inv, mon_tue_prices, state, False, expired_now, WARSAW
    ) == (True, "tariff_horizon_expired")

    # 5. Solar regime flip outside active charging triggers replan
    sunny_plan = plan_charging_schedule(
        settings=settings,
        inverter=locked_inv,
        price_slots=mon_tue_prices,
        solar_forecast=forecast_sunny,
        now=t_1430,
    )
    assert should_replan_deye_schedule(
        sunny_plan, locked_inv, mon_tue_prices, state, False, t_1430, WARSAW
    ) == (True, "solar_regime_changed")

    # 6. EV active charging during locked Deye window overrides immediately
    bmw_charging = VehicleStatus(
        vehicle_key="bmw",
        display_name="BMW",
        soc_pct=18,
        is_plugged_in=True,
        is_charging=True,
        time_remaining_minutes=120,
        fetched_at=t_2335,
    )
    ev_active_plan = plan_charging_schedule(
        settings=settings,
        inverter=locked_inv,
        price_slots=mon_tue_prices,
        solar_forecast=forecast_dry,
        vehicles=[bmw_charging],
        now=t_2335,
    )
    assert (
        ev_conflicts_with_locked_tou(
            ev_active_plan, plan_1856.target_tou_slots, mon_tue_prices, t_2335, WARSAW
        )
        is True
    )
    assert should_replan_deye_schedule(
        ev_active_plan, locked_inv, mon_tue_prices, state, False, t_2335, WARSAW
    ) == (True, "ev_conflict_override")

    # 7. Low-SoC EV reservation precedes/overlaps locked Deye -> overrides, then stabilizes!
    bmw_idle_low = VehicleStatus(
        vehicle_key="bmw",
        display_name="BMW",
        soc_pct=15,
        is_plugged_in=False,
        is_charging=False,
        fetched_at=t_1856,
    )
    ev_post_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=15),
        price_slots=mon_tue_prices,
        solar_forecast=forecast_dry,
        vehicles=[bmw_idle_low],
        now=t_1856,
    )
    assert should_replan_deye_schedule(
        ev_post_plan, locked_inv, mon_tue_prices, state, False, t_1856, WARSAW
    ) == (True, "ev_conflict_override")

    # Once replanned to ev_post_plan, same EV recommendation holds within MPC deadband
    ev_aligned_state = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in ev_post_plan.target_tou_slots],
        deye_plan_horizon_end=mon_tue_prices[-1].end,
        deye_plan_solar_sufficient=False,
    )
    assert should_replan_deye_schedule(
        ev_post_plan,
        _make_inverter(soc=15, tou_slots=ev_post_plan.target_tou_slots),
        mon_tue_prices,
        ev_aligned_state,
        False,
        t_1856,
        WARSAW,
        settings=settings,
    ) == (False, "mpc_within_deadband")

    # A manually suboptimal non-overlapping schedule triggers rolling MPC replan when gain >= 1 PLN,
    # and stays within deadband when min_replan_savings_pln is raised above the gain
    non_overlapping_tou = map_windows_to_tou_slots(
        windows=[mon_tue_prices[26:28]],  # Tue 02:00-04:00 (0.90 PLN) vs optimal 0.22 PLN
        planned_soc=95,
        min_soc=15,
        tz=WARSAW,
    )
    post_ev_state = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in non_overlapping_tou],
        deye_plan_horizon_end=mon_tue_prices[-1].end,
        deye_plan_solar_sufficient=False,
    )
    assert (
        ev_conflicts_with_locked_tou(
            ev_post_plan, non_overlapping_tou, mon_tue_prices, t_1856, WARSAW
        )
        is False
    )
    assert should_replan_deye_schedule(
        ev_post_plan,
        _make_inverter(soc=15, tou_slots=non_overlapping_tou),
        mon_tue_prices,
        post_ev_state,
        False,
        t_1856,
        WARSAW,
        settings=settings,
    ) == (True, "mpc_cost_improvement")
    assert should_replan_deye_schedule(
        ev_post_plan,
        _make_inverter(soc=15, tou_slots=non_overlapping_tou),
        mon_tue_prices,
        post_ev_state,
        False,
        t_1856,
        WARSAW,
        settings=settings.model_copy(update={"min_replan_savings_pln": 50.0}),
    ) == (False, "mpc_within_deadband")


def test_constant_battery_discharge_projects_lower_soc_at_scheduled_charging_window() -> None:
    base = datetime(2026, 11, 19, 14, 0, tzinfo=WARSAW)
    now = datetime(2026, 11, 19, 14, 30, tzinfo=WARSAW)

    # Cheapest 2h window is 02:00-04:00 (indices 12 & 13 from 14:00)
    hourly_rates = [0.90] * 24
    hourly_rates[12] = 0.20
    hourly_rates[13] = 0.20
    prices = _make_hourly_prices(base, hourly_rates)
    forecast = _make_solar_forecast(base, [0.0] * 24)

    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=20,
        battery_target_soc=95,
        battery_max_charge_kw=5.0,
        typical_daily_usage_kwh=12.0,  # 0.5 kWh/h constant discharge
        usage_buffer_pct=10.0,
        solar_sufficient_kwh_threshold=12.0,
    )

    # 1. SoC 65% at 14:30 discharges 11.5h * 0.5 kW = 5.75 kWh down to 20% floor (2.0 kWh) by 02:00
    plan_65 = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=65),
        price_slots=prices,
        solar_forecast=forecast,
        now=now,
    )
    assert plan_65.grid_deficit_kwh == 7.5  # Needs 2h (not 1h / 3.0 kWh) at 02:00-04:00
    active_65 = [
        (s.start_time, s.end_time, s.target_soc) for s in plan_65.target_tou_slots if s.grid_charge
    ]
    assert active_65 == [("02:00", "04:00", 95)]

    # 2. Even at SoC 95% at 14:30, battery drops by 11.5h * 0.55 = 6.325 kWh by 02:00 (2h)
    plan_95 = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=95),
        price_slots=prices,
        solar_forecast=forecast,
        now=now,
    )
    assert plan_95.grid_deficit_kwh == 6.325
    active_95 = [
        (s.start_time, s.end_time, s.target_soc) for s in plan_95.target_tou_slots if s.grid_charge
    ]
    assert active_95 == [("02:00", "04:00", 95)]


def test_solar_charging_restricted_to_sunrise_plus_1h_until_sunset_minus_1h() -> None:
    day_start = datetime(2026, 11, 19, 0, 0, tzinfo=WARSAW)
    now = datetime(2026, 11, 19, 6, 0, tzinfo=WARSAW)

    # Sunrise 07:00, Sunset 16:00 -> effective solar charging strictly in 08:00..15:00
    daylight = DaylightWindow(
        sunrise=datetime(2026, 11, 19, 7, 0, tzinfo=WARSAW),
        sunset=datetime(2026, 11, 19, 16, 0, tzinfo=WARSAW),
    )

    hourly_rates = [0.85] * 24
    hourly_rates[18] = 0.25
    hourly_rates[19] = 0.25
    prices = _make_hourly_prices(day_start, hourly_rates)

    # Case A: 13 kWh outside [08:00, 15:00) (07:00=7kWh, 15:00=6kWh) + 3 kWh inside (10:00..13:00)
    pv_outside_heavy = [0.0] * 24
    pv_outside_heavy[7] = 7.0
    pv_outside_heavy[10] = 1.0
    pv_outside_heavy[11] = 1.0
    pv_outside_heavy[12] = 1.0
    pv_outside_heavy[15] = 6.0
    forecast_a = SolarForecast(
        hours=_make_solar_forecast(day_start, pv_outside_heavy).hours,
        daylight_windows=[daylight],
        fetched_at=now,
    )

    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=20,
        battery_target_soc=95,
        battery_max_charge_kw=5.0,
        typical_daily_usage_kwh=12.0,  # 0.5 kWh/h constant discharge
        solar_sufficient_kwh_threshold=12.0,
    )

    # 06:00..18:00 (12h): -6.6 kWh buffered load + 3.0 kWh PV from 60% -> 2.4 kWh -> 7.1 kWh deficit
    plan_a = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=60),
        price_slots=prices,
        solar_forecast=forecast_a,
        now=now,
    )
    assert plan_a.expected_pv_kwh == 3.0
    assert plan_a.solar_sufficient is False
    assert plan_a.grid_deficit_kwh == 7.1
    active_a = [(s.start_time, s.end_time) for s in plan_a.target_tou_slots if s.grid_charge]
    assert active_a == [("18:00", "20:00")]

    # Case B: High PV outside [08:00, 15:00) cannot lure solar_slow EV window outside daylight
    pv_sunny = [0.0] * 24
    pv_sunny[7] = 5.0  # Before sunrise+1h (ignored)
    pv_sunny[10] = 3.5
    pv_sunny[11] = 3.5
    pv_sunny[12] = 3.5
    pv_sunny[13] = 3.5  # 14.0 kWh inside [08:00, 15:00)
    forecast_b = SolarForecast(
        hours=_make_solar_forecast(day_start, pv_sunny).hours,
        daylight_windows=[daylight],
        fetched_at=now,
    )
    bmw = VehicleStatus(vehicle_key="bmw", display_name="BMW", soc_pct=15, fetched_at=now)
    plan_b = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=40),
        price_slots=prices,
        solar_forecast=forecast_b,
        vehicles=[bmw],
        now=now,
    )
    assert plan_b.expected_pv_kwh == 14.0
    assert plan_b.solar_sufficient is True
    assert len(plan_b.ev_recommendations) == 1
    assert plan_b.ev_recommendations[0].mode == "solar_slow"
    assert plan_b.ev_recommendations[0].recommended_window == "10:00-14:00"


def test_away_from_home_ev_defers_alerts_and_skips_home_deye_blocking() -> None:
    day_start = datetime(2026, 11, 22, 0, 0, tzinfo=WARSAW)
    now = datetime(2026, 11, 22, 11, 0, tzinfo=WARSAW)

    # Cheapest 3h = 12:00-15:00, next cheapest = 16:00-19:00
    hourly_rates = [0.90] * 24
    for h in (12, 13, 14):
        hourly_rates[h] = 0.20
    for h in (16, 17, 18):
        hourly_rates[h] = 0.30
    prices = _make_hourly_prices(day_start, hourly_rates)
    forecast = _make_solar_forecast(day_start, [0.0] * 24)
    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=20,
        battery_target_soc=95,
        battery_max_charge_kw=5.0,
        typical_daily_usage_kwh=12.0,
    )

    # 1. MINI away from home -> no EV rec; Deye uses 13:00-15:00 + 18:00-19:00
    mini_away = VehicleStatus(
        vehicle_key="mini",
        display_name="MINI",
        soc_pct=28,
        is_at_home=False,
        distance_from_home_m=8500.0,
        fetched_at=now,
    )
    away_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=20),
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[mini_away],
        now=now,
    )
    assert away_plan.ev_recommendations == []
    assert away_plan.blocked_ev_hours == []
    assert "away from home (8.5km); deferred EV charging" in away_plan.rationale
    assert [(s.start_time, s.end_time) for s in away_plan.target_tou_slots if s.grid_charge] == [
        ("13:00", "15:00"),
        ("16:00", "19:00"),
    ]

    # 2. Away public fast-charging does NOT block home Deye or suppress at-home BMW alert
    mini_away_charging = VehicleStatus(
        vehicle_key="mini",
        display_name="MINI",
        soc_pct=45,
        is_plugged_in=True,
        is_charging=True,
        time_remaining_minutes=60,
        is_at_home=False,
        distance_from_home_m=15000.0,
        fetched_at=now,
    )
    bmw_home = VehicleStatus(
        vehicle_key="bmw",
        display_name="BMW",
        soc_pct=15,
        is_at_home=True,
        distance_from_home_m=20.0,
        fetched_at=now,
    )
    mixed_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=20),
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[mini_away_charging, bmw_home],
        now=now,
    )
    assert mixed_plan.ev_actively_charging == []
    assert len(mixed_plan.ev_recommendations) == 1
    assert mixed_plan.ev_recommendations[0].vehicle_key == "bmw"
    assert mixed_plan.ev_recommendations[0].recommended_window == "12:00-15:00"
    assert [(s.start_time, s.end_time) for s in mixed_plan.target_tou_slots if s.grid_charge] == [
        ("17:00", "19:00")
    ]

    # 3. MINI returns home at 15:30 while Deye was locked on 16:00-18:00 -> overrides & alerts
    t_return = datetime(2026, 11, 22, 15, 30, tzinfo=WARSAW)
    mini_home = VehicleStatus(
        vehicle_key="mini",
        display_name="MINI",
        soc_pct=28,
        is_at_home=True,
        distance_from_home_m=12.0,
        fetched_at=t_return,
    )
    locked_slots = map_windows_to_tou_slots([prices[16:18]], planned_soc=95, min_soc=20, tz=WARSAW)
    locked_state = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in locked_slots],
        deye_plan_horizon_end=prices[-1].end,
        deye_plan_solar_sufficient=False,
    )
    return_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=20, tou_slots=locked_slots),
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[mini_home],
        now=t_return,
    )
    assert len(return_plan.ev_recommendations) == 1
    assert return_plan.ev_recommendations[0].recommended_window == "16:00-19:00"
    assert should_replan_deye_schedule(
        return_plan,
        _make_inverter(soc=20, tou_slots=locked_slots),
        prices,
        locked_state,
        False,
        t_return,
        WARSAW,
    ) == (True, "ev_conflict_override")


def test_postponed_ev_restricts_slots_and_triggers_force_replan() -> None:
    day_start = datetime(2026, 11, 22, 0, 0, tzinfo=WARSAW)
    now = datetime(2026, 11, 22, 11, 0, tzinfo=WARSAW)

    # 12:00-15:00 is cheapest, 16:00-19:00 is next cheapest, 19:00-21:00 for Deye
    hourly_rates = [0.95] * 24
    for h in (12, 13, 14):
        hourly_rates[h] = 0.20
    for h in (16, 17, 18):
        hourly_rates[h] = 0.30
    for h in (19, 20):
        hourly_rates[h] = 0.40
    prices = _make_hourly_prices(day_start, hourly_rates)
    forecast = _make_solar_forecast(day_start, [0.0] * 24)

    mini = VehicleStatus(
        vehicle_key="mini",
        display_name="MINI",
        soc_pct=25,
        is_at_home=False,
        fetched_at=now,
    )
    mini_home = mini.model_copy(update={"is_at_home": True, "distance_from_home_m": 15.0})
    settings = Settings(_env_file=None, battery_max_charge_kw=5.0)

    postpone_cutoff = datetime(2026, 11, 22, 16, 0, tzinfo=WARSAW)
    plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=20),
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[mini_home],
        now=now,
        postponed_vehicles={"mini": postpone_cutoff},
    )
    assert len(plan.ev_recommendations) == 1
    assert plan.ev_recommendations[0].recommended_window == "16:00-19:00"
    assert "postponed >= 16:00" in plan.rationale
    assert [(s.start_time, s.end_time) for s in plan.target_tou_slots if s.grid_charge] == [
        ("19:00", "21:00")
    ]

    # Postponing beyond available tariff horizon defers EV recommendation cleanly
    far_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=20),
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[mini_home],
        now=now,
        postponed_vehicles={"mini": now + timedelta(hours=30)},
    )
    assert far_plan.ev_recommendations == []
    assert "no eligible slots in horizon yet" in far_plan.rationale

    # Manual postpone force_replan bypasses sticky daily lock
    locked_slots = map_windows_to_tou_slots([prices[15:17]], planned_soc=95, min_soc=20, tz=WARSAW)
    state = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in locked_slots],
        deye_plan_horizon_end=prices[-1].end,
        deye_plan_solar_sufficient=False,
    )
    assert should_replan_deye_schedule(
        plan,
        _make_inverter(soc=20, tou_slots=locked_slots),
        prices,
        state,
        False,
        now,
        WARSAW,
        force_replan=True,
    ) == (True, "manual_postpone_replan")


def test_joint_ev_and_deye_optimization_avoids_morning_tariff_cliff() -> None:
    """Live 2026-11-22/23 tariffs: EV moves to 00-03 so Deye charges 03-06 before 06:00 cliff."""
    base = datetime(2026, 11, 22, 0, 0, tzinfo=WARSAW)
    now = datetime(2026, 11, 22, 16, 45, tzinfo=WARSAW)

    rates_48h = [
        # 2026-11-22 00:00..23:00
        0.6587,
        0.7814,
        0.7825,
        0.7918,
        0.8108,
        0.6878,
        0.6890,
        0.6586,
        0.6586,
        0.6965,
        0.7062,
        0.6633,
        0.6615,
        0.8025,
        1.0808,
        1.2967,
        1.3908,
        1.5230,
        1.4707,
        1.4754,
        1.3913,
        1.3370,
        1.2750,
        1.0643,
        # 2026-11-23 00:00..23:00
        0.9552,
        0.9749,
        0.9235,
        0.8800,
        0.8835,
        0.8690,
        1.5746,
        2.0418,
        2.1060,
        2.0752,
        1.9020,
        1.9184,
        1.8708,
        1.5793,
        1.6556,
        2.1073,
        2.0677,
        1.9321,
        1.8352,
        1.7722,
        1.5967,
        1.2799,
        0.8751,
        0.7963,
    ]
    prices = _make_hourly_prices(base, rates_48h)
    pv = [0.0] * 48
    pv[34] = 1.0  # ~2 kWh tomorrow midday
    pv[35] = 1.0
    forecast = _make_solar_forecast(base, pv)

    mini_home = VehicleStatus(
        vehicle_key="mini",
        display_name="MINI",
        soc_pct=30,
        is_at_home=True,
        distance_from_home_m=15.0,
        fetched_at=now,
    )
    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=15.0,
        battery_min_soc=15,
        battery_target_soc=95,
        battery_max_charge_kw=5.0,
        typical_daily_usage_kwh=15.0,
        usage_buffer_pct=10.0,
        solar_sufficient_kwh_threshold=12.0,
        ev_max_charge_kw=11.0,
    )

    plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=25),
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[mini_home],
        now=now,
    )

    assert len(plan.ev_recommendations) == 1
    assert plan.ev_recommendations[0].recommended_window == "01:00-04:00"
    active_tou = [(s.start_time, s.end_time) for s in plan.target_tou_slots if s.grid_charge]
    assert active_tou == [("04:00", "06:00")]

    # Re-evaluating against an older sticky plan with EV previously at 03:00-06:00 must replan Deye
    old_deye = map_windows_to_tou_slots(
        windows=[prices[30:31], prices[37:39]],  # 06:00-07:00 & 13:00-15:00
        planned_soc=95,
        min_soc=15,
        tz=WARSAW,
    )
    prior_state = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in old_deye],
        deye_plan_horizon_end=prices[-1].end,
        deye_plan_solar_sufficient=False,
        vehicle_alerts={
            "mini": VehicleAlertRecord(
                last_notified_at=now - timedelta(hours=1),
                last_notified_soc=30,
                recommended_window="03:00-06:00",
                window_start=prices[27].start,
                window_end=prices[30].end,
            )
        },
    )
    assert should_replan_deye_schedule(
        plan,
        _make_inverter(soc=25, tou_slots=old_deye),
        prices,
        prior_state,
        False,
        now,
        WARSAW,
    ) == (True, "ev_window_changed")


def test_should_replan_deye_schedule_when_ev_constraint_clears_or_transitions() -> None:
    base = datetime(2026, 11, 28, 0, 0, tzinfo=WARSAW)
    t_plan = datetime(2026, 11, 28, 17, 0, tzinfo=WARSAW)
    t_charging = datetime(2026, 11, 29, 1, 30, tzinfo=WARSAW)
    t_done = datetime(2026, 11, 29, 3, 30, tzinfo=WARSAW)

    # Day 1 (Nov 29): cheapest 09:00-13:00 (0.20), moderate 13:00-15:00 & 16:00-17:00 (0.35)
    rates = [0.95] * 48
    for h in (33, 34, 35, 36):  # Nov 29 09:00-13:00
        rates[h] = 0.20
    for h in (37, 38, 40):  # Nov 29 13:00-15:00 & 16:00-17:00
        rates[h] = 0.35
    rates[39] = 0.85  # Nov 29 15:00-16:00
    prices = _make_hourly_prices(base, rates)
    forecast = _make_solar_forecast(base, [0.0] * 48)
    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=15,
        battery_target_soc=95,
        battery_max_charge_kw=2.0,
        typical_daily_usage_kwh=12.0,
        usage_buffer_pct=10.0,
        solar_sufficient_kwh_threshold=12.0,
        ev_max_charge_kw=11.0,
    )

    mini_low = VehicleStatus(
        vehicle_key="mini",
        display_name="MINI",
        soc_pct=40,
        is_at_home=True,
        distance_from_home_m=15.0,
        fetched_at=t_plan,
    )
    ev_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=28),
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[mini_low],
        now=t_plan,
    )
    assert len(ev_plan.ev_recommendations) == 1
    assert ev_plan.ev_recommendations[0].recommended_window == "09:00-12:00"
    ev_constraints = extract_ev_constraints(ev_plan)
    assert list(ev_constraints.keys()) == ["mini"]
    assert ev_constraints["mini"].startswith("window:09:00-12:00@")

    # Verify extract_ev_constraints handles no EV, active charging, and empty-slots fallback
    no_ev_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=15),
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[],
        now=t_done,
    )
    assert extract_ev_constraints(no_ev_plan) == {}
    empty_slot_plan = ChargingPlan(
        generated_at=t_plan,
        solar_sufficient=False,
        expected_pv_kwh=0.0,
        ev_recommendations=[
            EvChargeRecommendation(
                vehicle_key="bmw",
                display_name="BMW",
                soc_pct=15,
                threshold_pct=20,
                mode="grid_cheap",
                recommended_window="10:00-13:00",
                slots=[],
            )
        ],
    )
    assert extract_ev_constraints(empty_slot_plan) == {"bmw": "window:10:00-13:00"}

    locked_inv = _make_inverter(soc=15, tou_slots=ev_plan.target_tou_slots)
    state = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in ev_plan.target_tou_slots],
        deye_plan_horizon_end=prices[-1].end,
        deye_plan_solar_sufficient=False,
        deye_plan_ev_constraints=ev_constraints,
    )

    # 1. Overnight active charging that doesn't overlap locked TOU stays sticky-locked
    mini_charging = VehicleStatus(
        vehicle_key="mini",
        display_name="MINI",
        soc_pct=44,
        is_plugged_in=True,
        is_charging=True,
        time_remaining_minutes=150,
        is_at_home=True,
        distance_from_home_m=15.0,
        fetched_at=t_charging,
    )
    active_ev_plan = plan_charging_schedule(
        settings=settings,
        inverter=locked_inv,
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[mini_charging],
        now=t_charging,
    )
    assert extract_ev_constraints(active_ev_plan) == {"mini": "charging"}
    assert should_replan_deye_schedule(
        active_ev_plan, locked_inv, prices, state, False, t_charging, WARSAW
    ) == (False, "mpc_within_deadband")

    # 2. EV finishes charging at 03:30 (SoC 80% > 40%) -> ev_constraint_cleared!
    mini_done = VehicleStatus(
        vehicle_key="mini",
        display_name="MINI",
        soc_pct=80,
        is_plugged_in=True,
        is_charging=False,
        is_at_home=True,
        distance_from_home_m=15.0,
        fetched_at=t_done,
    )
    done_plan = plan_charging_schedule(
        settings=settings,
        inverter=locked_inv,
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[mini_done],
        now=t_done,
    )
    assert should_replan_deye_schedule(
        done_plan, locked_inv, prices, state, False, t_done, WARSAW
    ) == (True, "ev_constraint_cleared")

    # 3. Transient CarData outage (degraded_vehicles) must NOT falsely clear EV constraints
    degraded_plan = plan_charging_schedule(
        settings=settings,
        inverter=locked_inv,
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[],
        now=t_done,
    )
    assert should_replan_deye_schedule(
        degraded_plan,
        locked_inv,
        prices,
        state,
        False,
        t_done,
        WARSAW,
        degraded_vehicles={"mini"},
    ) == (False, "mpc_within_deadband")

    # 4. Active charging session above threshold clears when charging finishes
    bmw_charging_state = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in ev_plan.target_tou_slots],
        deye_plan_horizon_end=prices[-1].end,
        deye_plan_solar_sufficient=False,
        deye_plan_ev_constraints={"bmw": "charging"},
    )
    assert should_replan_deye_schedule(
        done_plan, locked_inv, prices, bmw_charging_state, False, t_done, WARSAW
    ) == (True, "ev_constraint_cleared")

    # 5. Legacy state.json without deye_plan_ev_constraints still triggers via cleared_ev_vehicles
    legacy_state = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in ev_plan.target_tou_slots],
        deye_plan_horizon_end=prices[-1].end,
        deye_plan_solar_sufficient=False,
        deye_plan_ev_constraints={},
    )
    assert should_replan_deye_schedule(
        done_plan,
        locked_inv,
        prices,
        legacy_state,
        False,
        t_done,
        WARSAW,
        cleared_ev_vehicles={"mini"},
    ) == (True, "ev_constraint_cleared")

    # 6. Stopping active charge while still below threshold transitions "charging" -> "window:..."
    mini_unplugged_low = VehicleStatus(
        vehicle_key="mini",
        display_name="MINI",
        soc_pct=35,
        is_plugged_in=False,
        is_charging=False,
        is_at_home=True,
        distance_from_home_m=15.0,
        fetched_at=t_done,
    )
    reopened_plan = plan_charging_schedule(
        settings=settings,
        inverter=locked_inv,
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[mini_unplugged_low],
        now=t_done,
    )
    charging_prior_state = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in ev_plan.target_tou_slots],
        deye_plan_horizon_end=prices[-1].end,
        deye_plan_solar_sufficient=False,
        deye_plan_ev_constraints={"mini": "charging"},
    )
    assert should_replan_deye_schedule(
        reopened_plan, locked_inv, prices, charging_prior_state, False, t_done, WARSAW
    ) == (True, "ev_window_changed")

    # 7. Missed window shifting to same HH:MM-HH:MM label on next day detects changed window_end
    same_clock_state = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in ev_plan.target_tou_slots],
        deye_plan_horizon_end=prices[-1].end,
        deye_plan_solar_sufficient=False,
        deye_plan_ev_constraints={},
        vehicle_alerts={
            "mini": VehicleAlertRecord(
                last_notified_at=base + timedelta(hours=8),
                last_notified_soc=35,
                recommended_window="09:00-12:00",
                window_start=base + timedelta(hours=9),
                window_end=base + timedelta(hours=12),
            )
        },
    )
    assert should_replan_deye_schedule(
        reopened_plan, locked_inv, prices, same_clock_state, False, t_done, WARSAW
    ) == (True, "ev_window_changed")


def test_overnight_partial_bridge_before_morning_peak_and_midday_trough() -> None:
    """Reproduces the Nov 29 13:00 -> Nov 30 scenario with a partial overnight bridge."""
    sun_00 = datetime(2026, 11, 29, 0, 0, tzinfo=WARSAW)
    now = datetime(2026, 11, 29, 13, 0, tzinfo=WARSAW)

    # 48h prices:
    # - Sun afternoon/evening (13..23): 1.00..1.20 PLN
    # - Mon 00..01: 0.90, 02..04: 0.55 (moderate night bridge)
    # - Mon 06..11 (30..35): 1.55 PLN morning peak!
    # - Mon 12..15 (36..39): 0.25 PLN cheaper midday trough!
    # - Mon 16..23 (40..47): 1.35 PLN evening peak
    rates = [1.05] * 48
    for h in (26, 27):  # Mon 02:00-04:00
        rates[h] = 0.55
    for h in range(30, 36):  # Mon 06:00-12:00
        rates[h] = 1.55
    for h in range(36, 40):  # Mon 12:00-16:00
        rates[h] = 0.25
    for h in range(40, 48):  # Mon 16:00-24:00
        rates[h] = 1.35
    prices = _make_hourly_prices(sun_00, rates)
    forecast = _make_solar_forecast(sun_00, [0.0] * 48)

    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=15,
        battery_target_soc=95,
        battery_max_charge_kw=3.0,
        battery_round_trip_efficiency=0.90,
        typical_daily_usage_kwh=12.0,  # 0.5 kW/h -> +10% buffer = 0.55 kW/h
        usage_buffer_pct=10.0,
    )
    # At Sun 13:00 with SoC=76%, evening 13..02 (13h * 0.55 = 7.15 kWh) drains SoC to ~15% floor!
    plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=76),
        price_slots=prices,
        solar_forecast=forecast,
        now=now,
    )

    active = [s for s in plan.target_tou_slots if s.grid_charge]
    # Must schedule BOTH a partial overnight bridge (leaving headroom for cheaper 12:00 trough)
    # and potentially a >24h midday charge recorded in planned_windows!
    assert any(s.start_time in ("02:00", "03:00") and s.target_soc < 95 for s in active)
    assert any(12 <= w.start.hour <= 15 for w in plan.planned_windows)
    assert plan.predicted_savings_pln > 0.0
    assert plan.predicted_optimized_cost_pln < plan.predicted_baseline_cost_pln


def test_unified_summer_solar_overnight_survival_and_pre_sunrise_bridge() -> None:
    """High SoC keeps grid_charge=OFF; low SoC bridges partially until sunrise PV."""
    day_00 = datetime(2026, 7, 15, 0, 0, tzinfo=WARSAW)
    now_22 = datetime(2026, 7, 15, 22, 0, tzinfo=WARSAW)

    # 48h tariff: cheap 2h night window 01:00-03:00 (0.35), pre-sunrise peak 05:00-09:00 (1.55)
    rates = [0.80] * 48
    for h in (25, 26):  # Jul 16 01:00-03:00
        rates[h] = 0.35
    for h in (29, 30, 31, 32):  # Jul 16 05:00-09:00
        rates[h] = 1.55
    prices = _make_hourly_prices(day_00, rates)

    # Strong daytime solar starting 09:00 on Jul 16 & Jul 17 -> well above 12 kWh/24h
    solar_kwh = [3.5 if 9 <= (h % 24) <= 15 else 0.0 for h in range(48)]
    forecast = SolarForecast(
        hours=[
            SolarHour(
                start=day_00 + timedelta(hours=h),
                end=day_00 + timedelta(hours=h + 1),
                irradiance_wm2=kwh * 120.0,
                estimated_kwh=kwh,
            )
            for h, kwh in enumerate(solar_kwh)
        ],
        daylight_windows=[
            DaylightWindow(
                sunrise=day_00 + timedelta(days=d, hours=8),
                sunset=day_00 + timedelta(days=d, hours=17),
            )
            for d in range(2)
        ],
        fetched_at=day_00,
    )
    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=15,
        battery_target_soc=95,
        battery_max_charge_kw=5.0,
        battery_round_trip_efficiency=0.90,
        typical_daily_usage_kwh=12.0,
        usage_buffer_pct=10.0,
        solar_sufficient_kwh_threshold=12.0,
    )

    # 1. High evening SoC (85%) survives night + expensive morning -> grid_charge=OFF
    high_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=85),
        price_slots=prices,
        solar_forecast=forecast,
        now=now_22,
    )
    assert high_plan.solar_sufficient is True
    assert all(not s.grid_charge for s in high_plan.target_tou_slots)
    assert high_plan.predicted_savings_pln == 0.0

    # 2. Low evening SoC (18%) before 1.55 PLN pre-sunrise hours -> small partial micro-bridge
    low_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=18),
        price_slots=prices,
        solar_forecast=forecast,
        now=now_22,
    )
    assert low_plan.solar_sufficient is True
    active = [s for s in low_plan.target_tou_slots if s.grid_charge]
    assert len(active) == 1
    assert active[0].start_time in ("01:00", "02:00")
    assert active[0].target_soc < 95  # Leaves plenty of battery headroom for free 09:00 PV!
    assert low_plan.predicted_savings_pln > 0.0


def test_round_trip_efficiency_suppresses_narrow_spread_churn() -> None:
    """Narrow spread where trough / RTE > peak must not trigger fruitless grid-to-battery churn."""
    base = datetime(2026, 11, 20, 0, 0, tzinfo=WARSAW)
    # 0.85 / 0.90 = 0.944 > 0.90 peak -> grid charging is strictly worse than direct grid import!
    rates = [0.85 if 1 <= (h % 24) <= 4 else 0.90 for h in range(48)]
    prices = _make_hourly_prices(base, rates)
    forecast = _make_solar_forecast(base, [0.0] * 48)
    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=15,
        battery_target_soc=95,
        battery_round_trip_efficiency=0.90,
        typical_daily_usage_kwh=12.0,
    )
    plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=15),
        price_slots=prices,
        solar_forecast=forecast,
        now=base,
    )
    assert all(not s.grid_charge for s in plan.target_tou_slots)
    assert plan.predicted_savings_pln == 0.0


def test_baseline_cost_and_rolling_mpc_deadband_vs_replan_and_rotation() -> None:
    """Verify baseline cost math with EV + battery, 1 PLN MPC deadband, and rotation."""
    day_00 = datetime(2026, 11, 24, 0, 0, tzinfo=WARSAW)
    now = datetime(2026, 11, 24, 1, 0, tzinfo=WARSAW)

    rates = [1.80] * 48
    # Cheapest 02:00-04:00 (0.25 PLN), secondary 04:00-06:00 (0.35 PLN), next day 02:00-04:00 (0.25)
    for h in (2, 3, 26, 27):
        rates[h] = 0.25
    for h in (4, 5):
        rates[h] = 0.35
    prices = _make_hourly_prices(day_00, rates)
    forecast = _make_solar_forecast(day_00, [0.0] * 48)
    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=15,
        battery_target_soc=95,
        battery_max_charge_kw=3.0,
        battery_round_trip_efficiency=0.90,
        typical_daily_usage_kwh=12.0,
        min_replan_savings_pln=1.0,
    )

    bmw_low = VehicleStatus(
        vehicle_key="bmw",
        display_name="BMW",
        soc_pct=15,
        is_at_home=True,
        distance_from_home_m=10.0,
        fetched_at=now,
    )
    ev_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=40),
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[bmw_low],
        now=now,
    )
    assert ev_plan.ev_recommendations
    assert ev_plan.predicted_baseline_cost_pln > ev_plan.predicted_optimized_cost_pln
    assert ev_plan.predicted_savings_pln == round(
        ev_plan.predicted_baseline_cost_pln - ev_plan.predicted_optimized_cost_pln, 2
    )

    # MPC deadband: persisted optimal schedule at 14:00 -> unexpected slight SoC drop (80% -> 75%)
    # where improvement < 1.00 PLN stays within deadband
    rates_mpc = [1.60] * 48
    for h in (2, 3, 26, 27):  # 02:00-04:00 both days
        rates_mpc[h] = 0.25
    rates_mpc[14] = 0.90  # tiny dip now (14:00)
    mpc_prices = _make_hourly_prices(day_00, rates_mpc)
    t_14 = datetime(2026, 11, 24, 14, 0, tzinfo=WARSAW)
    idle_inv = _make_inverter(soc=16)  # Unexpected drain vs high-SoC idle plan!
    idle_tou = build_idle_tou_slots(15)
    mpc_plan = plan_charging_schedule(
        settings=settings,
        inverter=idle_inv,
        price_slots=mpc_prices,
        solar_forecast=forecast,
        now=t_14,
    )
    idle_state = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in idle_tou],
        deye_plan_horizon_end=mpc_prices[-1].end,
        deye_plan_solar_sufficient=False,
    )
    # 16% -> idle all day across 1.60 PLN vs charging 0.90 / 0.25 saves >> 1.00 PLN!
    assert should_replan_deye_schedule(
        mpc_plan,
        idle_inv,
        mpc_prices,
        idle_state,
        False,
        t_14,
        WARSAW,
        settings=settings,
    ) == (True, "mpc_cost_improvement")
    assert should_replan_deye_schedule(
        mpc_plan,
        idle_inv,
        mpc_prices,
        idle_state,
        False,
        t_14,
        WARSAW,
        settings=settings.model_copy(update={"min_replan_savings_pln": 999.0}),
    ) == (False, "mpc_within_deadband")

    # Completed window rotation: Day 1 02:00-04:00 completed by 05:00 while Day 2 rotates in
    t_05 = datetime(2026, 11, 24, 5, 0, tzinfo=WARSAW)
    rot_rates = [1.60] * 48
    rot_rates[2] = 0.25
    rot_rates[3] = 0.25  # Day 1 02:00-04:00 (already completed by 05:00)
    rot_rates[38] = 0.25
    rot_rates[39] = 0.25  # Day 2 14:00-16:00 (strictly outside locked 02:00-04:00 ring slot)
    rot_prices = _make_hourly_prices(day_00, rot_rates)
    completed_tou = map_windows_to_tou_slots(
        [rot_prices[2:4]], planned_soc=95, min_soc=15, tz=WARSAW
    )
    rotated_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=80, tou_slots=completed_tou),
        price_slots=rot_prices,
        solar_forecast=forecast,
        now=t_05,
    )
    rot_state = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in completed_tou],
        deye_plan_horizon_end=rot_prices[-1].end,
        deye_plan_solar_sufficient=False,
        deye_planned_windows=[
            PlannedWindowRecord(start=rot_prices[2].start, end=rot_prices[4].start, target_soc=95),
            PlannedWindowRecord(
                start=rot_prices[38].start, end=rot_prices[40].start, target_soc=95
            ),
        ],
    )
    assert should_replan_deye_schedule(
        rotated_plan,
        _make_inverter(soc=80, tou_slots=completed_tou),
        rot_prices,
        rot_state,
        False,
        t_05,
        WARSAW,
        settings=settings,
    ) == (True, "window_completed_rotation")


def test_pre_1400_continuation_tail_uses_elapsed_night_trough() -> None:
    """Before 14:00 Day-Ahead publish, elapsed 00-13 tariffs must populate tomorrow's tail."""
    day_00 = datetime(2026, 11, 25, 0, 0, tzinfo=WARSAW)
    now_12 = datetime(2026, 11, 25, 12, 0, tzinfo=WARSAW)
    # 00-05: 0.25 PLN trough, 07-10: 1.50 PLN peak, 12-16: 0.70 PLN midday, 17-22: 1.65 PLN peak
    rates = [0.85] * 24
    for h in range(0, 6):
        rates[h] = 0.25
    for h in range(7, 10):
        rates[h] = 1.50
    for h in range(12, 16):
        rates[h] = 0.70
    for h in range(17, 22):
        rates[h] = 1.65
    prices = _make_hourly_prices(day_00, rates)
    forecast = _make_solar_forecast(day_00, [0.0] * 24)
    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=15,
        battery_target_soc=95,
        battery_max_charge_kw=3.0,
        typical_daily_usage_kwh=12.0,
    )
    # 12:00..00:00 (12h * 0.55 = 6.60 kWh) vs 80% SoC (6.50 kWh usable):
    # tomorrow 00:00..06:00 has 0.25 PLN night prices so midday 0.70 PLN should NOT overcharge!
    ctx = build_simulation_context(settings, 80, prices, forecast, now=now_12)
    tail_prices = [round(s.price_pln_kwh, 2) for s in ctx.steps[ctx.real_step_count :]]
    assert 0.25 in tail_prices[:6]  # Tomorrow 00:00..06:00 picked up elapsed 00..06 prices!

    plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=80),
        price_slots=prices,
        solar_forecast=forecast,
        now=now_12,
        sim_context=ctx,
    )
    assert all(not s.grid_charge for s in plan.target_tou_slots)


def test_rotation_without_completed_windows_and_partial_overlap_cleanup() -> None:
    """Verify rotation when Day 1 had 0 ring windows and on partial-overlap cleanup."""
    day_00 = datetime(2026, 11, 24, 0, 0, tzinfo=WARSAW)
    forecast = _make_solar_forecast(day_00, [0.0] * 48)
    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=15,
        battery_target_soc=95,
        battery_max_charge_kw=5.0,
        typical_daily_usage_kwh=12.0,
        min_replan_savings_pln=50.0,  # Force rotation check to govern without MPC deadband
    )

    # 1. Day 1 had 0 ring windows (locked all OFF), Day 2 02:00-04:00 enters ring at 03:00 -> rotate
    t_03 = datetime(2026, 11, 24, 3, 0, tzinfo=WARSAW)
    rates = [0.95] * 48
    rates[26] = 0.25
    rates[27] = 0.25  # Day 2 02:00-04:00
    prices = _make_hourly_prices(day_00, rates)
    all_off = build_idle_tou_slots(15)
    fresh_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=25, tou_slots=all_off),
        price_slots=prices,
        solar_forecast=forecast,
        now=t_03,
    )
    rot_state_empty = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in all_off],
        deye_plan_horizon_end=prices[-1].end,
        deye_plan_solar_sufficient=False,
        deye_planned_windows=[
            PlannedWindowRecord(start=prices[26].start, end=prices[28].start, target_soc=95)
        ],
    )
    assert should_replan_deye_schedule(
        fresh_plan,
        _make_inverter(soc=25, tou_slots=all_off),
        prices,
        rot_state_empty,
        False,
        t_03,
        WARSAW,
        settings=settings,
    ) == (True, "window_completed_rotation")

    # 2. Partial overlap: Day 1 charged 14:00-16:00; Day 2 at 17:00 only wants 15:00-16:00
    t_17 = datetime(2026, 11, 24, 17, 0, tzinfo=WARSAW)
    partial_rates = [0.95] * 48
    partial_rates[14] = 0.25
    partial_rates[15] = 0.25
    partial_rates[39] = 0.25  # Only Day 2 15:00-16:00!
    partial_prices = _make_hourly_prices(day_00, partial_rates)
    locked_14_16 = map_windows_to_tou_slots(
        [partial_prices[14:16]], planned_soc=95, min_soc=15, tz=WARSAW
    )
    fresh_15_16 = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=35, tou_slots=locked_14_16),
        price_slots=partial_prices,
        solar_forecast=forecast,
        now=t_17,
    )
    partial_state = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in locked_14_16],
        deye_plan_horizon_end=partial_prices[-1].end,
        deye_plan_solar_sufficient=False,
        deye_planned_windows=[
            PlannedWindowRecord(
                start=partial_prices[14].start, end=partial_prices[16].start, target_soc=95
            )
        ],
    )
    assert should_replan_deye_schedule(
        fresh_15_16,
        _make_inverter(soc=35, tou_slots=locked_14_16),
        partial_prices,
        partial_state,
        False,
        t_17,
        WARSAW,
        settings=settings,
    ) == (True, "window_completed_rotation")


def test_dp_stepped_ramp_anti_annexation_and_hardware_floor_simulation() -> None:
    """Verify stepped ramps, no trailing peak annexation, hardware OFF floor, and >6 collapse."""
    day_00 = datetime(2026, 11, 25, 0, 0, tzinfo=WARSAW)
    # 1. Stepped ramp: 01:00=0.60, 02:00=0.10 before 1.80 PLN peak; 5kW on 10kWh battery
    rates = [1.80] * 24
    rates[1] = 0.60
    rates[2] = 0.10
    prices = _make_hourly_prices(day_00, rates)
    forecast = _make_solar_forecast(day_00, [0.0] * 24)
    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=15,
        battery_target_soc=95,
        battery_max_charge_kw=5.0,
        typical_daily_usage_kwh=12.0,
    )
    # Starting at 25%, 02:00 alone can only reach +50% (5 kW -> 75% if empty), so 01:00 must
    # charge minimally to ~45-55% while 02:00 finishes to 95% (stepped, NOT [95%, 95%])!
    ramp_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=30),
        price_slots=prices,
        solar_forecast=forecast,
        now=day_00,
    )
    ramp_active = [s for s in ramp_plan.target_tou_slots if s.grid_charge]
    assert len(ramp_active) == 2
    assert ramp_active[0].start_time == "01:00" and ramp_active[0].target_soc < 95
    assert ramp_active[1].start_time == "02:00" and ramp_active[1].target_soc == 95

    # 2. Anti-annexation: cheap 02:00-04:00 reaching 95% before sunny pv >= load expensive morning
    pv_morning = [0.8 if h in (4, 5, 28, 29) else 0.0 for h in range(48)]
    peak_rates = [1.80] * 48
    peak_rates[2] = 0.20
    peak_rates[3] = 0.20
    peak_rates[26] = 0.20
    peak_rates[27] = 0.20
    sunny_peak_prices = _make_hourly_prices(day_00, peak_rates)
    sunny_peak_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=15),
        price_slots=sunny_peak_prices,
        solar_forecast=_make_solar_forecast(day_00, pv_morning),
        now=day_00,
    )
    assert [
        (s.start_time, s.end_time) for s in sunny_peak_plan.target_tou_slots if s.grid_charge
    ] == [("02:00", "04:00")]

    # 3. simulate_tou_trajectory: active ON slot with energy > target_kwh & grid_charge=False floor
    ctx = build_simulation_context(settings, 80, sunny_peak_prices, forecast, now=day_00)
    custom_tou = build_idle_tou_slots(40)  # Discharge floor = 40% even though min_soc=15
    custom_tou[1] = TouSlot(
        slot_index=2, start_time="04:00", end_time="08:00", target_soc=50, grid_charge=True
    )
    sim = simulate_tou_trajectory(custom_tou, ctx.steps[:6], 80, settings, WARSAW, True)
    assert sim.min_soc_pct >= 50.0  # Discharged 80% -> ~69% during active slot without buying!

    # Lowering BATTERY_MIN_SOC (40 -> 15) triggers MPC replan vs locked idle slots at 40%
    old_floor_slots = build_idle_tou_slots(40)
    floor_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=50, tou_slots=old_floor_slots),
        price_slots=sunny_peak_prices,
        solar_forecast=forecast,
        now=datetime(2026, 11, 25, 6, 0, tzinfo=WARSAW),
    )
    floor_state = AppState(
        last_run_dry_run=False,
        last_deye_schedule=[s.to_record() for s in old_floor_slots],
        deye_plan_horizon_end=sunny_peak_prices[-1].end,
        deye_plan_solar_sufficient=False,
    )
    assert should_replan_deye_schedule(
        floor_plan,
        _make_inverter(soc=50, tou_slots=old_floor_slots),
        sunny_peak_prices,
        floor_state,
        False,
        datetime(2026, 11, 25, 6, 0, tzinfo=WARSAW),
        WARSAW,
        settings=settings,
    ) == (True, "mpc_cost_improvement")

    # 4. >6 raw segment collapse into exactly 6 contiguous TouSlots
    four_separated = [prices[1:2], prices[4:5], prices[8:9], prices[12:13]]
    collapsed = map_windows_to_tou_slots(
        four_separated, planned_soc=80, min_soc=15, tz=WARSAW, window_target_socs=[50, 60, 70, 95]
    )
    _assert_valid_deye_6_slot_ring(collapsed)


def test_sunny_ev_overnight_microbridge_and_f003_deferral_paths() -> None:
    """Sunny EV solar_slow must NOT block overnight pre-sunrise battery micro-bridges."""
    day_00 = datetime(2026, 7, 15, 0, 0, tzinfo=WARSAW)
    now_22 = datetime(2026, 7, 15, 22, 0, tzinfo=WARSAW)

    rates = [0.80] * 48
    for h in (25, 26):  # Jul 16 01:00-03:00
        rates[h] = 0.35
    for h in (29, 30, 31, 32):  # Jul 16 05:00-09:00 expensive pre-sunrise!
        rates[h] = 1.55
    prices = _make_hourly_prices(day_00, rates)
    solar_kwh = [3.5 if 9 <= (h % 24) <= 15 else 0.0 for h in range(48)]
    forecast = SolarForecast(
        hours=[
            SolarHour(
                start=day_00 + timedelta(hours=h),
                end=day_00 + timedelta(hours=h + 1),
                irradiance_wm2=kwh * 120.0,
                estimated_kwh=kwh,
            )
            for h, kwh in enumerate(solar_kwh)
        ],
        daylight_windows=[
            DaylightWindow(
                sunrise=day_00 + timedelta(days=d, hours=8),
                sunset=day_00 + timedelta(days=d, hours=17),
            )
            for d in range(2)
        ],
        fetched_at=day_00,
    )
    settings = Settings(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=15,
        battery_target_soc=95,
        battery_max_charge_kw=5.0,
        solar_sufficient_kwh_threshold=12.0,
    )
    mini_home = VehicleStatus(
        vehicle_key="mini",
        display_name="MINI",
        soc_pct=32,
        is_at_home=True,
        distance_from_home_m=10.0,
        fetched_at=now_22,
    )
    bmw_away = VehicleStatus(
        vehicle_key="bmw",
        display_name="BMW",
        soc_pct=15,
        is_at_home=False,
        distance_from_home_m=5000.0,
        fetched_at=now_22,
    )
    plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=18),
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[mini_home, bmw_away],
        now=now_22,
    )
    assert len(plan.ev_recommendations) == 1
    assert plan.ev_recommendations[0].mode == "solar_slow"
    # Even with MINI solar_slow scheduled 10:00-14:00, Deye STILL micro-bridges at 01:00-03:00!
    active_deye = [s for s in plan.target_tou_slots if s.grid_charge]
    assert len(active_deye) == 1
    assert active_deye[0].start_time in ("01:00", "02:00")
    assert active_deye[0].target_soc < 95

    # Verify solar_sufficient=True paused, postponed-past-horizon, and pinned-window EV paths
    bmw_home = bmw_away.model_copy(update={"is_at_home": True, "distance_from_home_m": 10.0})
    f003_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=80),
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[bmw_home, mini_home],
        now=now_22,
        paused_vehicles={"bmw"},
        postponed_vehicles={"mini": datetime(2026, 7, 17, 12, 0, tzinfo=WARSAW)},
    )
    assert f003_plan.ev_recommendations == []
    assert "paused after max missed windows" in f003_plan.rationale
    assert "no eligible slots in horizon yet" in f003_plan.rationale

    pinned_plan = plan_charging_schedule(
        settings=settings,
        inverter=_make_inverter(soc=80),
        price_slots=prices,
        solar_forecast=forecast,
        vehicles=[mini_home],
        now=now_22,
        active_ev_windows={
            "mini": (
                datetime(2026, 7, 16, 11, 0, tzinfo=WARSAW),
                datetime(2026, 7, 16, 15, 0, tzinfo=WARSAW),
            )
        },
    )
    assert pinned_plan.ev_recommendations[0].recommended_window == "11:00-15:00"


def test_stepped_split_threshold_merges_small_midday_dip_and_keeps_large_cliff() -> None:
    """Require >= 0.50 PLN savings to split contiguous charging blocks into stepped targets."""
    day0 = datetime(2026, 12, 1, 0, 0, tzinfo=WARSAW)
    rates = [
        1.265,
        1.265,
        1.263,
        1.249,
        1.241,
        1.987,
        2.158,
        2.147,
        1.905,
        1.752,
        1.670,
        1.6696,
        1.7188,
        1.5041,
        1.98,
        2.30,
        2.45,
        2.50,
        2.40,
        2.15,
        1.90,
        1.70,
        1.55,
        1.25,
    ]
    prices = _make_hourly_prices(day0, rates)
    forecast = _make_solar_forecast(
        day0,
        [0.4 if h in (11, 12, 13) else 0.0 for h in range(48)],
    )
    usage_profile = UsageProfileState(
        weekday_hourly_kw=[
            0.37,
            0.37,
            0.40,
            0.30,
            0.27,
            0.27,
            0.37,
            0.93,
            0.65,
            0.39,
            0.40,
            0.36,
            0.56,
            0.64,
            0.59,
            0.45,
            0.64,
            0.64,
            0.68,
            0.72,
            0.58,
            0.47,
            0.33,
            0.40,
        ],
        weekday_sample_counts=[10] * 24,
    )
    now = datetime(2026, 12, 1, 11, 48, 57, tzinfo=WARSAW)
    base_kwargs = dict(
        _env_file=None,
        battery_capacity_kwh=10.0,
        battery_min_soc=15,
        battery_target_soc=95,
        battery_max_charge_kw=2.0,
        typical_daily_usage_kwh=12.0,
    )

    # 1. Default min_stepped_split_savings_pln=0.50 merges 11:00-14:00 (skips small split churn)
    merged_plan = plan_charging_schedule(
        settings=Settings(**base_kwargs),
        inverter=_make_inverter(soc=24, tou_slots=build_idle_tou_slots(15)),
        price_slots=prices,
        solar_forecast=forecast,
        usage_profile=usage_profile,
        now=now,
    )
    merged_active = [
        (s.start_time, s.end_time, s.target_soc)
        for s in merged_plan.target_tou_slots
        if s.grid_charge
    ]
    assert [(s[0], s[1]) for s in merged_active] == [("11:00", "14:00"), ("23:00", "00:00")]
    assert 60 <= merged_active[0][2] < 95

    # 2. Lowering threshold to 0.05 PLN recovers the stepped ramp split
    split_plan = plan_charging_schedule(
        settings=Settings(**base_kwargs, min_stepped_split_savings_pln=0.05),
        inverter=_make_inverter(soc=24, tou_slots=build_idle_tou_slots(15)),
        price_slots=prices,
        solar_forecast=forecast,
        usage_profile=usage_profile,
        now=now,
    )
    split_active = [
        (s.start_time, s.end_time) for s in split_plan.target_tou_slots if s.grid_charge
    ]
    assert split_active == [("11:00", "13:00"), ("13:00", "14:00"), ("23:00", "00:00")]

    # 3. _coalesce_adjacent_same_target merges abutting equal targets and keeps others separate
    assert _coalesce_adjacent_same_target([], []) == ([], [])
    w_same, t_same = _coalesce_adjacent_same_target(
        [[prices[11], prices[12]], [prices[13]], [prices[23]]],
        [68, 68, 35],
    )
    assert [len(w) for w in w_same] == [3, 1]
    assert t_same == [68, 35]
