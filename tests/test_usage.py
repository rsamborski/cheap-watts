"""Offline unit tests for 30-min telemetry usage profiling, trend adjustment, and log bootstrap."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from src.config import Settings
from src.engine.usage import (
    TelemetrySample,
    UsageProfileState,
    UsageProfileStore,
    bootstrap_from_log_file,
    derive_interval_metrics,
    learned_daily_summary,
    predict_load_kwh_between,
    record_telemetry_sample,
)
from src.models import InverterStatus

WARSAW = ZoneInfo("Europe/Warsaw")


def _make_inverter(
    *,
    soc: int = 60,
    load_power_w: float = 0.0,
    pv_power_w: float = 0.0,
    grid_power_w: float = 0.0,
    battery_power_w: float = 0.0,
    total_load_kwh: float | None = None,
    today_load_kwh: float | None = None,
    today_pv_kwh: float | None = None,
    today_grid_buy_kwh: float | None = None,
    now: datetime,
) -> InverterStatus:
    return InverterStatus(
        device_sn="2700012345",
        battery_soc=soc,
        load_power_w=load_power_w,
        pv_power_w=pv_power_w,
        grid_power_w=grid_power_w,
        battery_power_w=battery_power_w,
        total_load_kwh=total_load_kwh,
        today_load_kwh=today_load_kwh,
        today_pv_kwh=today_pv_kwh,
        today_grid_buy_kwh=today_grid_buy_kwh,
        tou_enabled=True,
        tou_slots=[],
        fetched_at=now,
    )


def test_usage_profile_store_roundtrip_cap_and_corrupt_recovery(tmp_path: Path) -> None:
    path = tmp_path / "data" / "usage_history.json"
    store = UsageProfileStore(path)

    # Absent file returns clean default
    empty = store.load()
    assert empty.weekday_hourly_kw == [0.0] * 24
    assert empty.recent_samples == []

    # Save enforces 2880 sample cap
    t0 = datetime(2026, 11, 20, 0, 0, tzinfo=WARSAW)
    profile = UsageProfileState(
        weekday_hourly_kw=[0.5] * 24,
        weekday_sample_counts=[6] * 24,
        bootstrapped_from_logs=True,
        recent_samples=[
            TelemetrySample(timestamp=t0 + timedelta(minutes=30 * i), battery_soc=50)
            for i in range(2905)
        ],
    )
    store.save(profile)
    loaded = store.load()
    assert loaded.bootstrapped_from_logs is True
    assert loaded.weekday_hourly_kw[0] == pytest.approx(0.5)
    assert len(loaded.recent_samples) == 2880
    assert loaded.recent_samples[0].timestamp == t0 + timedelta(minutes=30 * 25)

    # Corrupt JSON falls back cleanly
    path.write_text("{not-valid-json", encoding="utf-8")
    recovered = store.load()
    assert recovered.recent_samples == []
    assert recovered.weekday_sample_counts == [0] * 24


def test_derive_interval_metrics_all_four_tiers_and_exclusions() -> None:
    t0 = datetime(2026, 11, 23, 12, 0, tzinfo=WARSAW)  # Monday
    t1 = t0 + timedelta(minutes=30)

    # Tier 1: total_load_kwh + same-day today_grid_buy_kwh
    s0 = TelemetrySample(
        timestamp=t0,
        battery_soc=60,
        total_load_kwh=1000.0,
        today_grid_buy_kwh=2.0,
        today_load_kwh=5.0,
        load_power_w=9999.0,
    )
    s1 = TelemetrySample(
        timestamp=t1,
        battery_soc=58,
        total_load_kwh=1000.45,
        today_grid_buy_kwh=2.30,
        today_load_kwh=5.40,
        load_power_w=9999.0,
    )
    load_kwh, grid_kwh = derive_interval_metrics(s0, s1, WARSAW, capacity_kwh=10.0, min_soc=15)
    assert load_kwh == pytest.approx(0.45)
    assert grid_kwh == pytest.approx(0.30)

    # Tier 2: same-day today_load_kwh when total_load_kwh absent; skipped across midnight reset
    t_pre_mid = datetime(2026, 11, 23, 23, 30, tzinfo=WARSAW)
    t_post_mid = datetime(2026, 11, 24, 0, 0, tzinfo=WARSAW)
    m0 = TelemetrySample(timestamp=t0, battery_soc=60, today_load_kwh=5.0, grid_power_w=200.0)
    m1 = TelemetrySample(timestamp=t1, battery_soc=55, today_load_kwh=5.35, grid_power_w=400.0)
    load_t2, grid_t2 = derive_interval_metrics(m0, m1, WARSAW, capacity_kwh=10.0, min_soc=15)
    assert load_t2 == pytest.approx(0.35)
    assert grid_t2 == pytest.approx(0.15)  # avg 300W * 0.5h

    mid0 = TelemetrySample(timestamp=t_pre_mid, battery_soc=60, today_load_kwh=12.0)
    mid1 = TelemetrySample(timestamp=t_post_mid, battery_soc=62, today_load_kwh=0.3)
    assert derive_interval_metrics(mid0, mid1, WARSAW, capacity_kwh=10.0, min_soc=15) == (
        None,
        0.0,
    )

    # Tier 3: load_power_w endpoint average when counters are absent
    p0 = TelemetrySample(timestamp=t0, battery_soc=50, load_power_w=500.0)
    p1 = TelemetrySample(timestamp=t1, battery_soc=48, load_power_w=700.0)
    load_t3, _ = derive_interval_metrics(p0, p1, WARSAW, capacity_kwh=10.0, min_soc=15)
    assert load_t3 == pytest.approx(0.30)  # avg 600W * 0.5h

    # Tier 4: non-charging delta-SoC + PV fallback; skipped when tou_grid_charging=True
    d0 = TelemetrySample(timestamp=t0, battery_soc=60, pv_power_w=400.0, tou_grid_charging=False)
    d1 = TelemetrySample(timestamp=t1, battery_soc=57, pv_power_w=600.0, tou_grid_charging=False)
    # 3% of 10 kWh = 0.30 kWh + 500W * 0.5h (0.25 kWh) = 0.55 kWh
    load_t4, _ = derive_interval_metrics(d0, d1, WARSAW, capacity_kwh=10.0, min_soc=15)
    assert load_t4 == pytest.approx(0.55)

    d1_tou = d1.model_copy(update={"tou_grid_charging": True})
    assert derive_interval_metrics(d0, d1_tou, WARSAW, capacity_kwh=10.0, min_soc=15) == (
        None,
        0.0,
    )

    # Active home EV excludes household load learning while still keeping grid_import_kwh for F004
    ev1 = s1.model_copy(update={"ev_charging_at_home": True})
    load_ev, grid_ev = derive_interval_metrics(s0, ev1, WARSAW, capacity_kwh=10.0, min_soc=15)
    assert load_ev is None
    assert grid_ev == pytest.approx(0.30)

    # Implausible low (<0.02 kW) and high (>8.0 kW) load rates rejected
    tiny1 = s0.model_copy(update={"timestamp": t1, "total_load_kwh": 1000.002})
    assert derive_interval_metrics(s0, tiny1, WARSAW, capacity_kwh=10.0, min_soc=15)[0] is None
    spike1 = s0.model_copy(update={"timestamp": t1, "total_load_kwh": 1005.0})
    assert derive_interval_metrics(s0, spike1, WARSAW, capacity_kwh=10.0, min_soc=15)[0] is None

    # Too short (<0.15h) and too long (>1.5h) interval gaps rejected
    too_short = s1.model_copy(update={"timestamp": t0 + timedelta(minutes=5)})
    too_long = s1.model_copy(update={"timestamp": t0 + timedelta(hours=2)})
    assert derive_interval_metrics(s0, too_short, WARSAW, 10.0, 15) == (None, None)
    assert derive_interval_metrics(s0, too_long, WARSAW, 10.0, 15) == (None, None)


def test_record_samples_weekday_weekend_ewma_cold_start_and_trend_blending() -> None:
    settings = Settings(_env_file=None, typical_daily_usage_kwh=12.0, usage_buffer_pct=10.0)
    profile = UsageProfileState()

    # Empty profile -> flat TYPICAL_DAILY_USAGE_KWH / 24 + buffer
    mon_08 = datetime(2026, 11, 23, 8, 0, tzinfo=WARSAW)
    assert predict_load_kwh_between(
        profile, settings, mon_08, mon_08 + timedelta(hours=2), mon_08, WARSAW
    ) == pytest.approx(1.0 * 1.10)
    assert predict_load_kwh_between(profile, settings, mon_08, mon_08, mon_08, WARSAW) == 0.0

    # Record 5 weekday morning intervals at ~1.0 kW (08:00..09:00) ending BEFORE Nov 28
    total_kwh = 100.0
    for week_offset in range(5):
        day_base = datetime(2026, 10, 19, 8, 0, tzinfo=WARSAW) + timedelta(weeks=week_offset)
        for step in (0, 1):
            ts = day_base + timedelta(minutes=30 * step)
            total_kwh += 0.50  # 1.0 kW during 30m step
            inv = _make_inverter(soc=70, total_load_kwh=total_kwh, now=ts)
            record_telemetry_sample(
                profile, inv, ts, WARSAW, capacity_kwh=10.0, min_soc=15, price_pln_kwh=0.80
            )
        # Out-of-order/duplicate timestamp ignored gracefully
        dup = record_telemetry_sample(
            profile, inv, ts, WARSAW, capacity_kwh=10.0, min_soc=15, price_pln_kwh=0.80
        )
        assert dup.timestamp == ts

    assert profile.weekday_sample_counts[8] >= 5
    assert profile.weekday_hourly_kw[8] == pytest.approx(1.0, abs=0.05)

    # Weekend hour 08 falls back cleanly to weekday hour 08 when weekend count == 0
    sat_08 = datetime(2026, 11, 28, 8, 0, tzinfo=WARSAW)
    wd_val = predict_load_kwh_between(
        profile, settings, mon_08, mon_08 + timedelta(hours=1), mon_08, WARSAW, include_buffer=False
    )
    we_fallback_val = predict_load_kwh_between(
        profile, settings, sat_08, sat_08 + timedelta(hours=1), sat_08, WARSAW, include_buffer=False
    )
    assert wd_val == pytest.approx(1.0, abs=0.05)
    assert we_fallback_val == pytest.approx(wd_val, abs=0.05)

    # Record 1 weekend sample at hour 08 (1.8 kW) -> blends weight 1/4 toward weekend value
    sat_08_30 = sat_08 + timedelta(minutes=30)
    record_telemetry_sample(
        profile,
        _make_inverter(soc=70, total_load_kwh=500.0, now=sat_08),
        sat_08,
        WARSAW,
        10.0,
        15,
    )
    record_telemetry_sample(
        profile,
        _make_inverter(soc=65, total_load_kwh=500.9, now=sat_08_30),
        sat_08_30,
        WARSAW,
        10.0,
        15,
    )
    assert profile.weekend_sample_counts[8] == 1
    assert profile.weekend_hourly_kw[8] == pytest.approx(1.8)
    blended_sat = predict_load_kwh_between(
        profile,
        settings,
        datetime(2026, 12, 5, 8, 0, tzinfo=WARSAW),
        datetime(2026, 12, 5, 9, 0, tzinfo=WARSAW),
        datetime(2026, 12, 5, 8, 0, tzinfo=WARSAW),
        WARSAW,
        include_buffer=False,
    )
    # 1/4 * 1.8 + 3/4 * 0.5 (flat) = 0.825 kWh
    assert blended_sat == pytest.approx(0.825)

    # Short-term 2h live trend: feed 2 elevated recent intervals at 2.0 kW before mon_now
    mon_now = datetime(2026, 12, 7, 10, 0, tzinfo=WARSAW)
    for idx, kwh in enumerate((600.0, 601.0, 602.0)):
        ts = mon_now - timedelta(minutes=60 - 30 * idx)
        record_telemetry_sample(
            profile,
            _make_inverter(soc=60 - idx, total_load_kwh=kwh, now=ts),
            ts,
            WARSAW,
            10.0,
            15,
        )
    trended_next_hour = predict_load_kwh_between(
        profile,
        settings,
        mon_now,
        mon_now + timedelta(hours=1),
        mon_now,
        WARSAW,
        include_buffer=False,
    )
    # Learned hour 10 (~2.0 kW across 2 intervals, blended 2/4 toward flat 0.5 = 1.25 kW)
    # plus clamped 2.0x trend boost decaying over 3h
    un_trended_far_hour = predict_load_kwh_between(
        profile,
        settings,
        mon_now + timedelta(hours=24),
        mon_now + timedelta(hours=25),
        mon_now,
        WARSAW,
        include_buffer=False,
    )
    assert trended_next_hour > un_trended_far_hour

    wd_24h, we_24h, sample_cnt = learned_daily_summary(profile, settings)
    assert sample_cnt > 0
    assert wd_24h > 12.0
    assert we_24h > 12.0


def test_bootstrap_from_log_file_parses_exclusions_and_is_idempotent(tmp_path: Path) -> None:
    log_file = tmp_path / "cheap-watts.log"
    # Non-existent file returns 0 and marks bootstrapped
    empty_prof = UsageProfileState()
    assert bootstrap_from_log_file(empty_prof, log_file, 10.0, 15, WARSAW) == 0
    assert empty_prof.bootstrapped_from_logs is True
    assert bootstrap_from_log_file(empty_prof, log_file, 10.0, 15, WARSAW) == 0

    deye_pfx = "cheap_watts.clients.deye[1]: Fetched Deye inverter status"
    log_file.write_text(
        "\n".join(
            [
                # Interval 1 (Mon 09:00 -> 09:30): valid 0.30 kWh via total_load_kwh (0.60 kW)
                f"2026-11-23 09:00:00 CET INFO     {deye_pfx} over local Solarman V5 "
                "| event=deye_local_status_fetched battery_soc=60 pv_power_w=0.0 "
                "load_power_w=500.0 total_load_kwh=100.0",
                f"2026-11-23 09:30:00 CET INFO     {deye_pfx} over local Solarman V5 "
                "| event=deye_local_status_fetched battery_soc=57 pv_power_w=0.0 "
                "load_power_w=600.0 total_load_kwh=100.3",
                # Interval 2 (Mon 12:00 -> 12:30): Active EV charging -> MUST BE EXCLUDED
                f"2026-11-23 12:00:00 CET INFO     {deye_pfx} over local Solarman V5 "
                "| event=deye_local_status_fetched battery_soc=56 pv_power_w=0.0 "
                "load_power_w=600.0 total_load_kwh=102.0",
                f"2026-11-23 12:30:00 CET INFO     {deye_pfx} over local Solarman V5 "
                "| event=deye_local_status_fetched battery_soc=54 pv_power_w=0.0 "
                "load_power_w=11600.0 total_load_kwh=107.5",
                "2026-11-23 12:30:01 CET INFO     cheap_watts.main[1]: "
                "Plan rationale: Active EV charging (BMW); skipped EV alerts",
                # Interval 3 (Mon 15:00 -> 15:30): active_charging_window_locked -> excluded
                f"2026-11-23 15:00:00 CET INFO     {deye_pfx} over local Solarman V5 "
                "| event=deye_local_status_fetched battery_soc=80 pv_power_w=0.0",
                "2026-11-23 15:00:01 CET INFO     cheap_watts.main[1]: "
                "Plan rationale: active_charging_window_locked",
                f"2026-11-23 15:30:00 CET INFO     {deye_pfx} over local Solarman V5 "
                "| event=deye_local_status_fetched battery_soc=75 pv_power_w=0.0",
                "2026-11-23 15:30:01 CET INFO     cheap_watts.main[1]: "
                "Plan rationale: active_charging_window_locked",
                # Interval 4 (Sat 14:00 -> 14:30): valid ΔSoC fallback -> 0.50 kWh (1.0 kW)
                f"2026-11-28 14:00:00 CET INFO     {deye_pfx} over local Solarman V5 "
                "| event=deye_local_status_fetched battery_soc=60 pv_power_w=200.0",
                f"2026-11-28 14:30:00 CET INFO     {deye_pfx} over local Solarman V5 "
                "| event=deye_local_status_fetched battery_soc=56 pv_power_w=200.0",
            ]
        ),
        encoding="utf-8",
    )

    profile = UsageProfileState()
    count = bootstrap_from_log_file(profile, log_file, capacity_kwh=10.0, min_soc=15, tz=WARSAW)
    assert count == 2
    assert profile.bootstrapped_from_logs is True
    assert profile.weekday_sample_counts[9] == 1
    assert profile.weekday_hourly_kw[9] == pytest.approx(0.6)
    assert profile.weekday_sample_counts[12] == 0
    assert profile.weekday_sample_counts[15] == 0
    assert profile.weekend_sample_counts[14] == 1
    assert profile.weekend_hourly_kw[14] == pytest.approx(1.0)
    # Second call is idempotent no-op
    assert bootstrap_from_log_file(profile, log_file, 10.0, 15, WARSAW) == 0
