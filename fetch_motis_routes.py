#!/usr/bin/env python3
"""
Fetch MOTIS PT Routes - Step 4b of ABMobility Pipeline
======================================================

Claude prompt: "Fetch public transit routes from MOTIS server, handling access/egress 
modes (walk/bike/car to stations) and parsing complex multi-leg transit itineraries."

Queries MOTIS /api/v5/plan endpoint with async HTTP for PT routes.
Parses legs, geometries (polyline decoding), and transfers.

Usage:
    python fetch_motis_routes.py --queries route_queries.csv --motis http://localhost:8080 --output motis_routes.db
"""

import argparse
import asyncio
import aiohttp
import json
import math
import time
import pandas as pd
from datetime import datetime
from typing import Dict, List, Optional, Tuple, Any
from pipeline_utils import DiskCache, decode_polyline


async def call_motis_async(
    session: aiohttp.ClientSession,
    motis_base: str,
    origin: Tuple[float, float],
    dest: Tuple[float, float],
    depart_unix: int,
    access_modes: List[str],
    timeout: int = 60
) -> Optional[Dict]:
    """
    Call MOTIS /api/v5/plan endpoint.
    
    Args:
        origin: (lon, lat)
        dest: (lon, lat)
        depart_unix: Unix timestamp
        access_modes: List of modes for pre/post transit (e.g., ['WALK', 'BIKE'])
    """
    try:
        time_iso = datetime.utcfromtimestamp(int(depart_unix)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    except Exception:
        time_iso = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%S.000Z")

    # Ensure WALK is always included
    access_modes = [m.upper() for m in access_modes]
    if "WALK" not in access_modes:
        access_modes.insert(0, "WALK")
    
    # For transit access/egress, typically don't use CAR (unless P&R scenario)
    transit_access = [m for m in access_modes if m != "CAR"]
    if not transit_access:
        transit_access = ["WALK"]
    
    transit_access_csv = ",".join(transit_access)
    direct_modes_csv = ",".join(access_modes)

    params = {
        "time": time_iso,
        "fromPlace": f"{origin[1]},{origin[0]}",  # MOTIS expects lat,lon
        "toPlace": f"{dest[1]},{dest[0]}",
        "arriveBy": "false",
        "timetableView": "false",
        "withFares": "false",
        "fastestDirectFactor": "1.5",
        "joinInterlinedLegs": "false",
        "preTransitModes": transit_access_csv,
        "postTransitModes": transit_access_csv,
        "directModes": direct_modes_csv,
        "maxTransfers": "3",
        "maxMatchingDistance": "500",
        "maxDirectTime": "1800",
    }

    url = motis_base.rstrip("/") + "/api/v5/plan"

    max_attempts = 3
    for attempt in range(max_attempts):
        try:
            async with session.get(url, params=params, timeout=timeout) as resp:
                if resp.status == 429:
                    await asyncio.sleep(1.0 * (2 ** attempt))
                    continue
                if resp.status >= 500:
                    await asyncio.sleep(0.5 * (2 ** attempt))
                    continue
                if resp.status != 200:
                    return {"error": f"http_{resp.status}"}
                
                j = await resp.json()
                break
        except asyncio.TimeoutError:
            await asyncio.sleep(0.5 * (2 ** attempt))
            continue
        except Exception as e:
            await asyncio.sleep(0.3 * (2 ** attempt))
            continue
    else:
        return {"error": "max_retries"}

    # Parse response
    itineraries = j.get("itineraries") or j.get("routes") or j.get("journeys") or []
    
    # Fallback to direct connections if no PT found
    if not itineraries and j.get("direct"):
        itineraries = j.get("direct", [])

    if not itineraries:
        return {"error": "no_itineraries", "raw_keys": list(j.keys()) if isinstance(j, dict) else None}

    first = itineraries[0]
    legs = first.get("legs") or first.get("segments") or []

    coords = []
    dur = 0.0
    dist = 0.0
    modes_used = []

    for leg in legs:
        # Extract mode
        leg_mode = leg.get("mode", "UNKNOWN")
        if leg_mode not in modes_used:
            modes_used.append(leg_mode)
        
        # Extract geometry
        leg_geom = leg.get("legGeometry", {})
        if isinstance(leg_geom, dict):
            points = leg_geom.get("points")
            if points and isinstance(points, str):
                try:
                    decoded = decode_polyline(points)
                    coords.extend(decoded)
                except Exception:
                    pass
            elif leg_geom.get("coordinates"):
                coords.extend(leg_geom["coordinates"])

        # Fallback geometry fields
        if isinstance(leg.get("geometry"), list):
            coords.extend(leg["geometry"])
        if isinstance(leg.get("polyline"), list):
            coords.extend(leg["polyline"])

        # Duration/distance
        if "duration" in leg:
            try:
                d = leg["duration"]
                if isinstance(d, (int, float)):
                    dur += d
                elif isinstance(d, str) and d.startswith("PT"):
                    import re
                    m = re.match(r'PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?', d)
                    if m:
                        h, mi, s = m.groups()
                        dur += int(h or 0) * 3600 + int(mi or 0) * 60 + int(s or 0)
            except Exception:
                pass
        if "distance" in leg:
            try:
                dist += float(leg["distance"])
            except Exception:
                pass

    # Fallback: from/to points if no geometry
    if not coords:
        for leg in legs:
            fr = leg.get("from", {})
            to = leg.get("to", {})
            if fr.get("lon") and fr.get("lat"):
                coords.append([fr["lon"], fr["lat"]])
            if to.get("lon") and to.get("lat"):
                coords.append([to["lon"], to["lat"]])

    # Compute full route distance from geometry (transit legs lack 'distance' field)
    # Equirectangular approximation — fast and accurate at city scale (Salzburg ~47.8°N)
    geom_dist = 0.0
    if coords and len(coords) >= 2:
        cos_lat = math.cos(math.radians(47.8))
        for i in range(1, len(coords)):
            dlon = (coords[i][0] - coords[i-1][0]) * cos_lat
            dlat = coords[i][1] - coords[i-1][1]
            geom_dist += math.sqrt(dlon * dlon + dlat * dlat) * 111320.0

    # Use geometry distance as the authoritative distance (includes transit legs)
    final_dist = geom_dist if geom_dist > 0 else (dist if dist > 0 else None)

    # Build WKT
    geometry_wkt = None
    if coords and len(coords) >= 2:
        # Remove duplicates while preserving order
        seen = set()
        unique_coords = []
        for c in coords:
            key = (round(c[0], 6), round(c[1], 6))
            if key not in seen:
                seen.add(key)
                unique_coords.append(c)
        if len(unique_coords) >= 2:
            points_str = ",".join([f"{c[0]} {c[1]}" for c in unique_coords])
            geometry_wkt = f"LINESTRING({points_str})"

    return {
        "status": "ok",
        "mode": "pt",
        "duration_s": dur if dur > 0 else first.get("duration"),
        "distance_m": final_dist,
        "geometry_wkt": geometry_wkt,
        "geometry_coords": coords if coords else None,
        "modes_used": modes_used,
        "transfers": first.get("transfers", len([l for l in legs if l.get("mode") not in ("WALK", "BICYCLE")]) - 1)
    }


async def fetch_all_pt_routes(
    queries: List[Dict],
    motis_base: str,
    cache: DiskCache,
    concurrency: int = 50,
    timeout: int = 60,
    weekday_date: str = "2026-01-13",
    weekend_date: str = "2026-01-18"
):
    """Fetch all PT routes using async with bounded concurrency."""
    
    # Filter to only PT queries that aren't already cached
    existing_keys = set(cache.keys())
    pt_queries = []
    
    for q in queries:
        qid = str(q.get("query_id", ""))
        key = f"{qid}|pt"
        
        if key in existing_keys:
            continue
        
        req_modes = q.get("required_modes", [])
        if isinstance(req_modes, str):
            try:
                req_modes = json.loads(req_modes.replace("'", '"'))
            except:
                req_modes = [m.strip() for m in req_modes.strip("[]").split(",")]
        
        if "pt" not in [m.lower() for m in req_modes]:
            continue
        
        pt_queries.append(q)
    
    print(f"Found {len(pt_queries)} PT queries to fetch (skipped {len(queries) - len(pt_queries)} cached)")
    
    if not pt_queries:
        return
    
    # Setup async session
    connector = aiohttp.TCPConnector(limit=concurrency, force_close=True)
    timeout_obj = aiohttp.ClientTimeout(total=timeout * 2, connect=30, sock_read=timeout)
    
    # Progress tracking
    completed = 0
    succeeded = 0
    failed = 0
    lock = asyncio.Lock()
    
    async def process_query(session: aiohttp.ClientSession, q: Dict):
        nonlocal completed, succeeded, failed
        
        qid = str(q.get("query_id", ""))
        key = f"{qid}|pt"
        
        try:
            origin = (float(q["origin_lon"]), float(q["origin_lat"]))
            dest = (float(q["dest_lon"]), float(q["dest_lat"]))
        except (KeyError, ValueError) as e:
            async with lock:
                completed += 1
                failed += 1
            return
        
        # Determine access modes based on required_modes
        req_modes = q.get("required_modes", [])
        if isinstance(req_modes, str):
            try:
                req_modes = json.loads(req_modes.replace("'", '"'))
            except:
                req_modes = [m.strip() for m in req_modes.strip("[]").split(",")]
        
        access_modes = ["WALK"]
        if "bike" in [m.lower() for m in req_modes]:
            access_modes.append("BIKE")
        # Note: CAR typically not used for PT access/egress, but can enable for P&R
        # if "car" in [m.lower() for m in req_modes]:
        #     access_modes.append("CAR")
        
        # Calculate departure time
        depart_bin = int(q.get("depart_time_bin", 480))  # default 8:00
        day_type = q.get("day_type", "weekday")
        
        if day_type == "weekend":
            ref_date = pd.to_datetime(weekend_date)
        else:
            ref_date = pd.to_datetime(weekday_date)
        
        depart_ts = ref_date + pd.Timedelta(minutes=depart_bin)
        depart_unix = int(depart_ts.timestamp())
        
        # Call MOTIS
        result = await call_motis_async(
            session, motis_base, origin, dest, depart_unix, access_modes, timeout
        )
        
        # Save result
        if result:
            cache.set(key, result)
        
        async with lock:
            completed += 1
            if result and result.get("status") == "ok":
                succeeded += 1
            else:
                failed += 1
            
            if completed % 1000 == 0 or completed == len(pt_queries):
                pct = 100 * completed / len(pt_queries)
                print(f"Progress: {completed}/{len(pt_queries)} ({pct:.1f}%) - succeeded: {succeeded}, failed: {failed}")
    
    async with aiohttp.ClientSession(connector=connector, timeout=timeout_obj) as session:
        # Use semaphore for bounded concurrency instead of rigid batches
        sem = asyncio.Semaphore(concurrency)
        
        async def sem_process(q):
            async with sem:
                await process_query(session, q)
        
        # Process all at once with semaphore-based throttling
        batch_size = 5000
        for i in range(0, len(pt_queries), batch_size):
            batch = pt_queries[i:i+batch_size]
            tasks = [sem_process(q) for q in batch]
            await asyncio.gather(*tasks, return_exceptions=True)
            # Flush cache between mega-batches
            cache.flush()
    
    cache.flush()
    print(f"Completed: {succeeded} succeeded, {failed} failed out of {len(pt_queries)} total")


def main():
    parser = argparse.ArgumentParser(description="Fetch MOTIS PT routes")
    parser.add_argument("--queries", required=True, help="Path to route_queries.csv")
    parser.add_argument("--motis", default="http://localhost:8080", help="MOTIS base URL")
    parser.add_argument("--output", default="out_precompute/motis_routes.db", help="Output SQLite DB path")
    parser.add_argument("--concurrency", type=int, default=200, help="Concurrent requests")
    parser.add_argument("--timeout", type=int, default=30, help="Request timeout in seconds")
    parser.add_argument("--weekday-date", default="2026-01-13", help="Reference weekday date")
    parser.add_argument("--weekend-date", default="2026-01-18", help="Reference weekend date")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of queries (for testing)")
    args = parser.parse_args()
    
    # Load queries
    print(f"Loading queries from {args.queries}")
    df = pd.read_csv(args.queries)
    print(f"Loaded {len(df)} queries")
    
    if args.limit:
        df = df.head(args.limit)
        print(f"Limited to {len(df)} queries")
    
    queries = df.to_dict("records")
    
    # Setup cache
    import os
    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    cache = DiskCache(args.output)
    
    # Run async fetcher
    print(f"Starting MOTIS PT route fetching (concurrency={args.concurrency}, timeout={args.timeout}s)")
    
    asyncio.run(fetch_all_pt_routes(
        queries,
        args.motis,
        cache,
        concurrency=args.concurrency,
        timeout=args.timeout,
        weekday_date=args.weekday_date,
        weekend_date=args.weekend_date
    ))
    
    cache.close()
    print(f"Done. Results saved to {args.output}")


if __name__ == "__main__":
    main()
