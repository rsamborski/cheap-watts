"""Household consumption learning from 30-min inverter telemetry and log bootstrapping."""

from __future__ import annotations

import logging
import os
import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from src.config import Settings
from src.models import InverterStatus

logger = logging.getLogger("cheap_watts.engine.usage")

_MAX_RETAINED_SAMPLES = 2880  # ~60 days of 30-minute telemetry
_EWMA_ALPHA = 0.15
_MIN_PLAUSIBLE_KW = 0.02
_MAX_PLAUSIBLE_KW = 8.0
_MIN_INTERVAL_HOURS = 0.15
_MAX_INTERVAL_HOURS = 1.5

_LOG_STATUS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:\s+([A-Z]{2,5}))?"
    r".*event=deye_(?:local_)?status_fetched\b(.*)$"
)
_BAT_SOC_RE = re.compile(r"\bbattery_soc=(\d+)")
_PV_W_RE = re.compile(r"\bpv_power_w=([\d.]+)")
_LOAD_W_RE = re.compile(r"\bload_power_w=([\d.]+)")
_TOTAL_LOAD_RE = re.compile(r"\btotal_load_kwh=([\d.]+)")


class TelemetrySample(BaseModel):
    """Single 30-minute inverter telemetry & price snapshot for load learning and F004."""

    timestamp: datetime
    battery_soc: int = Field(ge=0, le=100)
    load_power_w: float = 0.0
    pv_power_w: float = 0.0
    grid_power_w: float = 0.0
    battery_power_w: float = 0.0
    total_load_kwh: float | None = None
    today_load_kwh: float | None = None
    today_pv_kwh: float | None = None
    today_grid_buy_kwh: float | None = None
    today_grid_sell_kwh: float | None = None
    today_battery_charge_kwh: float | None = None
    today_battery_discharge_kwh: float | None = None
    price_pln_kwh: float | None = None
    ev_charging_at_home: bool = False
    tou_grid_charging: bool = False
    derived_load_kwh: float | None = None
    derived_grid_import_kwh: float | None = None


class UsageProfileState(BaseModel):
    """Persisted weekday/weekend 24-hour EWMA household load profile and recent samples."""

    weekday_hourly_kw: list[float] = Field(default_factory=lambda: [0.0] * 24)
    weekday_sample_counts: list[int] = Field(default_factory=lambda: [0] * 24)
    weekend_hourly_kw: list[float] = Field(default_factory=lambda: [0.0] * 24)
    weekend_sample_counts: list[int] = Field(default_factory=lambda: [0] * 24)
    bootstrapped_from_logs: bool = False
    recent_samples: list[TelemetrySample] = Field(default_factory=list)


class UsageProfileStore:
    """Atomic JSON file store for `UsageProfileState`."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> UsageProfileState:
        """Load persisted usage profile, returning a fresh default if absent or corrupt."""
        if not self.path.exists():
            return UsageProfileState()
        try:
            raw = self.path.read_text(encoding="utf-8")
            return UsageProfileState.model_validate_json(raw)
        except (OSError, ValueError) as exc:
            logger.warning(
                "Failed to load usage history file; starting with empty profile",
                extra={"event": "usage_profile_load_error", "error": str(exc)},
            )
            return UsageProfileState()

    def save(self, profile: UsageProfileState) -> None:
        """Atomically persist usage profile to disk via temporary file replacement."""
        if len(profile.recent_samples) > _MAX_RETAINED_SAMPLES:
            profile.recent_samples = profile.recent_samples[-_MAX_RETAINED_SAMPLES:]
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_suffix(f"{self.path.suffix}.tmp")
        serialized = profile.model_dump_json(indent=2)
        tmp_path.write_text(f"{serialized}\n", encoding="utf-8")
        os.replace(tmp_path, self.path)


def derive_interval_metrics(
    prev: TelemetrySample,
    curr: TelemetrySample,
    tz: ZoneInfo,
    capacity_kwh: float,
    min_soc: int,
) -> tuple[float | None, float | None]:
    """Derive `(household_load_kwh, grid_import_kwh)` between two telemetry snapshots."""
    dt_hours = (curr.timestamp.timestamp() - prev.timestamp.timestamp()) / 3600.0
    if not (_MIN_INTERVAL_HOURS <= dt_hours <= _MAX_INTERVAL_HOURS):
        return None, None

    prev_date = prev.timestamp.astimezone(tz).date()
    curr_date = curr.timestamp.astimezone(tz).date()

    grid_import_kwh: float | None
    if (
        prev.today_grid_buy_kwh is not None
        and curr.today_grid_buy_kwh is not None
        and prev_date == curr_date
        and curr.today_grid_buy_kwh >= prev.today_grid_buy_kwh
    ):
        grid_import_kwh = round(curr.today_grid_buy_kwh - prev.today_grid_buy_kwh, 4)
    else:
        avg_grid_kw = max(0.0, 0.5 * (prev.grid_power_w + curr.grid_power_w)) / 1000.0
        grid_import_kwh = round(avg_grid_kw * dt_hours, 4)

    if prev.ev_charging_at_home or curr.ev_charging_at_home:
        return None, grid_import_kwh

    raw_load_kwh: float | None = None
    counter_or_soc_sourced = False
    if (
        prev.total_load_kwh is not None
        and curr.total_load_kwh is not None
        and curr.total_load_kwh >= prev.total_load_kwh
    ):
        raw_load_kwh = curr.total_load_kwh - prev.total_load_kwh
        counter_or_soc_sourced = True
    elif (
        prev.today_load_kwh is not None
        and curr.today_load_kwh is not None
        and prev_date == curr_date
        and curr.today_load_kwh >= prev.today_load_kwh
    ):
        raw_load_kwh = curr.today_load_kwh - prev.today_load_kwh
        counter_or_soc_sourced = True
    elif prev.load_power_w > 0.0 or curr.load_power_w > 0.0:
        raw_load_kwh = 0.5 * (prev.load_power_w + curr.load_power_w) / 1000.0 * dt_hours
    elif (
        not prev.tou_grid_charging
        and not curr.tou_grid_charging
        and prev.battery_soc > min_soc
        and curr.battery_soc > min_soc
        and curr.battery_soc <= prev.battery_soc
    ):
        delta_bat_kwh = ((prev.battery_soc - curr.battery_soc) / 100.0) * capacity_kwh
        pv_kwh = 0.5 * (prev.pv_power_w + curr.pv_power_w) / 1000.0 * dt_hours
        raw_load_kwh = delta_bat_kwh + pv_kwh
        counter_or_soc_sourced = True

    if raw_load_kwh is None:
        return None, grid_import_kwh

    kw = raw_load_kwh / dt_hours
    # Preserve 0.0 kWh cumulative/daily counter deltas to avoid 0.1 kWh quantization bias
    min_plausible = 0.0 if counter_or_soc_sourced else _MIN_PLAUSIBLE_KW
    if kw < min_plausible or kw > _MAX_PLAUSIBLE_KW:
        return None, grid_import_kwh
    return round(raw_load_kwh, 4), grid_import_kwh


def _update_ewma_bucket(
    profile: UsageProfileState,
    mid_local: datetime,
    kw: float,
) -> None:
    is_weekend = mid_local.weekday() >= 5
    rates = profile.weekend_hourly_kw if is_weekend else profile.weekday_hourly_kw
    counts = profile.weekend_sample_counts if is_weekend else profile.weekday_sample_counts
    hour = mid_local.hour
    count = counts[hour]
    if count < 6:
        rates[hour] = round((rates[hour] * count + kw) / (count + 1), 4)
    else:
        rates[hour] = round((1.0 - _EWMA_ALPHA) * rates[hour] + _EWMA_ALPHA * kw, 4)
    counts[hour] = count + 1


def record_telemetry_sample(
    profile: UsageProfileState,
    inverter: InverterStatus,
    now: datetime,
    tz: ZoneInfo,
    capacity_kwh: float,
    min_soc: int,
    price_pln_kwh: float | None = None,
    ev_charging_at_home: bool = False,
    tou_grid_charging: bool = False,
) -> TelemetrySample:
    """Record a new telemetry snapshot, derive interval usage, and update hourly EWMA."""
    sample = TelemetrySample(
        timestamp=now,
        battery_soc=inverter.battery_soc,
        load_power_w=inverter.load_power_w,
        pv_power_w=inverter.pv_power_w,
        grid_power_w=inverter.grid_power_w,
        battery_power_w=inverter.battery_power_w,
        total_load_kwh=inverter.total_load_kwh,
        today_load_kwh=inverter.today_load_kwh,
        today_pv_kwh=inverter.today_pv_kwh,
        today_grid_buy_kwh=inverter.today_grid_buy_kwh,
        today_grid_sell_kwh=inverter.today_grid_sell_kwh,
        today_battery_charge_kwh=inverter.today_battery_charge_kwh,
        today_battery_discharge_kwh=inverter.today_battery_discharge_kwh,
        price_pln_kwh=price_pln_kwh,
        ev_charging_at_home=ev_charging_at_home,
        tou_grid_charging=tou_grid_charging,
    )
    if profile.recent_samples:
        prev = profile.recent_samples[-1]
        prev_ts = prev.timestamp.timestamp()
        curr_ts = sample.timestamp.timestamp()
        if curr_ts <= prev_ts:
            return prev
        load_kwh, grid_import_kwh = derive_interval_metrics(
            prev=prev,
            curr=sample,
            tz=tz,
            capacity_kwh=capacity_kwh,
            min_soc=min_soc,
        )
        sample.derived_load_kwh = load_kwh
        sample.derived_grid_import_kwh = grid_import_kwh
        if load_kwh is not None:
            dt_hours = (curr_ts - prev_ts) / 3600.0
            mid_ts = datetime.fromtimestamp(0.5 * (prev_ts + curr_ts), tz=tz)
            _update_ewma_bucket(profile, mid_ts, load_kwh / dt_hours)

    profile.recent_samples.append(sample)
    if len(profile.recent_samples) > _MAX_RETAINED_SAMPLES:
        profile.recent_samples = profile.recent_samples[-_MAX_RETAINED_SAMPLES:]
    return sample


def _parse_log_timestamp(ts_str: str, tz_abbr: str | None, tz: ZoneInfo) -> datetime:
    """Parse log timestamp string in `tz`, using `%Z` abbreviation to disambiguate DST fall-back."""
    naive = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
    dt0 = naive.replace(tzinfo=tz, fold=0)
    dt1 = naive.replace(tzinfo=tz, fold=1)
    if tz_abbr and dt1.tzname() == tz_abbr and dt0.tzname() != tz_abbr:
        return dt1
    return dt0


def bootstrap_from_log_file(
    profile: UsageProfileState,
    log_path: Path,
    capacity_kwh: float,
    min_soc: int,
    tz: ZoneInfo,
) -> int:
    """Seed weekday/weekend hourly load profile once from historical `cheap-watts.log*` files."""
    if profile.bootstrapped_from_logs:
        return 0
    profile.bootstrapped_from_logs = True

    candidate_paths: list[Path] = [
        log_path.with_name(f"{log_path.name}.{idx}")
        for idx in range(5, 0, -1)
        if log_path.with_name(f"{log_path.name}.{idx}").exists()
    ]
    if log_path.exists():
        candidate_paths.append(log_path)
    if not candidate_paths:
        return 0

    lines: list[str] = []
    for candidate in candidate_paths:
        try:
            lines.extend(candidate.read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            continue
    if not lines:
        return 0

    parsed: list[TelemetrySample] = []
    for line in lines:
        if parsed:
            if "Active EV charging" in line:
                parsed[-1].ev_charging_at_home = True
            if "active_charging_window_locked" in line:
                parsed[-1].tou_grid_charging = True

        match = _LOG_STATUS_RE.match(line)
        if not match:
            continue
        ts = _parse_log_timestamp(match.group(1), match.group(2), tz)
        tail = match.group(3)
        soc_m = _BAT_SOC_RE.search(tail)
        pv_m = _PV_W_RE.search(tail)
        if not soc_m or not pv_m:
            continue
        load_m = _LOAD_W_RE.search(tail)
        total_m = _TOTAL_LOAD_RE.search(tail)
        parsed.append(
            TelemetrySample(
                timestamp=ts,
                battery_soc=int(soc_m.group(1)),
                pv_power_w=float(pv_m.group(1)),
                load_power_w=float(load_m.group(1)) if load_m else 0.0,
                total_load_kwh=float(total_m.group(1)) if total_m else None,
            )
        )

    bootstrapped_count = 0
    for prev, curr in zip(parsed, parsed[1:], strict=False):
        prev_ts = prev.timestamp.timestamp()
        curr_ts = curr.timestamp.timestamp()
        dt_h = (curr_ts - prev_ts) / 3600.0
        if not (0.35 <= dt_h <= 0.75):
            continue
        load_kwh, _ = derive_interval_metrics(
            prev=prev,
            curr=curr,
            tz=tz,
            capacity_kwh=capacity_kwh,
            min_soc=min_soc,
        )
        if load_kwh is None:
            continue
        mid_local = datetime.fromtimestamp(0.5 * (prev_ts + curr_ts), tz=tz)
        _update_ewma_bucket(profile, mid_local, load_kwh / dt_h)
        bootstrapped_count += 1

    if bootstrapped_count > 0:
        logger.info(
            "Bootstrapped household load profile from historical log",
            extra={
                "event": "usage_profile_bootstrapped",
                "intervals": bootstrapped_count,
                "log_file": str(log_path),
            },
        )
    return bootstrapped_count


def _base_hourly_kw(profile: UsageProfileState, local_dt: datetime, flat_kw: float) -> float:
    hour = local_dt.hour
    is_weekend = local_dt.weekday() >= 5
    primary_rates = profile.weekend_hourly_kw if is_weekend else profile.weekday_hourly_kw
    primary_counts = profile.weekend_sample_counts if is_weekend else profile.weekday_sample_counts
    count = primary_counts[hour]
    learned_kw = primary_rates[hour]

    if count == 0:
        fallback_rates = profile.weekday_hourly_kw if is_weekend else profile.weekend_hourly_kw
        fallback_counts = (
            profile.weekday_sample_counts if is_weekend else profile.weekend_sample_counts
        )
        if fallback_counts[hour] > 0:
            count = fallback_counts[hour]
            learned_kw = fallback_rates[hour]
        else:
            return flat_kw

    if count < 4:
        weight = count / 4.0
        return weight * learned_kw + (1.0 - weight) * flat_kw
    return learned_kw


def _recent_load_trend_ratio(
    profile: UsageProfileState,
    now_dt: datetime,
    tz: ZoneInfo,
    flat_kw: float,
) -> float | None:
    if len(profile.recent_samples) < 2:
        return None
    cutoff_ts = (now_dt - timedelta(hours=2)).timestamp()
    now_ts = now_dt.timestamp()
    actual_kwh = 0.0
    expected_kwh = 0.0
    used_intervals = 0
    for prev, curr in zip(profile.recent_samples, profile.recent_samples[1:], strict=False):
        prev_ts = prev.timestamp.timestamp()
        curr_ts = curr.timestamp.timestamp()
        if curr_ts > now_ts or curr_ts <= cutoff_ts:
            continue
        if curr.derived_load_kwh is None or prev.ev_charging_at_home or curr.ev_charging_at_home:
            continue
        dt_h = (curr_ts - prev_ts) / 3600.0
        if not (_MIN_INTERVAL_HOURS <= dt_h <= _MAX_INTERVAL_HOURS):
            continue
        mid_local = datetime.fromtimestamp(0.5 * (prev_ts + curr_ts), tz=tz)
        actual_kwh += curr.derived_load_kwh
        expected_kwh += _base_hourly_kw(profile, mid_local, flat_kw) * dt_h
        used_intervals += 1

    if used_intervals < 2 or expected_kwh <= 0.05:
        return None
    raw_ratio = actual_kwh / expected_kwh
    return min(2.0, max(0.6, raw_ratio))


def predict_load_kwh_between(
    profile: UsageProfileState | None,
    settings: Settings,
    start_dt: datetime,
    end_dt: datetime,
    now_dt: datetime,
    tz: ZoneInfo,
    include_buffer: bool = True,
) -> float:
    """Predict expected household load kWh over `[start_dt, end_dt)`."""
    if end_dt <= start_dt:
        return 0.0

    flat_kw = settings.typical_daily_usage_kwh / 24.0
    has_learned = profile is not None and (
        sum(profile.weekday_sample_counts) + sum(profile.weekend_sample_counts) > 0
    )
    trend_ratio = (
        _recent_load_trend_ratio(profile, now_dt, tz, flat_kw)
        if has_learned and profile is not None
        else None
    )
    trend_end = now_dt + timedelta(hours=3)

    total_kwh = 0.0
    cursor = start_dt.astimezone(tz)
    end_local = end_dt.astimezone(tz)
    while cursor < end_local:
        next_hour = cursor.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
        seg_end = min(next_hour, end_local)
        dt_hours = (seg_end - cursor).total_seconds() / 3600.0
        base_kw = (
            _base_hourly_kw(profile, cursor, flat_kw)
            if has_learned and profile is not None
            else flat_kw
        )
        if trend_ratio is not None and cursor < trend_end and seg_end > now_dt:
            mid = cursor + (seg_end - cursor) / 2
            lead_h = max(0.0, (mid - now_dt).total_seconds() / 3600.0)
            decay = max(0.0, 1.0 - lead_h / 3.0) * 0.5
            base_kw *= 1.0 + decay * (trend_ratio - 1.0)
        total_kwh += base_kw * dt_hours
        cursor = seg_end

    if include_buffer:
        total_kwh *= 1.0 + settings.usage_buffer_pct / 100.0
    return total_kwh


def learned_daily_summary(
    profile: UsageProfileState, settings: Settings
) -> tuple[float, float, int]:
    """Return `(weekday_24h_kwh, weekend_24h_kwh, total_samples)` for status display."""
    flat_kw = settings.typical_daily_usage_kwh / 24.0
    wd_total = 0.0
    we_total = 0.0
    for h in range(24):
        wd_c = profile.weekday_sample_counts[h]
        we_c = profile.weekend_sample_counts[h]
        wd_kw = (
            (min(wd_c, 4) / 4.0) * profile.weekday_hourly_kw[h]
            + (1.0 - min(wd_c, 4) / 4.0) * flat_kw
            if wd_c > 0
            else flat_kw
        )
        we_kw = (
            (min(we_c, 4) / 4.0) * profile.weekend_hourly_kw[h]
            + (1.0 - min(we_c, 4) / 4.0) * flat_kw
            if we_c > 0
            else wd_kw
        )
        wd_total += wd_kw
        we_total += we_kw
    total_samples = sum(profile.weekday_sample_counts) + sum(profile.weekend_sample_counts)
    return round(wd_total, 2), round(we_total, 2), total_samples
