#!/usr/bin/env python3
"""
Quick Route Analysis - Sampling approach for large datasets

Claude prompt: "Perform quick statistical analysis of trips, routes, and workplaces 
using sampling for large datasets to provide rapid insights."
"""

import pandas as pd
import numpy as np
import sqlite3
import json
import random
from pathlib import Path
from collections import defaultdict
from pipeline_utils import haversine_km, OUT_DIR as DEFAULT_DATA_DIR

DATA_DIR = Path(DEFAULT_DATA_DIR)
BUILDINGS_PATH = Path("data/sbg_buildings.geojson")


def analyze_trips_sample(trips_path: Path, sample_size: int = 100000):
    """Analyze trip statistics with sampling."""
    print(f"Sampling trips from {trips_path}...")
    
    # Count total rows
    with open(trips_path, 'r') as f:
        total_lines = sum(1 for _ in f) - 1
    
    print(f"Total trips: {total_lines:,}")
    
    skip_rate = max(1, total_lines // sample_size)
    df = pd.read_csv(trips_path, skiprows=lambda i: i > 0 and random.random() > (1/skip_rate),
                     nrows=sample_size)
    
    print(f"Sampled {len(df):,} trips")
    
    stats = {
        'total_trips': total_lines,
        'sampled': len(df),
        'by_activity_to': {},
        'by_activity_from': {},
        'duration_overall': []
    }
    
    # Analyze by activity
    for activity, group in df.groupby('activity_to'):
        durations = group['arrive_min'] - group['depart_min']
        durations = durations[durations > 0]
        stats['by_activity_to'][str(activity)] = {
            'count': len(group),
            'avg_duration_min': float(durations.mean()) if len(durations) > 0 else 0,
            'median_duration_min': float(durations.median()) if len(durations) > 0 else 0
        }
    
    for activity, group in df.groupby('activity_from'):
        durations = group['arrive_min'] - group['depart_min']
        durations = durations[durations > 0]
        stats['by_activity_from'][str(activity)] = {
            'count': len(group),
            'avg_duration_min': float(durations.mean()) if len(durations) > 0 else 0,
            'median_duration_min': float(durations.median()) if len(durations) > 0 else 0
        }
    
    # Overall duration
    durations = df['arrive_min'] - df['depart_min']
    durations = durations[durations > 0]
    if len(durations) > 0:
        stats['duration_overall'] = {
            'mean': float(durations.mean()),
            'median': float(durations.median()),
            'std': float(durations.std()),
            'p25': float(durations.quantile(0.25)),
            'p75': float(durations.quantile(0.75))
        }
    
    return stats


def analyze_routes_sample(db_path: Path, sample_size: int = 50000):
    """Analyze routes with sampling."""
    print(f"Sampling routes from {db_path}...")
    
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    
    # Count total
    cursor.execute("SELECT COUNT(*) FROM cache")
    total = cursor.fetchone()[0]
    print(f"Total routes in DB: {total:,}")
    
    # Calculate sample rate
    sample_rate = min(1.0, sample_size / total)
    
    stats = {
        'total_routes': total,
        'by_mode': defaultdict(lambda: {'distances_km': [], 'durations_min': [], 'count': 0})
    }
    
    # Stream through data with sampling
    cursor.execute("SELECT k, v FROM cache")
    sampled = 0
    
    while sampled < sample_size:
        rows = cursor.fetchmany(10000)
        if not rows:
            break
        
        for key, val_json in rows:
            if random.random() > sample_rate:
                continue
            
            try:
                parts = key.split('|')
                mode = parts[-1].strip() if len(parts) > 2 else 'unknown'
                
                if val_json:
                    val = json.loads(val_json)
                    mode_from_val = val.get('mode', mode)
                    if mode_from_val:
                        mode = mode_from_val
                    
                    distance_m = float(val.get('distance_m', 0) or 0)
                    duration_s = float(val.get('duration_s', 0) or 0)
                    
                    if distance_m > 0:
                        stats['by_mode'][mode]['distances_km'].append(distance_m / 1000)
                    if duration_s > 0:
                        stats['by_mode'][mode]['durations_min'].append(duration_s / 60)
                    stats['by_mode'][mode]['count'] += 1
                    sampled += 1
                    
            except (json.JSONDecodeError, TypeError, ValueError):
                pass
    
    conn.close()
    print(f"Sampled {sampled:,} routes")
    
    return stats


def analyze_workplaces(workplace_path: Path):
    """Analyze workplace assignments."""
    print(f"Analyzing workplaces from {workplace_path}...")
    
    df = pd.read_csv(workplace_path)
    
    stats = {
        'total': len(df),
        'assigned': df['workplace_building_id'].notna().sum(),
        'unassigned': df['workplace_building_id'].isna().sum(),
        'by_muni': df['workplace_muni'].value_counts().head(10).to_dict()
    }
    
    return stats


def analyze_episodes_sample(episodes_path: Path, sample_size: int = 100000):
    """Analyze episodes with sampling."""
    print(f"Sampling episodes from {episodes_path}...")
    
    # Count total
    with open(episodes_path, 'r') as f:
        total_lines = sum(1 for _ in f) - 1
    
    print(f"Total episodes: {total_lines:,}")
    
    skip_rate = max(1, total_lines // sample_size)
    df = pd.read_csv(episodes_path, skiprows=lambda i: i > 0 and random.random() > (1/skip_rate),
                     nrows=sample_size)
    
    stats = {
        'total_episodes': total_lines,
        'sampled': len(df),
        'unique_people': df['PID'].nunique() if 'PID' in df.columns else 0,
        'by_activity': df['MACT_GR'].value_counts().to_dict() if 'MACT_GR' in df.columns else {}
    }
    
    return stats


def print_report(trip_stats, route_stats, workplace_stats, episode_stats):
    """Print analysis report."""
    print("\n" + "="*60)
    print("ROUTE & TRIP ANALYSIS REPORT")
    print("="*60)
    
    print("\n## Trip Statistics")
    print(f"Total trips: {trip_stats.get('total_trips', 0):,}")
    print(f"Sampled: {trip_stats.get('sampled', 0):,}")
    
    if 'duration_overall' in trip_stats and trip_stats['duration_overall']:
        d = trip_stats['duration_overall']
        print(f"\nOverall Trip Duration (minutes):")
        print(f"  Mean: {d['mean']:.1f}")
        print(f"  Median: {d['median']:.1f}")
        print(f"  Std: {d['std']:.1f}")
        print(f"  P25-P75: {d['p25']:.1f} - {d['p75']:.1f}")
    
    print(f"\nBy Activity (trip destination):")
    print(f"{'Activity':<10} {'Count':>10} {'Avg Dur':>10} {'Med Dur':>10}")
    print("-"*45)
    for act, data in sorted(trip_stats.get('by_activity_to', {}).items()):
        print(f"{act:<10} {data['count']:>10,} {data['avg_duration_min']:>10.1f} {data['median_duration_min']:>10.1f}")
    
    print("\n## Route Statistics")
    print(f"Total routes: {route_stats.get('total_routes', 0):,}")
    
    print(f"\nBy Mode:")
    print(f"{'Mode':<10} {'Count':>10} {'Avg Dist':>12} {'Med Dist':>12} {'Avg Dur':>10} {'Med Dur':>10}")
    print("-"*70)
    
    for mode, data in sorted(route_stats.get('by_mode', {}).items()):
        distances = data.get('distances_km', [])
        durations = data.get('durations_min', [])
        
        avg_dist = np.mean(distances) if distances else 0
        med_dist = np.median(distances) if distances else 0
        avg_dur = np.mean(durations) if durations else 0
        med_dur = np.median(durations) if durations else 0
        
        print(f"{mode:<10} {data['count']:>10,} {avg_dist:>10.2f} km {med_dist:>10.2f} km {avg_dur:>8.1f} m {med_dur:>8.1f} m")
    
    # More detailed distance distribution
    print("\n### Distance Distribution by Mode (km)")
    print(f"{'Mode':<10} {'Min':>8} {'P25':>8} {'P50':>8} {'P75':>8} {'P95':>8} {'Max':>8}")
    print("-"*60)
    for mode, data in sorted(route_stats.get('by_mode', {}).items()):
        distances = data.get('distances_km', [])
        if distances:
            arr = np.array(distances)
            print(f"{mode:<10} {np.min(arr):>8.2f} {np.percentile(arr,25):>8.2f} {np.percentile(arr,50):>8.2f} {np.percentile(arr,75):>8.2f} {np.percentile(arr,95):>8.2f} {np.max(arr):>8.2f}")
    
    print("\n## Workplace Statistics")
    print(f"Total people: {workplace_stats.get('total', 0):,}")
    print(f"Assigned: {workplace_stats.get('assigned', 0):,}")
    print(f"Unassigned: {workplace_stats.get('unassigned', 0):,}")
    
    print("\nTop municipalities:")
    for muni, count in list(workplace_stats.get('by_muni', {}).items())[:5]:
        print(f"  {muni}: {count:,}")
    
    print("\n## Episode Statistics")
    print(f"Total episodes: {episode_stats.get('total_episodes', 0):,}")
    print(f"Unique people: {episode_stats.get('unique_people', 0):,}")
    
    print("\nBy Activity:")
    for act, count in sorted(episode_stats.get('by_activity', {}).items(), key=lambda x: -x[1])[:10]:
        print(f"  {act}: {count:,}")
    
    # Issues analysis
    print("\n" + "="*60)
    print("POTENTIAL ISSUES")
    print("="*60)
    
    issues = []
    
    # Check distances
    for mode, data in route_stats.get('by_mode', {}).items():
        distances = data.get('distances_km', [])
        if distances:
            median = np.median(distances)
            if mode.lower() == 'car' and median < 8:
                issues.append(f"CAR routes median={median:.2f} km - seems short (expected ~10-20 km)")
            elif mode.lower() == 'foot' and median < 1.5:
                issues.append(f"FOOT routes median={median:.2f} km - seems short (expected ~1.5-3 km)")
            elif mode.lower() == 'bicycle' and median < 3:
                issues.append(f"BICYCLE routes median={median:.2f} km - seems short (expected ~3-8 km)")
    
    # Check trip durations vs expected
    trip_dur = trip_stats.get('duration_overall', {})
    if trip_dur and trip_dur.get('median', 0) < 15:
        issues.append(f"Trip duration median={trip_dur['median']:.1f} min - may be too short")
    
    # Check workplace coverage
    wp = workplace_stats
    if wp.get('total', 0) > 0:
        assign_rate = wp.get('assigned', 0) / wp.get('total', 1)
        if assign_rate < 0.5:
            issues.append(f"Only {assign_rate*100:.1f}% workplaces assigned")
    
    if issues:
        for issue in issues:
            print(f"  - {issue}")
    else:
        print("  No obvious issues detected")
    
    print("\n" + "="*60)


def main():
    trip_stats = analyze_trips_sample(DATA_DIR / 'trips.csv')
    route_stats = analyze_routes_sample(DATA_DIR / 'routes_simplified.db')
    workplace_stats = analyze_workplaces(DATA_DIR / 'workplaces_assigned.csv')
    episode_stats = analyze_episodes_sample(DATA_DIR / 'persons_with_episodes.csv')
    
    print_report(trip_stats, route_stats, workplace_stats, episode_stats)


if __name__ == '__main__':
    main()
