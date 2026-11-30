#!/usr/bin/env python3
"""
Prepare GAMA Model Input - Step 7 of ABMobility Pipeline
=========================================================

Claude prompt: "Convert preprocessed trips and routes into optimized CSV/SQLite format 
for GAMA agent-based model, with lazy-loading route geometries and multi-modal alternatives."

Creates:
1. agents.csv - Person data with home coordinates
2. trips_with_routes.csv - Trips with ALL available modes and their durations
3. route_points.db - SQLite database for lazy-loading route points by trip_id|mode
4. buildings_simple.csv - Building centroids (no geometry for faster loading)

KEY: Each trip stores ALL available route alternatives (car, pt, bike, foot) so that 
GAMA agents can make mode choices based on their evolving preferences.

Route keys: "trip_id|mode" (e.g., "12345|car", "12345|bike")

Expected input files (in out_precompute/):
- trips.csv, persons_with_episodes.csv, building_snapped.json
- routes_simplified.db, routes_geometry.db, routes_cache.db, motis_routes.db
- route_queries.csv
"""

import argparse
import json
import os
import sqlite3
import gc
import pandas as pd
from typing import Dict, Optional, Tuple
from collections import defaultdict
from pipeline_utils import MAX_DISTANCES


def log_memory_usage(stage: str = ""):
    """Log current memory usage for debugging."""
    try:
        import psutil
        process = psutil.Process(os.getpid())
        mem_mb = process.memory_info().rss / 1024 / 1024
        print(f"[MEMORY] {stage}: {mem_mb:.1f} MB")
    except ImportError:
        pass


def check_disk_space(path: str, min_gb: float = 10.0) -> bool:
    """Check if there's enough disk space and warn if low."""
    try:
        import shutil
        total, used, free = shutil.disk_usage(path)
        free_gb = free / (1024**3)
        print(f"[DISK] Free space: {free_gb:.1f} GB")
        if free_gb < min_gb:
            print(f"WARNING: Low disk space! Only {free_gb:.1f} GB free (recommend >= {min_gb:.0f} GB)")
            return False
        return True
    except Exception as e:
        print(f"Could not check disk space: {e}")
        return True


def is_realistic_route(mode: str, distance_m: float) -> bool:
    """Check if route distance is realistic for the mode."""
    if distance_m is None or distance_m <= 0:
        return True  # Allow if no distance
    max_dist = MAX_DISTANCES.get(mode.lower() if mode else "foot", 100000)
    return distance_m <= max_dist


class RouteDB:
    """Unified route database for efficient lookups."""
    
    def __init__(self, db_path: str):
        self.conn = sqlite3.connect(db_path)
        # Use DELETE mode instead of WAL to reduce disk space usage
        self.conn.execute("PRAGMA journal_mode=DELETE")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA temp_store=MEMORY")  # Keep temp in RAM
        self.conn.execute("PRAGMA cache_size=5000")    # Limit cache ~20MB
        self._pending_commits = 0
        self._create_tables()
    
    def _create_tables(self):
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS routes (
                route_key TEXT PRIMARY KEY,
                mode TEXT,
                duration_s REAL,
                distance_m REAL,
                num_points INTEGER
            );
            CREATE TABLE IF NOT EXISTS route_points (
                route_key TEXT,
                point_idx INTEGER,
                lon REAL,
                lat REAL,
                time_s REAL,
                dist_m REAL,
                PRIMARY KEY (route_key, point_idx)
            );
            CREATE INDEX IF NOT EXISTS idx_route_points_key ON route_points(route_key);
        """)
        self.conn.commit()
    
    def add_route(self, route_key: str, mode: str, duration_s: float, distance_m: float, points: list):
        """Add a route with its points."""
        self.conn.execute(
            "INSERT OR REPLACE INTO routes VALUES (?, ?, ?, ?, ?)",
            (route_key, mode, duration_s, distance_m, len(points))
        )
        # Clear existing points
        self.conn.execute("DELETE FROM route_points WHERE route_key = ?", (route_key,))
        # Insert new points using executemany for efficiency
        point_data = [
            (route_key, i, pt.get("lon"), pt.get("lat"), pt.get("time_s", 0), pt.get("dist_m", 0))
            for i, pt in enumerate(points)
        ]
        self.conn.executemany("INSERT INTO route_points VALUES (?, ?, ?, ?, ?, ?)", point_data)
        
        # Auto-commit every 1000 routes to prevent large transactions
        self._pending_commits += 1
        if self._pending_commits >= 1000:
            self.conn.commit()
            self._pending_commits = 0
    
    def commit(self):
        self.conn.commit()
    
    def close(self):
        self.conn.close()


def load_cache_db_streaming(db_path: str):
    """Generator to stream entries from a SQLite cache DB without loading all into memory."""
    if not os.path.exists(db_path):
        print(f"DB not found: {db_path}")
        return
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("SELECT k, v FROM cache")
    for k, v in cur:
        try:
            yield k, json.loads(v)
        except:
            pass
    conn.close()


def load_cache_db_filtered(db_path: str, needed_keys: set, batch_size: int = 2000):
    """Load only entries with keys in needed_keys set.
    
    For large key sets (>50k), streams through DB once with Python filtering.
    For smaller sets, uses batched SQL queries.
    """
    if not os.path.exists(db_path):
        print(f"DB not found: {db_path}")
        return
    
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA cache_size = 5000")
    cur = conn.cursor()
    
    # For very large key sets, streaming + Python filter is faster than SQL IN queries
    if len(needed_keys) > 50000:
        print(f"  Using streaming mode for {len(needed_keys)} keys (faster for large sets)...")
        cur.execute("SELECT COUNT(*) FROM cache")
        total_rows = cur.fetchone()[0]
        
        cur.execute("SELECT k, v FROM cache")
        loaded = 0
        scanned = 0
        for k, v in cur:
            scanned += 1
            if k in needed_keys:  # O(1) set lookup
                try:
                    yield k, json.loads(v)
                    loaded += 1
                except:
                    pass
            if scanned % 500000 == 0:
                pct = 100 * scanned / total_rows
                print(f"  Streaming progress: {pct:.0f}% scanned, {loaded} loaded")
        print(f"  Streaming complete: {loaded}/{scanned} rows matched")
        conn.close()
        return
    
    # For smaller key sets, batched SQL is fine
    # Check if there's an index on k
    cur.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='cache'")
    indexes = [row[0] for row in cur.fetchall()]
    if not any('k' in idx.lower() for idx in indexes):
        print(f"  Note: Creating index on k for faster lookups...")
        try:
            cur.execute("CREATE INDEX IF NOT EXISTS idx_cache_k ON cache(k)")
            conn.commit()
        except:
            pass
    
    # Convert needed_keys to list and process in batches
    keys_list = list(needed_keys)
    total = len(keys_list)
    loaded = 0
    
    for i in range(0, total, batch_size):
        batch = keys_list[i:i+batch_size]
        placeholders = ','.join(['?' for _ in batch])
        cur.execute(f"SELECT k, v FROM cache WHERE k IN ({placeholders})", batch)
        
        for k, v in cur.fetchall():
            try:
                yield k, json.loads(v)
                loaded += 1
            except:
                pass
        
        # Log progress every 50k keys or at the end
        if (i + batch_size) % 50000 < batch_size or i + batch_size >= total:
            pct = 100 * min(i + batch_size, total) / total
            print(f"  Filtered load progress: {pct:.0f}% ({i+1}/{n_batches} keys, {loaded} loaded)")
    
    conn.close()


def load_cache_db(db_path: str) -> Dict[str, dict]:
    """Load all entries from a SQLite cache DB."""
    if not os.path.exists(db_path):
        print(f"DB not found: {db_path}")
        return {}
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("SELECT k, v FROM cache")
    data = {}
    for k, v in cur.fetchall():
        try:
            data[k] = json.loads(v)
        except:
            pass
    conn.close()
    print(f"Loaded {len(data)} entries from {db_path}")
    return data


def build_coord_pair_index(queries_df: pd.DataFrame) -> Dict[Tuple[str, str], str]:
    """Build lookup from coord pair to query_id for MOTIS route matching."""
    index = {}
    for _, q in queries_df.iterrows():
        qid = str(q.get("query_id", ""))
        o_key = f"{q.get('origin_lon'):.5f},{q.get('origin_lat'):.5f}"
        d_key = f"{q.get('dest_lon'):.5f},{q.get('dest_lat'):.5f}"
        index[(o_key, d_key)] = qid
    return index


def main():
    parser = argparse.ArgumentParser(description="Prepare optimized data for GAMA model")
    parser.add_argument("--trips", default="out_precompute/trips.csv")
    parser.add_argument("--persons", default="out_precompute/persons_with_episodes.csv")
    parser.add_argument("--buildings", default="out_precompute/building_snapped.json")
    parser.add_argument("--age-gender", default="data/sbg_age_gender.csv", help="Age/gender distribution data")
    parser.add_argument("--routes-cache-db", default="out_precompute/routes_cache.db")
    parser.add_argument("--routes-geometry-db", default="out_precompute/routes_geometry.db")
    parser.add_argument("--simplified-db", default="out_precompute/routes_simplified.db")
    parser.add_argument("--motis-db", default="out_precompute/motis_routes.db")
    parser.add_argument("--queries", default="out_precompute/route_queries.csv")
    parser.add_argument("--outdir", default="master_thesis/includes")
    parser.add_argument("--max-trips", type=int, default=None, help="Limit number of trips to process")
    parser.add_argument("--max-agents", type=int, default=None, help="Limit number of agents")
    parser.add_argument("--skip-motis", action="store_true", help="Skip loading MOTIS PT routes (faster, no PT)")
    parser.add_argument("--use-simplified", action="store_true", default=True, help="Prefer simplified routes with temporal interpolation (default: True)")
    args = parser.parse_args()
    
    os.makedirs(args.outdir, exist_ok=True)
    log_memory_usage("Start")
    
    # Check disk space before starting
    check_disk_space(args.outdir, min_gb=15.0)
    
    # =========================================================================
    # Load input data
    # =========================================================================
    print(f"Loading trips...")
    trips = pd.read_csv(args.trips)
    print(f"Loaded {len(trips)} trips")
    
    # Load persons - extract unique persons from episodes
    print(f"Loading persons...")
    persons_episodes = pd.read_csv(args.persons)
    # Filter out corrupted rows (invalid PIDs from HETUS diary leakage)
    valid_mask = persons_episodes['PID'].astype(str).str.match(r'^\d+_\d+', na=False)
    n_invalid = (~valid_mask).sum()
    if n_invalid > 0:
        print(f"Dropping {n_invalid} rows with invalid PID values")
        persons_episodes = persons_episodes[valid_mask]
    # Get unique persons with their attributes (take first occurrence)
    people = persons_episodes.groupby('PID').first().reset_index()
    people = people.rename(columns={'PID': 'person_id', 'HID': 'household_id'})
    print(f"Loaded {len(people)} unique persons")
    log_memory_usage("After loading trips/persons")
    
    # Load age/gender distribution data
    print(f"Loading age/gender distribution...")
    age_gender_df = pd.read_csv(args.age_gender)    
    # Replace '-' with 0 or NaN and convert to numeric
    age_gender_df['number'] = pd.to_numeric(age_gender_df['number'], errors='coerce').fillna(0)
    
    # Filter out rows with 0 counts
    age_gender_df = age_gender_df[age_gender_df['number'] > 0]    # Calculate age/gender probabilities by district
    age_gender_probs = {}
    for bezirk in age_gender_df['bezirk_id'].unique():
        district_data = age_gender_df[age_gender_df['bezirk_id'] == bezirk]
        total = district_data['number'].sum()
        probs = []
        for _, row in district_data.iterrows():
            probs.append({
                'gender': row['gender'],
                'age_group': row['age_group'],
                'probability': row['number'] / total if total > 0 else 0
            })
        age_gender_probs[bezirk] = probs
    print(f"Loaded age/gender distribution for {len(age_gender_probs)} districts")
    
    # Assign age and gender to persons based on district probabilities
    import numpy as np
    np.random.seed(42)  # For reproducibility
    
    def assign_age_gender(person_id):
        """Assign age and gender based on district probability distribution."""
        # Use person_id hash to deterministically select district (simplified)
        districts = list(age_gender_probs.keys())
        district = districts[hash(str(person_id)) % len(districts)] if districts else 50101
        
        if district not in age_gender_probs or not age_gender_probs[district]:
            return 30, 'male'  # Default fallback
        
        probs_list = age_gender_probs[district]
        probs = [p['probability'] for p in probs_list]
        choice = np.random.choice(len(probs_list), p=probs if sum(probs) > 0 else None)
        selected = probs_list[choice]
        
        # Convert age_group to numeric age (use midpoint)
        age_str = selected['age_group']
        if age_str == '<4':
            age = 2
        elif '—' in age_str or '-' in age_str:
            parts = age_str.replace('—', '-').split('-')
            age = (int(parts[0]) + int(parts[1])) // 2
        elif '+' in age_str:
            age = int(age_str.replace('+', '')) + 5  # e.g., 85+ -> 90
        else:
            age = 30  # Default
        
        return age, selected['gender']
    
    people['age'], people['gender'] = zip(*people['person_id'].astype(str).apply(assign_age_gender))
    print(f"Assigned age and gender to all persons")
    
    # Load building coordinates from JSON
    print(f"Loading building coordinates...")
    with open(args.buildings, 'r') as f:
        building_coords_raw = json.load(f)
    # Convert to {building_id: (lon, lat)} format
    building_coords = {str(k): (v[0], v[1]) for k, v in building_coords_raw.items()}
    print(f"Loaded {len(building_coords)} building coordinates")
    
    print(f"Loading route queries...")
    queries = pd.read_csv(args.queries)
    print(f"Loaded {len(queries)} queries")
    
    # Build coord pair -> query_id index for MOTIS matching
    coord_to_qid = build_coord_pair_index(queries)
    
    # =========================================================================
    # Build route lookup structures (streaming to save memory)
    # =========================================================================
    print(f"Building route lookup index...")
    
    # First pass: collect unique OD pairs from trips
    print(f"Collecting unique OD pairs from trips...")
    unique_pairs = set()
    for _, t in trips.iterrows():
        origin_bid_raw = t.get("origin_building")
        dest_bid_raw = t.get("dest_building")
        if pd.isna(origin_bid_raw) or pd.isna(dest_bid_raw):
            continue
        origin_bid = str(int(origin_bid_raw))
        dest_bid = str(int(dest_bid_raw))
        origin_coords = building_coords.get(origin_bid)
        dest_coords = building_coords.get(dest_bid)
        if origin_coords and dest_coords:
            o_key = f"{origin_coords[0]:.5f},{origin_coords[1]:.5f}"
            d_key = f"{dest_coords[0]:.5f},{dest_coords[1]:.5f}"
            unique_pairs.add((o_key, d_key))
    
    print(f"Found {len(unique_pairs)} unique OD pairs")
    
    # Build set of needed qids based on unique_pairs FIRST (needed for PT route filtering)
    needed_qids = set()
    for o_key, d_key in unique_pairs:
        qid = coord_to_qid.get((o_key, d_key))
        if qid:
            needed_qids.add(qid)
    print(f"Need PT routes for {len(needed_qids)} unique query IDs")
    
    # Load route data for these pairs
    route_lookup = {}  # (o_key, d_key, mode) -> {duration_s, distance_m, points}
    
    # Load simplified routes first (preferred for temporal interpolation)
    # Handle both key formats:
    # - 3-part: "o_key|d_key|mode" from routes_geometry.db
    # - 2-part: "qid|pt" from motis_routes.db
    pt_from_simplified = {}  # Store PT routes separately (qid|pt format)
    if args.use_simplified and os.path.exists(args.simplified_db):
        print(f"Loading simplified routes (memory-efficient filtered query)...")
        
        # Build set of needed keys for 3-part format (o_key|d_key|mode)
        modes = ["foot", "bike", "car", "pt"]
        needed_3part_keys = set()
        for (o_key, d_key) in unique_pairs:
            for mode in modes:
                needed_3part_keys.add(f"{o_key}|{d_key}|{mode}")
        
        # Build set of needed keys for 2-part format (qid|pt)
        needed_2part_keys = set(f"{qid}|pt" for qid in needed_qids)
        
        all_needed_keys = needed_3part_keys | needed_2part_keys
        print(f"Querying {len(all_needed_keys)} specific keys from simplified DB ({len(unique_pairs)} trip pairs, {len(needed_qids)} pt qids)...")
        
        count = 0
        pt_count = 0
        for k, v in load_cache_db_filtered(args.simplified_db, all_needed_keys, batch_size=10000):
            parts = k.split("|")
            if len(parts) == 3:
                # 3-part key: o_key|d_key|mode
                o_key, d_key, mode = parts
                route_lookup[(o_key, d_key, mode)] = v
                count += 1
            elif len(parts) == 2:
                # 2-part key: qid|pt (MOTIS format)
                pt_from_simplified[k] = v
                pt_count += 1
        print(f"Loaded {count} simplified routes for trip pairs, {pt_count} PT routes (qid format)")
        log_memory_usage("After loading simplified routes")
        gc.collect()  # Force garbage collection to free memory
    
    # Skip geometry fallback when using filtered routes (filtered routes are authoritative;
    # missing routes were removed as unrealistic in step 6, so re-loading from raw geometry
    # would reintroduce them). Also avoids streaming the very large geometry DB (~20 GB).
    if os.path.exists(args.routes_geometry_db) and not args.use_simplified:
        print(f"Loading geometry routes (fallback)...")
        
        # Build set of keys still missing
        modes = ["foot", "bike", "car"]  # PT comes from MOTIS
        needed_geom_keys = set()
        for (o_key, d_key) in unique_pairs:
            for mode in modes:
                if (o_key, d_key, mode) not in route_lookup:
                    needed_geom_keys.add(f"{o_key}|{d_key}|{mode}")
        
        if needed_geom_keys:
            print(f"Querying {len(needed_geom_keys)} missing route keys from geometry DB...")
            count = 0
            for k, v in load_cache_db_filtered(args.routes_geometry_db, needed_geom_keys, batch_size=10000):
                parts = k.split("|")
                if len(parts) == 3:
                    o_key, d_key, mode = parts
                    route_lookup[(o_key, d_key, mode)] = v
                    count += 1
            print(f"Loaded {count} geometry routes for trip pairs")
        else:
            print(f"All routes already loaded from simplified DB, skipping geometry DB")
    
    # Check if we need to load additional duration/distance from routes_cache.db
    # This is only needed if simplified/geometry routes don't have duration_s
    routes_missing_duration = sum(1 for v in route_lookup.values() if v.get("duration_s") is None)
    print(f"Routes loaded so far: {len(route_lookup)} total, {routes_missing_duration} missing duration")
    
    # Build qid -> (o_key, d_key) mapping for MOTIS lookup
    print(f"Building query ID to coordinates mapping...")
    qid_to_coords = {}
    for _, q in queries.iterrows():
        qid = str(q.get("query_id", ""))
        o_key = f"{q.get('origin_lon'):.5f},{q.get('origin_lat'):.5f}"
        d_key = f"{q.get('dest_lon'):.5f},{q.get('dest_lat'):.5f}"
        qid_to_coords[qid] = (o_key, d_key)
    
    # Only load routes_cache.db if we have routes missing duration AND the file exists and is different from geometry DB
    cache_loaded = 0
    if routes_missing_duration > 0 and os.path.exists(args.routes_cache_db) and args.routes_cache_db != args.routes_geometry_db:
        print(f"Loading route cache for duration/distance (filtered)...")
        
        # Build keys we need: routes with missing duration
        needed_cache_keys = set()
        for (o_key, d_key, mode) in route_lookup.keys():
            if mode == "pt":
                continue  # PT handled by MOTIS
            v = route_lookup[(o_key, d_key, mode)]
            if v.get("duration_s") is None:
                # Try both 2-part (qid|mode) and 3-part (o_key|d_key|mode) keys
                needed_cache_keys.add(f"{o_key}|{d_key}|{mode}")
                qid = coord_to_qid.get((o_key, d_key))
                if qid:
                    needed_cache_keys.add(f"{qid}|{mode}")
        
        if needed_cache_keys:
            print(f"Querying {len(needed_cache_keys)} keys from routes_cache DB...")
            for k, v in load_cache_db_filtered(args.routes_cache_db, needed_cache_keys, batch_size=10000):
                if v.get("status") != "ok":
                    continue
                parts = k.split("|")
                if len(parts) == 2:
                    qid, mode = parts
                    if qid in qid_to_coords:
                        o_key, d_key = qid_to_coords[qid]
                        key = (o_key, d_key, mode)
                        if key in route_lookup:
                            if route_lookup[key].get("duration_s") is None:
                                route_lookup[key]["duration_s"] = v.get("duration_s")
                            if route_lookup[key].get("distance_m") is None:
                                route_lookup[key]["distance_m"] = v.get("distance_m")
                            cache_loaded += 1
                elif len(parts) == 3:
                    o_key, d_key, mode = parts
                    key = (o_key, d_key, mode)
                    if key in route_lookup:
                        if route_lookup[key].get("duration_s") is None:
                            route_lookup[key]["duration_s"] = v.get("duration_s")
                        if route_lookup[key].get("distance_m") is None:
                            route_lookup[key]["distance_m"] = v.get("distance_m")
                        cache_loaded += 1
            print(f"Updated {cache_loaded} routes with duration/distance from cache")
        else:
            print(f"No routes missing duration")
    else:
        print(f"Skipping routes_cache.db (simplified routes already have duration/distance)")
    
    # Load MOTIS routes for PT (only for required query IDs)
    # First use PT routes already loaded from simplified DB
    motis_routes = pt_from_simplified.copy()
    print(f"Using {len(motis_routes)} PT routes from simplified DB")
    
    if args.skip_motis:
        print(f"Skipping raw MOTIS DB (--skip-motis flag set)")
    elif args.use_simplified:
        # When using simplified/filtered routes, the PT routes from the filtered DB are
        # authoritative. The raw MOTIS DB would reintroduce routes that may have been
        # filtered or are duplicates. Skip the slow 20GB scan.
        print(f"Skipping raw MOTIS DB (using simplified/filtered routes as authoritative source; have {len(motis_routes)} PT routes)")
    elif len(motis_routes) >= len(needed_qids) * 0.5:
        print(f"Skipping raw MOTIS DB (already have {len(motis_routes)}/{len(needed_qids)} PT routes from simplified)")
    else:
        # Use FAST filtered loading instead of scanning entire 60GB DB
        print(f"Loading MOTIS PT routes using filtered SQL query...")
        print(f"Need PT routes for {len(needed_qids)} unique query IDs, already have {len(motis_routes)}")
        
        # Build full keys: "qid|pt" format
        needed_motis_keys = set(f"{qid}|pt" for qid in needed_qids if f"{qid}|pt" not in motis_routes)
        print(f"Querying {len(needed_motis_keys)} specific keys from MOTIS DB...")
        
        motis_loaded = 0
        for k, v in load_cache_db_filtered(args.motis_db, needed_motis_keys, batch_size=10000):
            if v.get("status") == "ok":
                motis_routes[k] = {
                    "status": "ok",
                    "duration_s": v.get("duration_s"),
                    "distance_m": v.get("distance_m"),
                    "mode": "pt"
                }
                motis_loaded += 1
        
        print(f"Loaded {motis_loaded} MOTIS routes via filtered query")
    
    log_memory_usage("After loading all routes")
    gc.collect()  # Force garbage collection
    
    # Limit agents if specified
    if args.max_agents:
        unique_pids = trips["person_id"].astype(str).unique()[:args.max_agents]
        trips = trips[trips["person_id"].astype(str).isin(unique_pids)]
        people = people[people["person_id"].astype(str).isin(unique_pids)]
        print(f"Limited to {len(unique_pids)} agents, {len(trips)} trips")
    
    # =========================================================================
    # 1. Create agents.csv with home coordinates
    # =========================================================================
    print(f"Creating agents.csv...")
    agents_rows = []
    for _, p in people.iterrows():
        pid = str(p.get("person_id", ""))
        home_bid = str(int(p.get("home_building_id", 0))) if pd.notna(p.get("home_building_id")) else ""
        home_coords = building_coords.get(home_bid, (None, None))
        
        # Parse n_cars
        n_cars = p.get("n_cars", 0)
        try:
            n_cars = int(n_cars) if pd.notna(n_cars) else 0
        except:
            n_cars = 0
        
        agents_rows.append({
            "person_id": pid,
            "household_id": p.get("household_id", ""),
            "age": int(p.get("age", 30)),
            "gender": str(p.get("gender", "male")),
            "has_car": 1 if n_cars > 0 else 0,
            "has_bicycle": 1 if str(p.get("has_bicycle", "")).lower() in ("1", "true", "yes") else 0,
            "has_pt_card": 1 if str(p.get("has_pt_card", "")).lower() in ("1", "true", "yes") else 0,
            "has_license": 1 if str(p.get("has_license", "")).lower() in ("1", "true", "yes") else 0,
            "home_building_id": home_bid,
            "home_lon": home_coords[0],
            "home_lat": home_coords[1],
        })
    
    agents_df = pd.DataFrame(agents_rows)
    agents_df.to_csv(os.path.join(args.outdir, "agents.csv"), index=False)
    print(f"Wrote agents.csv with {len(agents_df)} agents")
    print(f"  Age range: {agents_df['age'].min():.0f} - {agents_df['age'].max():.0f} (mean: {agents_df['age'].mean():.1f})")
    print(f"  Gender: {(agents_df['gender'] == 'male').sum()} male, {(agents_df['gender'] == 'female').sum()} female")
    
    # =========================================================================
    # 2. Create buildings_simple.csv
    # =========================================================================
    print(f"Creating buildings_simple.csv...")
    buildings_rows = []
    for bid, coords in building_coords.items():
        buildings_rows.append({
            "id": bid,
            "lon": coords[0],
            "lat": coords[1],
        })
    
    buildings_df = pd.DataFrame(buildings_rows)
    buildings_df.to_csv(os.path.join(args.outdir, "buildings_simple.csv"), index=False)
    print(f"Wrote buildings_simple.csv with {len(buildings_df)} buildings")
    
    # =========================================================================
    # 3. Create trips_with_routes.csv and route_points.db
    # =========================================================================
    print(f"Creating trips_with_routes.csv and route_points.db...")
    
    # Initialize route DB for lazy loading
    route_db_path = os.path.join(args.outdir, "route_points.db")
    if os.path.exists(route_db_path):
        os.remove(route_db_path)
    route_db = RouteDB(route_db_path)
    
    trips_rows = []
    trip_id = 0
    routes_added = 0
    
    # Limit trips if specified
    if args.max_trips:
        trips = trips.head(args.max_trips)
        print(f"Limited to {len(trips)} trips")
    
    total_trips = len(trips)
    
    for idx, (_, t) in enumerate(trips.iterrows()):
        pid = str(t.get("person_id", ""))
        origin_bid_raw = t.get("origin_building")
        dest_bid_raw = t.get("dest_building")
        if pd.isna(origin_bid_raw) or pd.isna(dest_bid_raw):
            continue
        origin_bid = str(int(origin_bid_raw))
        dest_bid = str(int(dest_bid_raw))
        depart_min = int(t.get("depart_min", 0))
        day_type = str(t.get("day_type", "weekday"))
        
        origin_coords = building_coords.get(origin_bid, (None, None))
        dest_coords = building_coords.get(dest_bid, (None, None))
        
        if origin_coords[0] is None or dest_coords[0] is None:
            continue
        
        # Determine mode availability
        n_cars = t.get("n_cars", 0)
        try:
            n_cars = int(n_cars) if pd.notna(n_cars) else 0
        except:
            n_cars = 0
        has_car = n_cars > 0
        has_bike = str(t.get("has_bicycle", "")).lower() in ("1", "true", "yes")
        has_pt = str(t.get("has_pt_card", "")).lower() in ("1", "true", "yes")
        
        o_key = f"{origin_coords[0]:.5f},{origin_coords[1]:.5f}"
        d_key = f"{dest_coords[0]:.5f},{dest_coords[1]:.5f}"
        
        # =====================================================================
        # MULTI-MODAL: Collect ALL available routes for this trip
        # =====================================================================
        available_modes = {}  # mode -> {duration_s, distance_m, points}
        
        # Always try foot (everyone can walk)
        key = (o_key, d_key, "foot")
        if key in route_lookup:
            rd = route_lookup[key]
            if is_realistic_route("foot", rd.get("distance_m")):
                available_modes["foot"] = rd
        
        # Try bike if has bicycle
        if has_bike:
            key = (o_key, d_key, "bike")
            if key in route_lookup:
                rd = route_lookup[key]
                if is_realistic_route("bike", rd.get("distance_m")):
                    available_modes["bike"] = rd
        
        # Try PT if has PT card
        if has_pt:
            # First try route_lookup (synthesized PT routes from simplified DB)
            key = (o_key, d_key, "pt")
            if key in route_lookup:
                rd = route_lookup[key]
                if is_realistic_route("pt", rd.get("distance_m")):
                    available_modes["pt"] = rd
            # Otherwise try MOTIS routes (if available)
            elif coord_to_qid.get((o_key, d_key)):
                qid = coord_to_qid.get((o_key, d_key))
                mkey = f"{qid}|pt"
                if mkey in motis_routes:
                    rd = motis_routes[mkey]
                    if is_realistic_route("pt", rd.get("distance_m")):
                        available_modes["pt"] = rd
        
        # Try car if has car access
        if has_car:
            key = (o_key, d_key, "car")
            if key in route_lookup:
                rd = route_lookup[key]
                if is_realistic_route("car", rd.get("distance_m")):
                    available_modes["car"] = rd
        
        # Skip trip if no modes available
        if not available_modes:
            continue
        
        # Create fallback route points (origin-dest only)
        def make_fallback_points(dur, dist):
            return [
                {"lon": origin_coords[0], "lat": origin_coords[1], "time_s": 0, "dist_m": 0},
                {"lon": dest_coords[0], "lat": dest_coords[1], "time_s": dur, "dist_m": dist}
            ]
        
        # Process each available mode and add to route_points.db
        mode_info = {}  # mode -> {duration_s, distance_m, num_points}
        
        for mode, route_data in available_modes.items():
            duration_s = route_data.get("duration_s", 600) or 600
            distance_m = route_data.get("distance_m", 1000) or 1000
            
            # Get route points
            points = []
            if "points" in route_data and route_data["points"]:
                points = route_data["points"]
            elif "geometry_coords" in route_data and route_data["geometry_coords"]:
                coords = route_data["geometry_coords"]
                if coords and len(coords) >= 2:
                    for i, c in enumerate(coords):
                        frac = i / max(1, len(coords) - 1)
                        points.append({
                            "lon": c[0],
                            "lat": c[1],
                            "time_s": frac * duration_s,
                            "dist_m": frac * distance_m
                        })
            
            # Fallback to simple origin-dest
            if not points:
                points = make_fallback_points(duration_s, distance_m)
            
            # Create route key: trip_id|mode
            route_key = f"{trip_id}|{mode}"
            
            # Add to route DB
            route_db.add_route(route_key, mode, duration_s, distance_m, points)
            routes_added += 1
            
            mode_info[mode] = {
                "duration_s": duration_s,
                "distance_m": distance_m,
                "num_points": len(points)
            }
        # Add trip record with ALL available mode information
        trip_record = {
            "trip_id": trip_id,
            "person_id": pid,
            "origin_building": origin_bid,
            "dest_building": dest_bid,
            "origin_lon": origin_coords[0],
            "origin_lat": origin_coords[1],
            "dest_lon": dest_coords[0],
            "dest_lat": dest_coords[1],
            "depart_min": depart_min,
            "day_type": day_type,
            # Mode availability flags
            "has_car_route": 1 if "car" in mode_info else 0,
            "has_pt_route": 1 if "pt" in mode_info else 0,
            "has_bike_route": 1 if "bike" in mode_info else 0,
            "has_foot_route": 1 if "foot" in mode_info else 0,
            # Duration for each mode (0 if not available)
            "car_duration_s": mode_info.get("car", {}).get("duration_s", 0),
            "pt_duration_s": mode_info.get("pt", {}).get("duration_s", 0),
            "bike_duration_s": mode_info.get("bike", {}).get("duration_s", 0),
            "foot_duration_s": mode_info.get("foot", {}).get("duration_s", 0),
            # Distance for each mode (0 if not available)
            "car_distance_m": mode_info.get("car", {}).get("distance_m", 0),
            "pt_distance_m": mode_info.get("pt", {}).get("distance_m", 0),
            "bike_distance_m": mode_info.get("bike", {}).get("distance_m", 0),
            "foot_distance_m": mode_info.get("foot", {}).get("distance_m", 0),
            # Number of route points per mode
            "car_num_points": mode_info.get("car", {}).get("num_points", 0),
            "pt_num_points": mode_info.get("pt", {}).get("num_points", 0),
            "bike_num_points": mode_info.get("bike", {}).get("num_points", 0),
            "foot_num_points": mode_info.get("foot", {}).get("num_points", 0),
            # Available modes as comma-separated string for easy GAMA parsing
            "available_modes": ",".join(sorted(mode_info.keys())),
        }
        trips_rows.append(trip_record)
        
        trip_id += 1
        
        if trip_id % 25000 == 0:
            route_db.commit()
            log_memory_usage(f"Trip {trip_id}")
            check_disk_space(args.outdir, min_gb=5.0)  # Warn if getting low
            print(f"Processed {trip_id}/{total_trips} trips ({100*trip_id/total_trips:.1f}%%)...")
    
    route_db.commit()
    route_db.close()
    
    trips_df = pd.DataFrame(trips_rows)

    # Compute time_budget_min: gap to next trip for the same person
    trips_df = trips_df.sort_values(['person_id', 'depart_min']).reset_index(drop=True)
    trips_df['next_depart'] = trips_df.groupby('person_id')['depart_min'].shift(-1)
    trips_df['time_budget_min'] = trips_df['next_depart'] - trips_df['depart_min']
    last_mask = trips_df['time_budget_min'].isna()
    trips_df.loc[last_mask, 'time_budget_min'] = (1440 - trips_df.loc[last_mask, 'depart_min']).clip(lower=30)
    trips_df = trips_df.drop(columns=['next_depart'])

    trips_df.to_csv(os.path.join(args.outdir, "trips_with_routes.csv"), index=False)
    print(f"Wrote trips_with_routes.csv with {len(trips_df)} trips")
    print(f"Wrote route_points.db with {routes_added} route alternatives")
    
    # =========================================================================
    # 4. Summary statistics
    # =========================================================================
    print(f"\n" + "="*60)
    print(f"GAMA DATA PREPARATION COMPLETE (MULTI-MODAL)")
    print(f"="*60)
    print(f"Output directory: {args.outdir}")
    print(f"Agents: {len(agents_df)}")
    print(f"Buildings: {len(buildings_df)}")
    print(f"Trips: {len(trips_df)}")
    print(f"Route alternatives in DB: {routes_added}")
    print(f"Average alternatives per trip: {routes_added / max(1, len(trips_df)):.2f}")
    print()
    print(f"Mode availability in trips:")
    print(f"  Car routes:  {trips_df['has_car_route'].sum()} ({100*trips_df['has_car_route'].mean():.1f}%)")
    print(f"  PT routes:   {trips_df['has_pt_route'].sum()} ({100*trips_df['has_pt_route'].mean():.1f}%)")
    print(f"  Bike routes: {trips_df['has_bike_route'].sum()} ({100*trips_df['has_bike_route'].mean():.1f}%)")
    print(f"  Foot routes: {trips_df['has_foot_route'].sum()} ({100*trips_df['has_foot_route'].mean():.1f}%)")
    print()
    print(f"Files created:")
    print(f"  - agents.csv (load at init)")
    print(f"  - buildings_simple.csv (load at init)")  
    print(f"  - trips_with_routes.csv (load at init, contains mode availability)")
    print(f"  - route_points.db (query on-demand by trip_id|mode)")
    print()
    print(f"GAMA route lookup format: trip_id|mode")
    print(f"  Example: SELECT * FROM route_points WHERE route_key = '12345|car' ORDER BY point_idx")
    print()
    print(f"Mode choice should be made in GAMA based on agent preferences!")
    print(f"="*60)


if __name__ == "__main__":
    main()



