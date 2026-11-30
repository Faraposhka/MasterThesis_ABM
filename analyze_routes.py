#!/usr/bin/env python3
"""
Route and Trip Analysis Script

Analyzes routes, trips, and workplace assignments to identify issues
with route distances being shorter than expected.

Usage:
    python analyze_routes.py [--output analysis_report.md]
"""

import pandas as pd
import numpy as np
import sqlite3
import json
import os
import logging
from pathlib import Path
from collections import defaultdict
from pipeline_utils import haversine_km, OUT_DIR as DEFAULT_DATA_DIR

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

# Configuration
DATA_DIR = Path(DEFAULT_DATA_DIR)
BUILDINGS_PATH = Path("data/sbg_buildings.geojson")


def load_buildings_centroids():
    """Load building centroids from GeoJSON."""
    try:
        import geopandas as gpd
        gdf = gpd.read_file(BUILDINGS_PATH)
        gdf['centroid'] = gdf.geometry.centroid
        centroids = {}
        for _, row in gdf.iterrows():
            bid = str(row.get('id', row.name))
            if hasattr(row.centroid, 'x'):
                centroids[bid] = (row.centroid.x, row.centroid.y)
        print(f"Loaded {len(centroids)} building centroids")
        return centroids
    except Exception as e:
        print(f"WARNING: Could not load buildings: {e}")
        return {}


def analyze_trips(trips_path: Path, centroids: dict) -> dict:
    """Analyze trip statistics by activity type."""
    print(f"Analyzing trips from {trips_path}...")
    
    stats = {
        'total_trips': 0,
        'by_activity': defaultdict(lambda: {
            'count': 0, 
            'durations': [], 
            'crow_fly_km': []
        }),
        'trips_with_same_od': 0,
        'missing_buildings': 0
    }
    
    # Read in chunks due to large file
    chunk_iter = pd.read_csv(trips_path, chunksize=50000)
    
    for chunk in chunk_iter:
        stats['total_trips'] += len(chunk)
        
        for _, row in chunk.iterrows():
            origin = str(row.get('origin_building', ''))
            dest = str(row.get('dest_building', ''))
            activity_to = str(row.get('activity_to', 'unknown'))
            depart_min = row.get('depart_min', 0)
            arrive_min = row.get('arrive_min', 0)
            
            if origin == dest:
                stats['trips_with_same_od'] += 1
                continue
            
            duration = arrive_min - depart_min if pd.notna(arrive_min) and pd.notna(depart_min) else 0
            
            # Calculate crow-fly distance if we have centroids
            crow_fly = None
            if origin in centroids and dest in centroids:
                o_coords = centroids[origin]
                d_coords = centroids[dest]
                crow_fly = haversine_km(o_coords[0], o_coords[1], d_coords[0], d_coords[1])
            else:
                stats['missing_buildings'] += 1
            
            stats['by_activity'][activity_to]['count'] += 1
            if duration > 0:
                stats['by_activity'][activity_to]['durations'].append(duration)
            if crow_fly is not None:
                stats['by_activity'][activity_to]['crow_fly_km'].append(crow_fly)
    
    return stats


def analyze_routes_db(db_path: Path) -> dict:
    """Analyze routes from SQLite cache (routes_simplified.db format)."""
    print(f"Analyzing routes from {db_path}...")
    
    stats = {
        'total_routes': 0,
        'by_mode': defaultdict(lambda: {
            'count': 0,
            'distances_km': [],
            'durations_min': [],
            'invalid': 0
        })
    }
    
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    
    cursor.execute("SELECT k, v FROM cache")
    
    batch_size = 10000
    while True:
        rows = cursor.fetchmany(batch_size)
        if not rows:
            break
        
        for key, val_json in rows:
            stats['total_routes'] += 1
            
            # Key format: "lon1,lat1|lon2,lat2|mode"
            parts = key.split('|')
            mode = parts[-1].strip() if len(parts) > 2 else 'unknown'
            
            try:
                if val_json:
                    val = json.loads(val_json)
                else:
                    continue
                    
                # Mode is also in the value
                mode_from_val = val.get('mode', mode)
                if mode_from_val:
                    mode = mode_from_val
                    
                distance_m = val.get('distance_m', 0) or 0
                duration_s = val.get('duration_s', 0) or 0
                
                distance_km = float(distance_m) / 1000
                duration_min = float(duration_s) / 60
                
                if distance_km > 0:
                    stats['by_mode'][mode]['distances_km'].append(distance_km)
                if duration_min > 0:
                    stats['by_mode'][mode]['durations_min'].append(duration_min)
                
                stats['by_mode'][mode]['count'] += 1
                
                if distance_km <= 0 and duration_min <= 0:
                    stats['by_mode'][mode]['invalid'] += 1
                    
            except (json.JSONDecodeError, TypeError, ValueError) as e:
                stats['by_mode'][mode]['invalid'] += 1
    
    conn.close()
    return stats


def analyze_routes_csv(csv_path: Path) -> dict:
    """Analyze routes from CSV file."""
    print(f"Analyzing routes from {csv_path}...")
    
    stats = {
        'total_routes': 0,
        'by_mode': defaultdict(lambda: {
            'count': 0,
            'distances_km': [],
            'durations_min': [],
            'invalid': 0
        })
    }
    
    # Read in chunks
    try:
        chunk_iter = pd.read_csv(csv_path, chunksize=50000)
    except Exception as e:
        print(f"ERROR: Could not read routes CSV: {e}")
        return stats
    
    for chunk in chunk_iter:
        stats['total_routes'] += len(chunk)
        
        for _, row in chunk.iterrows():
            mode = str(row.get('mode', 'unknown'))
            distance_m = row.get('distance_m', 0)
            duration_s = row.get('duration_s', 0)
            
            if pd.isna(distance_m):
                distance_m = 0
            if pd.isna(duration_s):
                duration_s = 0
            
            distance_km = float(distance_m) / 1000
            duration_min = float(duration_s) / 60
            
            if distance_km > 0:
                stats['by_mode'][mode]['distances_km'].append(distance_km)
            if duration_min > 0:
                stats['by_mode'][mode]['durations_min'].append(duration_min)
            
            stats['by_mode'][mode]['count'] += 1
            
            if distance_km <= 0 and duration_min <= 0:
                stats['by_mode'][mode]['invalid'] += 1
    
    return stats


def analyze_workplaces(workplace_path: Path, buildings_centroids: dict = None) -> dict:
    """Analyze workplace assignments."""
    print(f"Analyzing workplaces from {workplace_path}...")
    
    stats = {
        'total': 0,
        'assigned': 0,
        'unassigned': 0,
        'by_muni': defaultdict(int),
        'distances_from_muni': []  # For checking if workplaces are in correct muni
    }
    
    df = pd.read_csv(workplace_path)
    stats['total'] = len(df)
    
    for _, row in df.iterrows():
        pid = str(row.get('PID', ''))
        muni = row.get('workplace_muni', '')
        bid = row.get('workplace_building_id', '')
        
        if pd.isna(bid) or str(bid).strip() == '':
            stats['unassigned'] += 1
        else:
            stats['assigned'] += 1
            if pd.notna(muni):
                stats['by_muni'][str(int(muni)) if pd.notna(muni) else 'unknown'] += 1
    
    return stats


def analyze_persons_with_episodes(episodes_path: Path) -> dict:
    """Analyze person episode data."""
    print(f"Analyzing person episodes from {episodes_path}...")
    
    stats = {
        'total_people': 0,
        'total_episodes': 0,
        'by_activity': defaultdict(int),
        'home_changes': 0,  # People who visit home multiple times (should be consistent)
        'avg_episodes_per_person': 0
    }
    
    chunk_iter = pd.read_csv(episodes_path, chunksize=50000)
    person_episodes = defaultdict(list)
    
    for chunk in chunk_iter:
        stats['total_episodes'] += len(chunk)
        
        for _, row in chunk.iterrows():
            pid = str(row.get('PID', row.get('person_id', '')))
            mact = str(row.get('MACT_GR', 'unknown'))
            building = str(row.get('building_id', ''))
            
            person_episodes[pid].append({'mact': mact, 'building': building})
            stats['by_activity'][mact] += 1
    
    stats['total_people'] = len(person_episodes)
    if stats['total_people'] > 0:
        stats['avg_episodes_per_person'] = stats['total_episodes'] / stats['total_people']
    
    # Check for home consistency
    for pid, episodes in person_episodes.items():
        home_buildings = set(ep['building'] for ep in episodes if ep['mact'] in ('1', '5'))
        if len(home_buildings) > 1:
            stats['home_changes'] += 1
    
    return stats


def calculate_statistics(values: list) -> dict:
    """Calculate descriptive statistics for a list of values."""
    if not values:
        return {'count': 0, 'mean': 0, 'median': 0, 'std': 0, 'min': 0, 'max': 0, 'p25': 0, 'p75': 0}
    
    arr = np.array(values)
    return {
        'count': len(arr),
        'mean': float(np.mean(arr)),
        'median': float(np.median(arr)),
        'std': float(np.std(arr)),
        'min': float(np.min(arr)),
        'max': float(np.max(arr)),
        'p25': float(np.percentile(arr, 25)),
        'p75': float(np.percentile(arr, 75))
    }


def generate_report(trip_stats: dict, route_stats: dict, workplace_stats: dict, episode_stats: dict) -> str:
    """Generate a markdown report with analysis results."""
    report = []
    report.append("# Route and Trip Analysis Report\n")
    report.append(f"Generated: {pd.Timestamp.now()}\n")
    
    # Trip Statistics
    report.append("\n## Trip Statistics\n")
    report.append(f"- **Total trips**: {trip_stats.get('total_trips', 0):,}")
    report.append(f"- **Trips with same O/D**: {trip_stats.get('trips_with_same_od', 0):,}")
    report.append(f"- **Missing building references**: {trip_stats.get('missing_buildings', 0):,}\n")
    
    report.append("\n### By Activity Type (trip destination)\n")
    report.append("| Activity | Count | Avg Duration (min) | Avg Crow-fly (km) | Median Crow-fly (km) |")
    report.append("|----------|-------|-------------------|-------------------|---------------------|")
    
    for activity, data in sorted(trip_stats.get('by_activity', {}).items()):
        dur_stats = calculate_statistics(data['durations'])
        cf_stats = calculate_statistics(data['crow_fly_km'])
        report.append(f"| {activity} | {data['count']:,} | {dur_stats['mean']:.1f} | {cf_stats['mean']:.2f} | {cf_stats['median']:.2f} |")
    
    # Route Statistics
    report.append("\n\n## Route Statistics\n")
    report.append(f"- **Total routes**: {route_stats.get('total_routes', 0):,}\n")
    
    report.append("\n### By Mode\n")
    report.append("| Mode | Count | Avg Distance (km) | Median (km) | Avg Duration (min) | Median (min) | Invalid |")
    report.append("|------|-------|-------------------|-------------|--------------------|--------------| --------|")
    
    for mode, data in sorted(route_stats.get('by_mode', {}).items()):
        dist_stats = calculate_statistics(data['distances_km'])
        dur_stats = calculate_statistics(data['durations_min'])
        report.append(f"| {mode} | {data['count']:,} | {dist_stats['mean']:.2f} | {dist_stats['median']:.2f} | {dur_stats['mean']:.1f} | {dur_stats['median']:.1f} | {data['invalid']:,} |")
    
    # Distance distribution analysis
    report.append("\n\n### Distance Distribution by Mode\n")
    report.append("| Mode | Min (km) | P25 (km) | P50 (km) | P75 (km) | Max (km) | Std (km) |")
    report.append("|------|----------|----------|----------|----------|----------|----------|")
    
    for mode, data in sorted(route_stats.get('by_mode', {}).items()):
        stats = calculate_statistics(data['distances_km'])
        report.append(f"| {mode} | {stats['min']:.2f} | {stats['p25']:.2f} | {stats['median']:.2f} | {stats['p75']:.2f} | {stats['max']:.2f} | {stats['std']:.2f} |")
    
    # Workplace Statistics
    report.append("\n\n## Workplace Assignment Statistics\n")
    report.append(f"- **Total people**: {workplace_stats.get('total', 0):,}")
    report.append(f"- **Assigned**: {workplace_stats.get('assigned', 0):,}")
    report.append(f"- **Unassigned**: {workplace_stats.get('unassigned', 0):,}\n")
    
    report.append("\n### By Municipality\n")
    report.append("| Municipality | Count |")
    report.append("|--------------|-------|")
    for muni, count in sorted(workplace_stats.get('by_muni', {}).items(), key=lambda x: -x[1])[:10]:
        report.append(f"| {muni} | {count:,} |")
    
    # Episode Statistics
    report.append("\n\n## Episode Statistics\n")
    report.append(f"- **Total people**: {episode_stats.get('total_people', 0):,}")
    report.append(f"- **Total episodes**: {episode_stats.get('total_episodes', 0):,}")
    report.append(f"- **Avg episodes per person**: {episode_stats.get('avg_episodes_per_person', 0):.1f}")
    report.append(f"- **People with inconsistent home**: {episode_stats.get('home_changes', 0):,}\n")
    
    report.append("\n### By Activity Type\n")
    report.append("| Activity | Count |")
    report.append("|----------|-------|")
    for activity, count in sorted(episode_stats.get('by_activity', {}).items(), key=lambda x: -x[1]):
        report.append(f"| {activity} | {count:,} |")
    
    # Potential Issues Analysis
    report.append("\n\n## Potential Issues Identified\n")
    
    issues = []
    
    # Check if routes are too short
    for mode, data in route_stats.get('by_mode', {}).items():
        stats = calculate_statistics(data['distances_km'])
        if mode.lower() == 'car' and stats['median'] < 8:
            issues.append(f"- **Car routes seem short**: Median {stats['median']:.2f} km (expected ~10-15 km for typical commutes)")
        elif mode.lower() == 'foot' and stats['median'] < 1.5:
            issues.append(f"- **Walking routes seem short**: Median {stats['median']:.2f} km (expected ~1.5-2 km)")
    
    # Check workplace assignment coverage
    if workplace_stats.get('total', 0) > 0:
        assign_rate = workplace_stats.get('assigned', 0) / workplace_stats.get('total', 1)
        if assign_rate < 0.8:
            issues.append(f"- **Low workplace assignment rate**: {assign_rate*100:.1f}% (expected >80%)")
    
    # Check for too many same O/D trips
    if trip_stats.get('total_trips', 0) > 0:
        same_od_rate = trip_stats.get('trips_with_same_od', 0) / trip_stats.get('total_trips', 1)
        if same_od_rate > 0.05:
            issues.append(f"- **High same-origin-destination rate**: {same_od_rate*100:.1f}% of trips have same O/D")
    
    # Check home consistency
    if episode_stats.get('home_changes', 0) > 0:
        issues.append(f"- **Inconsistent home locations**: {episode_stats['home_changes']} people visit different 'home' buildings")
    
    # Check if crow-fly distances correlate with assigned durations
    for activity, data in trip_stats.get('by_activity', {}).items():
        if activity in ('2', '3'):  # Work/school activities
            dur_stats = calculate_statistics(data['durations'])
            cf_stats = calculate_statistics(data['crow_fly_km'])
            if dur_stats['mean'] > 0 and cf_stats['mean'] > 0:
                # Rough check: 30 min should cover ~15-20 km by car, ~2-3 km by foot
                expected_ratio = dur_stats['mean'] / (cf_stats['mean'] * 3)  # rough km per minute
                if expected_ratio > 10:
                    issues.append(f"- **Activity {activity} mismatch**: Duration {dur_stats['mean']:.0f} min vs crow-fly {cf_stats['mean']:.2f} km")
    
    if issues:
        for issue in issues:
            report.append(issue)
    else:
        report.append("- No obvious issues detected based on basic statistics")
    
    return "\n".join(report)


def main():
    import argparse
    parser = argparse.ArgumentParser(description='Analyze routes and trips')
    parser.add_argument('--output', '-o', default='analysis_report.md', help='Output report file')
    parser.add_argument('--data-dir', default='out_precompute', help='Data directory')
    args = parser.parse_args()
    
    global DATA_DIR
    DATA_DIR = Path(args.data_dir)
    
    # Load building centroids for distance calculations
    centroids = load_buildings_centroids()
    
    # Analyze data
    trip_stats = {}
    trips_path = DATA_DIR / 'trips.csv'
    if trips_path.exists():
        trip_stats = analyze_trips(trips_path, centroids)
    else:
        print(f"WARNING: Trips file not found: {trips_path}")
    
    route_stats = {}
    routes_db_path = DATA_DIR / 'routes_simplified.db'
    routes_csv_path = DATA_DIR / 'routes_multimodal.csv'
    if routes_db_path.exists():
        route_stats = analyze_routes_db(routes_db_path)
    elif routes_csv_path.exists():
        route_stats = analyze_routes_csv(routes_csv_path)
    else:
        print("WARNING: No routes data found")
    
    workplace_stats = {}
    workplace_path = DATA_DIR / 'workplaces_assigned.csv'
    if workplace_path.exists():
        workplace_stats = analyze_workplaces(workplace_path, centroids)
    
    episode_stats = {}
    episodes_path = DATA_DIR / 'persons_with_episodes.csv'
    if episodes_path.exists():
        episode_stats = analyze_persons_with_episodes(episodes_path)
    
    # Generate report
    report = generate_report(trip_stats, route_stats, workplace_stats, episode_stats)
    
    # Save report
    with open(args.output, 'w', encoding='utf-8') as f:
        f.write(report)
    
    print(f"Report saved to {args.output}")
    print("\n" + report)


if __name__ == '__main__':
    main()
