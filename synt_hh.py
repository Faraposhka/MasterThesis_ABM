#!/usr/bin/env python3
"""
Synthesize Households & Assign Attributes - Step 2 of ABMobility Pipeline
==========================================================================

Claude prompt: "Create realistic synthetic households from individual persons, 
assign socioeconomic attributes (occupation, education, car ownership, mobility 
cards), and spatially assign workplaces using commute OD matrices and POI data."

This script:
1. Groups persons into households matching observed size distributions
2. Assigns person attributes: occupation, education, license, work-from-home
3. Assigns household attributes: cars, bikes, PT cards
4. Assigns workplaces using OD matrices and POI-enhanced building weights

Outputs:
- households.csv: household_id, size, n_cars, n_bikes, home_building_id
- people_with_household_and_attrs.csv: enriched person attributes  
- workplaces_assigned.csv: PID, workplace_building_id
- buildings_assigned.geojson: buildings with poi_count, nonresidential flags
"""
import argparse
import os
import re
import uuid
from collections import defaultdict

import geopandas as gpd
import numpy as np
import pandas as pd

# Configuration
TEEN_WORK_PROB = 0.05
VERY_YOUNG_CHILD_AGE = 5
RETIREMENT_AGE = 65
LICENSE_MIN_AGE = 17
UNIVERSITY_MIN_AGE = 21
HIGH_SCHOOL_MIN_AGE = 18
SECONDARY_MIN_AGE = 15

# ═══════════════════════════════════════════════════════════════════════════════
# Utility Functions  
# ═══════════════════════════════════════════════════════════════════════════════

def normalize_dict(d: dict) -> dict:
    """Claude prompt: "Normalize dictionary values to sum to 1.0 for probability sampling.\""""
    s = sum(d.values()) or 1.0
    return {k: float(v) / s for k, v in d.items()}


def sample_from_dict(d: dict, rng: np.random.Generator):
    """Claude prompt: "Sample a key from dictionary using values as weights.\""""
    cats = list(d.keys())
    probs = np.array([d[c] for c in cats], dtype=float)
    probs = probs / (probs.sum() or 1.0)
    return cats[int(rng.choice(len(cats), p=probs))]


def parse_age_group(age_group: str) -> tuple[int, int]:
    """
    Claude prompt: "Parse age group strings like '<18', '25-35', '65+' into 
    numeric ranges for age-aware attribute assignment."
    """
    s = str(age_group).strip()
    
    # <18
    if s.startswith('<'):
        return 0, int(s[1:]) - 1
    # 65+
    if '+' in s:
        return int(s.replace('+', '')), 120
    # 25-35
    if '-' in s or '–' in s or '—' in s:
        parts = re.split(r'[-–—]', s)
        return int(parts[0]), int(parts[1])
    # Single number
    if s.isdigit():
        v = int(s)
        return v, v
    
    return 18, 120  # Default adult


def is_child(age_group: str, threshold: int, rng: np.random.Generator) -> bool:
    """Probabilistically determine if person is a child based on age group."""
    lb, ub = parse_age_group(age_group)
    if ub < threshold:
        return True
    if lb >= threshold:
        return False
    # Partial overlap - use probability
    total = ub - lb + 1
    child_years = max(0, threshold - lb)
    prob = child_years / total if total > 0 else 0
    return rng.random() < prob


# ═══════════════════════════════════════════════════════════════════════════════
# Parse Input CSVs
# ═══════════════════════════════════════════════════════════════════════════════

def parse_household_stats(path: str) -> dict:
    """Parse municipality-level household statistics."""
    df = pd.read_csv(path, dtype={"gemeinde_id": str})
    
    muni_stats = {}
    for _, row in df.iterrows():
        muni_id = str(row["gemeinde_id"])
        indicator = str(row["indicator"]).strip()
        value = float(row["value"])
        
        if "person_hh" in indicator or "_person" in indicator:
            muni_stats.setdefault(muni_id, {}).setdefault("size_dist", {})[indicator] = value
        elif "kind" in indicator:
            muni_stats.setdefault(muni_id, {}).setdefault("kids_dist", {})[indicator] = value
    
    # Normalize distributions
    for muni_id in muni_stats:
        if "size_dist" in muni_stats[muni_id]:
            muni_stats[muni_id]["size_dist"] = normalize_dict(muni_stats[muni_id]["size_dist"])
    
    return muni_stats


def parse_mobility_stats(path: str) -> dict:
    """Parse regional mobility statistics."""
    df = pd.read_csv(path)
    region_cols = list(df.columns[2:])  # Skip indicator and category columns
    
    region_stats = {str(region): {} for region in region_cols}
    
    for _, row in df.iterrows():
        indicator = str(row.iloc[0]).strip()
        category = str(row.iloc[1]).strip()
        
        for region in region_cols:
            val = row[region]
            if pd.notna(val):
                region_stats[str(region)].setdefault(indicator, {})[category] = float(val)
    
    # Normalize distributions
    for region in region_stats:
        for indicator in region_stats[region]:
            region_stats[region][indicator] = normalize_dict(region_stats[region][indicator])
    
    return region_stats


def parse_commute_od(path: str) -> tuple[dict, dict]:
    """Parse commute origin-destination matrices."""
    df = pd.read_csv(path, dtype=str)
    df["anzahl"] = pd.to_numeric(df["anzahl"], errors="coerce").fillna(0.0)
    
    od_worker = {}
    od_student = {}
    
    for _, row in df.iterrows():
        typ = str(row["pendeltyp"])
        origin = str(row["wohnhort"])
        dest = str(row["arbeitsort"])
        count = float(row["anzahl"])
        
        if "Erwerb" in typ:  # Workers
            od_worker.setdefault(origin, {})[dest] = od_worker.get(origin, {}).get(dest, 0) + count
        if "Schul" in typ:  # Students
            od_student.setdefault(origin, {})[dest] = od_student.get(origin, {}).get(dest, 0) + count
    
    return od_worker, od_student


# ═══════════════════════════════════════════════════════════════════════════════
# POI Mapping
# ═══════════════════════════════════════════════════════════════════════════════

def map_pois_to_buildings(pois_path: str, buildings_gdf: gpd.GeoDataFrame):
    """
    Claude prompt: "Spatially join POIs (workplaces, shops, offices) to building  
    footprints to identify non-residential buildings for workplace assignment."
    """
    print(f"Loading POIs from {pois_path}")
    pois = gpd.read_file(pois_path)
    
    if pois.empty:
        buildings_gdf["poi_count"] = 0
        buildings_gdf["nonresidential"] = False
        return buildings_gdf
    
    # Reproject for accurate spatial operations
    pois = pois.to_crs("EPSG:3857")
    bld = buildings_gdf.to_crs("EPSG:3857").copy()
    
    # Spatial join
    joined = gpd.sjoin(pois, bld, how="left", predicate="within")
    
    # Count POIs per building
    poi_counts = joined.groupby("index_right").size().rename("poi_count")
    
    buildings_gdf["poi_count"] = buildings_gdf.index.map(poi_counts).fillna(0).astype(int)
    
    # Mark non-residential buildings
    nonres_tags = {"office", "industrial", "commercial", "retail", "warehouse"}
    if "building" in buildings_gdf.columns:
        buildings_gdf["nonresidential"] = buildings_gdf["building"].astype(str).str.lower().isin(nonres_tags)
    else:
        buildings_gdf["nonresidential"] = False
    
    return buildings_gdf


# ═══════════════════════════════════════════════════════════════════════════════
# Household Generation
# ═══════════════════════════════════════════════════════════════════════════════

def sample_household_sizes(size_dist: dict, total_people: int, rng: np.random.Generator) -> list[int]:
    """
    Claude prompt: "Generate household sizes matching observed distribution while 
    exactly consuming all persons in the population."
    """
    if not size_dist:
        size_dist = {"1": 0.33, "2": 0.34, "3": 0.18, "4": 0.1, "5+": 0.05}
    
    # Parse sizes from keys
    size_map = {}
    for key in size_dist:
        if "5" in str(key) or "+" in str(key) or "mehr" in str(key):
            size_map[key] = 5
        else:
            match = re.search(r"(\d+)", str(key))
            size_map[key] = int(match.group(1)) if match else 1
    
    # Sample sizes
    cats = list(size_dist.keys())
    probs = np.array([size_dist[c] for c in cats])
    probs = probs / probs.sum()
    
    sizes = []
    current_total = 0
    
    while current_total < total_people:
        idx = rng.choice(len(cats), p=probs)
        size = size_map[cats[idx]]
        sizes.append(size)
        current_total += size
    
    # Adjust last household to exact match
    if current_total > total_people:
        excess = current_total - total_people
        sizes[-1] = max(1, sizes[-1] - excess)
    
    return sizes


def allocate_households_to_buildings(hh_sizes: list[int], buildings_df: pd.DataFrame) -> list[dict]:
    """Allocate households to buildings based on assigned_pop."""
    households = []
    sizes_iter = iter(hh_sizes)
    current_size = next(sizes_iter, None)
    
    if "assigned_pop" not in buildings_df.columns:
        # Fallback: distribute evenly
        for size in hh_sizes:
            building_id = buildings_df.iloc[len(households) % len(buildings_df)]["id"]
            households.append({"building_id": str(building_id), "size": size})
        return households
    
    # Allocate based on building capacity
    for _, building in buildings_df.iterrows():
        if current_size is None:
            break
        
        capacity = int(building.get("assigned_pop", 0))
        building_id = str(building["id"])
        
        while capacity > 0 and current_size is not None:
            if current_size <= capacity:
                households.append({"building_id": building_id, "size": current_size})
                capacity -= current_size
                current_size = next(sizes_iter, None)
            else:
                households.append({"building_id": building_id, "size": capacity})
                current_size -= capacity
                capacity = 0
    
    return households


def assign_people_to_households(households: list[dict], people_df: pd.DataFrame, 
                                child_threshold: int, rng: np.random.Generator) -> dict:
    """Assign people to households, returning person_id -> household_id mapping."""
    people = people_df.reset_index(drop=True)
    
    # Separate children and adults
    child_flags = [is_child(ag, child_threshold, rng) for ag in people["age_group"]]
    child_indices = [i for i, c in enumerate(child_flags) if c]
    adult_indices = [i for i, c in enumerate(child_flags) if not c]
    
    person_to_hh = {}
    muni_id = people.iloc[0]["muni_id"] if len(people) > 0 else "unknown"
    
    for hh in households:
        size = hh["size"]
        hh_id = f"{muni_id}_{uuid.uuid4().hex[:8]}"
        hh["household_id"] = hh_id
        
        assigned = []
        
        # Prioritize having adults in households
        while len(assigned) < size and adult_indices:
            assigned.append(adult_indices.pop(0))
        
        # Fill remaining with children
        while len(assigned) < size and child_indices:
            assigned.append(child_indices.pop(0))
        
        # Map persons to household
        for idx in assigned:
            person_id = people.at[idx, "person_id"]
            person_to_hh[person_id] = hh_id
        
        hh["n_children"] = sum(1 for i in assigned if child_flags[i])
    
    # Handle unassigned people
    for idx in range(len(people)):
        person_id = people.at[idx, "person_id"]
        if person_id not in person_to_hh:
            fallback_hh_id = f"{muni_id}_{uuid.uuid4().hex[:8]}"
            households.append({
                "household_id": fallback_hh_id,
                "building_id": people.at[idx, "home_building_id"],
                "size": 1,
                "n_children": 1 if child_flags[idx] else 0
            })
            person_to_hh[person_id] = fallback_hh_id
    
    return person_to_hh


# ═══════════════════════════════════════════════════════════════════════════════
# Attribute Assignment
# ═══════════════════════════════════════════════════════════════════════════════

def sample_person_attributes(person_row, region_stats: dict, rng: np.random.Generator) -> dict:
    """
    Claude prompt: "Assign realistic socioeconomic attributes to persons based on age, 
    household composition, and regional statistics: occupation, education, license, 
    work-from-home status, transport modes."
    """
    lb, ub = parse_age_group(person_row["age_group"])
    approx_age = lb
    is_child_flag = person_row.get("is_child", False)
    
    # Default attributes
    attrs = {
        "occupation": "none",
        "education": "no data",
        "has_license": False,
        "has_pt_card": False,
        "pt_card_type": None,
        "has_bicycle": False,
        "bicycle_type": None,
        "availability_of_car": "never",
    }
    
    # Occupation (age-gated)
    if is_child_flag:
        if ub < VERY_YOUNG_CHILD_AGE:
            attrs["occupation"] = "none"
            attrs["education"] = "no yet"
        else:
            attrs["occupation"] = "studying"
            attrs["education"] = "obligatory school"
        
        if approx_age >= LICENSE_MIN_AGE:
            attrs["has_license"] = rng.random() < 0.15
    else:
        # Adults
        if approx_age >= 75:
            attrs["occupation"] = "pension" if rng.random() > 0.02 else "worker"
        elif approx_age >= RETIREMENT_AGE:
            attrs["occupation"] = "pension" if rng.random() > 0.12 else "worker"
        elif "Occupation" in region_stats:
            attrs["occupation"] = sample_from_dict(region_stats["Occupation"], rng)
        else:
            attrs["occupation"] = "worker"
        
        # Education
        if "Education level" in region_stats:
            edu = sample_from_dict(region_stats["Education level"], rng)
            # Age-appropriate education
            if approx_age < UNIVERSITY_MIN_AGE and edu == "university":
                edu = "high school"
            attrs["education"] = edu
        
        # License
        if approx_age >= LICENSE_MIN_AGE:
            if "posession of driving license" in region_stats:
                val = sample_from_dict(region_stats["posession of driving license"], rng)
                attrs["has_license"] = "yes" in str(val).lower()
            else:
                attrs["has_license"] = rng.random() < 0.79
    
    # PT card
    if attrs["occupation"] == "studying":
        attrs["has_pt_card"] = rng.random() < 0.40
        attrs["pt_card_type"] = "semester ticket" if attrs["has_pt_card"] else None
    elif approx_age >= 65:
        attrs["has_pt_card"] = rng.random() < 0.20
        attrs["pt_card_type"] = "senior discount" if attrs["has_pt_card"] else None
    
    # Bicycle
    if approx_age >= 3:
        attrs["has_bicycle"] = rng.random() < 0.60
        attrs["bicycle_type"] = "electric" if rng.random() < 0.15 else "normal"
    
    # Car availability
    if not is_child_flag and approx_age >= LICENSE_MIN_AGE:
        if attrs["has_license"]:
            attrs["availability_of_car"] = rng.choice(["all the time", "partially", "never"], 
                                                     p=[0.57, 0.23, 0.20])
    
    return attrs


# ═══════════════════════════════════════════════════════════════════════════════
# Workplace Assignment
# ═══════════════════════════════════════════════════════════════════════════════

def sample_destination(od_map: dict, origin: str, rng: np.random.Generator) -> str:
    """Sample destination municipality using OD flows."""
    origin_district = str(origin)[:3] if len(str(origin)) >= 5 else str(origin)
    
    if origin_district in od_map and sum(od_map[origin_district].values()) > 0:
        dests = list(od_map[origin_district].keys())
        probs = np.array(list(od_map[origin_district].values()))
        probs = probs / probs.sum()
        return str(rng.choice(dests, p=probs))
    
    return origin


def choose_workplace_building(buildings_df: pd.DataFrame, rng: np.random.Generator) -> str:
    """Choose a workplace building, preferring POI-backed buildings."""
    if buildings_df.empty:
        return None
    
    # Prefer POI-backed buildings
    if "poi_count" in buildings_df.columns:
        poi_buildings = buildings_df[buildings_df["poi_count"] > 0]
        if not poi_buildings.empty:
            weights = poi_buildings["poi_count"] * poi_buildings.get("capacity", 1)
            probs = weights / weights.sum()
            return str(rng.choice(poi_buildings["id"].values, p=probs))
    
    # Fallback to any building
    if "capacity" in buildings_df.columns:
        weights = buildings_df["capacity"]
        probs = weights / weights.sum()
        return str(rng.choice(buildings_df["id"].values, p=probs))
    
    return str(rng.choice(buildings_df["id"].values))


# ═══════════════════════════════════════════════════════════════════════════════
# Main
# ═══════════════════════════════════════════════════════════════════════════════

def main():
    parser = argparse.ArgumentParser(description="Synthesize households and assign attributes")
    parser.add_argument("--people", required=True)
    parser.add_argument("--buildings", required=True)
    parser.add_argument("--household_stats", required=True)
    parser.add_argument("--mobility_stats", required=True)
    parser.add_argument("--commute", required=True)
    parser.add_argument("--pois", required=False, help="Optional POI GeoJSON")
    parser.add_argument("--outdir", default="out_precompute")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--child_age_threshold", type=int, default=18)
    args = parser.parse_args()

    rng = np.random.default_rng(args.seed)
    os.makedirs(args.outdir, exist_ok=True)

    # Load data
    print("Loading input files...")
    people = pd.read_csv(args.people, dtype=str)
    buildings = gpd.read_file(args.buildings)
    
    # Detect columns
    muni_col = next((c for c in ["muni_id", "bezirk_id", "gemeinde_id"] if c in people.columns), None)
    home_col = next((c for c in ["home_building_id", "building_id"] if c in people.columns), None)
    
    if not muni_col or not home_col:
        raise ValueError("Could not detect required columns in people CSV")
    
    people = people.rename(columns={muni_col: "muni_id", home_col: "home_building_id"})
    
    if "id" not in buildings.columns:
        buildings["id"] = buildings.index
    buildings["id"] = buildings["id"].astype(str)
    
    # Parse statistics
    print("Parsing statistics...")
    muni_stats = parse_household_stats(args.household_stats)
    region_stats = parse_mobility_stats(args.mobility_stats)
    od_worker, od_student = parse_commute_od(args.commute)
    
    # Map POIs if provided
    if args.pois:
        buildings = map_pois_to_buildings(args.pois, buildings)
    else:
        buildings["poi_count"] = 0
        buildings["nonresidential"] = False
    
    # Process by municipality
    print("Generating households...")
    all_households = []
    person_to_hh = {}
    
    for muni_id in people["muni_id"].unique():
        print(f"  Processing {muni_id}...")
        muni_people = people[people["muni_id"] == muni_id].copy()
        muni_buildings = buildings[buildings.get("ref:at:gkz") == muni_id].copy()
        
        # Sample household sizes
        size_dist = muni_stats.get(muni_id, {}).get("size_dist")
        hh_sizes = sample_household_sizes(size_dist, len(muni_people), rng)
        
        # Allocate households
        households = allocate_households_to_buildings(hh_sizes, muni_buildings)
        
        # Assign people to households
        mapping = assign_people_to_households(households, muni_people, args.child_age_threshold, rng)
        
        all_households.extend(households)
        person_to_hh.update(mapping)
    
    # Create household DataFrame
    people["household_id"] = people["person_id"].map(person_to_hh)
    people["is_child"] = [is_child(ag, args.child_age_threshold, rng) for ag in people["age_group"]]
    
    households_df = pd.DataFrame(all_households)
    households_df["n_cars"] = [rng.choice([0, 1, 2], p=[0.2, 0.6, 0.2]) for _ in range(len(households_df))]
    
    # Sample person attributes
    print("Sampling person attributes...")
    region = "Salzburg"  # Simplified - could detect from muni_id
    attrs_list = []
    
    for _, person in people.iterrows():
        attrs = sample_person_attributes(person, region_stats.get(region, {}), rng)
        attrs_list.append(attrs)
    
    attrs_df = pd.DataFrame(attrs_list)
    people_final = pd.concat([people, attrs_df], axis=1)
    
    # Assign workplaces
    print("Assigning workplaces...")
    workplaces = []
    
    for _, person in people_final.iterrows():
        if person["occupation"] in ["worker", "studying"]:
            dest_muni = sample_destination(od_worker if person["occupation"] == "worker" else od_student,
                                          person["muni_id"], rng)
            dest_buildings = buildings[buildings.get("ref:at:gkz") == dest_muni]
            workplace = choose_workplace_building(dest_buildings, rng)
            workplaces.append({"PID": person["person_id"], "workplace_building_id": workplace})
    
    workplaces_df = pd.DataFrame(workplaces)
    
    # Save outputs
    print("Saving outputs...")
    households_df.to_csv(os.path.join(args.outdir, "households.csv"), index=False)
    people_final.to_csv(os.path.join(args.outdir, "people_with_household_and_attrs.csv"), index=False)
    workplaces_df.to_csv(os.path.join(args.outdir, "workplaces_assigned.csv"), index=False)
    buildings.to_file(os.path.join(args.outdir, "buildings_assigned.geojson"), driver="GeoJSON")
    
    print(f"Done! Wrote outputs to {args.outdir}")
    print(f"  {len(people_final)} persons in {len(households_df)} households")
    print(f"  {len(workplaces_df)} workplace assignments")


if __name__ == "__main__":
    main()
