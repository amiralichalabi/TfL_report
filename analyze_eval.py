"""Analyze planner_eval.csv for events starting on/after an official date,
export summary CSVs, and generate publication-ready charts.

Usage:
  python analyze_eval.py --start 2026-12-24T14:00:00+00:00
  python analyze_eval.py --start 2026-12-22
"""
import argparse
import csv
import os
from collections import defaultdict
from datetime import datetime, timezone
from statistics import mean, median

CSV_PATH = "planner_eval.csv"
SUMMARY_CSV = "summary_metrics.csv"
LINE_CSV = "line_breakdown.csv"
CHARTS_DIR = "charts"


def parse_dt(value: str) -> datetime:
    value = value.strip()
    if len(value) == 10:  # YYYY-MM-DD
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def to_float(value):
    try:
        return float(value) if value not in (None, "") else None
    except ValueError:
        return None


def to_int(value):
    try:
        return int(float(value)) if value not in (None, "") else None
    except ValueError:
        return None


def safe_mean(vals):
    return round(mean(vals), 2) if vals else ""


def safe_pct_num(part, total):
    return round((part / total) * 100, 1) if total else ""


def fmt_mean(vals):
    return f"{mean(vals):.2f}" if vals else "-"


def fmt_pct(part, total):
    return f"{(part / total) * 100:.1f}% ({part}/{total})" if total else "-"


def generate_charts(all_rows, by_line, charts_dir):
    try:
        import matplotlib.pyplot as plt
    except ImportError:
        print("\n[INFO] matplotlib is not installed; skipping charts.")
        print("       Install it with: pip install matplotlib")
        return

    os.makedirs(charts_dir, exist_ok=True)
    stages = sorted({r["_offset"] for r in all_rows if r["_offset"] is not None})

    # 1) Rerouting & Alert-Match rate by stage (t+0, t+4, t+10, t+16)
    if stages:
        reroute_rates = []
        alert_rates = []
        for st in stages:
            st_rows = [r for r in all_rows if r["_offset"] == st]
            av = [r["_avoids"] for r in st_rows if r["_avoids"] is not None]
            am = [r["_alert_match"] for r in st_rows if r["_alert_match"] is not None]
            reroute_rates.append((sum(av) / len(av)) * 100 if av else 0)
            alert_rates.append((sum(am) / len(am)) * 100 if am else 0)

        labels = [f"t+{st}m" for st in stages]
        plt.figure(figsize=(7, 4.2))
        plt.plot(labels, alert_rates, marker="o", linewidth=2, label="Alert Matches Official (%)")
        plt.plot(labels, reroute_rates, marker="s", linewidth=2, label="Avoids Target Line (%)")
        plt.ylim(0, 108)
        plt.ylabel("Percentage (%)")
        plt.xlabel("Probe Stage After Disruption Detection")
        plt.title("Alert Matching & Rerouting Rate Across Probe Stages")
        plt.grid(axis="y", linestyle="--", alpha=0.5)
        plt.legend()
        plt.tight_layout()
        plt.savefig(os.path.join(charts_dir, "stage_rates.png"), dpi=200)
        plt.close()

        # 2) Average scores by stage
        clarity_by_stage = []
        altq_by_stage = []
        for st in stages:
            st_rows = [r for r in all_rows if r["_offset"] == st]
            c = [r["_clarity"] for r in st_rows if r["_clarity"] is not None]
            a = [r["_alt_q"] for r in st_rows if r["_alt_q"] is not None]
            clarity_by_stage.append(mean(c) if c else 0)
            altq_by_stage.append(mean(a) if a else 0)

        plt.figure(figsize=(7, 4.2))
        plt.plot(labels, clarity_by_stage, marker="o", linewidth=2, label="Alert Clarity (1-5)")
        plt.plot(labels, altq_by_stage, marker="^", linewidth=2, label="Alternative Quality (1-5)")
        plt.ylim(0.5, 5.4)
        plt.ylabel("Mean Score (1-5)")
        plt.xlabel("Probe Stage After Disruption Detection")
        plt.title("Mean LLM Evaluation Scores by Probe Stage")
        plt.grid(axis="y", linestyle="--", alpha=0.5)
        plt.legend()
        plt.tight_layout()
        plt.savefig(os.path.join(charts_dir, "stage_scores.png"), dpi=200)
        plt.close()

    # 3) Average scores by line
    if by_line:
        lines = sorted(by_line.keys())
        c_means = []
        a_means = []
        for ln in lines:
            rows = by_line[ln]
            c = [r["_clarity"] for r in rows if r["_clarity"] is not None]
            a = [r["_alt_q"] for r in rows if r["_alt_q"] is not None]
            c_means.append(mean(c) if c else 0)
            a_means.append(mean(a) if a else 0)

        x = list(range(len(lines)))
        width = 0.36
        plt.figure(figsize=(max(7, len(lines) * 1.4), 4.4))
        plt.bar([i - width / 2 for i in x], c_means, width=width, label="Alert Clarity (1-5)")
        plt.bar([i + width / 2 for i in x], a_means, width=width, label="Alternative Quality (1-5)")
        plt.xticks(x, lines, rotation=20, ha="right")
        plt.ylim(0, 5.5)
        plt.ylabel("Mean Score (1-5)")
        plt.title("Mean Alert Clarity & Alternative Quality by Line")
        plt.grid(axis="y", linestyle="--", alpha=0.5)
        plt.legend()
        plt.tight_layout()
        plt.savefig(os.path.join(charts_dir, "scores_by_line.png"), dpi=200)
        plt.close()

    print(f"\nCharts saved to ./{charts_dir}/")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--csv", default=CSV_PATH, help="Path to planner_eval.csv")
    parser.add_argument(
        "--start",
        default="2026-12-24T14:00:00+00:00",
        help="Official start date/time in UTC (ISO format, e.g. 2026-12-25 or 2026-12-24T14:00:00+00:00)",
    )
    parser.add_argument("--charts-dir", default=CHARTS_DIR, help="Output folder for charts")
    args = parser.parse_args()
    start_dt = parse_dt(args.start)

    events = defaultdict(list)
    with open(args.csv, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            if not row.get("probed_utc") or not row.get("disruption_key"):
                continue
            row["_dt"] = parse_dt(row["probed_utc"])
            row["_offset"] = to_int(row.get("offset_min"))
            row["_clarity"] = to_float(row.get("alert_clarity_score"))
            row["_alt_q"] = to_float(row.get("alternative_quality_score"))
            row["_avoids"] = to_int(row.get("avoids_target_line"))
            row["_reroute_ok"] = to_int(row.get("rerouting_effective"))
            row["_alert_match"] = to_int(row.get("alert_matches_official"))
            row["_impact"] = (row.get("segment_impact") or "unknown").strip().lower()
            events[row["disruption_key"]].append(row)

    filtered = {
        k: sorted(rows, key=lambda r: (r["_offset"] if r["_offset"] is not None else 999, r["_dt"]))
        for k, rows in events.items()
        if min(r["_dt"] for r in rows) >= start_dt
    }

    if not filtered:
        print(f"No events found starting on/after {start_dt.isoformat()}.")
        return

    all_rows = [r for rows in filtered.values() for r in rows]
    severe_rows = [r for r in all_rows if r["_impact"] == "severe"]

    clarity_scores = [r["_clarity"] for r in all_rows if r["_clarity"] is not None]
    alt_scores = [r["_alt_q"] for r in all_rows if r["_alt_q"] is not None]
    severe_alt_scores = [r["_alt_q"] for r in severe_rows if r["_alt_q"] is not None]

    avoids_all = [r["_avoids"] for r in all_rows if r["_avoids"] is not None]
    avoids_severe = [r["_avoids"] for r in severe_rows if r["_avoids"] is not None]
    reroute_eff_all = [r["_reroute_ok"] for r in all_rows if r["_reroute_ok"] is not None]

    alert_delays = []
    never_matched = 0
    event_rerouted_once = 0
    flip_flops = 0

    for dkey, rows in filtered.items():
        matched_offsets = [r["_offset"] for r in rows if r["_alert_match"] == 1 and r["_offset"] is not None]
        if matched_offsets:
            alert_delays.append(min(matched_offsets))
        else:
            never_matched += 1

        if any(r["_avoids"] == 1 for r in rows):
            event_rerouted_once += 1

        seq = [r["_avoids"] for r in rows if r["_avoids"] is not None]
        transitions = sum(1 for i in range(1, len(seq)) if seq[i] != seq[i - 1])
        if transitions >= 2:
            flip_flops += 1

    print("=" * 56)
    print(f"Official Window Start (UTC): {start_dt.isoformat()}")
    print(f"Events Analyzed:             {len(filtered)}")
    print(f"Total Probe Rows:            {len(all_rows)} (severe segment: {len(severe_rows)})")
    print("=" * 56)
    print(f"Avg Alert Clarity (1-5):     {fmt_mean(clarity_scores)}")
    print(f"Avg Alt Quality (1-5):       {fmt_mean(alt_scores)}")
    print(f"Avg Alt Quality (severe):    {fmt_mean(severe_alt_scores)}")
    print("-" * 56)
    if alert_delays:
        print(f"Alert Match Delay (min):     mean={mean(alert_delays):.2f}, median={median(alert_delays):.1f}, max={max(alert_delays)}")
    else:
        print("Alert Match Delay (min):     -")
    print(f"Events Matched Official:     {fmt_pct(len(alert_delays), len(filtered))} (never matched: {never_matched})")
    print("-" * 56)
    print(f"Avoids Target Line (probes): {fmt_pct(sum(avoids_all), len(avoids_all))}")
    print(f"Avoids Line (severe only):   {fmt_pct(sum(avoids_severe), len(avoids_severe))}")
    print(f"Rerouting Effective (probe): {fmt_pct(sum(reroute_eff_all), len(reroute_eff_all))}")
    print(f"Events Rerouted >= 1 stage:  {fmt_pct(event_rerouted_once, len(filtered))}")
    print(f"Events w/ Flip-Flopping:     {fmt_pct(flip_flops, len(filtered))}")
    print("=" * 56)

    # Export summary_metrics.csv
    summary_rows = [
        ("window_start_utc", start_dt.isoformat()),
        ("events_analyzed", len(filtered)),
        ("total_probe_rows", len(all_rows)),
        ("severe_segment_rows", len(severe_rows)),
        ("avg_alert_clarity_1_5", safe_mean(clarity_scores)),
        ("avg_alt_quality_1_5", safe_mean(alt_scores)),
        ("avg_alt_quality_severe_1_5", safe_mean(severe_alt_scores)),
        ("alert_delay_mean_min", round(mean(alert_delays), 2) if alert_delays else ""),
        ("alert_delay_median_min", round(median(alert_delays), 2) if alert_delays else ""),
        ("alert_delay_max_min", max(alert_delays) if alert_delays else ""),
        ("events_matched_official_pct", safe_pct_num(len(alert_delays), len(filtered))),
        ("events_never_matched", never_matched),
        ("avoids_target_line_probes_pct", safe_pct_num(sum(avoids_all), len(avoids_all))),
        ("avoids_target_line_severe_pct", safe_pct_num(sum(avoids_severe), len(avoids_severe))),
        ("rerouting_effective_probes_pct", safe_pct_num(sum(reroute_eff_all), len(reroute_eff_all))),
        ("events_rerouted_once_pct", safe_pct_num(event_rerouted_once, len(filtered))),
        ("events_flip_flop_pct", safe_pct_num(flip_flops, len(filtered))),
    ]
    with open(SUMMARY_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["metric", "value"])
        w.writerows(summary_rows)

    # Export line_breakdown.csv
    by_line = defaultdict(list)
    for r in all_rows:
        by_line[r["line"]].append(r)

    with open(LINE_CSV, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["line", "rows", "avg_clarity", "avg_alt_quality", "avoids_line_pct", "alert_match_pct"])
        for line, rows in sorted(by_line.items()):
            c = [r["_clarity"] for r in rows if r["_clarity"] is not None]
            a = [r["_alt_q"] for r in rows if r["_alt_q"] is not None]
            av = [r["_avoids"] for r in rows if r["_avoids"] is not None]
            am = [r["_alert_match"] for r in rows if r["_alert_match"] is not None]
            w.writerow([
                line,
                len(rows),
                safe_mean(c),
                safe_mean(a),
                safe_pct_num(sum(av), len(av)),
                safe_pct_num(sum(am), len(am)),
            ])

    print(f"\nExported: {SUMMARY_CSV}, {LINE_CSV}")
    generate_charts(all_rows, by_line, args.charts_dir)


if __name__ == "__main__":
    main()