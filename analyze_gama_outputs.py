"""
Analyze GAMA model outputs for manuscript:
  1. Mode activity timeseries plots (smoothed + stacked, N-day average)
  2. Day 1 vs last full day convergence comparison
  3. Mode statistics table (original + corrected, per-day + convergence)
  4. Night (0-4 AM) and day (6-20) population density heatmaps
  5. Mode share convergence across days

Supports arbitrary number of simulation days. Incomplete final days
(< 250 timesteps) are automatically excluded from analysis.

Usage:
    python analyze_gama_outputs.py [--results-dir master_thesis/results]
"""
import argparse
import os, sys, re, ast
import numpy as np
import pandas as pd
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import matplotlib.colors as mcolors
from matplotlib.ticker import FuncFormatter, MultipleLocator


ROLLING_WINDOW = 5  # 5 × 5-min intervals = 25-minute smoothing window


def savefig(fig, out_dir, name):
    """Save figure as PNG and PDF."""
    fig.savefig(os.path.join(out_dir, name + '.png'))
    fig.savefig(os.path.join(out_dir, name + '.pdf'))
    plt.close(fig)
    print(f'  -> {name} saved')





def hour_formatter(x, _):
    return f'{int(x):02d}:00'


def style_timeseries_ax(ax, ylabel='Number of travelers'):
    """Apply consistent styling to a timeseries axis."""
    ax.set_xlabel('Hour of day')
    ax.set_ylabel(ylabel)
    ax.set_xlim(0, 24)
    ax.xaxis.set_major_locator(MultipleLocator(3))
    ax.xaxis.set_minor_locator(MultipleLocator(1))
    ax.xaxis.set_major_formatter(FuncFormatter(hour_formatter))
    ax.grid(True, alpha=0.15, which='major')
    ax.grid(True, alpha=0.06, which='minor')


def main():
    parser = argparse.ArgumentParser(description="Analyze GAMA simulation outputs")
    parser.add_argument("--results-dir", default=os.path.join("master_thesis", "results"),
                        help="Directory containing GAMA result CSVs")
    args = parser.parse_args()

    RESULTS_DIR = args.results_dir
    OUT_DIR = os.path.join(RESULTS_DIR, "figures")
    os.makedirs(OUT_DIR, exist_ok=True)

    # ── Global styling (thesis-appropriate) ──────────────────────────────────
    plt.rcParams.update({
        'font.family': 'serif',
        'font.size': 8,
        'axes.titlesize': 9,
        'axes.labelsize': 8,
        'legend.fontsize': 7,
        'xtick.labelsize': 7,
        'ytick.labelsize': 7,
        'figure.dpi': 300,
        'savefig.dpi': 300,
        'savefig.bbox': 'tight',
        'axes.spines.top': False,
        'axes.spines.right': False,
        'legend.framealpha': 0.9,
        'legend.edgecolor': '0.8',
    })
    MODE_COLORS = {'car': '#e41a1c', 'pt': '#377eb8', 'bike': '#4daf4a', 'walk': '#ff7f00'}
    MODE_LABELS = {'car': 'Car', 'pt': 'Public transport', 'bike': 'Bicycle', 'walk': 'Walking'}
    MODES = ['car', 'pt', 'bike', 'walk']

    # ═══════════════════════════════════════════════════════════════════════════
    # 1. LOAD TIMESERIES & SPLIT BY DAY
    # ═══════════════════════════════════════════════════════════════════════════
    print('── 1. Loading mode_activity_timeseries.csv')
    ts_path = os.path.join(RESULTS_DIR, 'mode_activity_timeseries.csv')
    with open(ts_path, 'r') as f:
        lines = f.readlines()
    header_idx = next(i for i, l in enumerate(lines) if l.startswith('timestamp,'))
    ts = pd.read_csv(ts_path, skiprows=header_idx)
    ts['timestamp'] = pd.to_datetime(ts['timestamp'])
    ts['fractional_hour'] = ts['hour'] + ts['minute'] / 60.0

    dates = sorted(ts['timestamp'].dt.date.unique())

    # Build per-day DataFrames, skip incomplete final day (< 250 rows = not a full day)
    day_dfs = {}
    for i, d in enumerate(dates):
        df = ts[ts['timestamp'].dt.date == d].copy()
        if len(df) < 250:
            print(f'  Day {i+1}: {d}  ({len(df)} rows) — INCOMPLETE, skipping')
            continue
        day_dfs[i + 1] = df
        print(f'  Day {i+1}: {d}  ({len(df)} rows)')

    n_days = len(day_dfs)
    day_numbers = sorted(day_dfs.keys())
    first_day = day_numbers[0]
    last_day = day_numbers[-1]
    print(f'  Using {n_days} complete days (Day {first_day} – Day {last_day})')
    print(f'  Rolling window: {ROLLING_WINDOW} steps = {ROLLING_WINDOW * 5} min')

    # ── 1a. Day 1 vs Last Day — smoothed line comparison (convergence) ───────
    d_first = day_dfs[first_day]
    d_last = day_dfs[last_day]
    fig, axes = plt.subplots(2, 2, figsize=(7.5, 5), sharex=True)
    for idx, mode in enumerate(MODES):
        ax = axes.flat[idx]
        for day_df, day_num, ls in [(d_first, first_day, '-'), (d_last, last_day, '--')]:
            smoothed = day_df[mode].rolling(ROLLING_WINDOW, center=True, min_periods=1).mean()
            ax.plot(day_df['fractional_hour'], smoothed, label=f'Day {day_num}',
                    color=MODE_COLORS[mode], linestyle=ls, linewidth=1.0)
        ax.set_title(MODE_LABELS[mode])
        style_timeseries_ax(ax, ylabel='Travelers')
        if idx == 0:
            ax.legend(loc='upper right')
    fig.suptitle(f'Travelers by mode — Day {first_day} vs Day {last_day} ({ROLLING_WINDOW*5}-min rolling avg)',
                 fontsize=9, y=1.01)
    fig.tight_layout()
    savefig(fig, OUT_DIR, 'timeseries_day_comparison')

    # ── 1b. Smoothed corrected timeseries — all modes, for selected days ─────
    # Plot first day and last day individually
    for day_num in [first_day, last_day]:
        day_df = day_dfs[day_num]
        day_date = dates[day_num - 1]
        fig, ax = plt.subplots(figsize=(7, 3.5))
        for mode in MODES:
            smoothed = day_df[mode].rolling(ROLLING_WINDOW, center=True, min_periods=1).mean()
            ax.plot(day_df['fractional_hour'], smoothed, label=MODE_LABELS[mode],
                    color=MODE_COLORS[mode], linewidth=1.1)
        ax.set_title(f'Travelers by mode — Day {day_num} ({day_date}) ({ROLLING_WINDOW*5}-min rolling avg)')
        style_timeseries_ax(ax)
        ax.legend(loc='upper right')
        fig.tight_layout()
        savefig(fig, OUT_DIR, f'timeseries_corrected_day{day_num}')

    # ── 1c. Stacked area — for first & last day ─────────────────────────────
    for day_num in [first_day, last_day]:
        day_df = day_dfs[day_num]
        day_date = dates[day_num - 1]
        fig, ax = plt.subplots(figsize=(7, 3.5))
        hours = day_df['fractional_hour'].values
        cols_data = {}
        for mode in MODES:
            cols_data[mode] = day_df[mode].rolling(ROLLING_WINDOW, center=True, min_periods=1).mean().values
        bottom = np.zeros(len(hours))
        for mode in MODES:
            ax.fill_between(hours, bottom, bottom + cols_data[mode],
                            label=MODE_LABELS[mode], color=MODE_COLORS[mode], alpha=0.7)
            bottom = bottom + cols_data[mode]
        ax.set_title(f'Travelers by mode — stacked area, Day {day_num} ({day_date})')
        style_timeseries_ax(ax)
        ax.legend(loc='upper right')
        fig.tight_layout()
        savefig(fig, OUT_DIR, f'timeseries_stacked_day{day_num}')

    # ── 1d. Stacked area — N-day average ────────────────────────────────────
    # Align all full days by fractional_hour, take mean, then stack
    all_indexed = {d: day_dfs[d].set_index('fractional_hour') for d in day_numbers}
    shared_hours = sorted(set.intersection(*[set(df.index) for df in all_indexed.values()]))
    hours_arr = np.array(shared_hours)

    fig, ax = plt.subplots(figsize=(7, 3.5))
    cols_avg = {}
    for mode in MODES:
        stacked = np.array([all_indexed[d].loc[shared_hours, mode].values for d in day_numbers])
        avg = stacked.mean(axis=0)
        cols_avg[mode] = pd.Series(avg).rolling(ROLLING_WINDOW, center=True, min_periods=1).mean().values
    bottom = np.zeros(len(hours_arr))
    for mode in MODES:
        ax.fill_between(hours_arr, bottom, bottom + cols_avg[mode],
                        label=MODE_LABELS[mode], color=MODE_COLORS[mode], alpha=0.7)
        bottom = bottom + cols_avg[mode]
    ax.set_title(f'Travelers by mode — stacked area, {n_days}-day average')
    style_timeseries_ax(ax)
    ax.legend(loc='upper right')
    fig.tight_layout()
    savefig(fig, OUT_DIR, 'timeseries_stacked_avg')

    # ── 1e. Traveling vs stationary (N-day average, smoothed) ────────────────
    trav_stacked = np.array([all_indexed[d].loc[shared_hours, 'traveling_total'].values for d in day_numbers])
    stat_stacked = np.array([all_indexed[d].loc[shared_hours, 'stationary'].values for d in day_numbers])
    trav_sm = pd.Series(trav_stacked.mean(axis=0)).rolling(ROLLING_WINDOW, center=True, min_periods=1).mean().values
    stat_sm = pd.Series(stat_stacked.mean(axis=0)).rolling(ROLLING_WINDOW, center=True, min_periods=1).mean().values
    fig, ax = plt.subplots(figsize=(7, 3))
    ax.fill_between(hours_arr, 0, trav_sm, label='Traveling', color='#984ea3', alpha=0.6)
    ax.fill_between(hours_arr, trav_sm, trav_sm + stat_sm,
                    label='Stationary', color='#a6cee3', alpha=0.5)
    ax.set_title(f'Traveling vs. stationary population ({n_days}-day average)')
    style_timeseries_ax(ax, ylabel='Population')
    ax.legend(loc='upper right')
    fig.tight_layout()
    savefig(fig, OUT_DIR, 'traveling_vs_stationary')

    # ═══════════════════════════════════════════════════════════════════════════
    # 2. MODE STATISTICS — PER-DAY + CONVERGENCE
    # ═══════════════════════════════════════════════════════════════════════════
    print(f'\n── 2. Mode statistics table ({n_days} days)')
    stat_path = os.path.join(RESULTS_DIR, 'mode_statistics.csv')
    with open(stat_path, 'r') as f:
        stat_lines = f.readlines()
    # Find the real header (unquoted line starting with 'day,')
    hdr_idx = 0
    for i, l in enumerate(stat_lines):
        stripped = l.strip().strip("'")
        if stripped.startswith('day,'):
            hdr_idx = i
            if not l.strip().startswith("'"):
                break  # prefer unquoted header
    stat = pd.read_csv(stat_path, skiprows=hdr_idx)
    # Clean column names (GAMA sometimes wraps in quotes)
    stat.columns = [c.strip().strip("'") for c in stat.columns]

    # Mode stats use day=1..N for simulation days; keep only first n_days
    stat['day'] = pd.to_numeric(stat['day'], errors='coerce')
    stat = stat[stat['day'].between(1, n_days)].copy()

    # Ensure numeric columns
    for col in ['total_trips', 'total_distance_km', 'total_time_min', 'avg_distance_km', 'avg_time_min']:
        if col in stat.columns:
            stat[col] = pd.to_numeric(stat[col], errors='coerce')

    stat_corr = stat.copy()

    # Per-day trip shares
    for d in stat_corr['day'].unique():
        mask = stat_corr['day'] == d
        day_total = stat_corr.loc[mask, 'total_trips'].sum()
        stat_corr.loc[mask, 'trip_share_pct'] = (stat_corr.loc[mask, 'total_trips'] / day_total * 100).round(2)
    stat_corr['avg_speed_kmh'] = (stat_corr['avg_distance_km'] / (stat_corr['avg_time_min'] / 60)).round(1)

    print(stat_corr[['day','mode','total_trips','trip_share_pct','avg_distance_km','avg_time_min','avg_speed_kmh']].to_string(index=False))

    stat_corr.to_csv(os.path.join(RESULTS_DIR, 'mode_statistics_corrected.csv'), index=False)
    print('  -> mode_statistics_corrected.csv saved')

    # ── Day 1 vs Last Day comparison ─────────────────────────────────────────
    stat_first = 1
    stat_last = n_days
    print(f'\n── Day {stat_first} vs Day {stat_last} comparison:')
    d1_stat = stat_corr[stat_corr['day'] == stat_first].set_index('mode')
    dl_stat = stat_corr[stat_corr['day'] == stat_last].set_index('mode')
    comparison = pd.DataFrame({
        f'D{stat_first} trips': d1_stat['total_trips'],
        f'D{stat_last} trips': dl_stat['total_trips'],
        'diff': dl_stat['total_trips'] - d1_stat['total_trips'],
        'diff_%': ((dl_stat['total_trips'] - d1_stat['total_trips']) / d1_stat['total_trips'] * 100).round(2),
        f'D{stat_first} share%': d1_stat['trip_share_pct'],
        f'D{stat_last} share%': dl_stat['trip_share_pct'],
        'share_diff_pp': (dl_stat['trip_share_pct'] - d1_stat['trip_share_pct']).round(2),
    })
    print(comparison.to_string())

    # ── 2b. Mode share convergence line plot ─────────────────────────────────
    fig, ax = plt.subplots(figsize=(6, 3.5))
    for mode in MODES:
        mode_data = stat_corr[stat_corr['mode'] == mode].sort_values('day')
        ax.plot(mode_data['day'], mode_data['trip_share_pct'], marker='o', markersize=4,
                label=MODE_LABELS[mode], color=MODE_COLORS[mode], linewidth=1.2)
    ax.set_xlabel('Simulation day')
    ax.set_ylabel('Trip share (%)')
    ax.set_title('Modal split convergence across simulation days')
    ax.set_xticks(range(1, n_days + 1))
    ax.legend(loc='center right')
    ax.grid(True, alpha=0.15)
    fig.tight_layout()
    savefig(fig, OUT_DIR, 'modal_split_convergence')

    # ── 2c. Mode share pie — Day 1 vs Last Day ──────────────────────────────
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(7, 3.5))
    for ax, d_num, title in [(ax1, stat_first, f'Day {stat_first}'),
                              (ax2, stat_last, f'Day {stat_last}')]:
        day_stat = stat_corr[stat_corr['day'] == d_num]
        labels = [MODE_LABELS.get(m, m) for m in day_stat['mode']]
        colors = [MODE_COLORS.get(m, '#999') for m in day_stat['mode']]
        ax.pie(day_stat['total_trips'], labels=labels, colors=colors,
               autopct='%1.1f%%', startangle=90, textprops={'fontsize': 7})
        ax.set_title(title)
    fig.suptitle('Modal split comparison', fontsize=9, y=1.02)
    fig.tight_layout()
    savefig(fig, OUT_DIR, 'modal_split_pie')

    # ── 2d. Grouped bar — Day 1 vs Last Day trip share ───────────────────────
    fig, ax = plt.subplots(figsize=(5.5, 3.2))
    x = np.arange(len(MODES))
    w = 0.35
    d1_shares = [d1_stat.loc[m, 'trip_share_pct'] for m in MODES]
    dl_shares = [dl_stat.loc[m, 'trip_share_pct'] for m in MODES]
    bars1 = ax.bar(x - w/2, d1_shares, w, label=f'Day {stat_first}',
                   color=[MODE_COLORS[m] for m in MODES], alpha=0.8)
    bars2 = ax.bar(x + w/2, dl_shares, w, label=f'Day {stat_last}',
                   color=[MODE_COLORS[m] for m in MODES], alpha=0.5,
                   edgecolor=[MODE_COLORS[m] for m in MODES], linewidth=1.0)
    ax.set_xticks(x)
    ax.set_xticklabels([MODE_LABELS[m] for m in MODES])
    ax.set_ylabel('Trip share (%)')
    ax.set_title(f'Modal split — Day {stat_first} vs Day {stat_last}')
    ax.bar_label(bars1, fmt='%.1f', fontsize=6, padding=1)
    ax.bar_label(bars2, fmt='%.1f', fontsize=6, padding=1)
    ax.legend()
    ax.grid(axis='y', alpha=0.15)
    fig.tight_layout()
    savefig(fig, OUT_DIR, 'modal_split_day1_vs_last')

    # ── 2e. Bar chart — avg distance and time (N-day average) ────────────────
    both_avg = stat_corr.groupby('mode').agg(
        avg_distance_km=('avg_distance_km', 'mean'),
        avg_time_min=('avg_time_min', 'mean'),
    ).reindex(MODES)
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(7, 3.2))
    x = np.arange(len(MODES))
    w = 0.5
    bars1 = ax1.bar(x, both_avg['avg_distance_km'], width=w,
                    color=[MODE_COLORS[m] for m in MODES])
    ax1.set_xticks(x)
    ax1.set_xticklabels([MODE_LABELS[m] for m in MODES])
    ax1.set_ylabel('Average distance (km)')
    ax1.set_title(f'Mean trip distance by mode ({n_days}-day avg)')
    ax1.bar_label(bars1, fmt='%.1f', fontsize=6)
    ax1.grid(axis='y', alpha=0.15)

    bars2 = ax2.bar(x, both_avg['avg_time_min'], width=w,
                    color=[MODE_COLORS[m] for m in MODES])
    ax2.set_xticks(x)
    ax2.set_xticklabels([MODE_LABELS[m] for m in MODES])
    ax2.set_ylabel('Average travel time (min)')
    ax2.set_title(f'Mean trip duration by mode ({n_days}-day avg)')
    ax2.bar_label(bars2, fmt='%.1f', fontsize=6)
    ax2.grid(axis='y', alpha=0.15)

    fig.tight_layout()
    savefig(fig, OUT_DIR, 'avg_distance_time_bar')

    # ═══════════════════════════════════════════════════════════════════════════
    # 3. POPULATION DENSITY HEATMAPS
    # ═══════════════════════════════════════════════════════════════════════════
    print('\n── 3. Parsing density_hourly.csv')
    density_path = os.path.join(RESULTS_DIR, 'density_hourly.csv')

    with open(density_path, 'r', encoding='utf-8') as f:
        raw = f.read()

    rows = []
    for line in raw.splitlines():
        line = line.strip().strip("'").strip('[').strip(']').strip("'").strip(',').strip("'")
        if not line:
            continue
        if line.startswith('timestamp') or line.startswith("'timestamp"):
            continue
        parts = re.split(r"','", line)
        for p in parts:
            p = p.strip().strip("'")
            if not p:
                continue
            fields = p.split(',')
            if len(fields) >= 7:
                try:
                    rows.append({
                        'timestamp': fields[0],
                        'hour': int(fields[1]),
                        'grid_x': int(fields[2]),
                        'grid_y': int(fields[3]),
                        'count': int(fields[4]),
                        'lon_center': float(fields[5]),
                        'lat_center': float(fields[6]),
                    })
                except (ValueError, IndexError):
                    continue

    density = pd.DataFrame(rows)
    print(f'  Parsed {len(density)} density records, hours {density["hour"].min()}-{density["hour"].max()}')
    print(f'  Unique hours: {sorted(density["hour"].unique())}')

    night = density[density['hour'].isin([0, 1, 2, 3])].copy()
    night_agg = night.groupby(['grid_x', 'grid_y', 'lon_center', 'lat_center'])['count'].mean().reset_index()
    night_agg.rename(columns={'count': 'mean_count'}, inplace=True)

    day = density[density['hour'].isin(range(6, 20))].copy()
    day_agg = day.groupby(['grid_x', 'grid_y', 'lon_center', 'lat_center'])['count'].mean().reset_index()
    day_agg.rename(columns={'count': 'mean_count'}, inplace=True)

    print(f'  Night cells: {len(night_agg)}, Day cells: {len(day_agg)}')

    def plot_density(agg_df, title, outname, vmax_percentile=99):
        fig, ax = plt.subplots(figsize=(6.5, 5.5))
        vmax = np.percentile(agg_df['mean_count'], vmax_percentile)
        vmin = 1
        sc = ax.scatter(
            agg_df['lon_center'], agg_df['lat_center'],
            c=agg_df['mean_count'].clip(lower=vmin),
            cmap='YlOrRd',
            norm=mcolors.LogNorm(vmin=vmin, vmax=max(vmax, 2)),
            s=10, marker='s', edgecolors='none', alpha=0.85
        )
        cbar = fig.colorbar(sc, ax=ax, shrink=0.7, label='Mean population per cell')
        cbar.ax.tick_params(labelsize=6)
        ax.set_xlabel('Longitude')
        ax.set_ylabel('Latitude')
        ax.set_title(title)
        ax.set_aspect('equal')
        ax.grid(True, alpha=0.1)
        fig.tight_layout()
        savefig(fig, OUT_DIR, outname)

    plot_density(night_agg, 'Population density — Night (00:00–04:00)', 'density_night_0_4')
    plot_density(day_agg,   'Population density — Day (06:00–20:00)',   'density_day_6_20')

    # ── 3c. Difference map ───────────────────────────────────────────────────
    merged = night_agg.merge(day_agg, on=['grid_x','grid_y','lon_center','lat_center'],
                             suffixes=('_night','_day'), how='outer').fillna(0)
    merged['diff'] = merged['mean_count_day'] - merged['mean_count_night']

    fig, ax = plt.subplots(figsize=(6.5, 5.5))
    vabs = np.percentile(np.abs(merged['diff']), 99)
    sc = ax.scatter(
        merged['lon_center'], merged['lat_center'],
        c=merged['diff'],
        cmap='RdBu_r',
        norm=mcolors.TwoSlopeNorm(vcenter=0, vmin=-vabs, vmax=vabs),
        s=10, marker='s', edgecolors='none', alpha=0.85
    )
    cbar = fig.colorbar(sc, ax=ax, shrink=0.7, label='Day − Night (mean pop.)')
    cbar.ax.tick_params(labelsize=6)
    ax.set_xlabel('Longitude')
    ax.set_ylabel('Latitude')
    ax.set_title('Population redistribution: Day (06–20) minus Night (00–04)')
    ax.set_aspect('equal')
    ax.grid(True, alpha=0.1)
    fig.tight_layout()
    savefig(fig, OUT_DIR, 'density_day_minus_night')

    # ═══════════════════════════════════════════════════════════════════════════
    # 4. Summary CSV exports
    # ═══════════════════════════════════════════════════════════════════════════
    # Export last full day's corrected timeseries as representative
    day_dfs[last_day].to_csv(os.path.join(RESULTS_DIR, 'timeseries_corrected.csv'), index=False)
    night_agg.to_csv(os.path.join(RESULTS_DIR, 'density_night_0_4.csv'), index=False)
    day_agg.to_csv(os.path.join(RESULTS_DIR, 'density_day_6_20.csv'), index=False)
    merged.to_csv(os.path.join(RESULTS_DIR, 'density_day_minus_night.csv'), index=False)

    print(f'\n== ALL DONE ({n_days} days analyzed) ==')
    print(f'Figures saved to: {OUT_DIR}')


if __name__ == '__main__':
    main()
