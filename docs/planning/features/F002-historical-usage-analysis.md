# F002: Predictive Usage Profiling & Holistic Cost Optimization

- **Feature ID:** `F002`
- **Status:** Implemented
- **Target:** `src/clients/deye.py`, `src/engine/usage.py`, `src/engine/planner.py`, `src/engine/diff.py`, `src/config.py`, `src/state.py`, `src/main.py`, `src/notify/email.py`, `deploy/crontab.example`

---

## Goal

Replace the static flat `TYPICAL_DAILY_USAGE_KWH / 24` assumption and fixed-deficit binary cutoff with:
1. Automated **household load profiling** learned directly from 30-minute `cheap-watts run` cycles over local Solarman V5 energy counters (zero extra cron jobs, zero Deye Cloud rate-limit exposure, and one-time historical bootstrap from `logs/cheap-watts.log`).
2. **Holistic full-horizon trajectory cost optimization** minimizing total net PLN electricity cost across all available Pstryk tariff hours (~36h + periodic continuation tail) and 3-day Open-Meteo PV forecasts, supporting partial per-slot `target_soc` bridge charging and rolling MPC replanning.

---

## Implemented Architecture & Requirements

1. **Zero-Extra-Cron 30-Minute Local Telemetry Sampling (`src/clients/deye.py`, `src/engine/usage.py`):**
   - `SolarmanV5Client.get_status()` optionally reads Deye energy holding registers `514..535` (`today_battery_charge_kwh`, `today_battery_discharge_kwh`, `today_grid_buy_kwh`, `today_grid_sell_kwh`, `today_load_kwh`, `uint32` `total_load_kwh`, `today_pv_kwh`) with graceful `None` fallback.
   - `DeyeCloudClient.get_status()` extracts optional daily/total load and PV counters when present.
   - `record_telemetry_sample` persists 30-minute snapshots (plus interval `price_pln_kwh` and derived `grid_import_kwh` for future `F004` actual-vs-baseline reporting) to `data/usage_history.json` (`USAGE_HISTORY_FILE`, capped at `2880` samples / ~60 days).
   - Multi-tier interval load derivation: monotonic `total_load_kwh` delta -> same-day `today_load_kwh` delta -> endpoint-averaged `load_power_w` -> non-charging `ΔSoC + PV` estimate.
   - Intervals where an EV is actively charging at home are automatically excluded from household EWMA learning while still recording grid import telemetry.
2. **Weekday / Weekend EWMA Profile, Live Trend Blending & Log Bootstrap:**
   - Learns separate 24-hour EWMA profiles for **weekdays (`Mon–Fri`)** and **weekends (`Sat–Sun`)** in `UsageProfileState`.
   - Applies cold-start blending (`count < 4` blends smoothly with `TYPICAL_DAILY_USAGE_KWH / 24`), short-term 2-hour live load trend adjustment decaying over the next 3 hours (`[0.6, 2.0]` ratio clamp), and configurable `USAGE_BUFFER_PCT`.
   - `bootstrap_from_log_file` runs once when `bootstrapped_from_logs=False` to seed weekday/weekend buckets from historical `logs/cheap-watts.log` entries while excluding logged EV charging intervals.
   - Exposed in `cheap-watts status` (`Learned usage: weekday=X.XX kWh/day, weekend=Y.YY kWh/day (...)`).
3. **Holistic Full-Horizon Trajectory DP & Partial Per-Slot `target_soc` (`src/engine/planner.py`):**
   - Solves finite-horizon dynamic programming (`0.5%` SoC grid + continuous `simulate_tou_trajectory` evaluation and periodic continuation tail) minimizing net PLN electricity cost across all upcoming Pstryk prices and 3-day PV forecasts.
   - Accounts for `BATTERY_ROUND_TRIP_EFFICIENCY` (`0.90` default) to eliminate fruitless narrow-spread churn and allows **partial `target_soc` per TOU slot** (e.g., an overnight bridge to `55%` to survive a morning tariff peak before topping up to `95%` in a cheaper midday trough or free PV), only splitting contiguous charging blocks into stepped sub-slots when doing so saves at least `MIN_STEPPED_SPLIT_SAVINGS_PLN` (`0.50` PLN default).
   - Simulates solar overnight survival uniformly across summer and winter (no hard binary `solar_sufficient` grid-charge cutoff for battery micro-bridges, while preserving EV `solar_slow` vs. `grid_cheap` logic and EV post-charging ordering).
   - Computes `predicted_optimized_cost_pln`, `predicted_baseline_cost_pln` (grid-charge `OFF` + standalone cheapest EV window), and `predicted_savings_pln`.
4. **Rolling MPC & Two-Tier Email Gating (`src/engine/planner.py`, `src/engine/diff.py`, `src/notify/email.py`, `src/main.py`):**
   - Replaces rigid per-horizon sticky locking with rolling Model Predictive Control (retaining `active_charging_window_locked` and EV mid-charge protection): replans on high-signal events (`initial_plan`, `new_tariff_horizon`, `tariff_horizon_expired`, `solar_regime_changed`, `ev_conflict_override`, `ev_window_changed`, `ev_constraint_cleared`, `dry_run_to_live_transition`, `manual_postpone_replan`), completed window rotation (`window_completed_rotation`), or intra-day savings `>= MIN_REPLAN_SAVINGS_PLN` (`1.0` PLN default, `mpc_cost_improvement`).
   - Default mode suppresses email notifications for silent intra-day writes (`mpc_cost_improvement`, `window_completed_rotation`), emailing only EV alerts, errors, and high-signal TOU transitions.
   - Pass `--notify-all-writes` (or set `NOTIFY_ALL_TOU_WRITES=true`) to receive an email on every effective TOU schedule change in both live `run` and `run --dry-run` (still zero emails on no-ops).

---

## Implementation Checklist

- [x] Read local Solarman V5 energy registers `514..535` (and Deye Cloud optional energy counters) in `src/clients/deye.py` with clean fallback.
- [x] Implement 30-min telemetry sampling, EV exclusion, weekday/weekend `2×24h` EWMA learning, live trend blending, and one-time log bootstrap in `src/engine/usage.py` (`data/usage_history.json`).
- [x] Implement full-horizon holistic DP + continuous TOU trajectory simulator with partial per-slot `target_soc`, battery round-trip efficiency, baseline cost comparison, and rolling `MIN_REPLAN_SAVINGS_PLN` MPC in `src/engine/planner.py`.
- [x] Add two-tier email gating and `--notify-all-writes` (`NOTIFY_ALL_TOU_WRITES`) across `src/engine/diff.py`, `src/notify/email.py`, `src/config.py`, `src/main.py`, and `deploy/crontab.example`.
- [x] Add comprehensive offline unit & integration tests (`tests/test_usage.py`, `tests/test_planner.py`, `tests/test_deye_client.py`, `tests/test_diff.py`, `tests/test_email_notifier.py`, `tests/test_cli.py`, `tests/test_pipeline.py`).
