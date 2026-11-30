#!/usr/bin/env python3
"""
ABMobility Master Pipeline Runner
==================================

Orchestrates the full data pipeline from raw inputs to GAMA-ready outputs,
with validation and inspection checkpoints after each step.

Pipeline Steps:
  1. create_pops.py      → Distribute population to buildings
  2. synt_hh.py          → Synthesize households, assign attributes & workplaces
  3. calculate_routes.py  → Match diaries, generate episodes & trips
  4a. fetch_osrm_routes   → Fetch car/bike/foot routes from OSRM
  4b. fetch_motis_routes  → Fetch public transit routes from MOTIS
  5. simplify_geometries  → Resample routes at temporal intervals
  6. filter_unrealistic   → Remove unrealistic routes (optional)
  7. prepare_gama         → Export GAMA-ready CSV files
  8. analyze (post-sim)   → Analyze GAMA simulation outputs

Usage:
    # Run full pipeline:
    python run_pipeline.py --all

    # Run from a specific step:
    python run_pipeline.py --from-step 4

    # Run only one step:
    python run_pipeline.py --step 2

    # Run with inspection pauses (interactive):
    python run_pipeline.py --all --inspect

    # Validate existing outputs without running:
    python run_pipeline.py --validate

    # Dry-run (show commands without executing):
    python run_pipeline.py --all --dry-run
"""

import argparse
import json
import logging
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("pipeline")

# ═══════════════════════════════════════════════════════════════════════════════
# Configuration
# ═══════════════════════════════════════════════════════════════════════════════

BASE_DIR = Path(__file__).parent
OUT_DIR = BASE_DIR / "out_precompute"
DATA_DIR = BASE_DIR / "data"
STAT_DIR = BASE_DIR / "stat_hh"
GAMA_DIR = BASE_DIR / "master_thesis" / "includes"

# Default arguments for each step (override with --extra-args)
DEFAULT_ARGS = {
    1: {
        "--buildings": str(DATA_DIR / "sbg_buildings.geojson"),
        "--age_gender": str(DATA_DIR / "sbg_age_gender.csv"),
        "--raster": str(DATA_DIR / "sbg_pop_density.tif"),
        "--out_people": str(OUT_DIR / "people.csv"),
        "--out_buildings": str(OUT_DIR / "buildings_assigned.geojson"),
        "--seed": "0",
    },
    2: {
        "--people": str(OUT_DIR / "people.csv"),
        "--buildings": str(OUT_DIR / "buildings_assigned.geojson"),
        "--household_stats": str(STAT_DIR / "household_data.csv"),
        "--mobility_stats": str(STAT_DIR / "mobility_data.csv"),
        "--commute": str(STAT_DIR / "commute_data.csv"),
        "--outdir": str(OUT_DIR),
        "--seed": "42",
    },
    3: {
        "--people": str(OUT_DIR / "people_with_household_and_attrs.csv"),
        "--hetus_people": str(DATA_DIR / "indfile_suf.csv"),
        "--diaries": str(DATA_DIR / "efile_suf.csv"),
        "--buildings": str(OUT_DIR / "buildings_assigned.geojson"),
        "--diary-meta": str(DATA_DIR / "ddfile_suf.csv"),
        "--outdir": str(OUT_DIR),
        "--seed": "42",
        "--skip-geometries": "",
        "--no-motis": "",
    },
    "3q": {
        "--trips": str(OUT_DIR / "trips.csv"),
        "--buildings": str(OUT_DIR / "building_snapped.json"),
        "--output": str(OUT_DIR / "route_queries.csv"),
    },
    "4a": {
        "--queries": str(OUT_DIR / "route_queries.csv"),
        "--output": str(OUT_DIR / "routes_geometry.db"),
    },
    "4b": {
        "--queries": str(OUT_DIR / "route_queries.csv"),
        "--output": str(OUT_DIR / "motis_routes.db"),
    },
    5: {
        "--routes-db": str(OUT_DIR / "routes_geometry.db"),
        "--geometry-db": str(OUT_DIR / "routes_geometry.db"),
        "--motis-db": str(OUT_DIR / "motis_routes.db"),
        "--output": str(OUT_DIR / "routes_simplified.db"),
    },
    6: {
        "--input": str(OUT_DIR / "routes_simplified.db"),
        "--output": str(OUT_DIR / "routes_filtered.db"),
    },
    7: {
        "--trips": str(OUT_DIR / "trips.csv"),
        "--persons": str(OUT_DIR / "persons_with_episodes.csv"),
        "--buildings": str(OUT_DIR / "building_snapped.json"),
        "--age-gender": str(DATA_DIR / "sbg_age_gender.csv"),
        "--simplified-db": str(OUT_DIR / "routes_filtered.db"),
        "--routes-geometry-db": str(OUT_DIR / "routes_geometry.db"),
        "--motis-db": str(OUT_DIR / "motis_routes.db"),
        "--queries": str(OUT_DIR / "route_queries.csv"),
        "--outdir": str(GAMA_DIR),
    },
}

STEP_SCRIPTS = {
    1:    "create_pops.py",
    2:    "synt_hh.py",
    3:    "calculate_routes.py",
    "3q": "generate_route_queries.py",
    "4a": "fetch_osrm_routes.py",
    "4b": "fetch_motis_routes.py",
    5:    "simplify_geometries.py",
    6:    "filter_unrealistic_routes.py",
    7:    "prepare_gama_optimized.py",
}

STEP_NAMES = {
    1:    "Create synthetic population",
    2:    "Synthesize households & assign attributes",
    3:    "Match diaries → episodes → trips (+ basic routing)",
    "3q": "Generate route queries from trips (shortcut)",
    "4a": "Fetch OSRM routes (car/bike/foot)",
    "4b": "Fetch MOTIS routes (public transit)",
    5:    "Simplify/resample route geometries",
    6:    "Filter unrealistic routes",
    7:    "Prepare GAMA model inputs",
}

# Order for --all execution
FULL_PIPELINE_ORDER = [1, 2, 3, "3q", "4a", "4b", 5, 6, 7]

# Intermediate files that can be deleted after downstream steps succeed
# key = step that CONSUMES the file, value = list of (file_path, producer_step)
INTERMEDIATE_FILES = {
    5: [
        # Step 5 consumes routes_geometry.db (4a), motis_routes.db (4b)
        (OUT_DIR / "routes_geometry.db", "4a"),
        (OUT_DIR / "motis_routes.db", "4b"),
    ],
}

# ═══════════════════════════════════════════════════════════════════════════════
# Utility functions
# ═══════════════════════════════════════════════════════════════════════════════

def check_server(url, label, timeout=3):
    """Check if a server is reachable. Returns True if up (even if it returns 4xx)."""
    try:
        req = urllib.request.Request(url, method="GET")
        urllib.request.urlopen(req, timeout=timeout)
        return True
    except urllib.error.HTTPError:
        # Server is up but returned 4xx/5xx (e.g. OSRM returns 400 on root)
        return True
    except (urllib.error.URLError, OSError):
        # Connection refused / unreachable — server is genuinely down
        return False


def check_routing_servers():
    """Check OSRM and MOTIS servers. Returns dict of service -> bool."""
    servers = {
        "OSRM car  (5000)": "http://localhost:5000",
        "OSRM bike (5002)": "http://localhost:5002",
        "OSRM foot (5001)": "http://localhost:5001",
        "MOTIS     (8080)": "http://localhost:8080",
    }
    status = {}
    for label, url in servers.items():
        up = check_server(url, label)
        status[label] = up
        sym = "UP" if up else "DOWN"
        print(f"  {label}: {sym}")
    return status


def _file_exists(path):
    return Path(path).exists()

def _csv_rows(path):
    """Count rows in a CSV (exclude header)."""
    try:
        import pandas as pd
        n = sum(1 for _ in open(path)) - 1
        return n
    except Exception:
        return -1

def _csv_cols(path):
    """Get column names from a CSV."""
    try:
        with open(path, 'r') as f:
            return f.readline().strip().split(',')
    except Exception:
        return []

def _db_count(path):
    """Count entries in a DiskCache SQLite DB."""
    try:
        conn = sqlite3.connect(path)
        n = conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
        conn.close()
        return n
    except Exception:
        return -1

def _file_size_mb(path):
    try:
        return os.path.getsize(path) / (1024 * 1024)
    except Exception:
        return 0.0


def validate_step(step_id) -> dict:
    """
    Validate outputs of a pipeline step. Returns dict with:
      ok: bool, messages: list[str], warnings: list[str]
    """
    msgs = []
    warns = []
    ok = True

    def check_file(path, desc, min_rows=None, required_cols=None):
        nonlocal ok
        p = Path(path)
        if not p.exists():
            msgs.append(f"  MISSING: {desc} ({p.name})")
            ok = False
            return False
        sz = _file_size_mb(path)
        msgs.append(f"  OK: {desc} ({p.name}, {sz:.1f} MB)")
        if p.suffix == '.csv':
            rows = _csv_rows(path)
            cols = _csv_cols(path)
            msgs.append(f"      {rows:,} rows, columns: {', '.join(cols[:8])}{'...' if len(cols)>8 else ''}")
            if min_rows and rows < min_rows:
                warns.append(f"  LOW ROW COUNT: {p.name} has {rows:,} rows (expected >= {min_rows:,})")
            if required_cols:
                missing = [c for c in required_cols if c not in cols]
                if missing:
                    warns.append(f"  MISSING COLUMNS in {p.name}: {missing}")
                    ok = False
        elif p.suffix == '.db':
            n = _db_count(path)
            if n >= 0:
                msgs.append(f"      {n:,} cache entries")
        elif p.suffix == '.json':
            try:
                with open(path) as f:
                    d = json.load(f)
                msgs.append(f"      {len(d):,} entries")
            except Exception:
                pass
        elif p.suffix == '.geojson':
            try:
                with open(path) as f:
                    d = json.load(f)
                n = len(d.get('features', []))
                msgs.append(f"      {n:,} features")
            except Exception:
                pass
        return True

    if step_id == 1:
        check_file(OUT_DIR / "people.csv", "Synthetic population",
                   min_rows=100000, required_cols=["person_id", "home_building_id", "gender", "age_group"])
        check_file(OUT_DIR / "buildings_assigned.geojson", "Buildings with assigned pop")

    elif step_id == 2:
        check_file(OUT_DIR / "households.csv", "Households",
                   min_rows=50000, required_cols=["household_id", "size"])
        check_file(OUT_DIR / "people_with_household_and_attrs.csv", "People with attributes",
                   min_rows=100000, required_cols=["person_id", "household_id", "has_license", "n_cars"])
        check_file(OUT_DIR / "workplaces_assigned.csv", "Workplace assignments",
                   required_cols=["PID", "workplace_building_id"])
        check_file(OUT_DIR / "buildings_assigned.geojson", "Buildings (updated)")

    elif step_id == 3:
        check_file(OUT_DIR / "persons_with_episodes.csv", "Person episodes",
                   min_rows=500000, required_cols=["PID", "start_min", "end_min", "building_id", "MACT_GR"])
        check_file(OUT_DIR / "trips.csv", "Trips",
                   min_rows=100000, required_cols=["person_id", "origin_building", "dest_building", "depart_min"])
        check_file(OUT_DIR / "building_snapped.json", "Building coordinate map")
        check_file(OUT_DIR / "route_queries.csv", "Route queries",
                   required_cols=["query_id", "origin_lon", "origin_lat", "dest_lon", "dest_lat"])

    elif step_id == "3q":
        check_file(OUT_DIR / "trips.csv", "Trips")
        check_file(OUT_DIR / "route_queries.csv", "Route queries")

    elif step_id == "4a":
        check_file(OUT_DIR / "routes_geometry.db", "OSRM route geometries")

    elif step_id == "4b":
        check_file(OUT_DIR / "motis_routes.db", "MOTIS PT routes")

    elif step_id == 5:
        check_file(OUT_DIR / "routes_simplified.db", "Simplified/resampled routes")

    elif step_id == 6:
        check_file(OUT_DIR / "routes_filtered.db", "Filtered routes")

    elif step_id == 7:
        check_file(GAMA_DIR / "agents.csv", "GAMA agents",
                   min_rows=10000, required_cols=["person_id", "home_building_id"])
        check_file(GAMA_DIR / "trips_with_routes.csv", "GAMA trips with routes",
                   min_rows=100000)
        check_file(GAMA_DIR / "buildings_simple.csv", "GAMA buildings",
                   required_cols=["id", "lon", "lat"])

    return {"ok": ok, "messages": msgs, "warnings": warns}


def validate_population_stats():
    """Deep inspection of synthetic population quality."""
    try:
        import pandas as pd
    except ImportError:
        print("WARNING: pandas not available for deep validation")
        return

    print("\n" + "=" * 70)
    print("POPULATION DEEP INSPECTION")
    print("=" * 70)

    ppl_path = OUT_DIR / "people_with_household_and_attrs.csv"
    if not ppl_path.exists():
        ppl_path = OUT_DIR / "people.csv"
    if not ppl_path.exists():
        print("  No population file found.")
        return

    df = pd.read_csv(ppl_path, low_memory=False)
    print(f"\n  Total persons: {len(df):,}")

    if "gender" in df.columns:
        print(f"\n  Gender distribution:")
        for g, cnt in df["gender"].value_counts().items():
            print(f"    {g}: {cnt:,} ({cnt/len(df)*100:.1f}%)")

    if "age_group" in df.columns:
        print(f"\n  Age group distribution:")
        for ag, cnt in df["age_group"].value_counts().sort_index().items():
            print(f"    {ag}: {cnt:,} ({cnt/len(df)*100:.1f}%)")

    if "has_license" in df.columns:
        lic = df["has_license"].sum()
        print(f"\n  Driving license: {lic:,} ({lic/len(df)*100:.1f}%)")

    if "n_cars" in df.columns:
        print(f"\n  Car ownership:")
        for nc, cnt in df["n_cars"].value_counts().sort_index().items():
            print(f"    {nc} cars: {cnt:,} ({cnt/len(df)*100:.1f}%)")

    if "has_pt_card" in df.columns:
        pt = df["has_pt_card"].sum()
        print(f"\n  PT card: {pt:,} ({pt/len(df)*100:.1f}%)")

    if "household_id" in df.columns:
        n_hh = df["household_id"].nunique()
        avg_size = len(df) / n_hh if n_hh > 0 else 0
        print(f"\n  Households: {n_hh:,}, avg size: {avg_size:.2f}")

    if "bezirk_id" in df.columns:
        print(f"\n  Population by district (top 10):")
        for bz, cnt in df["bezirk_id"].value_counts().head(10).items():
            print(f"    {bz}: {cnt:,}")


def validate_trips_stats():
    """Deep inspection of trip generation quality."""
    try:
        import pandas as pd
        import numpy as np
    except ImportError:
        return

    print("\n" + "=" * 70)
    print("TRIPS DEEP INSPECTION")
    print("=" * 70)

    trips_path = OUT_DIR / "trips.csv"
    if not trips_path.exists():
        print("  No trips.csv found.")
        return

    df = pd.read_csv(trips_path, low_memory=False)
    print(f"\n  Total trips: {len(df):,}")
    print(f"  Unique persons: {df['person_id'].nunique():,}")
    print(f"  Avg trips/person: {len(df)/df['person_id'].nunique():.1f}")

    if "depart_min" in df.columns and "arrive_min" in df.columns:
        df["duration_min"] = df["arrive_min"] - df["depart_min"]
        valid = df[df["duration_min"] > 0]
        print(f"\n  Trip duration (min): mean={valid['duration_min'].mean():.1f}, "
              f"median={valid['duration_min'].median():.0f}, "
              f"p95={valid['duration_min'].quantile(0.95):.0f}")

    if "activity_to" in df.columns:
        print(f"\n  Trips by destination activity:")
        act_map = {1: "Personal care", 2: "Work", 3: "Education",
                   4: "Housework", 5: "Family care", 6: "Leisure",
                   7: "Travel", 8: "Other/unspecified"}
        for act, cnt in df["activity_to"].value_counts().sort_index().items():
            label = act_map.get(int(act), str(act)) if pd.notna(act) else "unknown"
            print(f"    {label}: {cnt:,} ({cnt/len(df)*100:.1f}%)")

    if "day_type" in df.columns:
        print(f"\n  By day type:")
        for dt, cnt in df["day_type"].value_counts().items():
            print(f"    {dt}: {cnt:,} ({cnt/len(df)*100:.1f}%)")

    # Departure time distribution
    if "depart_min" in df.columns:
        df["depart_hour"] = df["depart_min"] // 60
        print(f"\n  Peak departure hours:")
        top_hours = df["depart_hour"].value_counts().sort_index()
        for h in range(24):
            cnt = top_hours.get(h, 0)
            bar = "#" * int(cnt / top_hours.max() * 40)
            print(f"    {h:02d}:00  {cnt:>7,}  {bar}")


def validate_routes_stats():
    """Deep inspection of route coverage and quality."""
    print("\n" + "=" * 70)
    print("ROUTES DEEP INSPECTION")
    print("=" * 70)

    for db_name in ["routes_simplified.db", "routes_geometry.db", "motis_routes.db", "routes_filtered.db"]:
        db_path = OUT_DIR / db_name
        if db_path.exists():
            n = _db_count(str(db_path))
            sz = _file_size_mb(str(db_path))
            print(f"\n  {db_name}: {n:,} entries ({sz:.1f} MB)")

            # Sample a few keys to show format
            try:
                conn = sqlite3.connect(str(db_path))
                rows = conn.execute("SELECT k FROM cache LIMIT 5").fetchall()
                conn.close()
                if rows:
                    print(f"    Sample keys: {[r[0] for r in rows]}")
            except Exception:
                pass

    queries_path = OUT_DIR / "route_queries.csv"
    if queries_path.exists():
        try:
            import pandas as pd
            q = pd.read_csv(queries_path)
            print(f"\n  Route queries: {len(q):,}")
            if "required_modes" in q.columns:
                print(f"    With modes specified: {q['required_modes'].notna().sum():,}")
        except Exception:
            pass


# ═══════════════════════════════════════════════════════════════════════════════
# Pipeline execution
# ═══════════════════════════════════════════════════════════════════════════════

def build_command(step_id, extra_args=None):
    """Build the command line for a pipeline step."""
    script = STEP_SCRIPTS.get(step_id)
    if not script:
        return None

    cmd = [sys.executable, str(BASE_DIR / script)]

    # Add default args
    defaults = DEFAULT_ARGS.get(step_id, {})
    for k, v in defaults.items():
        cmd.append(k)
        if v:  # skip empty string values (flags like --skip-geometries)
            cmd.append(v)

    # Add extra args
    if extra_args:
        cmd.extend(extra_args)

    return cmd


def run_step(step_id, dry_run=False, inspect=False, extra_args=None):
    """Run a single pipeline step."""
    name = STEP_NAMES.get(step_id, f"Step {step_id}")
    script = STEP_SCRIPTS.get(step_id)

    print("\n" + "=" * 70)
    print(f"STEP {step_id}: {name}")
    print(f"Script: {script}")
    print("=" * 70)

    cmd = build_command(step_id, extra_args)
    if not cmd:
        print(f"ERROR: Unknown step: {step_id}")
        return False

    print(f"Command: {' '.join(cmd)}\n")

    if dry_run:
        print("  [DRY RUN - skipping execution]")
        return True

    # Check that script exists
    if not (BASE_DIR / script).exists():
        print(f"ERROR: Script not found: {script}")
        return False

    start = time.time()
    try:
        result = subprocess.run(cmd, cwd=str(BASE_DIR), check=False)
        elapsed = time.time() - start
        print(f"\n  Completed in {elapsed:.0f}s (exit code {result.returncode})")

        if result.returncode != 0:
            print(f"ERROR: Step {step_id, result.returncode} failed with exit code %d")
            return False

    except KeyboardInterrupt:
        print("WARNING: Step interrupted by user")
        return False
    except Exception as e:
        print(f"ERROR: Step {step_id, e} failed: {step_id, e}")
        return False

    # Validate outputs
    print("\n--- Validation ---")
    val = validate_step(step_id)
    for m in val["messages"]:
        print(m)
    for w in val["warnings"]:
        print(f"  WARNING: {w}")

    if not val["ok"]:
        print(f"ERROR: Validation FAILED for step {step_id}")
        return False

    # Quick sanity check (always runs, lightweight)
    _quick_sanity_check(step_id)

    # Interactive inspection pause
    if inspect:
        print("\n--- Inspection Point ---")
        if step_id == 1:
            validate_population_stats()
        elif step_id == 2:
            validate_population_stats()
        elif step_id == 3:
            validate_trips_stats()
        elif step_id in (5, 6, "4a", "4b"):
            validate_routes_stats()

        resp = input("\nContinue to next step? [Y/n/inspect] ").strip().lower()
        if resp == "n":
            print("Pipeline paused. Re-run with --from-step to continue.")
            return False
        elif resp == "inspect":
            validate_population_stats()
            validate_trips_stats()
            validate_routes_stats()
            resp2 = input("\nContinue? [Y/n] ").strip().lower()
            if resp2 == "n":
                return False

    return True


def _quick_sanity_check(step_id):
    """Lightweight sanity check after each step — prints key numbers."""
    try:
        import pandas as pd
    except ImportError:
        return

    print("\n--- Quick Sanity Check ---")

    if step_id == 1:
        p = OUT_DIR / "people.csv"
        if p.exists():
            df = pd.read_csv(p, usecols=["person_id", "gender", "age_group", "home_building_id"],
                             low_memory=False)
            n_m = (df["gender"] == "male").sum() if "gender" in df.columns else 0
            n_f = (df["gender"] == "female").sum() if "gender" in df.columns else 0
            n_bld = df["home_building_id"].nunique() if "home_building_id" in df.columns else 0
            print(f"  Persons: {len(df):,}  (male {n_m:,}, female {n_f:,})")
            print(f"  Spread across {n_bld:,} buildings")
            if len(df) < 200_000 or len(df) > 500_000:
                print(f"  ⚠ Population count outside expected 200k–500k range")

    elif step_id == 2:
        hh = OUT_DIR / "households.csv"
        pw = OUT_DIR / "people_with_household_and_attrs.csv"
        if hh.exists() and pw.exists():
            h = pd.read_csv(hh, usecols=["household_id", "size", "n_cars"], low_memory=False)
            pf = pd.read_csv(pw, usecols=["person_id", "household_id", "has_license"], low_memory=False)
            print(f"  Households: {len(h):,}  (avg size {h['size'].mean():.2f}, "
                  f"avg cars {h['n_cars'].mean():.2f})")
            print(f"  Persons with attributes: {len(pf):,}  "
                  f"(license rate {pf['has_license'].mean()*100:.1f}%)")
            orphan = pf[~pf["household_id"].isin(h["household_id"])]
            if len(orphan):
                print(f"  ⚠ {len(orphan):,} persons without a valid household!")

    elif step_id == 3:
        ep = OUT_DIR / "persons_with_episodes.csv"
        tr = OUT_DIR / "trips.csv"
        if ep.exists() and tr.exists():
            # read only needed columns for speed
            edf = pd.read_csv(ep, usecols=["PID"], low_memory=False)
            tdf = pd.read_csv(tr, usecols=["person_id", "depart_min", "arrive_min"],
                              low_memory=False)
            avg_trips = len(tdf) / tdf["person_id"].nunique() if tdf["person_id"].nunique() else 0
            tdf["dur"] = tdf["arrive_min"] - tdf["depart_min"]
            neg = (tdf["dur"] < 0).sum()
            print(f"  Episodes: {len(edf):,}  for {edf['PID'].nunique():,} persons")
            print(f"  Trips: {len(tdf):,}  ({avg_trips:.1f} trips/person, "
                  f"median duration {tdf['dur'].median():.0f} min)")
            if neg:
                print(f"  ⚠ {neg:,} trips with negative duration!")

    elif step_id == "3q":
        rq = OUT_DIR / "route_queries.csv"
        tr = OUT_DIR / "trips.csv"
        if rq.exists() and tr.exists():
            n_q = sum(1 for _ in open(rq)) - 1
            n_t = sum(1 for _ in open(tr)) - 1
            ratio = n_q / n_t if n_t else 0
            print(f"  Route queries: {n_q:,}  from {n_t:,} trips  (dedup ratio {ratio:.3f})")

    elif step_id in ("4a", "4b", 5, 6):
        for db_name in ["routes_cache.db", "routes_geometry.db", "motis_routes.db",
                        "routes_simplified.db", "routes_filtered.db"]:
            db_path = OUT_DIR / db_name
            if db_path.exists():
                n = _db_count(str(db_path))
                sz = _file_size_mb(str(db_path))
                print(f"  {db_name}: {n:,} entries ({sz:.1f} MB)")

    elif step_id == 7:
        ag = GAMA_DIR / "agents.csv"
        tw = GAMA_DIR / "trips_with_routes.csv"
        if ag.exists():
            n = sum(1 for _ in open(ag)) - 1
            print(f"  GAMA agents: {n:,}")
        if tw.exists():
            n = sum(1 for _ in open(tw)) - 1
            print(f"  GAMA trips_with_routes: {n:,}")


def cleanup_intermediates(completed_step):
    """Delete intermediate files once their consumer step has completed."""
    files = INTERMEDIATE_FILES.get(completed_step, [])
    for fpath, producer in files:
        if fpath.exists():
            sz = _file_size_mb(str(fpath))
            print(f"  Cleaning up {fpath.name} ({sz:.0f} MB) — produced by step {producer}, consumed by step {completed_step}")
            try:
                fpath.unlink()
            except Exception as e:
                print(f"WARNING: Failed to delete {fpath, e}: {fpath, e}")


# ═══════════════════════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(
        description="ABMobility Pipeline Runner",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Steps:
  1   Create synthetic population
  2   Synthesize households & assign attributes  
  3   Match diaries, generate episodes & trips
  3q  Generate route queries from trips (shortcut)
  4a  Fetch OSRM routes (car/bike/foot)
  4b  Fetch MOTIS routes (public transit)
  5   Simplify/resample route geometries
  6   Filter unrealistic routes
  7   Prepare GAMA model inputs

Examples:
  python run_pipeline.py --all --inspect
  python run_pipeline.py --from-step 4a
  python run_pipeline.py --step 2 --step 3
  python run_pipeline.py --validate
        """,
    )

    group = parser.add_mutually_exclusive_group()
    group.add_argument("--all", action="store_true", help="Run full pipeline (steps 1-7)")
    group.add_argument("--step", action="append", help="Run specific step(s). Can repeat.")
    group.add_argument("--from-step", help="Run from this step onward")
    group.add_argument("--validate", action="store_true", help="Validate existing outputs only")
    group.add_argument("--inspect-all", action="store_true", help="Run deep inspection of all outputs")

    parser.add_argument("--dry-run", action="store_true", help="Show commands without executing")
    parser.add_argument("--inspect", action="store_true", help="Pause after each step for inspection")
    parser.add_argument("--skip-routing-servers", action="store_true",
                        help="Skip steps 4a/4b (OSRM/MOTIS) if servers are not running")
    parser.add_argument("--extra-args", nargs=argparse.REMAINDER,
                        help="Extra arguments passed to the current step script")

    args = parser.parse_args()

    # Ensure output directory exists
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    if args.validate:
        print("=" * 70)
        print("VALIDATING ALL PIPELINE OUTPUTS")
        print("=" * 70)
        all_ok = True
        for step_id in FULL_PIPELINE_ORDER:
            name = STEP_NAMES.get(step_id, str(step_id))
            print(f"\n--- Step {step_id}: {name} ---")
            val = validate_step(step_id)
            for m in val["messages"]:
                print(m)
            for w in val["warnings"]:
                print(f"  WARNING: {w}")
            if not val["ok"]:
                all_ok = False
        print("\n" + ("ALL OUTPUTS VALID" if all_ok else "SOME OUTPUTS MISSING OR INVALID"))
        return 0 if all_ok else 1

    if args.inspect_all:
        validate_population_stats()
        validate_trips_stats()
        validate_routes_stats()
        return 0

    # Determine which steps to run
    steps_to_run = []
    if args.all:
        steps_to_run = list(FULL_PIPELINE_ORDER)
    elif args.step:
        for s in args.step:
            try:
                steps_to_run.append(int(s))
            except ValueError:
                steps_to_run.append(s)
    elif args.from_step:
        try:
            start = int(args.from_step)
        except ValueError:
            start = args.from_step
        found = False
        for s in FULL_PIPELINE_ORDER:
            if s == start:
                found = True
            if found:
                steps_to_run.append(s)
        if not found:
            print(f"ERROR: Unknown step: {args.from_step}")
            return 1
    else:
        parser.print_help()
        return 0

    # Filter out routing servers if requested
    if args.skip_routing_servers:
        steps_to_run = [s for s in steps_to_run if s not in ("4a", "4b")]

    print("=" * 70)
    print("ABMobility Pipeline")
    print("=" * 70)
    print(f"Steps to run: {steps_to_run}")
    if args.dry_run:
        print("MODE: Dry run (no execution)")
    if args.inspect:
        print("MODE: Interactive inspection enabled")
    print()

    # Pre-flight: check routing servers if routing steps are in the plan
    routing_steps = {"4a", "4b", 3}  # step 3 with OSRM needs servers too
    needs_routing = any(s in routing_steps for s in steps_to_run)
    if needs_routing and not args.dry_run:
        print("--- Routing Server Check ---")
        srv = check_routing_servers()
        osrm_up = all(v for k, v in srv.items() if "OSRM" in k)
        motis_up = any(v for k, v in srv.items() if "MOTIS" in k)
        if not osrm_up and any(s in (3, "4a") for s in steps_to_run):
            print("ERROR: OSRM servers are down — steps 3 and 4a require them.")
            print("ERROR: Start OSRM on ports 5000/5001/5002 and re-run.")
            return 1
        if not motis_up and "4b" in steps_to_run:
            print("ERROR: MOTIS is down — step 4b requires it on port 8080.")
            print("ERROR: Start MOTIS and re-run, or use --skip-routing-servers.")
            return 1
        print()

    failed = False
    for step_id in steps_to_run:
        success = run_step(
            step_id,
            dry_run=args.dry_run,
            inspect=args.inspect,
            extra_args=args.extra_args,
        )
        if not success:
            print(f"ERROR: Pipeline stopped at step {step_id}")
            failed = True
            break

        # Clean up intermediate files once their consumer succeeds
        if not args.dry_run:
            cleanup_intermediates(step_id)

    if not failed:
        print("\n" + "=" * 70)
        print("PIPELINE COMPLETE")
        print("=" * 70)

        if not args.dry_run:
            print("\nFinal validation:")
            for step_id in steps_to_run:
                val = validate_step(step_id)
                status = "OK" if val["ok"] else "FAIL"
                name = STEP_NAMES.get(step_id, str(step_id))
                print(f"  [{status}] Step {step_id}: {name}")

    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
