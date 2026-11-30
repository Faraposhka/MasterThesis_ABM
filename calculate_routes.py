#!/usr/bin/env python3
"""
Calculate Routes - Step 3 of ABMobility Pipeline  
=================================================

Claude prompt: "Match synthetic persons to HETUS time-use diaries with hierarchical filtering 
(age/occupation/household), assign activities to buildings, generate trips between episodes, 
precompute multimodal routes from OSRM (car/bike/foot) and MOTIS (PT)."

Inputs (CLI args):
 - --people: synthetic population CSV (person_id, household_id, home_building_id, muni_id, age_group, n_cars, has_pt_card, has_bicycle)
 - --hetus_people: HETUS people metadata CSV (HID, PID, IND2, INDC3, HHC1, WGHT2)
 - --diaries: HETUS diary CSV (HID, PID, DIARY, TIMESLOT, MACT_GR/MACT, WHERE, WGHT2)
 - --buildings: buildings GeoJSON (polygons)
 - --pois: optional POI GeoJSON
 - --osrm-car, --osrm-bike, --osrm-foot: OSRM service URLs (e.g. http://localhost:5000)
 - --motis: MOTIS HTTP wrapper URL (e.g. http://localhost:8080)
 - --date: reference date YYYY-MM-DD for timestamps
 - --tz: timezone (e.g. Europe/Vienna)
 - --time-bin: minutes for time-binning PT queries (default 60)
 - --outdir: output directory (default ./out)
 - --seed: RNG seed

Outputs (in outdir):
 - persons_with_episodes.csv
 - trips.csv
 - route_queries.csv
 - routes_multimodal.geojson
 - routes_cache.json

Dependencies: pandas, geopandas, numpy, requests, shapely, aiohttp
"""

from __future__ import annotations
import argparse
import json
import math
import os
import time
import logging
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Optional, Tuple, Dict, Any, List
import threading

import asyncio
import aiohttp
import sqlite3
import concurrent.futures
import re

import pandas as pd
import numpy as np
import geopandas as gpd
import requests
from urllib.parse import urlencode
from shapely.geometry import Point, LineString
from pipeline_utils import DiskCache, decode_polyline

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("synth_sched")

# lightweight caches to speed repeated candidate lookups
POI_BUILDING_TOKEN_INDEX: Dict[str, set] = {}
CAND_CACHE: Dict[Tuple, List[str]] = {}
DISTRICT_BUILDINGS_CACHE: Dict[str, gpd.GeoDataFrame] = {}  # Pre-computed buildings by district

# ---------------------------
# Utilities
# ---------------------------
def timeslot_to_minutes(timeslot: int) -> int:
    return 4 * 60 + (int(timeslot) - 1) * 10

def ensure_dir(d):
    os.makedirs(d, exist_ok=True)

def normalize_str_map(s):
    return str(s).strip() if pd.notna(s) else ""

SEM = asyncio.Semaphore(20)


def read_people(path, **kwargs):
    """Read CSV with flexible delimiter detection and column name cleaning."""
    for sep in (';', ',', None):
        try:
            df = pd.read_csv(path, sep=sep, engine='python' if sep is None else 'c', **kwargs)
            df.columns = [str(c).strip().replace('\ufeff', '') for c in df.columns]
            return df
        except Exception:
            continue
    return pd.DataFrame()


def run_coro_sync(coro):
    """Run async coroutine from synchronous code."""
    try:
        loop = asyncio.get_running_loop()
        if loop.is_running():
            # Run in thread with new loop
            def _run():
                new_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(new_loop)
                try:
                    return new_loop.run_until_complete(coro)
                finally:
                    new_loop.close()
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as ex:
                return ex.submit(_run).result()
    except RuntimeError:
        pass
    return asyncio.run(coro)


# ---------------------------
# Diary collapse & HETUS index
# ---------------------------
def collapse_diary_to_episodes(diary_df: pd.DataFrame) -> pd.DataFrame:
    """Claude prompt: 'Collapse HETUS 10-minute timeslot diary data into continuous episodes.
    Group consecutive timeslots with same MACT_GR/WHERE codes, convert to minute-based intervals.'
    """
    diary_df = diary_df.sort_values(["HID", "PID", "DIARY", "TIMESLOT"])
    rows = []
    for (hid, pid, d), grp in diary_df.groupby(["HID", "PID", "DIARY"]):
        prev_act = None
        prev_where = None
        start_slot = None
        prev_row = None
        for _, r in grp.iterrows():
            slot = int(r["TIMESLOT"])
            act = r.get("MACT_GR", r.get("MACT"))
            where = r.get("WHERE", None)
            if prev_act is None:
                prev_act, prev_where, start_slot = act, where, slot
                prev_row = r
                continue
            if act == prev_act and where == prev_where:
                prev_row = r
                continue
            end_slot = slot - 1
            rows.append({
                "HID": str(hid), "PID": str(pid), "DIARY": str(d),
                "start_slot": start_slot, "end_slot": end_slot,
                "start_min": timeslot_to_minutes(start_slot),
                "end_min": timeslot_to_minutes(end_slot) + 9,
                "MACT_GR": prev_act, "WHERE": prev_where,
                "WGHT2": float(prev_row.get("WGHT2", 1.0))
            })
            prev_act, prev_where, start_slot = act, where, slot
            prev_row = r
        if prev_act is not None:
            rows.append({
                "HID": str(hid), "PID": str(pid), "DIARY": str(d),
                "start_slot": start_slot, "end_slot": int(prev_row["TIMESLOT"]),
                "start_min": timeslot_to_minutes(start_slot),
                "end_min": timeslot_to_minutes(int(prev_row["TIMESLOT"])) + 9,
                "MACT_GR": prev_act, "WHERE": prev_where,
                "WGHT2": float(prev_row.get("WGHT2", 1.0))
            })
    return pd.DataFrame(rows)

def hetus_person_to_key(meta_row: pd.Series):
    """Claude prompt: 'Extract HETUS person attributes for diary matching: age band (IND2),
    gender (IND1), household size (HHC1), employment status (IND18), work time (IND11),
    education (INDC7_2), professional status (INDC6), PT card possession.'
    """
    age_band = normalize_str_map(meta_row.get("IND2", meta_row.get("age_group", "unk")))
    gender = normalize_str_map(meta_row.get("IND1", "unk"))  # 1=male, 2=female
    hh_size = normalize_str_map(meta_row.get("HHC1", meta_row.get("household_size", "unk")))
    
    # Employment status (IND18 - main source of livelihood)
    employment = normalize_str_map(meta_row.get("IND18", "unk"))
    # Map to broader categories: employed(10), unemployed(20), retired(30), student(50), homemaker(60), other
    
    # Full-time vs part-time (IND11)
    work_time = normalize_str_map(meta_row.get("IND11", "unk"))  # 1=fulltime, 2=parttime, -1=filter
    
    # Education level (INDC7_2)
    education = normalize_str_map(meta_row.get("INDC7_2", "unk"))
    
    # Professional status (INDC6)
    prof_status = normalize_str_map(meta_row.get("INDC6", meta_row.get("INDC3", meta_row.get("INDC5", "unk"))))
    
    # PT card possession
    has_pt = False
    for c in ("posession of a time or discount card for PT", "posession_of_pt_card", "has_pt_card", "IND_PT"):
        if c in meta_row.index:
            v = meta_row.get(c)
            if pd.notna(v) and str(v).strip() not in ("0", "-9", "-1", "", "2", "no", "false"):
                has_pt = True
            break
    
    return {
        "age_band": age_band,
        "gender": gender,
        "hh_size": hh_size,
        "employment": employment,
        "work_time": work_time,
        "education": education,
        "prof_status": prof_status,
        "has_pt": has_pt
    }

def build_diary_index_with_meta(episodes_df: pd.DataFrame, hetus_people_meta: Optional[pd.DataFrame], diary_meta: Optional[pd.DataFrame] = None) -> Dict:
    """Claude prompt: 'Build hierarchical diary index for efficient matching. Keys ordered by
    specificity: (age,gender,employment,hh,diary) → (age,gender,employment,diary) → ... → (diary).
    Include WGHT2 sampling weights and weekend flags from DDV1A column.'
    """
    meta_index = {}
    if hetus_people_meta is not None:
        for _, r in hetus_people_meta.iterrows():
            hid = str(r.get("HID", r.get("hid", "")))
            pid = str(r.get("PID", r.get("pid", "")))
            meta_index[(hid, pid)] = r
    # build diary meta map (weekday/weekend) keyed by (HID,PID,DIARY)
    diary_meta_map = {}
    if diary_meta is not None:
        for _, r in diary_meta.iterrows():
            hid = str(r.get("HID", r.get("hid", "")))
            pid = str(r.get("PID", r.get("pid", "")))
            diary = str(r.get("DIARY", r.get("diary", "")))
            ddv1a = str(r.get("DDV1A", "")).strip()
            diary_meta_map[(hid, pid, diary)] = (ddv1a == '2')

    diary_groups = defaultdict(list)
    for (hid, pid, d), grp in episodes_df.groupby(["HID", "PID", "DIARY"]):
        meta_row = meta_index.get((str(hid), str(pid)))
        default_attrs = {"age_band":"unk","gender":"unk","hh_size":"unk","employment":"unk","work_time":"unk","education":"unk","prof_status":"unk","has_pt":False}
        attrs = hetus_person_to_key(meta_row) if meta_row is not None else default_attrs
        try:
            w = float(grp.iloc[0].get("WGHT2", 1.0))
            if w <= 0: w = 1.0
        except Exception:
            w = 1.0
        is_weekend = diary_meta_map.get((str(hid), str(pid), str(d)), None)
        diary_entry = {"hid": str(hid), "pid": str(pid), "diary": str(d), "episodes": grp.copy(), "wg": w, "attrs": attrs, "is_weekend": is_weekend}
        diary_index = str(d)
        # Hierarchical matching keys (specific→general): age+gender+employment+hh, age+gender+employment, age+gender+hh, age+employment, age+gender, age+hh, age, diary
        a, g, e, h = attrs["age_band"], attrs["gender"], attrs["employment"], attrs["hh_size"]
        keys = [(a,g,e,h,diary_index), (a,g,e,diary_index), (a,g,h,diary_index), (a,e,diary_index), (a,g,diary_index), (a,h,diary_index), (a,diary_index), (diary_index,)]
        
        for k in keys:
            diary_groups[k].append(diary_entry)
    return diary_groups

# Mapping tables: synthetic person attributes → HETUS numeric codes (Austrian HETUS 2021/22)
_SYNTH_AGE_TO_HETUS_IND2 = {"<4":"1", "5—9":"1", "10—14":"1", "15—19":"2", "20—24":"3", "25—29":"4", "30—34":"5", "35—39":"6", "40—44":"7", "45—49":"8", "50—54":"9", "55—59":"10", "60—64":"11", "65—69":"12", "70—74":"13", "75—79":"14", "80—84":"14", "85—89":"14", "90—94":"14", "95+":"14"}
for _k, _v in list(_SYNTH_AGE_TO_HETUS_IND2.items()):
    _SYNTH_AGE_TO_HETUS_IND2[_k.replace("\u2014", "-")] = _v; _SYNTH_AGE_TO_HETUS_IND2[_k.replace("\u2014", "\u2013")] = _v
_SYNTH_GENDER_TO_HETUS = {"male":"1", "female":"2", "m":"1", "f":"2"}
_SYNTH_OCC_TO_HETUS_IND18 = {"worker":"10", "civil_service":"10", "farmer":"10", "self-employed":"10", "job_seek":"20", "pension":"30", "in_care":"40", "studying":"50", "vocational studying":"50", "work_in_houseold":"60", "none":"-1", "no data":"80"}


def _map_synth_to_hetus(person_row) -> dict:
    """Convert synthetic person attributes to HETUS code strings for diary matching."""
    raw_age = str(person_row.get("age_group", person_row.get("IND2", "unk"))).strip()
    raw_gender = str(person_row.get("gender", person_row.get("IND1", "unk"))).strip()
    raw_occ = str(person_row.get("occupation", person_row.get("employment",
                  person_row.get("IND18", "unk")))).strip()
    raw_hh = person_row.get("household_size", person_row.get("HHC1", ""))
    hh = str(raw_hh).strip() if pd.notna(raw_hh) and str(raw_hh).strip() not in ("", "nan") else ""

    age = _SYNTH_AGE_TO_HETUS_IND2.get(raw_age, raw_age)
    gender = _SYNTH_GENDER_TO_HETUS.get(raw_gender.lower(), raw_gender)
    employment = _SYNTH_OCC_TO_HETUS_IND18.get(raw_occ, raw_occ)

    return {"age": age, "gender": gender, "employment": employment, "hh": hh}


def sample_diary_for_synthetic(person_row, diary_index_groups: Dict, rng: np.random.Generator, prefer_weekend: Optional[bool] = None):
    # Map synthetic person attributes to HETUS coding system
    mapped = _map_synth_to_hetus(person_row)
    age = mapped["age"]
    gender = mapped["gender"]
    employment = mapped["employment"]
    hh = mapped["hh"]
    
    # Build hierarchical candidate keys matching the diary index structure
    diary_variants = ["1","2",""]
    candidate_keys = []
    for d in diary_variants:
        candidate_keys.extend([
            # Level 1: Exact match on key demographics + employment
            (age, gender, employment, hh, d),
            # Level 2: Age + gender + employment
            (age, gender, employment, d),
            # Level 3: Age + gender + household
            (age, gender, hh, d),
            # Level 4: Age + employment
            (age, employment, d),
            # Level 5: Age + gender
            (age, gender, d),
            # Level 6: Age + household
            (age, hh, d),
            # Level 7: Age only
            (age, d),
            # Level 8: Diary only (fallback)
            (d,)
        ])
    
    # Remove duplicates while preserving order
    seen = set(); keys_ordered = []
    for k in candidate_keys:
        if k not in seen:
            seen.add(k); keys_ordered.append(k)
    for k in keys_ordered:
        entries = diary_index_groups.get(k)
        if entries:
            # filter by weekend preference if requested
            candidates = entries
            if prefer_weekend is not None:
                candidates = [e for e in entries if e.get("is_weekend") is prefer_weekend]
                if not candidates:
                    candidates = entries
            weights = [e["wg"] for e in candidates]
            ps = np.array(weights, dtype=float)
            if ps.sum() <= 0: ps = np.ones_like(ps)
            ps = ps / ps.sum()
            idx = int(rng.choice(np.arange(len(candidates)), p=ps))
            return candidates[idx]


def vectorized_select_diaries(people_df: pd.DataFrame, diary_index_groups: Dict, rng: np.random.Generator, prefer_weekend: Optional[bool] = None):
    """Diary selection for all rows in `people_df`.
    Returns a dict mapping people_df index -> diary_entry (or None).
    Uses to_dict('records') instead of iterrows for ~5-10x speedup.
    """
    n = len(people_df)
    if n == 0:
        return {}

    records = people_df.to_dict('records')
    indices = people_df.index.tolist()
    selected = {}
    for idx, prow in zip(indices, records):
        try:
            sel = sample_diary_for_synthetic(prow, diary_index_groups, rng, prefer_weekend=prefer_weekend)
        except Exception:
            sel = None
        selected[idx] = sel
    return selected

# ---------------------------
# POI -> building mapping
# ---------------------------
def map_pois_to_buildings(pois_path: Optional[str], buildings_gdf: gpd.GeoDataFrame) -> gpd.GeoDataFrame:
    """Claude prompt: 'Spatially join POI points to building polygons. For unmatched POIs,
    find nearest building centroid. Count POIs per building, mark nonresidential buildings
    (office/industrial/commercial/retail tags). Project to EPSG:3857 for accurate distances.'
    """
    buildings = buildings_gdf.copy()
    buildings["id"] = buildings["id"].astype(str)
    buildings["poi_count"] = 0
    if not pois_path:
        return buildings
    try:
        pois = gpd.read_file(pois_path)
    except Exception as e:
        print(f"WARNING: Failed to read POIs: {e}")
        return buildings
    pois = pois[~(pois.geometry.is_empty | pois.geometry.isna())].copy()
    if pois.empty:
        return buildings
    # project to metric for spatial join
    target_crs = "EPSG:3857"
    pois_p = pois.to_crs(target_crs)
    bld_p = buildings.to_crs(target_crs)
    try:
        joined = gpd.sjoin(pois_p, bld_p, how="left", predicate="within")
    except TypeError:
        joined = gpd.sjoin(pois_p, bld_p, how="left", op="within")
    # for unmatched, find nearest building (simple)
    unmatched = joined[joined["index_right"].isna()].copy()
    if not unmatched.empty:
        print(f"Assigning {len(unmatched)} unmatched POIs to nearest building")
        b_centroids = bld_p.geometry.centroid
        sindex = b_centroids.sindex
        for idx in unmatched.index:
            pt = unmatched.at[idx, "geometry"]
            # nearest candidate
            try:
                possible = list(sindex.nearest(pt.bounds, 1))
                if possible:
                    joined.at[idx, "index_right"] = possible[0]
            except Exception:
                continue
    # map back to building ids
    joined = joined.reset_index()
    idx_to_bid = pd.Series(bld_p["id"].values, index=bld_p.index).to_dict()
    joined["building_id_mapped"] = joined["index_right"].map(idx_to_bid)
    counts = joined.groupby("building_id_mapped").size().rename("poi_count_new").reset_index()
    counts = counts.rename(columns={"building_id_mapped": "id"})
    counts["id"] = counts["id"].astype(str)
    buildings = buildings.merge(counts, on="id", how="left")
    # prefer existing 'poi_count' if present, otherwise use merged 'poi_count_new'
    if "poi_count" in buildings.columns and "poi_count_new" in buildings.columns:
        buildings["poi_count"] = buildings["poi_count_new"].fillna(buildings["poi_count"]).astype(int)
        buildings = buildings.drop(columns=["poi_count_new"])
    elif "poi_count_new" in buildings.columns:
        buildings["poi_count"] = buildings["poi_count_new"].fillna(0).astype(int)
        buildings = buildings.drop(columns=["poi_count_new"])
    else:
        buildings["poi_count"] = 0
    # heuristic nonresidential flag
    for c in ("building","building:use","landuse","amenity"):
        if c in buildings.columns:
            building_tag_col = c; break
    if building_tag_col:
        nonres_tags = {"office","industrial","commercial","retail","warehouse","factory","manufactory"}
        buildings["nonresidential"] = buildings[building_tag_col].astype(str).apply(lambda x: str(x).lower() in nonres_tags)
    else:
        buildings["nonresidential"] = False
    return buildings


async def _compute_snapped_for_buildings_async(buildings_iter, osrm_base: str, profile: str, sem: asyncio.Semaphore):
    timeout = aiohttp.ClientTimeout(total=20)
    connector = aiohttp.TCPConnector(limit=60, force_close=True)
    async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
        tasks = []
        for bid, lon, lat in buildings_iter:
            tasks.append(_nearest_one(session, osrm_base, profile, bid, lon, lat, sem))
        res = await asyncio.gather(*tasks, return_exceptions=True)
    return res

async def _nearest_one(session, osrm_base, profile, bid, lon, lat, sem):
    url = f"{osrm_base.rstrip('/')}/nearest/v1/{profile}/{lon},{lat}"
    try:
        try:
            await sem.acquire()
        except asyncio.CancelledError:
            return (bid, None, None)
        # retry loop for transient errors
        attempts = 3
        j = None
        for attempt in range(attempts):
            try:
                async with session.get(url, timeout=10) as r:
                    if r.status != 200:
                        await asyncio.sleep(0.2 * (2 ** attempt))
                        continue
                    j = await r.json()
                    break
            except Exception:
                await asyncio.sleep(0.2 * (2 ** attempt))
                continue
        if j is None:
            return (bid, None, None)
    finally:
        try:
            sem.release()
        except Exception:
            pass
    wps = j.get("waypoints") or []
    if not wps:
        return (bid, None, None)
    loc = wps[0].get("location")
    if loc and isinstance(loc, (list, tuple)) and len(loc) >= 2:
        return (bid, float(loc[0]), float(loc[1]))
    return (bid, None, None)

def compute_snapped_building_points(buildings_gdf: gpd.GeoDataFrame, osrm_base: str, profile: str, cache_path: str):
    """Claude prompt: 'Snap building representative points to OSRM road network using /nearest API.
    Cache results to JSON (building_id -> [lon, lat]). Use async/await with semaphore for concurrency.
    Round coordinates to 5 decimals for quantization. Retry transient errors with exponential backoff.'
    """
    if os.path.exists(cache_path):
        try:
            with open(cache_path, "r", encoding="utf8") as fh:
                return json.load(fh)
        except Exception:
            pass
    # prepare list of representative points
    items = []
    for _, r in buildings_gdf.iterrows():
        geom = r.geometry
        if geom is None or geom.is_empty:
            continue
        c = geom.representative_point()
        items.append((str(r["id"]), float(c.x), float(c.y)))
    sem = asyncio.Semaphore(60)
    try:
        res = run_coro_sync(_compute_snapped_for_buildings_async(items, osrm_base, profile, sem))
    except Exception:
        res = []
    mapping = {}
    for r in res:
        try:
            bid, lon, lat = r
            if lon is None or lat is None:
                continue
            # round to 5 decimals to quantize
            mapping[str(bid)] = [round(float(lon), 5), round(float(lat), 5)]
        except Exception:
            continue
    # save
    try:
        with open(cache_path, "w", encoding="utf8") as fh:
            json.dump(mapping, fh)
    except Exception:
        pass
    return mapping


# ---------------------------
# Assign episode -> building
# ---------------------------
def find_candidate_buildings_for_episode(ep_row: pd.Series, person_row: pd.Series, pois_gdf: Optional[gpd.GeoDataFrame], buildings_gdf: gpd.GeoDataFrame, building_muni_field: Optional[str]):
    """Claude prompt: "Filter building candidates by activity type using WHERE/MACT_GR codes.
    Prioritize POI-backed buildings via token index, fallback to district-wide search (3-digit prefix).
    Map HETUS codes: 11/12=home, 13=work, 15=eat, 16=shop, 17=leisure. Prefer nonresidential buildings."
    """
    raw_where = ep_row.get("WHERE")
    where = raw_where
    # Map numeric HETUS WHERE codes (10-19) to categories, ignore movement codes (>=20)
    try:
        wcode = int(str(raw_where).strip())
        if wcode >= 20: where = None
        else: where = {10:None, 11:"home", 12:"home", 13:"work", 14:"home", 15:"eat", 16:"shop", 17:"leisure", 19:None}.get(wcode, None)
    except: pass
    # If WHERE missing, infer from MACT_GR activity code
    if not where:
        mact = str(ep_row.get("MACT_GR", "")).strip()
        where = {"1":"home", "2":"eat", "3":"work", "4":"school", "5":"home", "6":"volunteer", "7":"leisure", "8":None}.get(mact, None)
    mapping = {None:["shop","office","leisure"], "home":["home"], "work":["office","industrial"], "school":["school","college","university","kindergarten"], "shop":["shop","retail"], "eat":["restaurant","cafe"]}
    types = mapping.get(where, mapping[None])
    muni = person_row.get("muni_id")
    district = str(muni)[:3] if muni is not None else None
    
    # prefer POI-backed buildings (fast token-index lookup when available)
    _id_col = "id_str" if "id_str" in buildings_gdf.columns else "id"
    if POI_BUILDING_TOKEN_INDEX and "building_id_mapped" in (pois_gdf.columns if pois_gdf is not None else []):
        # cache key: (types tuple, district) - use district instead of exact municipality for broader search
        cache_key = (tuple(sorted(types)), district)
        cached = CAND_CACHE.get(cache_key)
        if cached is not None:
            if cached:
                if _id_col == "id_str":
                    return buildings_gdf[buildings_gdf["id_str"].isin(cached)]
                return buildings_gdf[buildings_gdf["id"].astype(str).isin(cached)]
        # gather candidate building ids by token lookup
        bids = set()
        for t in types:
            bids.update(POI_BUILDING_TOKEN_INDEX.get(t, set()))
        if bids:
            if _id_col == "id_str":
                cand = buildings_gdf[buildings_gdf["id_str"].isin(bids)]
            else:
                cand = buildings_gdf[buildings_gdf["id"].astype(str).isin(list(bids))]
            if not cand.empty:
                CAND_CACHE[cache_key] = (cand[_id_col] if _id_col == "id_str" else cand["id"].astype(str)).tolist()
                return cand
        CAND_CACHE[cache_key] = []
    
    # Claude prompt: "Use pre-computed district cache (3-digit municipality prefix).
    # Allows shopping/leisure activities in neighboring municipalities for realistic behavior."
    if building_muni_field and district is not None and building_muni_field in buildings_gdf.columns:
        # Use pre-computed district cache
        if district in DISTRICT_BUILDINGS_CACHE:
            cand = DISTRICT_BUILDINGS_CACHE[district]
        else:
            # First try same district (municipalities starting with same 3 digits)
            district_mask = buildings_gdf[building_muni_field].astype(str).str[:3] == district
            cand = buildings_gdf[district_mask]
            # If district has very few buildings, use all buildings
            if len(cand) < 100:
                cand = buildings_gdf
            # Cache for future lookups
            DISTRICT_BUILDINGS_CACHE[district] = cand
    else:
        cand = buildings_gdf
    # prefer nonresidential
    if "nonresidential" in cand.columns and cand["nonresidential"].any():
        return cand[cand["nonresidential"] == True]
    return cand

def assign_building_to_episode(ep_row: pd.Series, person_row: pd.Series, pois_gdf: Optional[gpd.GeoDataFrame], buildings_gdf: gpd.GeoDataFrame, building_muni_field: Optional[str], rng: np.random.Generator, person_stable_locations: Optional[Dict[str, str]] = None, prev_building_id: Optional[str] = None, available_travel_time: Optional[int] = None, snapped_map: Optional[Dict] = None):
    """Claude prompt: "Assign buildings to activity episodes using gravity model with distance decay.
    Cache activity locations per person-day for consistency. Filter candidates by activity type
    (home/work/shop/school), apply POI attractiveness weights, compute haversine distances from home,
    select probabilistically with gravity formula: weight = attractiveness / (distance_km + 0.5).
    Spatial pre-filter keeps only buildings within 20km when 50+ candidates exist."
    
    Args:
        person_stable_locations: Cache dict {(pid, mact_gr, day_type): building_id}
        prev_building_id: Previous episode location (for future spatial continuity)
        available_travel_time: Minutes available for travel (reserved for constraints)
        snapped_map: Building coordinates dict {building_id: (lon, lat)}
    """
    # Home episodes: MACT_GR 1(sleep)/5(household) or WHERE 11/12(home)
    mact = str(ep_row.get("MACT_GR","")).strip()
    where = str(ep_row.get("WHERE","")).strip()
    is_home = mact in ("1", "5") or where in ("11", "12", "home", "house")
    
    if is_home:
        home_bid = person_row.get("home_building_id")
        if pd.notna(home_bid) and str(home_bid).strip(): return str(home_bid)

        print(f"WARNING: Person {person_row.get('person_id', person_row.get('PID', 'unknown'))} has no home_building_id, using fallback")
        return str(buildings_gdf.iloc[0]["id"]) if not buildings_gdf.empty else None
    
    # Cache activity locations per person per day for consistency
    pid = str(person_row.get("person_id", person_row.get("PID", "")))
    day_type = str(ep_row.get("day_type", "weekday"))
    if person_stable_locations is not None and mact:
        cache_key = (pid, mact, day_type)
        if cache_key in person_stable_locations:
            return person_stable_locations[cache_key]
    
    cand = find_candidate_buildings_for_episode(ep_row, person_row, pois_gdf, buildings_gdf, building_muni_field)
    if cand is None or cand.empty: return person_row.get("home_building_id")
    # Gravity model: attractiveness / (distance + decay)
    
    # Get home coordinates for distance calculation
    home_bid = str(person_row.get("home_building_id", ""))
    home_coords = snapped_map.get(home_bid) if snapped_map else None
    
    # Base attractiveness from POI count
    if "poi_count" in cand.columns:
        attractiveness = cand["poi_count"].fillna(0).astype(float) + 1.0
    else:
        attractiveness = pd.Series(np.ones(len(cand)), index=cand.index)
    
    # Apply capacity multiplier if available
    if "capacity" in cand.columns:
        attractiveness = attractiveness * cand["capacity"].fillna(1.0).astype(float)
    
    # Cap attractiveness to prevent extreme dominance by large malls
    attractiveness = attractiveness.clip(upper=20.0)
    
    # Calculate gravity weights with distance decay
    if home_coords and ("_lon_rad" in cand.columns or snapped_map):
        home_lon, home_lat = home_coords
        home_lat_rad = np.radians(home_lat)
        home_lon_rad = np.radians(home_lon)

        # Use pre-computed radian coordinate columns if available (numpy vectorized)
        if "_lon_rad" in cand.columns:
            lons_rad = cand["_lon_rad"].values
            lats_rad = cand["_lat_rad"].values
        else:
            # Fallback: build arrays from snapped_map
            _id_vals = (cand["id_str"].values if "id_str" in cand.columns
                        else cand["id"].astype(str).values)
            lons_rad = np.full(len(cand), np.nan)
            lats_rad = np.full(len(cand), np.nan)
            for _ci, _bid in enumerate(_id_vals):
                _c = snapped_map.get(_bid)
                if _c:
                    lons_rad[_ci] = np.radians(_c[0])
                    lats_rad[_ci] = np.radians(_c[1])

        valid = np.isfinite(lons_rad)
        distances_km = np.full(len(cand), 5.0)  # default 5km for unknown coords
        if valid.any():
            dlat = lats_rad[valid] - home_lat_rad
            dlon = lons_rad[valid] - home_lon_rad
            a = np.sin(dlat / 2) ** 2 + np.cos(home_lat_rad) * np.cos(lats_rad[valid]) * np.sin(dlon / 2) ** 2
            c = 2 * np.arctan2(np.sqrt(a), np.sqrt(1 - a))
            distances_km[valid] = 6371.0 * c

        # Spatial pre-filter: keep only buildings within 20 km to avoid wasting
        # probability mass on very distant candidates
        if len(cand) > 50:
            near_mask = distances_km <= 20.0
            if near_mask.sum() >= 10:
                cand = cand.iloc[near_mask]
                attractiveness = attractiveness.iloc[near_mask]
                distances_km = distances_km[near_mask]

        distances = pd.Series(distances_km, index=cand.index)
        # Gravity model: weight = attractiveness / (distance + 0.5)
        # The 0.5 decay factor prevents division by zero and models that even 0km trips have some cost
        w = attractiveness / (distances + 0.5)
    else:
        # No coordinates available - use attractiveness only
        w = attractiveness
    
    # Select building probabilistically
    if w.sum() <= 0:
        idx = int(rng.integers(0, len(cand)))
        selected_building = str(cand.iloc[idx]["id"])
    else:
        probs = w / w.sum()
        idx = int(rng.choice(np.arange(len(cand)), p=probs.values))
        selected_building = str(cand.iloc[idx]["id"])
    
    # Cache the selected building for this activity type for the entire day
    if person_stable_locations is not None and mact:
        cache_key = (pid, mact, day_type)
        person_stable_locations[cache_key] = selected_building
    
    return selected_building

# ---------------------------
# Trips and queries
# ---------------------------
def episodes_to_trips(person_eps_df: pd.DataFrame) -> pd.DataFrame:
    """Claude prompt: 'Convert episodes to trips: consecutive episodes with different buildings.
    Extract departure/arrival times, activity types, propagate person attributes (n_cars, has_bicycle).'
    """
    eps = person_eps_df.sort_values("start_min").reset_index(drop=True)
    trips = []
    for i in range(len(eps)-1):
        a = eps.iloc[i]; b = eps.iloc[i+1]
        o = a.get("building_id"); d = b.get("building_id")
        if o is None or d is None or str(o) == str(d): continue
        trip = {"person_id": a["PID"], "household_id": a.get("HID"), "origin_building": str(o), "dest_building": str(d), "depart_min": int(a["end_min"])+1, "arrive_min": int(b["start_min"]), "activity_from": a.get("MACT_GR"), "activity_to": b.get("MACT_GR"), "day_type": a.get("day_type", "weekday")}
        # propagate person-level attributes
        for ac in ("n_cars","has_bicycle","has_pt_card","availability_of_car","has_license"):
            if ac in a.index:
                trip[ac] = a.get(ac)
        trips.append(trip)
    return pd.DataFrame(trips)

def deduplicate_od_queries(trips_df: pd.DataFrame, buildings_gdf: gpd.GeoDataFrame, time_bin_min: int, snapped_map: Optional[Dict[str, List[float]]] = None) -> pd.DataFrame:
    """Claude prompt: 'Deduplicate route queries by (origin_coords, dest_coords, time_bin).
    Derive required modes from person attributes: n_cars→car, has_bicycle→bike, has_pt_card→pt, foot always.
    Quantize coordinates to 5 decimals to collapse near-duplicates. Skip same-building and missing-geometry trips.'
    """
    geom_map = {} 
    if snapped_map:
        # use snapped coordinates
        for bid, loc in snapped_map.items():
            try:
                geom_map[str(bid)] = (float(loc[0]), float(loc[1]))
            except Exception:
                continue
    else:
        if "geometry" in buildings_gdf.columns:
            for _, r in buildings_gdf.iterrows():
                geom = r.geometry
                if geom is None or geom.is_empty: continue
                c = geom.representative_point()
                geom_map[str(r["id"])] = (c.x, c.y)
    records = []
    # We want per-query required modes derived from trip person's attributes (car, bike, pt, foot).
    seen = {}
    skipped_no_geom = 0
    skipped_same_loc = 0
    total_processed = 0
    
    for _, t in trips_df.iterrows():
        total_processed += 1
        o = str(t["origin_building"]); d = str(t["dest_building"])
        
        # normalize ID just in case
        if o.endswith(".0"): o = o[:-2]
        if d.endswith(".0"): d = d[:-2]

        try:
            depart_bin = int(math.floor(int(t["depart_min"]) / time_bin_min) * time_bin_min)
        except Exception:
            continue
        
        if o not in geom_map or d not in geom_map:
            skipped_no_geom += 1
            # Skipped trip with missing geometry
            continue
        
        # Collapse same-location trips (if exact same building) - though intra-building trips might be relevant? 
        # Usually routing engines fail or return 0 for same coordinate.
        if o == d:
            skipped_same_loc += 1
            continue

        # key on snapped geometry when available to collapse near-duplicates
        if o in geom_map and d in geom_map:
            ok = geom_map[o]; dk = geom_map[d]
            # quantize to integer micro-degrees to reduce uniqueness
            okey = (round(ok[0],5), round(ok[1],5))
            dkey = (round(dk[0],5), round(dk[1],5))
            key = (okey, dkey, depart_bin)
        else:
            key = (o, d, depart_bin)
        if o not in geom_map or d not in geom_map:
            continue

        modes = set()
        modes.add("foot")
        # car if n_cars > 0 or availability mentions time
        if "n_cars" in t and pd.notna(t.get("n_cars")):
            try:
                if int(t.get("n_cars", 0)) > 0:
                    modes.add("car")
            except Exception:
                pass
        if "availability_of_car" in t and pd.notna(t.get("availability_of_car")):
            av = str(t.get("availability_of_car","" )).strip().lower()
            if av not in ("never","no",""):
                modes.add("car")
        # bike
        if "has_bicycle" in t and pd.notna(t.get("has_bicycle")) and str(t.get("has_bicycle")).strip().lower() in ("1","true","yes","y","t"):
            modes.add("bike")
        # public transport
        if "has_pt_card" in t and pd.notna(t.get("has_pt_card")) and str(t.get("has_pt_card")).strip().lower() in ("1","true","yes","y","t"):
            modes.add("pt")

        if key not in seen:
            # origin/dest lon/lat from geom_map when possible
            if o in geom_map:
                ox,oy = geom_map[o]
            else:
                ox,oy = None, None
            if d in geom_map:
                dx,dy = geom_map[d]
            else:
                dx,dy = None, None
            qid = f"q_{len(seen):08d}"
            day_type = t.get("day_type", "weekday")  # Preserve day_type for MOTIS date mapping
            seen[key] = {"query_id": qid, "origin_id": o, "dest_id": d, "origin_lon": ox, "origin_lat": oy, "dest_lon": dx, "dest_lat": dy, "depart_time_bin": depart_bin, "day_type": day_type, "required_modes": set(modes)}
        else:
            seen[key]["required_modes"].update(modes)

    if skipped_no_geom > 0:
        print(f"WARNING: Deduplication: Skipped {skipped_no_geom}/{total_processed} trips due to missing building geometry (e.g. '1' fallback).")
    if skipped_same_loc > 0:
        print(f"Deduplication: Skipped {skipped_same_loc}/{total_processed} trips that start and end at the same building.")

    # convert seen dict to list of records
    for key, v in seen.items():
        rec = v.copy()
        # store required_modes as list for serialization
        rec["required_modes"] = sorted(list(rec.get("required_modes", [])))
        records.append(rec)
    return pd.DataFrame(records)

# ---------------------------
# Route resolution (OSRM & MOTIS)
# ---------------------------
def call_osrm_route(osrm_base: str, profile: str, origin: Tuple[float,float], dest: Tuple[float,float]) -> Optional[Dict]:
    """Claude prompt: 'Query OSRM /route API for car/bike/foot routing. Request full geometry (geojson),
    return distance_m, duration_s, geometry_coords. Timeout 30s.'
    """
    lon1, lat1 = origin; lon2, lat2 = dest
    url = f"{osrm_base.rstrip('/')}/route/v1/{profile}/{lon1},{lat1};{lon2},{lat2}"
    params = {"overview":"full","geometries":"geojson","annotations":"false","alternatives":"false"}
    try:
        r = requests.get(url, params=params, timeout=30)
        if r.status_code != 200: return None
        j = r.json(); if_routes = j.get("routes")
        if not if_routes: return None
        route = if_routes[0]
        return {"distance_m": float(route.get("distance",0.0)), "duration_s": float(route.get("duration",0.0)), "geometry_coords": route.get("geometry",{}).get("coordinates",[])}
    except Exception as e:
        # print(f"DEBUG: OSRM call error: {e}")
        return None

async def call_motis_async(
    session: aiohttp.ClientSession,
    motis_base: str,
    origin: Tuple[float, float],
    dest: Tuple[float, float],
    depart_unix: int,
    allowed_modes: Optional[List[str]] = None,
    arrive_by: bool = False
) -> Optional[Dict]:
    """Claude prompt: 'Query MOTIS /api/v5/plan for public transit routing with multimodal access.
    Use semaphore for concurrency control, retry with exponential backoff (5 attempts).
    Parse legGeometry polylines, fallback to direct connections if no transit found.
    Configure preTransitModes (allow CAR for park&ride), postTransitModes (exclude CAR at destination).'
    """

    try:
        time_iso = datetime.utcfromtimestamp(int(depart_unix)).strftime(
            "%Y-%m-%dT%H:%M:%S.000Z"
        )
    except Exception:
        time_iso = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z")

    if allowed_modes is None:
        # Use only WALK for faster transit access
        allowed_modes = ["WALK"]

    allowed_modes = [m.upper() for m in allowed_modes]
    if "WALK" not in allowed_modes:
        allowed_modes.insert(0, "WALK")
    
    # Claude prompt: "Configure MOTIS mode restrictions for realistic multimodal routing:
    # - directModes: all modes (CAR, BIKE, WALK) for direct non-transit trips
    # - preTransitModes: CAR excluded to model park-and-ride (drive to station, leave car)
    # - postTransitModes: CAR excluded (cannot pick up car at destination after PT)
    # - BIKE allowed both pre/post transit (can take bike on train or park at station)"
    
    direct_modes_csv = ",".join(dict.fromkeys(allowed_modes))
    transit_access_modes = [m for m in allowed_modes if m != "CAR"]
    transit_access_csv = ",".join(dict.fromkeys(transit_access_modes))

    params = {
        "time": time_iso,
        "fromPlace": f"{origin[1]},{origin[0]}",
        "toPlace": f"{dest[1]},{dest[0]}",
        "arriveBy": "true" if arrive_by else "false",
        # Optimization: Use timetableView=false for single fastest connection (avoids window search)
        "timetableView": "false",
        # "numItineraries": "1", # Only relevant if timetableView=true
        "withFares": "false",
        "fastestDirectFactor": "1.5",
        "joinInterlinedLegs": "false",
        "preTransitModes": transit_access_csv,
        "postTransitModes": transit_access_csv,
        "directModes": direct_modes_csv,
        "maxTransfers": "2",
        "maxMatchingDistance": "250",
        "maxDirectTime": "900",
        "fromName": f"{origin[1]},{origin[0]},0"
    }

    url = motis_base.rstrip("/") + "/api/v5/plan"

    # Acquire semaphore explicitly to handle cancellation and add retries
    try:
        try:
            # print("DEBUG: Waiting to acquire MOTIS semaphore (concurrency slot)")
            await SEM.acquire()
            # print("DEBUG: Acquired MOTIS semaphore")
        except asyncio.CancelledError:
            # print("DEBUG: MOTIS request cancelled while waiting for semaphore")
            return None
        attempts = 5
        j = None
        for attempt in range(attempts):
            try:


                # print("DEBUG: MOTIS HTTP attempt %d/%d to {attempt+1, attempts, url}")
                async with session.get(url, params=params, timeout=60) as r:
                    txt = await r.text()
                    if r.status != 200:
                        # include response text for debugging
                        j = {"_error": "http_status", "_status": r.status, "_raw": txt}
                        backoff = min(8, 0.5 * (2 ** attempt))

                        # print(f"DEBUG: MOTIS non-200 status {r.status, backoff}, backing off {r.status, backoff}s")
                        await asyncio.sleep(backoff)
                        continue
                    try:
                        j = json.loads(txt)
                    except Exception:
                        # return raw text if json parsing failed
                        j = {"_error": "invalid_json", "_raw": txt}
                    break
            except Exception as e:
                backoff = min(8, 0.5 * (2 ** attempt))


                # print("DEBUG: MOTIS call attempt %d error: {attempt+1, e, backoff}; backing off {attempt+1, e, backoff}s")
                await asyncio.sleep(backoff)
                continue
        if j is None:
            # print("DEBUG: MOTIS request exhausted attempts without result")
            return None
    finally:
        try:
            SEM.release()
            # print("DEBUG: Released MOTIS semaphore")
        except Exception:
            pass

    # If the call returned a structured error, forward it for logging
    if isinstance(j, dict) and j.get("_error"):
        return {"error": j.get("_error"), "raw": j.get("_raw"), "status": j.get("_status")}

    itineraries = None
    if isinstance(j, dict):
        itineraries = j.get("itineraries") or j.get("routes") or j.get("journeys")
        # Fallback to direct connections (walking/biking) if no transit itinerary found
        # This handles short distance trips where PT is invalid but walking is possible
        if not itineraries and j.get("direct"):
             # "direct" is a list of Itinerary objects just like "itineraries"
             itineraries = j.get("direct")

    if not itineraries:
        # include raw text where possible
        return {"error": "no_itineraries", "raw": j}

    first = itineraries[0]
    legs = first.get("legs") or first.get("segments") or []

    coords = []
    dur = 0.0
    dist = 0.0

    # Extract geometry from legGeometry (MOTIS v5 format)
    for leg in legs:
        leg_geom = leg.get("legGeometry", {})
        if isinstance(leg_geom, dict):
            points = leg_geom.get("points")
            if isinstance(points, list):
                # Legacy: sometimes list of coords
                coords.extend(points)
            elif isinstance(points, str):
                # Encoded Polyline
                try:
                    # MOTIS usually provides precision in the object, otherwise default to 5
                    prec = leg_geom.get("precision", 5)
                    decoded = decode_polyline(points, precision=prec)
                    coords.extend(decoded)
                except Exception as e:
                    print(f"WARNING: Failed to decode polyline: {e}")

        # Fallback: legacy geometry fields
        if isinstance(leg.get("geometry"), list):
            coords.extend(leg["geometry"])
        if isinstance(leg.get("polyline"), list):
            coords.extend(leg["polyline"])
            
        if "duration" in leg:
            try:
                dur += float(leg["duration"])
            except Exception:
                pass
        if "distance" in leg:
            try:
                dist += float(leg["distance"])
            except Exception:
                pass

    # Fallback to from/to points if no geometry
    if not coords:
        for leg in legs:
            fr = leg.get("from")
            to = leg.get("to")
            if isinstance(fr, dict) and "lon" in fr:
                coords.append([fr["lon"], fr["lat"]])
            if isinstance(to, dict) and "lon" in to:
                coords.append([to["lon"], to["lat"]])

    # Convert to WKT LINESTRING for lightweight storage
    geometry_wkt = None
    if coords and len(coords) >= 2:
        points_str = ",".join([f"{c[0]} {c[1]}" for c in coords])
        geometry_wkt = f"LINESTRING({points_str})"

    return {
        "distance_m": dist if dist > 0 else None,
        "duration_s": dur if dur > 0 else None,
        "geometry_coords": coords,
        "geometry_wkt": geometry_wkt
    }

async def _call_motis_once(
    motis_base,
    origin,
    dest,
    depart_unix,
    allowed_modes,
    arrive_by,
    motis_timeout: int = 60,
    motis_concurrency: int = 20
):
    timeout = aiohttp.ClientTimeout(total=motis_timeout)
    connector = aiohttp.TCPConnector(limit=motis_concurrency, force_close=True)

    async with aiohttp.ClientSession(
        timeout=timeout,
        connector=connector
    ) as session:
        return await call_motis_async(
            session,
            motis_base,
            origin,
            dest,
            depart_unix,
            allowed_modes=allowed_modes,
            arrive_by=arrive_by
        )


def fetch_motis_raw(
    motis_base: str,
    origin: Tuple[float, float],
    dest: Tuple[float, float],
    time_iso: str,
    arrive_by: bool = False,
    allowed_modes: Optional[List[str]] = None,
    with_fares: bool = False,
    timeout: int = 60
):
    """Synchronous helper to fetch the raw MOTIS /api/v5/plan JSON (for debugging/condensing).
    Returns parsed JSON or a dict with an "error" key on failure.
    """
    if allowed_modes is None:
        allowed_modes = ["WALK", "BIKE", "CAR"]
    modes_csv = ",".join(dict.fromkeys([m.upper() for m in allowed_modes]))
    params = {
        "time": time_iso,
        # MOTIS expects 'lat,lon' strings; origin/dest are internal (lon,lat)
        "fromPlace": f"{origin[1]},{origin[0]}",
        "toPlace": f"{dest[1]},{dest[0]}",
        "arriveBy": "true" if arrive_by else "false",
        "withFares": "true" if with_fares else "false",
        "fastestDirectFactor": "1.5",
        "joinInterlinedLegs": "false",
        "preTransitModes": modes_csv,
        "postTransitModes": modes_csv,
        "directModes": modes_csv,
        "maxTransfers": "3",
        "maxMatchingDistance": "250",
        "maxDirectTime": "900",
    }
    url = motis_base.rstrip("/") + "/api/v5/plan"
    try:
        r = requests.get(url, params=params, timeout=timeout)
        if r.status_code != 200:
            return {"error": "http_status", "status": r.status_code, "raw": r.text}
        try:
            return r.json()
        except Exception:
            return {"error": "invalid_json", "raw": r.text}
    except Exception as e:
        return {"error": "request_error", "detail": str(e)}


def fetch_motis_raw_threaded(motis_base: str, origin: Tuple[float, float], dest: Tuple[float, float], time_iso: str, arrive_by: bool = False, allowed_modes: Optional[List[str]] = None, with_fares: bool = False, timeout: int = 60):
    """Alias for fetch_motis_raw kept for clarity when used via ThreadPoolExecutor."""
    return fetch_motis_raw(motis_base, origin, dest, time_iso, arrive_by=arrive_by, allowed_modes=allowed_modes, with_fares=with_fares, timeout=timeout)


def condense_motis_plan(raw_j: Dict) -> Dict:
    """Condense a full MOTIS /plan JSON into a compact summary.

    Output schema:
    {"from":{lat,lon},"to":{lat,lon},"itineraries":[{duration,startTime,endTime,transfers,distance,modes,legs_count,polylines:[...]}]}
    """
    out = {"itineraries": []}
    if not isinstance(raw_j, dict):
        return {"error": "invalid_response", "raw": raw_j}
    # detect itineraries key
    itineraries = raw_j.get("itineraries") or raw_j.get("routes") or raw_j.get("journeys") or []
    # try to add simple from/to if available
    fr = raw_j.get("from")
    to = raw_j.get("to")
    try:
        if isinstance(fr, dict) and "lat" in fr and "lon" in fr:
            out["from"] = {"lat": float(fr["lat"]), "lon": float(fr["lon"]) }
        if isinstance(to, dict) and "lat" in to and "lon" in to:
            out["to"] = {"lat": float(to["lat"]), "lon": float(to["lon"]) }
    except Exception:
        pass

    for itin in itineraries:
        try:
            duration = itin.get("duration")
            startTime = itin.get("startTime") or itin.get("departure")
            endTime = itin.get("endTime") or itin.get("arrival")
            transfers = itin.get("transfers") if itin.get("transfers") is not None else itin.get("changes")
            legs = itin.get("legs") or itin.get("segments") or []
            total_dist = 0.0
            modes = []
            polylines = []
            for leg in legs:
                # distance/duration at leg level
                try:
                    if "distance" in leg:
                        total_dist += float(leg.get("distance") or 0.0)
                except Exception:
                    pass
                # collect mode
                m = leg.get("mode") or leg.get("type") or leg.get("transportMode")
                if m:
                    modes.append(m)
                # legGeometry points
                lg = leg.get("legGeometry") or leg.get("leg_geometry") or leg.get("geometry") or leg.get("legGeometryPoints")
                if isinstance(lg, dict) and lg.get("points"):
                    polylines.append(lg.get("points"))
                elif isinstance(lg, str):
                    polylines.append(lg)
                # steps inside leg can carry polyline strings
                steps = leg.get("steps") or leg.get("subSteps") or []
                if isinstance(steps, list):
                    for s in steps:
                        if not isinstance(s, dict):
                            continue
                        sp = None
                        if s.get("polyline") and isinstance(s.get("polyline"), dict):
                            sp = s.get("polyline").get("points")
                        elif s.get("polyline") and isinstance(s.get("polyline"), str):
                            sp = s.get("polyline")
                        elif s.get("polylinePoints"):
                            sp = s.get("polylinePoints")
                        if sp:
                            polylines.append(sp)

            out_itin = {
                "duration": duration,
                "startTime": startTime,
                "endTime": endTime,
                "transfers": transfers,
                "distance": total_dist if total_dist > 0 else None,
                "modes": list(dict.fromkeys([str(x).upper() for x in modes if x])),
                "legs_count": len(legs),
                "polylines": polylines
            }
            out["itineraries"].append(out_itin)
        except Exception:
            continue
    return out


def call_motis_sync_bridge(*args, **kwargs):
    """Run async MOTIS call from sync code."""
    return run_coro_sync(_call_motis_once(*args, **kwargs))

def batch_resolve_multimodal(
    queries_df: pd.DataFrame,
    osrm_bases: Dict[str,str],
    motis_base: Optional[str],
    cache_db_path: str,
    depart_time_unix_fn,
    time_bin_min: int,
    out_cache_path: str,
    motis_arriveby: bool = False,
    motis_enabled: bool = True,
    motis_timeout: int = 60,
    motis_concurrency: int = 20,
    motis_max_pt_queries: Optional[int] = None,
    motis_allowed_modes: Optional[List[str]] = None,
    motis_sample_seed: int = 42,
    skip_geometries: bool = False
):
    """
    New flow:
    - Use DiskCache at cache_db_path to persist results.
    - For OSRM modes (car,bike,foot) batch unique snapped origin/dest pairs and call /table in chunks for durations/distances.
    - Request route geometries with /route only for missing geometry entries or when needed for timeline export.
    - Use MOTIS bridge for PT as before (cached per qid|pt).
    """
    dc = DiskCache(cache_db_path)
    queries = queries_df.to_dict("records")
    # Request logger to emit a sample of routing requests for debugging/inspection
    class RequestLogger:
        def __init__(self, log_every: int = 100, out_html: Optional[str] = None):
            self.route_count = 0
            self.motis_count = 0
            self.lock = threading.Lock()
            self.log_every = max(1, int(log_every))
            self.out_html = out_html

        def _append_html_link(self, html_line: str):
            if not self.out_html:
                return
            try:
                with open(self.out_html, 'a', encoding='utf8') as fh:
                    fh.write(html_line + "\n")
            except Exception:
                pass

        def maybe_log_route(self, origin, dest, profile, qkey=None, url: Optional[str] = None):
            with self.lock:
                self.route_count += 1
                if (self.route_count % self.log_every) == 0:


                    print("ROUTE #%d: profile={self.route_count, profile, origin, dest, qkey} origin={self.route_count, profile, origin, dest, qkey} dest={self.route_count, profile, origin, dest, qkey} qkey={self.route_count, profile, origin, dest, qkey}")
                    if url:
                        link = f'<a href="{url}">ROUTE #{self.route_count} {qkey or ""}</a><br/>'
                        self._append_html_link(link)

        def maybe_log_motis(self, origin, dest, depart_unix, allowed, qkey=None, url: Optional[str] = None):
            with self.lock:
                self.motis_count += 1
                if (self.motis_count % self.log_every) == 0:
                    try:
                        ts = datetime.utcfromtimestamp(int(depart_unix)).strftime("%Y-%m-%dT%H:%M:%SZ")
                    except Exception:
                        ts = str(depart_unix)


                    print("MOTIS #%d: depart={self.motis_count, ts, origin, dest, allowed, qkey} origin={self.motis_count, ts, origin, dest, allowed, qkey} dest={self.motis_count, ts, origin, dest, allowed, qkey} allowed={self.motis_count, ts, origin, dest, allowed, qkey} qkey={self.motis_count, ts, origin, dest, allowed, qkey}")
                    if url:
                        link = f'<a href="{url}">MOTIS #{self.motis_count} {qkey or ""} depart={ts}</a><br/>'
                        self._append_html_link(link)

    # prepare output HTML path for sampled links (if out_cache_path provided)
    try:
        out_html_path = None
        if out_cache_path:
            out_dir = os.path.dirname(out_cache_path) or os.getcwd()
            ensure_dir(out_dir)
            out_html_path = os.path.join(out_dir, 'sampled_requests.html')
    except Exception:
        out_html_path = None

    request_logger = RequestLogger(log_every=100, out_html=out_html_path)
    # geometry simplification helper (approximate tolerance in degrees)
    def simplify_coords(coords, tol_deg=0.0001):
        try:
            if not coords or len(coords) < 2:
                return coords
            # coords are expected as [[lon,lat], ...]
            ls = LineString(coords)
            simp = ls.simplify(tolerance=tol_deg, preserve_topology=False)
            if not hasattr(simp, 'coords'):
                return coords
            return [[float(c[0]), float(c[1])] for c in list(simp.coords)]
        except Exception:
            return coords
    # build mapping of unique coord pairs per mode
    pairs_by_mode = defaultdict(set)
    qid_map = {}
    for r in queries:
        qid = str(r["query_id"])
        origin = r.get("origin_lon"), r.get("origin_lat")
        dest = r.get("dest_lon"), r.get("dest_lat")
        req_modes = set(r.get("required_modes") or [])
        if "foot" not in req_modes:
            req_modes = req_modes.union({"foot"})
        for m in req_modes:
            pairs_by_mode[m].add((origin, dest))
        qid_map[qid] = r

    # prepare PT query sampling (deterministic by seed) to limit MOTIS load
    pt_qids = [str(r["query_id"]) for r in queries if "pt" in set(r.get("required_modes") or [])]
    if motis_max_pt_queries is not None and isinstance(motis_max_pt_queries, int) and motis_max_pt_queries > 0 and len(pt_qids) > motis_max_pt_queries:
        rng_sample = np.random.default_rng(motis_sample_seed)
        idx = rng_sample.choice(np.arange(len(pt_qids)), size=motis_max_pt_queries, replace=False)
        pt_qids = [pt_qids[i] for i in sorted(idx.tolist())]
    allowed_pt_qids = set(pt_qids)

    # helper to flatten coords and call table
    async def _table_chunk(session: aiohttp.ClientSession, osrm_url: str, chunk_pairs: List[Tuple[Tuple[float,float], Tuple[float,float]]], profile: str):
        # build local unique coords for the chunk
        local_pts = {}
        idx = 0
        for o,d in chunk_pairs:
            for p in (o,d):
                if p not in local_pts:
                    local_pts[p] = idx; idx += 1
        coords = [f"{p[0]},{p[1]}" for p in local_pts.keys()]
        if not coords:
            return {"_error": "no_coords"}
        coord_str = ";".join(coords)
        url = f"{osrm_url.rstrip('/')}/table/v1/{profile}/{coord_str}"
        params = {"annotations":"duration,distance"}
        # robust retry with exponential backoff for transient errors and server overload
        max_attempts = 5
        j = None
        last_status = None
        last_error = None
        for attempt in range(max_attempts):
            try:
                attempt_timeout = 60 + (attempt * 30)  # Progressive timeout
                async with session.get(url, params=params, timeout=attempt_timeout) as resp:
                    last_status = resp.status
                    if resp.status == 429:  # Rate limited
                        backoff = min(30, 2 * (2 ** attempt))
                        # print(f"DEBUG: OSRM table rate limited (429), backing off {backoff}s")
                        await asyncio.sleep(backoff)
                        continue
                    elif resp.status >= 500:  # Server error
                        backoff = min(20, 1 * (2 ** attempt))

                        # print(f"DEBUG: OSRM table server error {resp.status, backoff}, backing off {resp.status, backoff}s")
                        await asyncio.sleep(backoff)
                        continue
                    elif resp.status != 200:
                        # print(f"DEBUG: OSRM table returned status {resp.status}")
                        last_error = f"http_{resp.status}"
                        break  # Non-retryable
                    j = await resp.json()
                    # Check OSRM response status
                    if j.get("code") != "Ok":
                        last_error = j.get("code", "unknown")
                        # print(f"DEBUG: OSRM table returned code={j.get("code"} message={j.get("code"}"), j.get("message"))
                        j = None  # Treat as failure
                    break
            except asyncio.TimeoutError:
                backoff = min(15, 1 * (2 ** attempt))
                last_error = "timeout"


                # print("DEBUG: OSRM table attempt %d/%d timed out, backing off {attempt+1, max_attempts, backoff}s")
                await asyncio.sleep(backoff)
                continue
            except Exception as e:
                backoff = min(10, 1 * (2 ** attempt))
                last_error = str(e)


                # print("DEBUG: OSRM table attempt %d/%d error: {attempt+1, max_attempts, e, backoff}, backing off {attempt+1, max_attempts, e, backoff}s")
                await asyncio.sleep(backoff)
                continue
        if j is None:
            return {"_error": last_error or "no_response", "_status": last_status, "_pairs": len(chunk_pairs)}
        durations = j.get("durations") or []
        distances = j.get("distances") or []
        if not durations and not distances:
            return {"_error": "empty_response", "_pairs": len(chunk_pairs)}
        # map back to pairs
        result = {}
        for o,d in chunk_pairs:
            oi = local_pts[o]; di = local_pts[d]
            try:
                dur = durations[oi][di]
            except Exception:
                dur = None
            try:
                dist = distances[oi][di]
            except Exception:
                dist = None
            result[(o,d)] = {"duration_s": dur, "distance_m": dist}
        return result

    async def _batch_tables_and_routes():
        # Use per-request timeouts rather than session-wide; session timeout is a fallback
        timeout = aiohttp.ClientTimeout(total=300, connect=30, sock_read=60)
        # Force close connections to avoid stale socket issues; limit concurrency
        connector = aiohttp.TCPConnector(limit=30, force_close=True, enable_cleanup_closed=True)
        # create a requests ThreadPoolExecutor if requested (use requests fallback for MOTIS)
        use_requests_fallback = False
        executor = None
        try:
            # if caller passed motis_allowed_modes as tuple including special flag, but prefer explicit param
            use_requests_fallback = bool(motis_allowed_modes and isinstance(motis_allowed_modes, list) and '__REQUESTS_FALLBACK__' in motis_allowed_modes)
        except Exception:
            use_requests_fallback = False
        if use_requests_fallback:
            executor = concurrent.futures.ThreadPoolExecutor(max_workers=motis_concurrency)
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            # process OSRM modes in parallel tasks
            for mode, pairs in pairs_by_mode.items():
                if mode == 'pt':
                    continue
                osrm_url = osrm_bases.get(mode)
                if not osrm_url:
                    # mark pairs as skipped
                    for o,d in pairs:
                        key = f"{format_coord(o)}|{format_coord(d)}|{mode}"
                        dc.set(key, {"status":"skip","mode":mode})
                    continue
                profile = 'driving' if mode=='car' else ('bicycle' if mode=='bike' else 'foot')
                pair_list = list(pairs)
                # chunk pairs so that each /table request has at most `max_unique_coords` unique coordinates.
                # OSRM often rejects requests with too many coordinates; keep a conservative default of 100.
                max_unique_coords = 100
                tasks = []
                current_chunk = []
                current_pts = set()
                def _flush_chunk():
                    nonlocal current_chunk, current_pts
                    if current_chunk:
                        tasks.append(_table_chunk(session, osrm_url, current_chunk, profile))
                        current_chunk = []
                        current_pts = set()

                for (o, d) in pair_list:
                    # count new unique points this pair would introduce
                    new_pts = 0
                    for p in (o, d):
                        if p not in current_pts:
                            new_pts += 1
                    if len(current_pts) + new_pts > max_unique_coords and current_chunk:
                        _flush_chunk()
                    current_chunk.append((o, d))
                    current_pts.update([o, d])
                # flush remaining
                _flush_chunk()
                
                # Process /table batches with progress logging
                print(f"Starting OSRM /table batches for mode={mode}: {len(tasks)} batches for {len(pair_list)} pairs")
                table_batch_size = 20  # Process in sub-batches for progress
                table_parts = [tasks[i:i+table_batch_size] for i in range(0, len(tasks), table_batch_size)]
                stored_pairs = 0
                failed_batches = 0
                error_counts = {}  # Track error types
                for part_idx, part in enumerate(table_parts):
                    try:
                        results = await asyncio.gather(*part, return_exceptions=True)
                        # merge results
                        for res in results:
                            if isinstance(res, Exception):
                                failed_batches += 1
                                # print(f"DEBUG: OSRM /table batch exception: {res}")
                                continue
                            if not isinstance(res, dict):
                                failed_batches += 1
                                continue
                            # Check for error response from _table_chunk
                            if "_error" in res:
                                failed_batches += 1
                                err_type = res.get("_error", "unknown")
                                error_counts[err_type] = error_counts.get(err_type, 0) + 1
                                if failed_batches <= 5:  # Log first few errors at warning level
                                    err_type = res.get("_status", "unknown")
                                    print(f"WARNING: OSRM /table batch error: {err_type} (status={res.get('_status')}, pairs={res.get('_pairs')})")
                                continue
                            for (o,d), v in res.items():
                                o_s = format_coord(o); d_s = format_coord(d)
                                key = f"{o_s}|{d_s}|{mode}"
                                dc.set(key, {"status":"ok","mode":mode,"distance_m":v.get("distance_m"),"duration_s":v.get("duration_s")})
                                stored_pairs += 1
                    except Exception as e:
                        failed_batches += len(part)
                        print(f"WARNING: OSRM /table part {part_idx+1}/{len(table_parts)} failed: {e}")
                    # Log progress every 10 parts
                    if (part_idx + 1) % 10 == 0 or part_idx == len(table_parts) - 1:
                        print(f"OSRM /table mode={mode}: {part_idx+1}/{len(table_parts)} parts done, {stored_pairs} pairs stored, {failed_batches} batches failed")
                    # Small delay between parts
                    if part_idx < len(table_parts) - 1:
                        await asyncio.sleep(0.02)
                # Log error summary
                if error_counts:
                    print(f"WARNING: OSRM /table mode={mode} error summary: {error_counts}")
                print(f"OSRM /table complete for mode={mode}: {stored_pairs} pairs stored, {failed_batches} batches failed")

            # ensure each qid|mode exists and optionally fetch geometry via /route
            route_tasks = []
            motis_tasks = []
            for q in queries:
                qid = str(q["query_id"])
                origin = (q.get("origin_lon"), q.get("origin_lat"))
                dest = (q.get("dest_lon"), q.get("dest_lat"))
                req_modes = set(q.get("required_modes") or [])
                if "foot" not in req_modes:
                    req_modes = req_modes.union({"foot"})
                for m in req_modes:
                    if m == 'pt':
                        key = f"{qid}|pt"
                        # skip if this PT query wasn't selected by sampling
                        if allowed_pt_qids and qid not in allowed_pt_qids:
                            dc.set(key, {"status":"skip","mode":"pt"})
                            continue
                        if not motis_enabled or not motis_base:
                            dc.set(key, {"status":"skip","mode":"pt"})
                            continue
                        if dc.get(key) is None:
                            depart_bin = int(q.get("depart_time_bin"))
                            day_type = q.get("day_type", "weekday")  # Get day_type for proper date mapping
                            depart_unix = depart_time_unix_fn(depart_bin, day_type)
                            # build allowed modes for MOTIS call; allow overriding via motis_allowed_modes
                            if motis_allowed_modes:
                                allowed = [mm.upper() for mm in motis_allowed_modes]
                                if "WALK" not in allowed:
                                    allowed.insert(0, "WALK")
                            else:
                                q_modes = [mm.upper() for mm in (q.get("required_modes") or [])]
                                allowed = ["WALK"]
                                if "BIKE" in q_modes or osrm_bases.get("bike"):
                                    allowed.append("BIKE")
                                if "CAR" in q_modes or osrm_bases.get("car"):
                                    allowed.append("CAR")
                            # queue an async MOTIS task (processed in batch below)
                            motis_tasks.append((f"{qid}|pt", origin, dest, depart_unix, allowed))
                        continue
                    o_s = format_coord(origin); d_s = format_coord(dest)
                    pair_key = f"{o_s}|{d_s}|{m}"
                    rec = dc.get(pair_key)
                    qkey = f"{qid}|{m}"
                    
                    # If /table result is missing, fallback to /route (instead of marking as fail)
                    if rec is None:
                        osrm_url = osrm_bases.get(m)
                        if osrm_url and dc.get(qkey) is None:
                            if skip_geometries:
                                # When skipping geometries, just mark as fail (will be filled later)
                                dc.set(qkey, {"status":"fail","mode":m,"_note":"table_miss"})
                            else:
                                # Try individual /route call as fallback
                                profile = 'driving' if m=='car' else ('bicycle' if m=='bike' else 'foot')
                                route_tasks.append((osrm_url, profile, origin, dest, qkey, m))  # Pass mode for correct storage
                        elif dc.get(qkey) is None:
                            dc.set(qkey, {"status":"fail","mode":m})
                        continue
                    # attach geometry via /route if missing (or store without geometry if skip_geometries)
                    if dc.get(qkey) is None:
                        if rec.get("status") == "ok":
                            if skip_geometries:
                                # Store duration/distance from /table without geometry
                                dc.set(qkey, {
                                    "status": "ok",
                                    "mode": m,
                                    "distance_m": rec.get("distance_m"),
                                    "duration_s": rec.get("duration_s")
                                })
                            else:
                                osrm_url = osrm_bases.get(m)
                                if osrm_url:
                                    profile = 'driving' if m=='car' else ('bicycle' if m=='bike' else 'foot')
                                    route_tasks.append((osrm_url, profile, origin, dest, qkey, m))  # Pass mode for correct storage
                                else:
                                    dc.set(qkey, rec)
                        else:
                            dc.set(qkey, rec)

            # perform route geometry fetches with concurrency
            async def _route_fetch(session, osrm_url, profile, origin, dest, qkey, mode=None):
                # mode is the logical mode (car/bike/foot), profile is OSRM profile (driving/bicycle/foot)
                if mode is None:
                    mode = 'car' if profile == 'driving' else ('bike' if profile == 'bicycle' else profile)
                # log sampled route requests for inspection
                try:
                    request_logger.maybe_log_route(origin, dest, profile, qkey=qkey)
                except Exception:
                    pass
                url = f"{osrm_url.rstrip('/')}/route/v1/{profile}/{origin[0]},{origin[1]};{dest[0]},{dest[1]}"
                params = {"overview":"full","geometries":"geojson","annotations":"false","alternatives":"false"}
                # log sampled route requests (include full URL with params)
                try:
                    params_qs = urlencode(params)
                    full_url = url + "?" + params_qs
                except Exception:
                    full_url = url
                try:
                    request_logger.maybe_log_route(origin, dest, profile, qkey=qkey, url=full_url)
                except Exception:
                    pass
                # robust retry loop with exponential backoff for OSRM overload
                max_attempts = 6
                j = None
                headers = {"Connection": "close"}
                for attempt in range(max_attempts):
                    try:
                        # progressive timeout: start short, extend on retries
                        attempt_timeout = 30 + (attempt * 15)
                        async with session.get(url, params=params, timeout=attempt_timeout, headers=headers) as r:
                            if r.status == 429:  # Rate limited
                                backoff = min(30, 2 * (2 ** attempt))
                                # print(f"DEBUG: OSRM rate limited (429), backing off {backoff}s")
                                await asyncio.sleep(backoff)
                                continue
                            elif r.status >= 500:  # Server error
                                backoff = min(20, 1 * (2 ** attempt))

                                # print(f"DEBUG: OSRM server error {r.status, backoff}, backing off {r.status, backoff}s")
                                await asyncio.sleep(backoff)
                                continue
                            elif r.status != 200:
                                # print(f"DEBUG: OSRM returned status {r.status}")
                                break  # Non-retryable client error
                            else:
                                try:
                                    j = await r.json()
                                except Exception:
                                    try:
                                        txt = await r.text()
                                        j = json.loads(txt)
                                    except Exception:
                                        j = None
                                break
                    except asyncio.TimeoutError:
                        backoff = min(15, 1 * (2 ** attempt))


                        # print("DEBUG: OSRM call attempt %d/%d timed out, backing off {attempt+1, max_attempts, backoff}s")
                        await asyncio.sleep(backoff)
                        continue
                    except (aiohttp.ClientConnectionError, aiohttp.ServerDisconnectedError, ConnectionResetError, BrokenPipeError, OSError) as e:
                        # transient socket/server disconnects — retry with longer backoff
                        backoff = min(20, 1.5 * (2 ** attempt))


                        # print("DEBUG: OSRM call attempt %d/%d socket error: {attempt+1, max_attempts, e, backoff}, backing off {attempt+1, max_attempts, e, backoff}s")
                        await asyncio.sleep(backoff)
                        continue
                    except Exception as e:
                        # other errors — log and retry conservatively
                        backoff = min(10, 1 * (2 ** attempt))


                        # print("DEBUG: OSRM call attempt %d/%d error: {attempt+1, max_attempts, e, backoff}, backing off {attempt+1, max_attempts, e, backoff}s")
                        await asyncio.sleep(backoff)
                        continue
                if j is None:
                    dc.set(qkey, {"status":"fail","mode":mode})
                    return
                routes = j.get("routes") or j.get("itineraries") or []
                if not routes:
                    dc.set(qkey, {"status":"fail","mode":mode})
                    return
                route = routes[0]
                existing = {"status":"ok","mode":mode}
                try:
                    existing["distance_m"] = float(route.get("distance", None))
                except Exception:
                    pass
                try:
                    existing["duration_s"] = float(route.get("duration", None))
                except Exception:
                    pass
                try:
                    geom = route.get("geometry", {}) or {}
                    coords = geom.get("coordinates", []) if isinstance(geom, dict) else []
                    # drop long walking routes ( >10km ) when profile == foot
                    if profile == 'foot':
                        try:
                            if existing.get("distance_m") is not None and float(existing.get("distance_m")) > 10000:
                                dc.set(qkey, {"status":"drop","mode":mode})
                                return
                        except Exception:
                            pass
                    # simplify geometry for storage
                    try:
                        coords_s = simplify_coords(coords, tol_deg=0.0001)
                    except Exception:
                        coords_s = coords
                    existing["geometry_coords"] = coords_s
                    
                    # Generate WKT LINESTRING for lightweight storage
                    if coords_s and len(coords_s) >= 2:
                        try:
                            points_str = ",".join([f"{c[0]} {c[1]}" for c in coords_s])
                            existing["geometry_wkt"] = f"LINESTRING({points_str})"
                        except Exception:
                            existing["geometry_wkt"] = None
                except Exception:
                    pass
                dc.set(qkey, existing)

            # run route fetch tasks in batches using the already-opened `session` to reuse connections
            if route_tasks:
                print(f"Starting OSRM route geometry fetches for {len(route_tasks)} queries...")
                rtasks = []
                for task_tuple in route_tasks:
                    # Unpack: (osrm_url, profile, origin, dest, qkey, mode)
                    if len(task_tuple) == 6:
                        osrm_url, profile, origin, dest, qkey, mode = task_tuple
                    else:
                        osrm_url, profile, origin, dest, qkey = task_tuple
                        mode = None
                    rtasks.append(_route_fetch(session, osrm_url, profile, origin, dest, qkey, mode))
                # batch to avoid too many concurrent coroutines — use smaller batches with throttling
                batch_size = 50  # Smaller batches for stability
                parts = [rtasks[i:i+batch_size] for i in range(0, len(rtasks), batch_size)]
                total_batches = len(parts)
                completed_batches = 0
                failed_batches = 0
                for batch_idx, part in enumerate(parts):
                    try:
                        # Wrap each batch in a timeout to prevent hanging indefinitely
                        await asyncio.wait_for(
                            asyncio.gather(*part, return_exceptions=True),
                            timeout=180  # 3 minutes max per batch of 50
                        )
                        completed_batches += 1
                    except asyncio.TimeoutError:
                        failed_batches += 1

                        print("WARNING: OSRM batch %d/%d timed out after 180s, continuing...")
                    except Exception as e:
                        failed_batches += 1


                        print("WARNING: OSRM batch %d/%d failed: {batch_idx + 1, total_batches, e}, continuing...")
                    # Log progress every 20 batches or every 1000 routes
                    if (batch_idx + 1) % 20 == 0 or batch_idx == 0:

                        print("OSRM route batches: %d/%d completed (%d failed)")
                    # Small delay between batches to let server recover
                    if batch_idx < total_batches - 1:
                        await asyncio.sleep(0.05)

                print("OSRM route fetching complete: %d/%d batches succeeded")

            # run MOTIS tasks asynchronously (if any)
            if motis_tasks:
                motis_conn = aiohttp.TCPConnector(limit=motis_concurrency, force_close=True)
                motis_timeout_obj = aiohttp.ClientTimeout(total=motis_timeout)
                # Use a bounded queue + worker pool to limit concurrent MOTIS requests and reuse a single session
                async with aiohttp.ClientSession(connector=motis_conn, timeout=motis_timeout_obj) as msess:
                    q = asyncio.Queue()
                    for (qk, o, d, du, allowed) in motis_tasks:
                        await q.put((qk, o, d, du, allowed))

                    # Simple progress counters
                    attempted, succeeded, failed = 0, 0, 0
                    total_tasks = len(motis_tasks)
                    log_interval = max(1, total_tasks // 20)

                    async def _motis_worker():
                        while True:
                            try:
                                qk, o, d, du, allowed = await q.get()
                            except asyncio.CancelledError:
                                break
                            res = None
                            # ensure we always mark task done to avoid queue hang
                            try:
                                # per-task retry/backoff
                                # log sampled MOTIS requests for inspection (include query link)
                                try:
                                    # build MOTIS query URL with params for clickable link
                                    time_iso = datetime.utcfromtimestamp(int(du)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
                                except Exception:
                                    time_iso = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z")
                                try:
                                    allowed_modes_local = [m.upper() for m in allowed]
                                except Exception:
                                    allowed_modes_local = [m.upper() for m in (allowed or [])]
                                if "WALK" not in allowed_modes_local:
                                    allowed_modes_local.insert(0, "WALK")
                                modes_csv = ",".join(dict.fromkeys(allowed_modes_local))
                                motis_params = {
                                    "time": time_iso,
                                    "fromPlace": f"{o[1]},{o[0]}",
                                    "toPlace": f"{d[1]},{d[0]}",
                                    "arriveBy": "true" if motis_arriveby else "false",
                                    "withFares": "true",
                                    "fastestDirectFactor": "1.5",
                                    "joinInterlinedLegs": "false",
                                    "preTransitModes": modes_csv,
                                    "postTransitModes": modes_csv,
                                    "directModes": modes_csv,
                                    "maxTransfers": "3",
                                    "maxMatchingDistance": "250",
                                    "maxDirectTime": "900",
                                    "fromName": f"{o[1]},{o[0]},0"
                                }
                                try:
                                    motis_base_url = motis_base.rstrip('/') + '/api/v5/plan'
                                    motis_full = motis_base_url + '?' + urlencode(motis_params)
                                except Exception:
                                    motis_full = None
                                try:
                                    request_logger.maybe_log_motis(o, d, du, allowed, qkey=qk, url=motis_full)
                                except Exception:
                                    pass

                                for attempt in range(3):
                                    try:
                                        # bound each attempt with an explicit timeout
                                        if use_requests_fallback and executor is not None:
                                            # run blocking requests-based fetch in threadpool
                                            loop = asyncio.get_running_loop()
                                            res = await asyncio.wait_for(
                                                loop.run_in_executor(
                                                    executor,
                                                    fetch_motis_raw_threaded,
                                                    motis_base,
                                                    o,
                                                    d,
                                                    time_iso,
                                                    motis_arriveby,
                                                    allowed_modes_local,
                                                    False,
                                                    motis_timeout
                                                ),
                                                timeout=motis_timeout
                                            )
                                        else:
                                            res = await asyncio.wait_for(
                                                call_motis_async(msess, motis_base, o, d, du, allowed_modes=allowed, arrive_by=motis_arriveby),
                                                timeout=motis_timeout
                                            )
                                        # if call returned a structured error, keep trying (may be transient)
                                        if isinstance(res, dict) and res.get("error"):

                                            # print(f"DEBUG: MOTIS returned error on attempt %d for {attempt, qk, res.get("error"}: {attempt, qk, res.get("error"}"))
                                            # print(f"DEBUG: MOTIS raw: {res.get("raw"}"))
                                            res = None
                                        else:
                                            break
                                    except asyncio.TimeoutError:
                                        # print(f"DEBUG: MOTIS call timed out for {qk}")
                                        pass
                                    except Exception as e:
                                        # print(f"DEBUG: MOTIS call exception for {qk}: {e}")
                                        pass
                                    await asyncio.sleep(0.5 * (2 ** attempt))

                                # Track progress
                                nonlocal attempted, succeeded, failed
                                attempted += 1
                                if attempted % log_interval == 0:

                                    print("MOTIS PT tasks: %d/%d (succeeded=%d, failed=%d)")
                                
                                if res and not (isinstance(res, dict) and res.get("error")):
                                    succeeded += 1
                                    try:
                                        # simplify geometry before storing (if present)
                                        geom_coords = res.get("geometry_coords")
                                        try:
                                            if geom_coords:
                                                geom_coords = simplify_coords(geom_coords, tol_deg=0.0001)
                                        except Exception:
                                            pass
                                        dc.set(qk, {"status":"ok","mode":"pt","distance_m":res.get("distance_m"),"duration_s":res.get("duration_s"),"geometry_coords":geom_coords})
                                    except Exception:
                                        logger.exception("Failed saving MOTIS result for %s", qk)
                                else:
                                    failed += 1
                                    # if we have extra debug info, log it at debug level
                                    try:
                                            pass  # Debug print removed

                                            # print(f"DEBUG: MOTIS failed for {qk, res.get("raw"}, raw response: {qk, res.get("raw"}"))
                                    except Exception:
                                        pass
                                        pass
                                    try:
                                        dc.set(qk, {"status":"fail","mode":"pt"})
                                    except Exception:
                                        pass
                            finally:
                                try:
                                    q.task_done()
                                except Exception:
                                    pass

                    n_workers = min(max(1, motis_concurrency), max(1, len(motis_tasks)))
                    workers = [asyncio.create_task(_motis_worker()) for _ in range(n_workers)]
                    await q.join()
                    for w in workers:
                        w.cancel()
                    await asyncio.gather(*workers, return_exceptions=True)
                    # final progress log

                    print("MOTIS PT tasks completed: attempted=%d succeeded=%d failed=%d")

    def format_coord(p):
        try:
            lon = float(p[0]); lat = float(p[1])
            return f"{round(lon,5)},{round(lat,5)}"
        except Exception:
            return "0,0"

    # run async batcher to fill DB-backed cache
    try:
        run_coro_sync(_batch_tables_and_routes())
    except Exception:
        logger.exception("Async OSRM batching failed; proceeding with whatever results are available.")

    # finalize
    dc.close()
    # also dump a small JSON summary for compatibility
    try:
        with open(out_cache_path, 'w', encoding='utf8') as fh:
            json.dump({"note":"db-backed cache used","path":cache_db_path}, fh)
    except Exception:
        pass
    return None


def _run_routing(args, trips: pd.DataFrame, buildings: gpd.GeoDataFrame, snapped_map: Optional[Dict] = None):
    """
    Routing-only helper: deduplicates queries, precomputes routes, exports results.
    Called both from the early --only-routing path and the normal flow.
    """
    # quick diagnostics
    try:
        total_trips = len(trips)
        car_trips = int(((trips.get("n_cars", 0).fillna(0).astype(int)) > 0).sum()) if "n_cars" in trips.columns else 0
        bike_trips = int(trips.get("has_bicycle", False).fillna(False).astype(bool).sum()) if "has_bicycle" in trips.columns else 0
        pt_trips = int(trips.get("has_pt_card", False).fillna(False).astype(bool).sum()) if "has_pt_card" in trips.columns else 0

        print("Trip mode availability summary: %d total, %d car, %d bike, %d pt")
    except Exception:
        pass

    # deduplicate queries
    print("Deduplicating OD+time queries...")
    queries = deduplicate_od_queries(trips, buildings, args.time_bin, snapped_map=snapped_map)
    queries.to_csv(os.path.join(args.outdir, "route_queries.csv"), index=False)

    print("Wrote route_queries.csv (%d unique queries)")

    # prepare cache and precompute multimodal routes
    cache_path = os.path.join(args.outdir, "routes_cache.json")
    cache_db_path = os.path.join(args.outdir, "routes_cache.db")

    # depart time function
    if args.date:
        base_date = pd.to_datetime(args.date)
    else:
        base_date = pd.to_datetime("2026-01-13")
    weekday_date = pd.to_datetime("2026-01-13")
    weekend_date = pd.to_datetime("2026-01-18")

    def depart_fn(depart_bin_min: int, day_type: str = "weekday") -> int:
        ref_date = weekend_date if day_type == "weekend" else weekday_date
        ts = (ref_date + pd.Timedelta(minutes=int(depart_bin_min))).to_pydatetime()
        if args.tz:
            try:
                ts = pd.Timestamp(ts).tz_localize(args.tz).timestamp()
                return int(ts)
            except Exception:
                return int(pd.Timestamp(ts).timestamp())
        return int(pd.Timestamp(ts).timestamp())

    osrm_bases = {"car": args.osrm_car, "bike": args.osrm_bike, "foot": args.osrm_foot}
    motis_base = args.motis

    print("Beginning route precomputation (this may take time)...")
    required_keys = set()
    for _, r in queries.iterrows():
        qid = str(r["query_id"]) if "query_id" in r else None
        if not qid:
            continue
        modes = r.get("required_modes") or []
        if "foot" not in modes:
            modes = modes + ["foot"]
        for m in modes:
            required_keys.add(f"{qid}|{m}")

    try:
        dc_exist = DiskCache(cache_db_path)
        existing_keys = set(dc_exist.keys())
        dc_exist.close()
    except Exception:
        existing_keys = set()
    missing = required_keys - existing_keys

    if missing:
        motis_enabled = not args.no_motis
        motis_allowed_modes = None
        if args.motis_allowed_modes:
            motis_allowed_modes = [m.strip() for m in args.motis_allowed_modes.split(',') if m.strip()]
        batch_resolve_multimodal(
            queries,
            osrm_bases,
            motis_base,
            cache_db_path,
            depart_fn,
            args.time_bin,
            cache_path,
            motis_arriveby=args.motis_arriveby,
            motis_enabled=motis_enabled,
            motis_timeout=args.motis_timeout,
            motis_concurrency=args.motis_concurrency,
            motis_max_pt_queries=args.motis_max_pt_queries,
            motis_allowed_modes=motis_allowed_modes,
            motis_sample_seed=args.motis_sample_seed,
            skip_geometries=args.skip_geometries
        )
        print(f"Route precomputation submitted (db cache: {cache_db_path}).")
    else:
        print(f"All required routes already present in DB cache ({cache_db_path}). Skipping precomputation.")

    # export routes as GeoJSON
    print("Exporting routes_geojson...")
    routes_geojson_path = os.path.join(args.outdir, "routes_multimodal.geojson")
    routes_csv_path = os.path.join(args.outdir, "routes_multimodal.csv")
    rows = []
    csv_rows = []
    try:
        dc = DiskCache(cache_db_path)
        for k in dc.keys():
            try:
                if '|' not in k:
                    continue
                val = dc.get(k)
                if not val or val.get("status") != "ok":
                    continue
                qid, mode = k.split("|", 1)
                coords = val.get("geometry_coords") or []
                geometry_wkt = val.get("geometry_wkt")
                csv_rows.append({
                    "query_id": qid,
                    "mode": mode,
                    "distance_m": val.get("distance_m"),
                    "duration_s": val.get("duration_s"),
                    "geometry_wkt": geometry_wkt
                })
                if not coords:
                    continue
                geom = LineString([(c[0], c[1]) for c in coords])
                rows.append({"query_id": qid, "mode": mode, "distance_m": val.get("distance_m"), "duration_s": val.get("duration_s"), "geometry": geom})
            except Exception:
                continue
        dc.close()
    except Exception:
        rows = []
        csv_rows = []

    if csv_rows:
        csv_df = pd.DataFrame(csv_rows)
        csv_df.to_csv(routes_csv_path, index=False)

        print("Wrote routes_multimodal.csv with %d routes (WKT geometry for GAMA)")

    if rows:
        gdf = gpd.GeoDataFrame(rows, geometry="geometry", crs="EPSG:4326")
        gdf.to_file(routes_geojson_path, driver="GeoJSON")

        print("Wrote routes_multimodal.geojson with %d routes")
    else:
        print("No route geometries to write.")

    try:
        with open(cache_path, "w", encoding="utf8") as fh:
            json.dump({"db_cache": cache_db_path}, fh)
    except Exception:
        pass

    print(f"All outputs written to {args.outdir}")
    print("Done.")


# ---------------------------
# Separate geometry fetching
# ---------------------------
def fetch_geometries_for_cache(
    cache_db_path: str,
    osrm_bases: Dict[str, str],
    concurrency: int = 100,
    batch_size: int = 200,
    use_simplified: bool = False,
    geometry_db_path: Optional[str] = None
):
    """
    Fetch geometries for all cache entries that have duration/distance but no geometry.
    This is much faster when run separately with high concurrency after /table pass.
    
    Args:
        cache_db_path: Path to SQLite cache DB (source for keys/coords)
        osrm_bases: Dict mapping mode -> OSRM base URL
        concurrency: Number of concurrent connections (default 100)
        batch_size: Number of requests per batch (default 200)
        use_simplified: If True, use straight-line geometries instead of fetching
        geometry_db_path: If provided, write geometries to separate DB (default: same as cache_db_path)
    """
    dc = DiskCache(cache_db_path)
    
    # Use separate geometry DB if specified
    if geometry_db_path and geometry_db_path != cache_db_path:
        geom_dc = DiskCache(geometry_db_path)
        print(f"Writing geometries to separate DB: {geometry_db_path}")
    else:
        geom_dc = dc
        geometry_db_path = cache_db_path
    
    # Find all entries that need geometries
    entries_needing_geom = []
    all_keys = list(dc.keys())

    print("Scanning %d cache entries for missing geometries...")
    
    # If using separate geom DB, check which keys already exist there
    existing_geom_keys = set()
    if geom_dc != dc:
        existing_geom_keys = set(geom_dc.keys())

        print("Geometry DB already has %d entries")
    
    for k in all_keys:
        try:
            v = dc.get(k)
            if v is None:
                continue
            # Skip if already has geometry in geom_dc (separate DB case)
            if geom_dc != dc and k in existing_geom_keys:
                continue
            # Skip if already has geometry in main cache (same DB case)
            if geom_dc == dc and (v.get("geometry_coords") or v.get("geometry_wkt")):
                continue
            # Skip if not ok status
            if v.get("status") != "ok":
                continue
            # Skip PT (handled separately by MOTIS)
            mode = v.get("mode")
            if mode == "pt":
                continue
            # Parse the key to get coordinates: format is "lon,lat|lon,lat|mode" or "qid|mode"
            parts = k.split("|")
            if len(parts) == 3:
                # Pair-level key: "o_lon,o_lat|d_lon,d_lat|mode"
                try:
                    o_parts = parts[0].split(",")
                    d_parts = parts[1].split(",")
                    origin = (float(o_parts[0]), float(o_parts[1]))
                    dest = (float(d_parts[0]), float(d_parts[1]))
                    entries_needing_geom.append((k, origin, dest, mode, v))
                except Exception:
                    continue
            elif len(parts) == 2:
                # Query-level key: "qid|mode" - need to look up coords from route_queries.csv
                # For now, skip these - they should have coords from pair-level entries
                continue
        except Exception:
            continue
    

    print("Found %d entries needing geometries")
    
    if not entries_needing_geom:
        dc.close()
        if geom_dc != dc:
            geom_dc.close()
        return
    
    if use_simplified:
        # Use straight-line geometries (very fast, no network calls)
        print("Generating simplified straight-line geometries...")
        updated = 0
        for k, origin, dest, mode, existing in entries_needing_geom:
            try:
                # Create 2-point LINESTRING from origin to dest
                coords = [[origin[0], origin[1]], [dest[0], dest[1]]]
                wkt = f"LINESTRING({origin[0]} {origin[1]},{dest[0]} {dest[1]})"
                # Store geometry data (only geometry fields in geom_dc)
                geom_data = {
                    "geometry_coords": coords,
                    "geometry_wkt": wkt,
                    "mode": mode
                }
                geom_dc.set(k, geom_data)
                updated += 1
            except Exception as e:
                # print(f"DEBUG: Failed to set simplified geometry: {e}")
                pass
        print(f"Added simplified geometries to {updated} entries in {geometry_db_path}")
        dc.close()
        if geom_dc != dc:
            geom_dc.close()
        return
    
    # Fetch real geometries from OSRM with high concurrency
    async def _fetch_geometry(session: aiohttp.ClientSession, osrm_url: str, profile: str, 
                              origin: Tuple[float, float], dest: Tuple[float, float], 
                              key: str, existing: Dict):
        """Fetch single route geometry."""
        url = f"{osrm_url.rstrip('/')}/route/v1/{profile}/{origin[0]},{origin[1]};{dest[0]},{dest[1]}"
        params = {"overview": "full", "geometries": "geojson", "annotations": "false", "alternatives": "false"}
        
        max_attempts = 3
        for attempt in range(max_attempts):
            try:
                async with session.get(url, params=params, timeout=30) as r:
                    if r.status == 429:
                        await asyncio.sleep(0.5 * (2 ** attempt))
                        continue
                    if r.status >= 500:
                        await asyncio.sleep(0.2 * (2 ** attempt))
                        continue
                    if r.status != 200:
                        return None
                    j = await r.json()
                    routes = j.get("routes") or []
                    if not routes:
                        return None
                    route = routes[0]
                    geom = route.get("geometry", {}) or {}
                    coords = geom.get("coordinates", []) if isinstance(geom, dict) else []
                    if coords:
                        # Simplify for storage
                        try:
                            ls = LineString(coords)
                            simp = ls.simplify(0.0001, preserve_topology=True)
                            coords = [[float(c[0]), float(c[1])] for c in list(simp.coords)]
                        except Exception:
                            pass
                        # Build WKT
                        if len(coords) >= 2:
                            points_str = ",".join([f"{c[0]} {c[1]}" for c in coords])
                            wkt = f"LINESTRING({points_str})"
                        else:
                            wkt = None
                        return (key, coords, wkt, existing)
                    return None
            except asyncio.TimeoutError:
                await asyncio.sleep(0.3 * (2 ** attempt))
            except Exception as e:
                await asyncio.sleep(0.2 * (2 ** attempt))
        return None
    
    async def _batch_fetch_geometries():
        timeout = aiohttp.ClientTimeout(total=60, connect=10, sock_read=30)
        connector = aiohttp.TCPConnector(limit=concurrency, force_close=True)
        
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            # Group by mode for correct OSRM endpoint
            by_mode = {}
            for entry in entries_needing_geom:
                k, origin, dest, mode, existing = entry
                if mode not in by_mode:
                    by_mode[mode] = []
                by_mode[mode].append(entry)
            
            total_updated = 0
            total_failed = 0
            
            for mode, entries in by_mode.items():
                osrm_url = osrm_bases.get(mode)
                if not osrm_url:


                    print("WARNING: No OSRM URL for mode {mode, len(entries}, skipping %d entries")
                    continue
                
                profile = 'driving' if mode == 'car' else ('bicycle' if mode == 'bike' else 'foot')


                print(f"Fetching geometries for mode={mode}: {len(entries)} entries with concurrency={concurrency}")
                
                # Process in batches
                batches = [entries[i:i+batch_size] for i in range(0, len(entries), batch_size)]
                
                for batch_idx, batch in enumerate(batches):
                    tasks = []
                    for k, origin, dest, m, existing in batch:
                        tasks.append(_fetch_geometry(session, osrm_url, profile, origin, dest, k, existing))
                    
                    results = await asyncio.gather(*tasks, return_exceptions=True)
                    
                    batch_updated = 0
                    batch_failed = 0
                    for res in results:
                        if isinstance(res, Exception) or res is None:
                            batch_failed += 1
                            continue
                        try:
                            k, coords, wkt, existing = res
                            # Store geometry data to separate geom DB
                            geom_data = {
                                "geometry_coords": coords,
                                "geometry_wkt": wkt,
                                "mode": mode
                            }
                            geom_dc.set(k, geom_data)
                            batch_updated += 1
                        except Exception:
                            batch_failed += 1
                    
                    total_updated += batch_updated
                    total_failed += batch_failed
                    
                    if (batch_idx + 1) % 10 == 0 or batch_idx == len(batches) - 1:


                        print(f"Mode={mode}: {batch_idx + 1}/{len(batches)} batches done, {total_updated} updated, {total_failed} failed")
                    
                    # Small delay between batches
                    if batch_idx < len(batches) - 1:
                        await asyncio.sleep(0.02)
            


            print("Geometry fetching complete: %d updated, %d failed (saved to {total_updated, total_failed, geometry_db_path})")
    
    run_coro_sync(_batch_fetch_geometries())
    dc.close()
    if geom_dc != dc:
        geom_dc.close()


def add_simplified_geometries_to_cache(cache_db_path: str, queries_csv_path: str, geometry_db_path: Optional[str] = None):
    """
    Add simplified straight-line geometries to all query-level cache entries.
    Reads origin/dest from route_queries.csv and updates cache entries.
    
    Args:
        cache_db_path: Path to routes cache DB (source for keys)
        queries_csv_path: Path to route_queries.csv with coordinates
        geometry_db_path: If provided, write geometries to separate DB
    """
    dc = DiskCache(cache_db_path)
    
    # Use separate geometry DB if specified
    if geometry_db_path and geometry_db_path != cache_db_path:
        geom_dc = DiskCache(geometry_db_path)
        print(f"Writing geometries to separate DB: {geometry_db_path}")
    else:
        geom_dc = dc
        geometry_db_path = cache_db_path
    
    # Load queries to get coordinates
    queries_df = pd.read_csv(queries_csv_path)

    print(f"Loaded {len(queries_df)} queries from {queries_csv_path}")
    
    # Build lookup: query_id -> (origin_lon, origin_lat, dest_lon, dest_lat)
    query_coords = {}
    for _, r in queries_df.iterrows():
        qid = str(r.get("query_id", ""))
        try:
            o_lon = float(r.get("origin_lon"))
            o_lat = float(r.get("origin_lat"))
            d_lon = float(r.get("dest_lon"))
            d_lat = float(r.get("dest_lat"))
            query_coords[qid] = (o_lon, o_lat, d_lon, d_lat)
        except Exception:
            continue
    

    print("Built coordinate lookup for %d queries")
    
    # Scan cache and update entries lacking geometry
    all_keys = list(dc.keys())
    updated = 0
    skipped_has_geom = 0
    skipped_no_coords = 0
    skipped_not_ok = 0
    
    for k in all_keys:
        try:
            v = dc.get(k)
            if v is None:
                continue
            # Check if geometry already exists in geom_dc
            existing_geom = geom_dc.get(k) if geom_dc != dc else None
            if existing_geom and (existing_geom.get("geometry_coords") or existing_geom.get("geometry_wkt")):
                skipped_has_geom += 1
                continue
            # Skip if not ok
            if v.get("status") != "ok":
                skipped_not_ok += 1
                continue
            
            mode = v.get("mode", "unknown")
            
            # Parse key to get query_id
            parts = k.split("|")
            if len(parts) == 2:
                qid = parts[0]
            elif len(parts) == 3:
                # Pair-level key, extract coords directly
                try:
                    o_parts = parts[0].split(",")
                    d_parts = parts[1].split(",")
                    o_lon, o_lat = float(o_parts[0]), float(o_parts[1])
                    d_lon, d_lat = float(d_parts[0]), float(d_parts[1])
                    coords = [[o_lon, o_lat], [d_lon, d_lat]]
                    wkt = f"LINESTRING({o_lon} {o_lat},{d_lon} {d_lat})"
                    geom_data = {
                        "geometry_coords": coords,
                        "geometry_wkt": wkt,
                        "mode": mode
                    }
                    geom_dc.set(k, geom_data)
                    updated += 1
                    continue
                except Exception:
                    skipped_no_coords += 1
                    continue
            else:
                skipped_no_coords += 1
                continue
            
            # Look up coordinates
            if qid not in query_coords:
                skipped_no_coords += 1
                continue
            
            o_lon, o_lat, d_lon, d_lat = query_coords[qid]
            coords = [[o_lon, o_lat], [d_lon, d_lat]]
            wkt = f"LINESTRING({o_lon} {o_lat},{d_lon} {d_lat})"
            geom_data = {
                "geometry_coords": coords,
                "geometry_wkt": wkt,
                "mode": mode
            }
            geom_dc.set(k, geom_data)
            updated += 1
            
        except Exception as e:

            # print(f"DEBUG: Error processing key {k, e}: {k, e}")
            continue
    
    dc.close()
    if geom_dc != dc:
        geom_dc.close()


    print("Simplified geometries: updated=%d, skipped_has_geom=%d, skipped_no_coords=%d, skipped_not_ok=%d (saved to {updated, skipped_has_geom, skipped_no_coords, skipped_not_ok, geometry_db_path})")


# ---------------------------
# Main pipeline
# ---------------------------
def main():
    p = argparse.ArgumentParser()
    p.add_argument("--people", required=True)
    p.add_argument("--hetus_people", required=True)
    p.add_argument("--diaries", required=True)
    p.add_argument("--buildings", required=True)
    p.add_argument("--pois", required=False, default=None)
    p.add_argument("--osrm-car", default="http://localhost:5000")
    p.add_argument("--osrm-bike", default="http://localhost:5001")
    p.add_argument("--osrm-foot", default="http://localhost:5002")
    p.add_argument("--motis", default="http://localhost:8080")
    p.add_argument("--motis-arriveby", action="store_true", help="Use arriveBy=true in MOTIS requests (default false)")
    p.add_argument("--no-motis", action="store_true", help="Disable MOTIS PT queries (default: enabled)")
    p.add_argument("--motis-timeout", type=int, default=60, help="Timeout (s) for MOTIS HTTP requests")
    p.add_argument("--motis-concurrency", type=int, default=20, help="Concurrent connections for MOTIS requests")
    p.add_argument("--motis-max-pt-queries", type=int, default=None, help="Limit number of PT queries to MOTIS (for load control)")
    p.add_argument("--motis-allowed-modes", type=str, default=None, help="Comma-separated allowed modes for MOTIS (e.g. WALK,BIKE,CAR)")
    p.add_argument("--motis-sample-seed", type=int, default=42, help="Seed for deterministic MOTIS query sampling")
    p.add_argument("--motis-test-from", type=str, default=None, help="Test origin for MOTIS dump as 'lat,lon' (e.g. 47.83743,13.26823)")
    p.add_argument("--motis-test-to", type=str, default=None, help="Test destination for MOTIS dump as 'lat,lon' (e.g. 47.82566,13.0146)")
    p.add_argument("--motis-test-time", type=str, default=None, help="Test time for MOTIS dump in ISO UTC (e.g. 2024-08-01T21:00:00Z)")
    p.add_argument("--motis-dump-condensed", type=str, default=None, help="If set, fetch MOTIS plan for test coords/time and write condensed JSON to this file then exit")
    p.add_argument("--diary-meta", default=None, help="HETUS diary metadata CSV (ddfile) with weekend flag DDV1A")
    p.add_argument("--max-people", type=int, default=None, help="Limit processing to first N people for testing")
    p.add_argument("--date", default=None, help="Reference date YYYY-MM-DD for diary times -> unix ts")
    p.add_argument("--tz", default=None, help="Timezone name, e.g. Europe/Vienna (optional)")
    # use 5-minute resolution by default
    p.add_argument("--time-bin", type=int, default=5)
    p.add_argument("--batch-size", type=int, default=10000, help="Number of people to process in each batch")
    p.add_argument("--only-routing", action="store_true", help="Skip episode generation and building assignment, verify/load trips.csv and proceed to routing")
    p.add_argument("--skip-geometries", action="store_true", help="Skip fetching route geometries (only get duration/distance via /table)")
    p.add_argument("--fetch-geometries", action="store_true", help="Only fetch geometries for existing cache entries that lack them")
    p.add_argument("--geometry-db", type=str, default=None, help="Separate DB file for geometries (default: routes_geometry.db in outdir)")
    p.add_argument("--geometry-concurrency", type=int, default=100, help="Concurrent connections for geometry fetching (default 100)")
    p.add_argument("--geometry-batch-size", type=int, default=200, help="Batch size for geometry fetching (default 200)")
    p.add_argument("--simplified-geometries", action="store_true", help="Use simplified straight-line geometries instead of fetching real routes")
    p.add_argument("--outdir", default="out_precompute")
    p.add_argument("--seed", type=int, default=42)
    args = p.parse_args()

    # If user requested a single MOTIS fetch + condensed dump, do it and exit early.
    if args.motis_dump_condensed:
        if not (args.motis_test_from and args.motis_test_to and args.motis_test_time):
            print("ERROR: --motis-dump-condensed requires --motis-test-from, --motis-test-to and --motis-test-time")
            return 1
        try:
            of = [float(x.strip()) for x in args.motis_test_from.split(",")]
            ot = [float(x.strip()) for x in args.motis_test_to.split(",")]
            # user provides 'lat,lon' -> convert to internal (lon,lat)
            origin = (of[1], of[0])
            dest = (ot[1], ot[0])
        except Exception:
            print("ERROR: Invalid --motis-test-from/to coordinate format; expected 'lat,lon'")
            return 1
        raw = fetch_motis_raw(args.motis, origin, dest, args.motis_test_time, arrive_by=args.motis_arriveby, allowed_modes=(args.motis_allowed_modes.split(",") if args.motis_allowed_modes else None), with_fares=False, timeout=args.motis_timeout)
        condensed = condense_motis_plan(raw)
        try:
            with open(args.motis_dump_condensed, 'w', encoding='utf8') as fh:
                json.dump(condensed, fh, ensure_ascii=False, indent=2)
            print(f"Wrote condensed MOTIS plan to {args.motis_dump_condensed}")
            return 0
        except Exception as e:
            print(f"ERROR: Failed to write condensed MOTIS output: {e}")
            return 1

    # =====================================================================
    # EARLY EXIT FOR --fetch-geometries: Only fetch geometries for existing cache
    # =====================================================================
    if args.fetch_geometries:
        cache_db_path = os.path.join(args.outdir, "routes_cache.db")
        queries_csv_path = os.path.join(args.outdir, "route_queries.csv")
        
        # Determine geometry DB path
        if args.geometry_db:
            geometry_db_path = args.geometry_db
        else:
            geometry_db_path = os.path.join(args.outdir, "routes_geometry.db")
        
        if not os.path.exists(cache_db_path):
            print(f"ERROR: Cache DB not found at {cache_db_path}. Run routing first.")
            return 1
        
        osrm_bases = {"car": args.osrm_car, "bike": args.osrm_bike, "foot": args.osrm_foot}
        
        if args.simplified_geometries:
            print("Adding simplified straight-line geometries...")
            if os.path.exists(queries_csv_path):
                add_simplified_geometries_to_cache(cache_db_path, queries_csv_path, geometry_db_path)
            else:
                # Fallback to pair-level entries
                fetch_geometries_for_cache(
                    cache_db_path,
                    osrm_bases,
                    concurrency=args.geometry_concurrency,
                    batch_size=args.geometry_batch_size,
                    use_simplified=True,
                    geometry_db_path=geometry_db_path
                )
        else:

            print("Fetching real route geometries from OSRM (concurrency=%d, batch_size=%d)...")
            fetch_geometries_for_cache(
                cache_db_path,
                osrm_bases,
                concurrency=args.geometry_concurrency,
                batch_size=args.geometry_batch_size,
                use_simplified=False,
                geometry_db_path=geometry_db_path
            )
        
        print(f"Geometry fetching complete. Geometries saved to: {geometry_db_path}")
        return 0

    ensure_dir(args.outdir)
    rng = np.random.default_rng(args.seed)

    print("Loading inputs...")
    people = read_people(args.people, dtype=str)
    if args.max_people:
        people = people.head(args.max_people)
    # read diary metadata (ddfile) if provided
    dd_meta = None
    if args.diary_meta:
        try:
            dd_meta = pd.read_csv(args.diary_meta, dtype=str, sep=None, engine='python')
        except Exception:
            dd_meta = None
    hetus_people = pd.read_csv(args.hetus_people, dtype=str, sep=None, engine='python')
    diaries = pd.read_csv(args.diaries, dtype=str, sep=None, engine='python')
    buildings = gpd.read_file(args.buildings)
    pois_path = args.pois

    # prepare buildings
    if "id" not in buildings.columns:
        buildings = buildings.reset_index().rename(columns={"index":"id"})
    buildings["id"] = buildings["id"].astype(str)
    
    # Output paths
    out_eps_path = os.path.join(args.outdir, "persons_with_episodes.csv")
    out_trips_path = os.path.join(args.outdir, "trips.csv")
    snapped_cache = os.path.join(args.outdir, "building_snapped.json")
    
    # =====================================================================
    # EARLY EXIT FOR --only-routing: Skip all episode/trip generation
    # =====================================================================
    if args.only_routing:
        print("--only-routing: Skipping episode generation, loading existing trips...")
        if not os.path.exists(out_trips_path):
            print(f"ERROR: Trips file {out_trips_path} not found. Cannot proceed with --only-routing.")
            return
        # Load snapped map
        try:
            snapped_map = compute_snapped_building_points(buildings, args.osrm_foot, "driving", snapped_cache)
        except Exception:
            snapped_map = None
        # Load trips and jump to routing
        try:
            trips = pd.read_csv(out_trips_path, low_memory=False)

            print("Successfully loaded %d trips.")
        except Exception as e:
            print(f"ERROR: Failed to read trips.csv: {e}")
            return
        # Normalize columns
        if "n_cars" in trips.columns:
            try:
                trips["n_cars"] = pd.to_numeric(trips["n_cars"], errors="coerce").fillna(0).astype(int)
            except Exception:
                trips["n_cars"] = 0
        if "has_bicycle" in trips.columns:
            trips["has_bicycle"] = trips["has_bicycle"].apply(lambda v: str(v).strip().lower() in ("1","true","yes","y","t") if pd.notna(v) else False)
        if "has_pt_card" in trips.columns:
            trips["has_pt_card"] = trips["has_pt_card"].apply(lambda v: str(v).strip().lower() in ("1","true","yes","y","t") if pd.notna(v) else False)
        if "availability_of_car" in trips.columns:
            trips["availability_of_car"] = trips["availability_of_car"].fillna("never").astype(str)
        def _norm_id(x):
            s = str(x).strip()
            if s.endswith(".0"):
                return s[:-2]
            return s
        if "origin_building" in trips.columns:
            trips["origin_building"] = trips["origin_building"].apply(_norm_id)
        if "dest_building" in trips.columns:
            trips["dest_building"] = trips["dest_building"].apply(_norm_id)
        # Jump to routing section (defined below after full pipeline)
        _run_routing(args, trips, buildings, snapped_map)
        return
    # =====================================================================
    # END EARLY EXIT
    # =====================================================================

    # infer capacity if missing
    if "capacity" not in buildings.columns:
        def infer_capacity(r):
            try:
                flats = r.get("flats")
                if pd.notna(flats) and str(flats).strip()!="":
                    return int(float(flats))
            except Exception:
                pass
            try:
                levels = r.get("levels")
                if pd.notna(levels) and str(levels).strip()!="":
                    return int(math.ceil(float(levels) * 2.5))
            except Exception:
                pass
            return 1
        buildings["capacity"] = buildings.apply(infer_capacity, axis=1)

    # map pois -> buildings and enrich
    buildings = map_pois_to_buildings(pois_path, buildings) if pois_path else map_pois_to_buildings(None, buildings)

    # collapse diaries to episodes
    print("Collapsing diaries into episodes...")
    episodes = collapse_diary_to_episodes(diaries)

    # build diary index with meta
    print("Indexing HETUS diaries by person attributes...")
    diary_index = build_diary_index_with_meta(episodes, hetus_people, diary_meta=dd_meta)

    # sample diary for each synthetic person and assign buildings
    print("Sampling diaries for synthetic people and assigning buildings...")
    person_eps_parts = []
    building_muni_field = next((c for c in ("ref:at:gkz","gemeinde_id","muni_id","bezirk_id","municipality") if c in buildings.columns), None)
    # read POIs once (avoid repeated reads inside loop)
    pois_gdf = None
    if pois_path:
        try:
            pois_gdf = gpd.read_file(pois_path)
        except Exception:
            pois_gdf = None
    # build a lightweight token -> building_id index from POIs to avoid repeated apply/filter
    if pois_gdf is not None and not pois_gdf.empty and "building_id_mapped" in pois_gdf.columns:
        try:
            POI_BUILDING_TOKEN_INDEX.clear()
            for _, pr in pois_gdf.iterrows():
                bid = pr.get("building_id_mapped")
                if pd.isna(bid):
                    continue
                bid = str(bid)
                text = " ".join([str(pr.get(c, "")) for c in ("amenity","shop","office","tourism") if pd.notna(pr.get(c))])
                if not text:
                    continue
                toks = set(re.findall(r"\w+", text.lower()))
                for t in toks:
                    POI_BUILDING_TOKEN_INDEX.setdefault(t, set()).add(bid)
        except Exception:
            POI_BUILDING_TOKEN_INDEX.clear()
    total_people = len(people)
    # person attribute columns to propagate into episodes/trips
    person_attr_cols = [c for c in ("n_cars","has_bicycle","has_pt_card","availability_of_car","has_license") if c in people.columns]

    # Vectorized diary sampling for all people (weekday + weekend)

    print("Vectorized sampling diaries for %d people...")
    weekday_selected = vectorized_select_diaries(people, diary_index, rng, prefer_weekend=False)
    weekend_selected = vectorized_select_diaries(people, diary_index, rng, prefer_weekend=True)

    # helper to extract pid/hid series
    pid_col = next((c for c in ("person_id", "PERSON_ID", "pid", "PID") if c in people.columns), None)
    hid_col = next((c for c in ("household_id", "HOUSEHOLD_ID", "hid", "HID") if c in people.columns), None)
    if pid_col is None or hid_col is None:
        raise ValueError("Synthetic population must contain person and household id columns")

    # Compute snapped building coordinates early for distance calculations
    # Moved before batch processing to be available globally
    snapped_cache = os.path.join(args.outdir, "building_snapped.json")
    try:
        snapped_map = compute_snapped_building_points(buildings, args.osrm_foot, "driving", snapped_cache)
    except Exception:
        snapped_map = None

    # Load workplace assignments once
    workplace_df = None
    workplace_path = os.path.join(args.outdir, "workplaces_assigned.csv")
    workplace_cache = {} # Dict[str, str] mapping PID -> building_id
    if os.path.exists(workplace_path):
        try:
            wdf = pd.read_csv(workplace_path)
            if "workplace_building_id" in wdf.columns and "PID" in wdf.columns:
                 # Create efficient lookup
                 workplace_cache = pd.Series(
                    wdf["workplace_building_id"].astype(str).values,
                    index=wdf["PID"].astype(str).values
                 ).to_dict()

            print("Loaded workplace assignments for %d people")
        except Exception as e:
            print(f"WARNING: Failed to load workplace assignments: {e}")

    # Pre-compute id_str and coordinate columns for fast lookups
    buildings["id_str"] = buildings["id"].astype(str)
    _bld_lon_rad = np.full(len(buildings), np.nan)
    _bld_lat_rad = np.full(len(buildings), np.nan)
    if snapped_map:
        _id_str_vals = buildings["id_str"].values
        for _i, _bid in enumerate(_id_str_vals):
            _coords = snapped_map.get(_bid)
            if _coords:
                _bld_lon_rad[_i] = np.radians(_coords[0])
                _bld_lat_rad[_i] = np.radians(_coords[1])
    buildings["_lon_rad"] = _bld_lon_rad
    buildings["_lat_rad"] = _bld_lat_rad
    print(f"Pre-computed coordinate arrays for {len(buildings)} buildings ({int(np.isfinite(_bld_lon_rad).sum())} with coords)")

    # Pre-compute buildings by district for fast lookup during assignment
    print("Pre-computing district building caches...")
    DISTRICT_BUILDINGS_CACHE.clear()
    if building_muni_field and building_muni_field in buildings.columns:
        buildings_str_muni = buildings[building_muni_field].astype(str)
        unique_districts = buildings_str_muni.str[:3].unique()
        for district in unique_districts:
            district_mask = buildings_str_muni.str[:3] == district
            DISTRICT_BUILDINGS_CACHE[district] = buildings[district_mask].copy()

        print("Pre-computed building caches for %d districts")

    # Pre-compute numpy arrays per district for fast gravity model (avoids GeoDataFrame ops in inner loop)
    _district_nr_arrays: Dict[str, Tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for _dist, _cand_gdf in DISTRICT_BUILDINGS_CACHE.items():
        _nr_mask = _cand_gdf.get("nonresidential", pd.Series(False, index=_cand_gdf.index))
        if hasattr(_nr_mask, 'any') and _nr_mask.any():
            _nr = _cand_gdf[_nr_mask]
        else:
            _nr = _cand_gdf
        _nr_ids = (_nr["id_str"].values if "id_str" in _nr.columns else _nr["id"].astype(str).values).copy()
        _nr_lons = _nr["_lon_rad"].values.copy() if "_lon_rad" in _nr.columns else np.full(len(_nr), np.nan)
        _nr_lats = _nr["_lat_rad"].values.copy() if "_lat_rad" in _nr.columns else np.full(len(_nr), np.nan)
        _district_nr_arrays[_dist] = (_nr_ids, _nr_lons, _nr_lats)

        print(f"District {_dist}: {len(_nr_ids)} nonresidential candidates ({int(np.isfinite(_nr_lons).sum())} with coords)")
    _default_district_arr = next(iter(_district_nr_arrays.values())) if _district_nr_arrays else None

    # initialize output files
    out_eps_path = os.path.join(args.outdir, "persons_with_episodes.csv")
    out_trips_path = os.path.join(args.outdir, "trips.csv")
    
    if args.only_routing:
        print(f"Skipping episode generation and building assignment (using existing {out_trips_path})")
        if not os.path.exists(out_trips_path):
            print(f"ERROR: Trips file {out_trips_path} not found. Cannot proceed with --only-routing.")
            return
    else:
        if os.path.exists(out_eps_path): os.remove(out_eps_path)
        if os.path.exists(out_trips_path): os.remove(out_trips_path)

    # BATCH PROCESSING
    total_people = len(people)
    batch_size = getattr(args, "batch_size", 10000)
    num_batches = math.ceil(total_people / batch_size)
    
    # Store unique queries globally to avoid reading trips file repeatedly if possible
    # But for massive scale, we'll read trips.csv at the end.

    for b_idx in (range(num_batches) if not args.only_routing else []):
        start_i = b_idx * batch_size
        end_i = min((b_idx + 1) * batch_size, total_people)

        print("Processing batch %d/%d (people %d-%d)...")
        
        people_batch = people.iloc[start_i:end_i].copy()
        
        person_eps_parts = []
        # build episodes for this batch

        print("Building episodes for batch %d...")
        
        # Pre-allocate for performance
        batch_count = len(people_batch)
        
        # Use index-based iteration instead of iterrows for speed
        _batch_indices = people_batch.index.tolist()
        _batch_records = people_batch.to_dict('records')
        _propagate_cols = person_attr_cols + ["home_building_id"]
        for i, (idx, prow) in enumerate(zip(_batch_indices, _batch_records)):
            if i % 1000 == 0 and i > 0:

                print("  ... person %d/%d in batch")

            pid_val = str(prow.get(pid_col, ""))
            hid_val = str(prow.get(hid_col, ""))
            
            selw = weekday_selected[idx]
            if selw is None:
                eps_w = pd.DataFrame([{"HID": hid_val, "PID": pid_val, "DIARY":"1", "start_slot":1, "end_slot":144, "start_min":timeslot_to_minutes(1), "end_min":timeslot_to_minutes(144)+9, "MACT_GR":"1", "WHERE":"home","WGHT2":1.0, "day_type":"weekday"}])
            else:
                eps_w = selw.get("episodes").copy().reset_index(drop=True)
                eps_w["day_type"] = "weekday"
            eps_w["HID"] = hid_val
            eps_w["PID"] = pid_val
            for ac in _propagate_cols:
                eps_w[ac] = prow.get(ac)
            person_eps_parts.append(eps_w)

            seln = weekend_selected[idx]
            if seln is None:
                eps_e = pd.DataFrame([{"HID": hid_val, "PID": pid_val, "DIARY":"1", "start_slot":1, "end_slot":144, "start_min":timeslot_to_minutes(1), "end_min":timeslot_to_minutes(144)+9, "MACT_GR":"1", "WHERE":"home","WGHT2":1.0, "day_type":"weekend"}])
            else:
                eps_e = seln.get("episodes").copy().reset_index(drop=True)
                eps_e["day_type"] = "weekend"
            eps_e["HID"] = hid_val
            eps_e["PID"] = pid_val
            for ac in _propagate_cols:
                eps_e[ac] = prow.get(ac)
            person_eps_parts.append(eps_e)

        people_eps = pd.concat(person_eps_parts, ignore_index=True, sort=False) if person_eps_parts else pd.DataFrame()
        
        # Filter overlapping episodes (vectorized using numpy arrays)
        if not people_eps.empty:

            print("  Filtering overlaps for batch %d...")
            people_eps = people_eps.sort_values(["PID", "day_type", "start_min"]).reset_index(drop=True)
            _pid_arr = people_eps["PID"].values
            _day_arr = people_eps["day_type"].values
            _start_arr = people_eps["start_min"].values
            _end_arr = people_eps["end_min"].values
            _keep = np.ones(len(people_eps), dtype=bool)
            if len(people_eps) > 1:
                _prev_end = _end_arr[0]
                _prev_key_p = _pid_arr[0]
                _prev_key_d = _day_arr[0]
                for _j in range(1, len(people_eps)):
                    if _pid_arr[_j] != _prev_key_p or _day_arr[_j] != _prev_key_d:
                        _prev_key_p = _pid_arr[_j]
                        _prev_key_d = _day_arr[_j]
                        _prev_end = _end_arr[_j]
                    elif _start_arr[_j] <= _prev_end:
                        _keep[_j] = False
                    else:
                        _prev_end = _end_arr[_j]
            people_eps = people_eps[_keep].reset_index(drop=True)

        # Consolidate consecutive home episodes (vectorized using numpy arrays)
        if not people_eps.empty:

            print("  Consolidating home episodes for batch %d...")
            people_eps = people_eps.sort_values(["PID", "day_type", "start_min"]).reset_index(drop=True)
            _mact_arr = people_eps["MACT_GR"].astype(str).str.strip().values
            _where_arr = people_eps["WHERE"].astype(str).str.strip().values
            _pid_arr = people_eps["PID"].values
            _day_arr = people_eps["day_type"].values
            _is_home = np.isin(_mact_arr, ["1", "5"]) | np.isin(_where_arr, ["11", "12"])
            # Detect group boundaries
            _n = len(people_eps)
            _grp_change = np.zeros(_n, dtype=bool)
            _grp_change[0] = True
            if _n > 1:
                _grp_change[1:] = (_pid_arr[1:] != _pid_arr[:-1]) | (_day_arr[1:] != _day_arr[:-1])
            # run_continue: home episode that continues a home run within same group
            _prev_home = np.zeros(_n, dtype=bool)
            _prev_home[1:] = _is_home[:-1]
            _run_continue = _is_home & _prev_home & ~_grp_change
            # run_start: first home episode in a run
            _run_start = _is_home & ~_run_continue
            # Update end_slot/end_min for run starts to the last continuation's values
            _end_slot_vals = people_eps["end_slot"].values.copy()
            _end_min_vals = people_eps["end_min"].values.copy()
            _j = 0
            while _j < _n:
                if _run_start[_j]:
                    _k = _j + 1
                    while _k < _n and _run_continue[_k]:
                        _k += 1
                    # _k-1 is the last episode in this home run
                    _end_slot_vals[_j] = _end_slot_vals[_k - 1]
                    _end_min_vals[_j] = _end_min_vals[_k - 1]
                    _j = _k
                else:
                    _j += 1
            people_eps["end_slot"] = _end_slot_vals
            people_eps["end_min"] = _end_min_vals
            people_eps.loc[_run_start, "MACT_GR"] = "1"
            people_eps.loc[_run_start, "WHERE"] = "11"
            people_eps = people_eps[~_run_continue].reset_index(drop=True)

        # Assign buildings (using pre-computed numpy arrays for gravity model)
        if not people_eps.empty:

            print("  Assigning buildings for batch %d...")
            person_stable_locations = {}
            people_eps["building_id"] = None
            
            # Map workplace assignments from cache
            if workplace_cache:
                people_eps["workplace_building_id"] = people_eps["PID"].astype(str).map(workplace_cache)
            
            assignment_errors = 0
            processed_assignments = 0
            building_assignments = {}  # orig_idx -> building_id (write back at end)
            # Per-person gravity cache: pid -> (filtered_ids, gravity_probs)
            _person_grav_cache: Dict[str, Tuple[np.ndarray, np.ndarray]] = {}
            
            total_person_days = len(people_eps.groupby(["PID", "day_type"]))
            for (pid, day), grp in people_eps.groupby(["PID", "day_type"]):
                processed_assignments += 1
                if processed_assignments % 2000 == 0:

                    print("  ... assigned buildings for %d/%d person-days in batch (%.1f%%)")

                grp_sorted = grp.sort_values("start_min")
                if len(grp_sorted) == 0: continue
                person_data = grp_sorted.iloc[0].to_dict()
                
                # Pre-compute gravity weights ONCE per person (covers all activity types)
                if pid not in _person_grav_cache:
                    _muni = person_data.get("muni_id")
                    _dist_key = str(_muni)[:3] if _muni is not None else None
                    _arr = _district_nr_arrays.get(_dist_key) if _dist_key else _default_district_arr
                    if _arr is None:
                        _arr = _default_district_arr
                    if _arr is not None:
                        _nr_ids, _nr_lons, _nr_lats = _arr
                        _hbid = str(person_data.get("home_building_id", ""))
                        _hcoords = snapped_map.get(_hbid) if snapped_map else None
                        if _hcoords:
                            _h_lon_r = np.radians(_hcoords[0])
                            _h_lat_r = np.radians(_hcoords[1])
                            _valid = np.isfinite(_nr_lons)
                            _dists = np.full(len(_nr_ids), 5.0)
                            if _valid.any():
                                _dlat = _nr_lats[_valid] - _h_lat_r
                                _dlon = _nr_lons[_valid] - _h_lon_r
                                _a = np.sin(_dlat / 2) ** 2 + np.cos(_h_lat_r) * np.cos(_nr_lats[_valid]) * np.sin(_dlon / 2) ** 2
                                _c = 2 * np.arctan2(np.sqrt(_a), np.sqrt(1 - _a))
                                _dists[_valid] = 6371.0 * _c
                            _near = _dists <= 20.0
                            if _near.sum() >= 10:
                                _f_ids = _nr_ids[_near]
                                _f_w = 1.0 / (_dists[_near] + 0.5)
                            else:
                                _f_ids = _nr_ids
                                _f_w = 1.0 / (_dists + 0.5)
                            _wsum = _f_w.sum()
                            _person_grav_cache[pid] = (_f_ids, _f_w / _wsum if _wsum > 0 else np.ones(len(_f_ids)) / len(_f_ids))
                        else:
                            # No home coords — uniform random
                            _person_grav_cache[pid] = (_nr_ids, np.ones(len(_nr_ids)) / len(_nr_ids))
                    else:
                        _person_grav_cache[pid] = None

                _grp_indices = grp_sorted.index.tolist()
                _grp_records = grp_sorted.to_dict('records')
                
                for i, (orig_idx, row) in enumerate(zip(_grp_indices, _grp_records)):
                    mact = str(row.get("MACT_GR", "")).strip()
                    where = str(row.get("WHERE", "")).strip()
                    is_home = mact in ("1", "5") or where in ("11", "12")
                    is_work = mact == "3" or where == "13"
                    
                    try:
                        if is_home:
                            home_bid = person_data.get("home_building_id")
                            if pd.notna(home_bid) and str(home_bid).strip() and str(home_bid) not in ("nan", "None"):
                                building_id = str(home_bid)
                            else:
                                building_id = "1"
                                assignment_errors += 1
                        elif is_work:
                            work_bid = row.get("workplace_building_id")
                            if pd.notna(work_bid) and str(work_bid).strip() and str(work_bid) not in ("nan", "None"):
                                building_id = str(work_bid)
                            else:
                                # Work episode but no workplace: use gravity model
                                _cache_key = (pid, mact, day)
                                if _cache_key in person_stable_locations:
                                    building_id = person_stable_locations[_cache_key]
                                else:
                                    _gc = _person_grav_cache.get(pid)
                                    if _gc is not None:
                                        _f_ids, _f_probs = _gc
                                        building_id = _f_ids[rng.choice(len(_f_ids), p=_f_probs)]
                                    else:
                                        building_id = str(person_data.get("home_building_id", "1"))
                                        assignment_errors += 1
                                    person_stable_locations[_cache_key] = building_id
                        else:
                            # Non-home, non-work: gravity model with caching per (pid, mact, day_type)
                            _cache_key = (pid, mact, day)
                            if _cache_key in person_stable_locations:
                                building_id = person_stable_locations[_cache_key]
                            else:
                                _gc = _person_grav_cache.get(pid)
                                if _gc is not None:
                                    _f_ids, _f_probs = _gc
                                    building_id = _f_ids[rng.choice(len(_f_ids), p=_f_probs)]
                                else:
                                    building_id = str(person_data.get("home_building_id", "1"))
                                    assignment_errors += 1
                                person_stable_locations[_cache_key] = building_id
                    except Exception:
                        home_bid = person_data.get("home_building_id")
                        if pd.notna(home_bid) and str(home_bid).strip() not in ("nan", "None", ""):
                            building_id = str(home_bid)
                        else:
                            building_id = "1"
                        assignment_errors += 1
                    
                    if building_id is None or str(building_id).strip() in ("", "None", "nan"):
                         home_bid = person_data.get("home_building_id")
                         building_id = str(home_bid) if pd.notna(home_bid) and str(home_bid).strip() not in ("nan", "None", "") else "1"
                         assignment_errors += 1
                    
                    building_assignments[orig_idx] = building_id

            # Vectorized write-back of building assignments
            if building_assignments:
                _assign_idx = list(building_assignments.keys())
                _assign_vals = [building_assignments[k] for k in _assign_idx]
                people_eps.loc[_assign_idx, "building_id"] = _assign_vals
            

            print("Batch %d: %d assignment errors (used fallbacks)")

            # Activity type mapping
            def map_activity_type(row):
                where = row.get("WHERE")
                try:
                    wcode = int(str(where).strip())
                except Exception:
                    wcode = None
                if wcode is not None and wcode < 20:
                     code_map = {11: "home", 12: "home", 13: "work", 14: "home", 15: "eat", 16: "shop", 17: "leisure"}
                     return code_map.get(wcode, "other")
                m = str(row.get("MACT_GR", "")).strip()
                mact_map = {"1": "home", "2": "eat", "3": "work", "4": "school", "5": "home", "6": "volunteer", "7": "leisure"}
                if m in mact_map:
                    return mact_map[m]
                if isinstance(where, str) and where.lower() in ("home","house"):
                     return "home"
                if isinstance(where, str):
                    w = where.lower()
                    if "shop" in w or "retail" in w: return "shop"
                    if "office" in w or "work" in w: return "work"
                    if "school" in w or "university" in w or "kindergarten" in w: return "school"
                    if "restaurant" in w or "cafe" in w or "eat" in w: return "eat"
                return "other"

            people_eps["activity_type"] = people_eps.apply(map_activity_type, axis=1)
            
            # Write Episodes to CSV (Append mode)
            mode = 'w' if b_idx == 0 else 'a'
            header = (b_idx == 0)
            people_eps.to_csv(out_eps_path, mode=mode, header=header, index=False)
            
            # Create trips

            print("  Creating trips for batch %d...")
            trip_list = []
            for j, (pid, grp) in enumerate(people_eps.groupby("PID"), start=1):
                if j % 1000 == 0:

                    print("  ... created trips for %d persons in batch")
                tdf = episodes_to_trips(grp)
                if not tdf.empty:
                    trip_list.append(tdf)
            
            if trip_list:
                trips_batch = pd.concat(trip_list, ignore_index=True, sort=False)

                print("  Enriching trips for batch %d...")
                # Enrich trips with attributes
                # Since we have the batch `people_batch`, we can enrich directly from it
                # Build lookup for this batch
                batch_attr_map = {}
                for _, prow in people_batch.iterrows():
                    attrs = {ac: prow.get(ac) for ac in person_attr_cols}
                    for pc in [c for c in ("person_id","PERSON_ID","pid","PID","id") if c in people_batch.columns]:
                         val = str(prow.get(pc))
                         if val: batch_attr_map[val] = attrs
                
                def _enrich_row(r):
                    pid = str(r["person_id"])
                    attrs = batch_attr_map.get(pid, {})
                    for k,v in attrs.items():
                        r[k] = v
                    return r
                
                trips_batch = trips_batch.apply(_enrich_row, axis=1)
                
                # Write Trips to CSV (Append mode)
                trips_batch.to_csv(out_trips_path, mode=mode, header=header, index=False)
            
            # Memory cleanup
            del people_eps
            del trip_list
            import gc; gc.collect()

    print(f"Finished batch processing. Reading consolidated trips for routing from {out_trips_path}...")
    try:
        # Use low_memory=False to avoid DtypeWarnings, or specify dtypes if known
        trips = pd.read_csv(out_trips_path, low_memory=False)

        print("Successfully loaded %d trips.")
    except Exception as e:
        print(f"ERROR: Failed to read trips.csv: {e}")
        trips = pd.DataFrame()
    
    # normalize some person columns
    if "n_cars" in trips.columns:
        try:
            trips["n_cars"] = pd.to_numeric(trips["n_cars"], errors="coerce").fillna(0).astype(int)
        except Exception:
            trips["n_cars"] = 0
    if "has_bicycle" in trips.columns:
        trips["has_bicycle"] = trips["has_bicycle"].apply(lambda v: str(v).strip().lower() in ("1","true","yes","y","t") if pd.notna(v) else False)
    if "has_pt_card" in trips.columns:
        trips["has_pt_card"] = trips["has_pt_card"].apply(lambda v: str(v).strip().lower() in ("1","true","yes","y","t") if pd.notna(v) else False)
    if "availability_of_car" in trips.columns:
        trips["availability_of_car"] = trips["availability_of_car"].fillna("never").astype(str)

    # Normalize building IDs to ensure matching with geometry map
    def _norm_id(x):
        s = str(x).strip()
        if s.endswith(".0"):
            return s[:-2]
        return s

    if "origin_building" in trips.columns:
        trips["origin_building"] = trips["origin_building"].apply(_norm_id)
    if "dest_building" in trips.columns:
        trips["dest_building"] = trips["dest_building"].apply(_norm_id)

    # quick diagnostics: how many trips appear to have car/bike/pt available
    try:
        total_trips = len(trips)
        car_trips = int(((trips.get("n_cars", 0).fillna(0).astype(int)) > 0).sum()) if "n_cars" in trips.columns else 0
        bike_trips = int(trips.get("has_bicycle", False).fillna(False).astype(bool).sum()) if "has_bicycle" in trips.columns else 0
        pt_trips = int(trips.get("has_pt_card", False).fillna(False).astype(bool).sum()) if "has_pt_card" in trips.columns else 0

        print("Trip mode availability summary: %d total, %d car, %d bike, %d pt")
    except Exception:
        pass

    # Save trips if this is NOT routing-only mode
    trips.to_csv(os.path.join(args.outdir, "trips.csv"), index=False)

    print("Wrote trips.csv (%d trips)")

    print("Completed trip creation for %d people")

    # Run routing using the helper function
    _run_routing(args, trips, buildings, snapped_map)

if __name__ == "__main__":
    main()



