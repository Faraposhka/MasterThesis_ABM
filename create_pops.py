#!/usr/bin/env python3
"""
Step 1. Create Synthetic Population 
This script assigns synthetic persons to buildings using a weighted probability approach:
  weight = raster_density × building_capacity

Outputs:
- people.csv: person_id, age_group, gender, home_building_id, bezirk_id
- buildings_assigned.geojson: buildings with assigned_pop count
"""
import argparse
import os
from math import ceil
import numpy as np
import pandas as pd
import geopandas as gpd
import rasterio


def create_capacity(row, flats_per_level=2.5, fallback_capacity=1):
    """
    Creates capacity values based upon the number of flats or estimate of the number of flats per level """
    try:
        flats = row.get("building:flats")
        if flats and int(flats) > 0:
            return int(flats)
    except (ValueError, TypeError):
        pass
    try:
        levels = row.get("building:levels")
        if levels and int(levels) > 0:
            return int(ceil(int(levels) * flats_per_level))
    except (ValueError, TypeError):
        pass
    
    return fallback_capacity


def sample_raster_at_points(raster_path, points):
    with rasterio.open(raster_path) as src:
        coords = [(pt.x, pt.y) for pt in points]
        samples = src.sample(coords)
        
        vals = [float(s[0]) if np.isfinite(float(s[0])) else 0.0 for s in samples]
    return np.array(vals, dtype=float)


def normalize_weights(weights):

    w = np.nan_to_num(weights, nan=0.0, posinf=0.0, neginf=0.0)
    w = np.maximum(w, 0)  # Clip negatives
    
    total = w.sum()
    if total < 1e-12:
        return np.ones_like(w) / max(len(w), 1)
    
    return w / total


def is_residential_building(row):#

    RESIDENTIAL = {'residential', 'apartments', 'house', 'terrace', 'detached',
                   'semidetached_house', 'row_house', 'bungalow', 'dormitory'}
    
    NON_RESIDENTIAL = {'commercial', 'industrial', 'retail', 'warehouse', 'kiosk',
                       'church', 'garage', 'shed', 'barn', 'greenhouse', 'office'}
    
    building_type = str(row.get("building", "")).strip().lower()
    
    if building_type in RESIDENTIAL:
        return True
    if building_type in NON_RESIDENTIAL:
        return False
    
    if building_type == "yes":
        has_flats = row.get("building:flats") not in (None, "")
        has_levels = row.get("building:levels") not in (None, "")
        has_residential_landuse = "residential" in str(row.get("landuse", "")).lower()
        return has_flats or has_levels or has_residential_landuse
    
    return False


def distribute_population(buildings_gdf, statcube_df, raster_path,
                         flats_per_level=2.5, vacancy_rate=0.0):

    
    # Filter to residential buildings and assign sequential IDs
    buildings = buildings_gdf.copy()
    original_count = len(buildings)
    buildings = buildings[buildings.apply(is_residential_building, axis=1)].reset_index(drop=True)
    
    buildings["id"] = buildings.index
    buildings["capacity"] = buildings.apply(lambda r: create_capacity(r, flats_per_level), axis=1)
    buildings["capacity"] = (buildings["capacity"] * (1 - vacancy_rate)).astype(int).clip(lower=0)
    
    centroids = buildings.geometry.centroid
    buildings["raster_density"] = sample_raster_at_points(raster_path, centroids)
    buildings["weight"] = buildings["raster_density"] * buildings["capacity"] + 1e-6

    people_records = []
    
    for muni, sc_group in statcube_df.groupby("bezirk_id"):
        """
        The function was created and a few times reedited through the usage of Claude.
        Prompt for creation of the function:
        I need the function that would assign the population with characteristics "gender" and "age_group"
        depending oon the total capacity of the buildings withhin the particular municipality.
        """
        sc_group = sc_group.copy()
        sc_group["number"] = pd.to_numeric(sc_group["number"], errors="coerce").fillna(0)
        total_pop = int(round(sc_group["number"].sum()))
        
        # Get buildings in this municipality
        muni_buildings = buildings[buildings.get("ref:at:gkz") == muni]
        if muni_buildings.empty:
            continue
        
        # Compute probability distribution and assign population
        probs = normalize_weights(muni_buildings["weight"].values)
        assigned_counts = np.random.multinomial(total_pop, probs)
        buildings.loc[muni_buildings.index, "assigned_pop"] = assigned_counts

        # Sample age/gender using CDF for efficiency
        demographics = sc_group[["gender", "age_group", "number"]].copy()
        demographics["prob"] = demographics["number"] / demographics["number"].sum()
        cdf = demographics["prob"].cumsum().values
        random_samples = np.random.rand(total_pop)
        indices = np.searchsorted(cdf, random_samples)
        sampled_demographics = demographics.reset_index(drop=True).iloc[indices][["gender", "age_group"]].to_numpy()

        # Allocate sampled persons to buildings
        person_id_base = len(people_records)
        person_idx = 0
        for building_idx, count in zip(muni_buildings.index, assigned_counts):
            building_id = buildings.at[building_idx, "id"]
            for _ in range(int(count)):
                if person_idx < total_pop:
                    gender, age_group = sampled_demographics[person_idx]
                    people_records.append({
                        "person_id": f"{muni}_{person_id_base + person_idx}",
                        "bezirk_id": muni,
                        "home_building_id": building_id,
                        "gender": gender,
                        "age_group": age_group
                    })
                    person_idx += 1

    buildings["assigned_pop"] = buildings.get("assigned_pop", pd.Series(0, index=buildings.index)).fillna(0).astype(int)
    people_df = pd.DataFrame(people_records)
    return buildings, people_df


def main():
    """This part was created with Claude, in order to create specifications for input and output files """
    parser = argparse.ArgumentParser()
    parser.add_argument("--buildings", required=True, help="Input buildings GeoJSON")
    parser.add_argument("--age_gender", required=True, help="Age/gender statistics CSV")
    parser.add_argument("--raster", required=True, help="Population density raster (TIF)")
    parser.add_argument("--out_people", default="out_precompute/people.csv")
    parser.add_argument("--out_buildings", default="out_precompute/buildings_assigned.geojson")
    args = parser.parse_args()

    os.makedirs(os.path.dirname(args.out_people) or ".", exist_ok=True)

    print("Loading input data...")
    buildings_gdf = gpd.read_file(args.buildings)
    statcube_df = pd.read_csv(args.age_gender, dtype={"bezirk_id": str})
    
    print("Distributing population...")
    buildings_assigned, people = distribute_population(buildings_gdf, statcube_df, args.raster)
    
    print("Saving outputs...")
    buildings_assigned.to_file(args.out_buildings, driver="GeoJSON")
    people.to_csv(args.out_people, index=False)
    print(f"Created {len(people):,} persons in {len(buildings_assigned):,} buildings")


if __name__ == "__main__":
    main()