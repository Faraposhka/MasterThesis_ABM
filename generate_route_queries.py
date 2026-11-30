#!/usr/bin/env python3
"""
Generate Route Queries - Step 3q of ABMobility Pipeline
========================================================

Claude prompt: "Deduplicate origin-destination pairs from trips, determining required 
transport modes per unique OD pair to minimize redundant routing API calls."

Creates route_queries.csv from trips.csv by:
1. Deduplicating OD pairs (rounded coordinates + time bins)
2. Determining required modes per person (car, bike, PT, foot)
3. Aggregating mode requirements per unique OD

Usage:
    python generate_route_queries.py --trips trips.csv --buildings building_snapped.json --output route_queries.csv
"""

import argparse
import json
import math
import os
import pandas as pd


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--trips", default="out_precompute/trips.csv")
    parser.add_argument("--buildings", default="out_precompute/building_snapped.json")
    parser.add_argument("--output", default="out_precompute/route_queries.csv")
    parser.add_argument("--time-bin", type=int, default=5)
    args = parser.parse_args()
    
    print(f"Loading trips from {args.trips}...")
    trips = pd.read_csv(args.trips, low_memory=False)
    print(f"Loaded {len(trips)} trips")
    
    print(f"Loading building coordinates from {args.buildings}...")
    with open(args.buildings, 'r') as f:
        building_snapped = json.load(f)
    geom_map = {str(k): (v[0], v[1]) for k, v in building_snapped.items()}
    print(f"Loaded {len(geom_map)} building coordinates")
    
    print("Deduplicating OD pairs...")
    seen = {}
    skipped_no_geom = 0
    skipped_same = 0
    
    for _, t in trips.iterrows():
        o = str(t["origin_building"])
        d = str(t["dest_building"])
        
        # Clean up IDs
        if o.endswith(".0"): o = o[:-2]
        if d.endswith(".0"): d = d[:-2]
        
        if o not in geom_map or d not in geom_map:
            skipped_no_geom += 1
            continue
        
        if o == d:
            skipped_same += 1
            continue
        
        try:
            depart_bin = int(math.floor(int(t["depart_min"]) / args.time_bin) * args.time_bin)
        except:
            depart_bin = 0
        
        ox, oy = geom_map[o]
        dx, dy = geom_map[d]
        
        # Key on rounded coords to collapse near-duplicates
        okey = (round(ox, 5), round(oy, 5))
        dkey = (round(dx, 5), round(dy, 5))
        key = (okey, dkey, depart_bin)
        
        # Determine modes
        modes = {"foot"}  # Everyone can walk
        
        if "n_cars" in t and pd.notna(t.get("n_cars")):
            try:
                if int(t.get("n_cars", 0)) > 0:
                    modes.add("car")
            except:
                pass
        if "availability_of_car" in t and pd.notna(t.get("availability_of_car")):
            av = str(t.get("availability_of_car", "")).strip().lower()
            if av not in ("never", "no", ""):
                modes.add("car")
        if "has_bicycle" in t and pd.notna(t.get("has_bicycle")):
            if str(t.get("has_bicycle")).strip().lower() in ("1", "true", "yes"):
                modes.add("bike")
        if "has_pt_card" in t and pd.notna(t.get("has_pt_card")):
            if str(t.get("has_pt_card")).strip().lower() in ("1", "true", "yes"):
                modes.add("pt")
        
        if key not in seen:
            day_type = t.get("day_type", "weekday")
            qid = f"q_{len(seen):08d}"
            seen[key] = {
                "query_id": qid,
                "origin_id": o,
                "dest_id": d,
                "origin_lon": ox,
                "origin_lat": oy,
                "dest_lon": dx,
                "dest_lat": dy,
                "depart_time_bin": depart_bin,
                "day_type": day_type,
                "required_modes": modes
            }
        else:
            seen[key]["required_modes"].update(modes)
    
    print(f"Skipped {skipped_no_geom} trips (no geometry), {skipped_same} trips (same origin/dest)")
    
    # Convert to DataFrame
    records = []
    for v in seen.values():
        rec = v.copy()
        rec["required_modes"] = sorted(list(rec["required_modes"]))
        records.append(rec)
    
    df = pd.DataFrame(records)
    df.to_csv(args.output, index=False)
    print(f"Wrote {len(df)} unique queries to {args.output}")
    
    # Stats
    has_car = df["required_modes"].apply(lambda x: "car" in x).sum()
    has_bike = df["required_modes"].apply(lambda x: "bike" in x).sum()
    has_pt = df["required_modes"].apply(lambda x: "pt" in x).sum()
    print(f"Mode coverage: car={has_car}, bike={has_bike}, pt={has_pt}, foot={len(df)}")


if __name__ == "__main__":
    main()
