#!/usr/bin/env python3
"""
Fetch OSRM Routes - Step 4a of ABMobility Pipeline
===================================================

Claude prompt: "Fetch car/bike/foot routes from OSRM servers, deduplicating OD 
pairs and batching requests with async HTTP for efficient parallel routing."

Fetches duration, distance, and geometry in one pass (more efficient than /table + /route).
Uses asyncio for concurrent HTTP requests to OSRM servers on localhost:5000-5002.

Usage:
    python fetch_osrm_routes.py --queries route_queries.csv --output routes_geometry.db
"""

import argparse
import asyncio
import aiohttp
import json
import time
import pandas as pd
from typing import Dict, List, Tuple, Optional
from pipeline_utils import DiskCache


async def fetch_route(session: aiohttp.ClientSession, osrm_url: str, profile: str,
                     origin: Tuple[float, float], dest: Tuple[float, float]) -> Optional[Dict]:
    """
    Claude prompt: "Fetch single route from OSRM with retry logic and geometry 
    simplification."
    """
    url = f"{osrm_url.rstrip('/')}/route/v1/{profile}/{origin[0]},{origin[1]};{dest[0]},{dest[1]}"
    params = {"overview": "full", "geometries": "geojson"}
    
    for attempt in range(3):
        try:
            async with session.get(url, params=params, timeout=30) as r:
                if r.status == 429:  # Rate limit
                    await asyncio.sleep(0.5 * (2 ** attempt))
                    continue
                if r.status >= 500:  # Server error
                    await asyncio.sleep(0.2 * (2 ** attempt))
                    continue
                if r.status != 200:
                    return None
                
                j = await r.json()
                routes = j.get("routes") or []
                if not routes:
                    return None
                
                route = routes[0]
                duration_s = float(route.get("duration", 0))
                distance_m = float(route.get("distance", 0))
                coords = route.get("geometry", {}).get("coordinates", [])
                
                # Simplify geometry (keep every Nth point, max 100 points)
                if len(coords) > 100:
                    step = len(coords) // 100
                    coords = coords[::step]
                    coords.append(route.get("geometry", {}).get("coordinates", [])[-1])
                
                return {
                    "status": "ok",
                    "duration_s": duration_s,
                    "distance_m": distance_m,
                    "geometry_coords": coords,
                    "mode": profile
                }
        except asyncio.TimeoutError:
            await asyncio.sleep(0.3 * (2 ** attempt))
        except Exception:
            await asyncio.sleep(0.2 * (2 ** attempt))
    
    return None


async def process_batch(session: aiohttp.ClientSession, osrm_bases: Dict[str, str],
                       tasks: List[Tuple[str, str, Tuple, Tuple]],
                       cache: DiskCache, semaphore: asyncio.Semaphore):
    """
    Claude prompt: "Process batch of OD pairs with semaphore-based concurrency 
    control, collecting results for batch write to cache."
    """
    results = {}
    
    async def fetch_one(key: str, mode: str, origin: Tuple, dest: Tuple):
        async with semaphore:
            osrm_url = osrm_bases.get(mode)
            if not osrm_url:
                return
            profile = {"car": "driving", "bike": "bicycle", "foot": "foot"}.get(mode, mode)
            result = await fetch_route(session, osrm_url, profile, origin, dest)
            results[key] = result if result else {"status": "error", "mode": mode}
    
    await asyncio.gather(*[fetch_one(k, m, o, d) for k, m, o, d in tasks], return_exceptions=True)
    
    # Batch write
    for k, v in results.items():
        cache.set(k, v)


async def main_async(args):
    print(f"Loading queries from {args.queries}...")
    queries_df = pd.read_csv(args.queries)
    print(f"Loaded {len(queries_df)} queries")
    
    osrm_bases = {"car": args.osrm_car, "bike": args.osrm_bike, "foot": args.osrm_foot}
    
    # Prepare work items (vectorized for speed)
    print("Preparing work items...")
    qids = queries_df["query_id"].astype(str).values
    o_lons = queries_df["origin_lon"].values
    o_lats = queries_df["origin_lat"].values
    d_lons = queries_df["dest_lon"].values
    d_lats = queries_df["dest_lat"].values
    modes_raw = queries_df["required_modes"].values
    
    work = []
    for i in range(len(queries_df)):
        try:
            modes_str = modes_raw[i]
            modes = eval(modes_str) if isinstance(modes_str, str) and modes_str.startswith("[") else ["foot"]
            # Filter out PT (OSRM doesn't handle it)
            modes = [m.strip() for m in modes if m.strip() not in ("pt", "transit")]
            if not modes:
                modes = ["foot"]
            work.append((qids[i], float(o_lons[i]), float(o_lats[i]), float(d_lons[i]), float(d_lats[i]), modes))
        except:
            continue
    
    print(f"Prepared {len(work)} work items")
    
    # Deduplicate OD pairs across modes
    print("Deduplicating OD pairs...")
    unique_tasks: Dict[str, Tuple[str, Tuple, Tuple]] = {}
    for qid, o_lon, o_lat, d_lon, d_lat, modes in work:
        for mode in modes:
            key = f"{o_lon:.5f},{o_lat:.5f}|{d_lon:.5f},{d_lat:.5f}|{mode}"
            if key not in unique_tasks:
                unique_tasks[key] = (mode, (o_lon, o_lat), (d_lon, d_lat))
    
    print(f"Unique OD-mode pairs: {len(unique_tasks)}")
    
    # Open cache and filter already-fetched
    cache = DiskCache(args.output)
    existing_keys = set(cache.keys())
    print(f"Cache has {len(existing_keys)} entries, skipping those")
    
    to_fetch = [(k, v[0], v[1], v[2]) for k, v in unique_tasks.items() if k not in existing_keys]
    print(f"Need to fetch: {len(to_fetch)} routes")
    
    if not to_fetch:
        print("All routes already cached!")
        cache.close()
        return
    
    # Process in batches
    semaphore = asyncio.Semaphore(args.concurrency)
    timeout = aiohttp.ClientTimeout(total=60, connect=10, sock_read=30)
    connector = aiohttp.TCPConnector(limit=args.concurrency, keepalive_timeout=30)
    
    t0 = time.time()
    fetched = 0
    total = len(to_fetch)
    
    async with aiohttp.ClientSession(connector=connector, timeout=timeout) as session:
        for i in range(0, total, args.batch_size):
            batch = to_fetch[i:i+args.batch_size]
            await process_batch(session, osrm_bases, batch, cache, semaphore)
            cache.flush()
            
            fetched += len(batch)
            elapsed = time.time() - t0
            rate = fetched / elapsed if elapsed > 0 else 0
            eta_min = (total - fetched) / rate / 60 if rate > 0 else 0
            print(f"Progress: {fetched}/{total} ({100*fetched/total:.1f}%) | {rate:.0f} routes/s | ETA: {eta_min:.1f} min")
    
    cache.close()
    print(f"Done! Total time: {(time.time()-t0)/60:.1f} min")


def main():
    parser = argparse.ArgumentParser(description="Fetch OSRM routes directly")
    parser.add_argument("--queries", default="out_precompute/route_queries.csv")
    parser.add_argument("--output", default="out_precompute/routes_geometry.db")
    parser.add_argument("--osrm-car", default="http://localhost:5000")
    parser.add_argument("--osrm-bike", default="http://localhost:5002")
    parser.add_argument("--osrm-foot", default="http://localhost:5001")
    parser.add_argument("--concurrency", type=int, default=500)
    parser.add_argument("--batch-size", type=int, default=5000)
    args = parser.parse_args()
    
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
