# F004: Optimization Cost & Savings Reporting

- **Feature ID:** `F004`
- **Status:** Planned (Post-v1)
- **Target:** `src/models.py`, `src/state.py`, `src/engine/planner.py`, `src/notify/email.py`, `src/main.py`, `deploy/crontab.example`, `tests/`

---

## Goal

Quantify and report how much PLN `cheap-watts` saves compared to running without optimization — surfacing daily predicted/realized savings alongside Deye reschedule notifications and delivering an automated end-of-month summary report showing cumulative monthly electricity savings.

---

## Requirements

1. **Unoptimized Baseline & Fair Cross-Midnight Battery Accounting:**
   - Define the unoptimized baseline ("without `cheap-watts`") as **PV-only self-consumption (`grid_charge=OFF` across all 6 Deye TOU slots)**: rooftop PV still covers daytime load and charges the battery from solar surplus, while any remaining household demand once battery SoC hits `BATTERY_MIN_SOC` is imported from the grid at that hour's live Pstryk price (and EV charging is compared against unoptimized plug-in / daily average tariff windows).
   - Account fairly for stored battery energy across midnight boundaries (either via FIFO / weighted-average cost attribution when stored grid kWh is discharged or via mark-to-market battery SoC delta valuation) so charging late at night for the next morning's peak does not distort single-day savings.
2. **Daily Predicted & Realized Cost Comparison:**
   - Expose `predicted_optimized_cost_pln`, `predicted_baseline_cost_pln`, and `predicted_savings_pln` on `ChargingPlan` (computed by running the holistic trajectory simulator on both the planned TOU schedule and the all-OFF baseline schedule).
   - Include the predicted daily/horizon cost comparison in Deye reschedule notification emails and structured cycle logs (`logs/cheap-watts.log`).
   - Persist daily realized and predicted cost/energy rollups (`optimized_cost_pln`, `baseline_cost_pln`, `savings_pln`, `grid_import_kwh`, `pv_used_kwh`, `ev_charged_kwh`) derived from the 30-minute telemetry history collected by the holistic optimizer.
3. **End-of-Month Summary Report (`cheap-watts report`):**
   - Add a `cheap-watts report` CLI subcommand (e.g., `--period month` / `--month YYYY-MM`, supporting `--dry-run` and `--send-email`) and a monthly cron entry in `deploy/crontab.example`.
   - Deliver a monthly SMTP summary detailing total electricity cost with `cheap-watts`, estimated cost without optimization, net PLN and `%` saved (split between home battery tariff arbitrage and EV smart-window shifting), a day-by-day summary table, and telemetry coverage metrics.

---

## Implementation Checklist

- [ ] Implement unoptimized PV-only baseline simulator and cross-midnight battery inventory/cost ledger math in `src/engine/planner.py` (or dedicated cost-accounting module).
- [ ] Populate `predicted_optimized_cost_pln`, `predicted_baseline_cost_pln`, and `predicted_savings_pln` on `ChargingPlan` (`src/models.py`) and surface the daily comparison in cycle logs and Deye reschedule emails (`src/notify/email.py`).
- [ ] Persist daily realized/predicted cost and energy rollups (`optimized_cost_pln`, `baseline_cost_pln`, `savings_pln`, `grid_import_kwh`, `pv_used_kwh`, `ev_charged_kwh`) in `src/state.py` from 30-minute telemetry slices.
- [ ] Add `cheap-watts report` CLI subcommand (`--period`, `--month`, `--dry-run`, `--send-email`) in `src/main.py` and monthly SMTP report template in `src/notify/email.py`.
- [ ] Document the monthly cron entry in `deploy/crontab.example` and update `README.md`.
- [ ] Add offline unit tests (> 90% coverage) covering baseline vs. optimized cost math, cross-midnight battery accounting, daily state rollups, email formatting, and CLI report generation.
