#!/usr/bin/env python3
"""
Simplify Route Geometries - Step 5 of ABMobility Pipeline
==========================================================

Claude prompt: "Resample route geometries for temporal resolution, spacing points 
according to mode speed (walk: 417m, bike: 1250m, car: 3333m per 5-min interval)."

Given a temporal resolution (e.g., 5 minutes), resamples route geometries so that 
points are evenly spaced based on average speed of each mode. This enables temporal 
matching in GAMA simulations.

Usage:
    python simplify_geometries.py --routes-db routes_cache.db --geometry-db routes_geometry.db \\
        --motis-db motis_routes.db --output routes_simplified.db --time-resolution 5
"""

import argparse
import math
import os
from typing import List, Dict, Optional
from pipeline_utils import DiskCache, DEFAULT_SPEEDS, haversine_m as haversine_distance


def interpolate_point(p1: List[float], p2: List[float], fraction: float) -> List[float]:
    """
    Claude prompt: "Linearly interpolate between two geographic points."
    """
    return [p1[0] + (p2[0] - p1[0]) * fraction, p1[1] + (p2[1] - p1[1]) * fraction]


def resample_geometry(coords: List[List[float]], target_spacing_m: float,
                     duration_s: Optional[float] = None, distance_m: Optional[float] = None) -> List[Dict]:
    """
    Claude prompt: "Resample route geometry to regular distance intervals based on 
    target spacing, calculating time and distance for each point."
    """
    if not coords or len(coords) < 2:
        if coords and len(coords) == 1:
            return [{"lon": coords[0][0], "lat": coords[0][1], "time_s": 0, "dist_m": 0}]
        return []
    
    # Calculate total geometry length
    total_length = 0
    segment_lengths = []
    for i in range(len(coords) - 1):
        d = haversine_distance(coords[i][0], coords[i][1], coords[i+1][0], coords[i+1][1])
        segment_lengths.append(d)
        total_length += d
    
    if total_length < 1:  # Less than 1 meter
        return [{"lon": coords[0][0], "lat": coords[0][1], "time_s": 0, "dist_m": 0}]
    
    # Use provided distance if available, otherwise use geometry length
    actual_distance = distance_m if distance_m and distance_m > 0 else total_length
    
    # Calculate average speed if duration provided
    if duration_s and duration_s > 0:
        avg_speed_mps = actual_distance / duration_s
    else:
        avg_speed_mps = 5.0 / 3.6  # Default walk speed
    
    # Resample at target spacing
    resampled = []
    current_dist = 0
    segment_idx = 0
    segment_start_dist = 0
    
    # Add first point
    resampled.append({
        "lon": coords[0][0], 
        "lat": coords[0][1], 
        "time_s": 0, 
        "dist_m": 0
    })
    
    next_sample_dist = target_spacing_m
    
    while segment_idx < len(segment_lengths):
        segment_end_dist = segment_start_dist + segment_lengths[segment_idx]
        
        # Check if next sample point is within this segment
        while next_sample_dist <= segment_end_dist and next_sample_dist < total_length:
            # Interpolate within segment
            segment_fraction = (next_sample_dist - segment_start_dist) / segment_lengths[segment_idx]
            pt = interpolate_point(coords[segment_idx], coords[segment_idx + 1], segment_fraction)
            
            # Scale distance to actual route distance
            scaled_dist = (next_sample_dist / total_length) * actual_distance
            time_at_point = scaled_dist / avg_speed_mps if avg_speed_mps > 0 else 0
            
            resampled.append({
                "lon": pt[0],
                "lat": pt[1],
                "time_s": time_at_point,
                "dist_m": scaled_dist
            })
            
            next_sample_dist += target_spacing_m
        
        segment_start_dist = segment_end_dist
        segment_idx += 1
    
    # Add last point if not already added
    last_pt = coords[-1]
    if len(resampled) == 0 or (resampled[-1]["lon"] != last_pt[0] or resampled[-1]["lat"] != last_pt[1]):
        resampled.append({
            "lon": last_pt[0],
            "lat": last_pt[1],
            "time_s": duration_s if duration_s else (actual_distance / avg_speed_mps),
            "dist_m": actual_distance
        })
    
    return resampled


def get_mode_speed(mode: str, duration_s: float = None, distance_m: float = None) -> float:
    """
    Claude prompt: "Calculate mode speed from actual duration/distance, or use 
    defaults (walk: 5, bike: 15, car: 40, PT: 25 km/h)."
    """
    if duration_s and duration_s > 0 and distance_m and distance_m > 0:
        derived_speed = (distance_m / 1000) / (duration_s / 3600)
        if 1 < derived_speed < 150:  # Sanity check
            return derived_speed
    return DEFAULT_SPEEDS.get(mode.lower() if mode else "foot", 5.0)


def calculate_spacing(speed_kmh: float, time_resolution_min: float) -> float:
    """
    Claude prompt: "Calculate point spacing in meters for given speed and time resolution."
    """
    return speed_kmh * (time_resolution_min / 60) * 1000


def parse_wkt_linestring(wkt: str) -> List[List[float]]:
    """Parse WKT LINESTRING to list of [lon, lat] coordinates."""
    if not wkt or not wkt.startswith("LINESTRING"):
        return []
    try:
        coords_str = wkt.replace("LINESTRING(", "").replace(")", "")
        return [[float(p) for p in pt.strip().split()[:2]] for pt in coords_str.split(",") if len(pt.strip().split()) >= 2]
    except:
        return []


def coords_to_wkt(coords: List[List[float]]) -> str:
    """Convert coordinates to WKT LINESTRING."""
    if not coords or len(coords) < 2:
        return None
    return f"LINESTRING({','.join([f'{c[0]} {c[1]}' for c in coords])})"


def process_route_entry(
    key: str,
    value: Dict,
    time_resolution_min: float
) -> Optional[Dict]:
    """Process a single route entry and return simplified version."""
    
    mode = value.get("mode", "foot")
    duration_s = value.get("duration_s")
    distance_m = value.get("distance_m")
    
    # Get coordinates from geometry_coords or geometry_wkt
    coords = value.get("geometry_coords")
    if not coords and value.get("geometry_wkt"):
        coords = parse_wkt_linestring(value["geometry_wkt"])
    
    if not coords or len(coords) < 2:
        # No geometry to simplify - just return basic info
        return {
            "mode": mode,
            "duration_s": duration_s,
            "distance_m": distance_m,
            "points": None,
            "simplified_wkt": None
        }
    
    # Calculate speed and spacing
    speed_kmh = get_mode_speed(mode, duration_s, distance_m)
    spacing_m = calculate_spacing(speed_kmh, time_resolution_min)
    
    # Resample geometry
    resampled = resample_geometry(coords, spacing_m, duration_s, distance_m)
    
    # Build simplified WKT
    if resampled and len(resampled) >= 2:
        simplified_coords = [[p["lon"], p["lat"]] for p in resampled]
        simplified_wkt = coords_to_wkt(simplified_coords)
    else:
        simplified_wkt = value.get("geometry_wkt")
        resampled = None
    
    return {
        "mode": mode,
        "duration_s": duration_s,
        "distance_m": distance_m,
        "speed_kmh": speed_kmh,
        "spacing_m": spacing_m,
        "points": resampled,
        "simplified_wkt": simplified_wkt,
        "original_points": len(coords),
        "simplified_points": len(resampled) if resampled else 0
    }


def build_od_key(origin: str, dest: str, mode: str) -> str:
    """Build O-D key for looking up geometry."""
    return f"{origin}|{dest}|{mode}"


def extract_od_from_key(key: str) -> Tuple[str, str, str]:
    """Extract origin, destination, mode from key."""
    parts = key.split("|")
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    elif len(parts) == 2:
        # Query format: q_XXXXXXXX|mode
        return None, None, parts[1]
    return None, None, None


def main():
    parser = argparse.ArgumentParser(description="Simplify route geometries for temporal resolution")
    parser.add_argument("--routes-db", default="out_precompute/routes_cache.db", 
                        help="Main routes cache DB")
    parser.add_argument("--geometry-db", default="out_precompute/routes_geometry.db",
                        help="Geometry DB (OSRM real geometries)")
    parser.add_argument("--motis-db", default="out_precompute/motis_routes.db",
                        help="MOTIS PT routes DB")
    parser.add_argument("--output", default="out_precompute/routes_simplified.db",
                        help="Output simplified routes DB")
    parser.add_argument("--time-resolution", type=float, default=5.0,
                        help="Time resolution in minutes (default: 5)")
    parser.add_argument("--limit", type=int, default=None,
                        help="Limit number of entries to process (for testing)")
    parser.add_argument("--batch-size", type=int, default=10000,
                        help="Commit batch size")
    args = parser.parse_args()
    
    print(f"Simplifying geometries for {args.time_resolution:.1f} minute resolution")
    print(f"Expected spacing: walk={calculate_spacing(5, args.time_resolution):.0f}m, "
          f"bike={calculate_spacing(15, args.time_resolution):.0f}m, "
          f"car={calculate_spacing(40, args.time_resolution):.0f}m, "
          f"pt={calculate_spacing(25, args.time_resolution):.0f}m")
    
    # Open output DB
    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    out_cache = DiskCache(args.output)
    
    # Track statistics
    stats = {
        "processed": 0,
        "with_geometry": 0,
        "simplified": 0,
        "skipped": 0,
        "by_mode": {}
    }
    
    # Open geometry DB for direct lookups (don't load into memory!)
    geom_cache = None
    if os.path.exists(args.geometry_db) and os.path.abspath(args.geometry_db) != os.path.abspath(args.routes_db):
        print(f"Opening geometry DB: {args.geometry_db}")
        try:
            geom_cache = DiskCache(args.geometry_db, read_only=True)
            print(f"Geometry DB has {geom_cache.count()} entries")
        except Exception as e:
            print(f"Failed to open geometry DB: {e}")
            geom_cache = None
    elif os.path.abspath(args.geometry_db) == os.path.abspath(args.routes_db):
        print("Geometry DB same as routes DB - skipping separate lookups")
    
    # Process routes_cache.db first (OSRM routes)
    if os.path.exists(args.routes_db):
        print(f"Processing routes cache: {args.routes_db}")
        
        try:
            src_cache = DiskCache(args.routes_db, read_only=True)
            routes_total = src_cache.count()
            print(f"  routes_cache has {routes_total} entries")
        except Exception as e:
            print(f"Failed to open routes cache: {e}")
            return
        
        count = 0
        
        for key, value in src_cache.items():
            if args.limit and stats["processed"] >= args.limit:
                break
            
            # Skip pt entries (handled separately) and non-ok entries
            mode = value.get("mode", "")
            if mode == "pt":
                stats["skipped"] += 1
                continue
            
            if value.get("status") not in ("ok", None):
                stats["skipped"] += 1
                continue
            
            # Get duration/distance from routes_cache
            duration_s = value.get("duration_s")
            distance_m = value.get("distance_m")
            
            # Try to get real geometry from geometry_db (direct lookup)
            coords = None
            if geom_cache:
                geom_data = geom_cache.get(key)
                if geom_data and geom_data.get("geometry_coords"):
                    coords = geom_data["geometry_coords"]
            
            if not coords:
                # Fall back to simplified geometry from routes_cache
                coords = value.get("geometry_coords")
            
            if not coords or len(coords) < 2:
                # No geometry - just store basic info
                result = {
                    "mode": mode,
                    "duration_s": duration_s,
                    "distance_m": distance_m,
                    "points": None
                }
            else:
                # Calculate speed and spacing
                speed_kmh = get_mode_speed(mode, duration_s, distance_m)
                spacing_m = calculate_spacing(speed_kmh, args.time_resolution)
                
                # Resample geometry
                resampled = resample_geometry(coords, spacing_m, duration_s, distance_m)
                
                result = {
                    "mode": mode,
                    "duration_s": duration_s,
                    "distance_m": distance_m,
                    "speed_kmh": speed_kmh,
                    "spacing_m": spacing_m,
                    "points": resampled,
                    "original_points": len(coords),
                    "simplified_points": len(resampled) if resampled else 0
                }
                
                if resampled:
                    stats["with_geometry"] += 1
                    if len(resampled) < len(coords):
                        stats["simplified"] += 1
            
            out_cache.set(key, result)
            
            stats["by_mode"][mode] = stats["by_mode"].get(mode, 0) + 1
            stats["processed"] += 1
            count += 1
            
            if count % 10000 == 0:
                pct = (count / routes_total * 100) if routes_total else 0
                print(f"  routes_cache: processed {count} entries ({pct:.1f}%)")
        
        src_cache.close()
        out_cache.flush()
        print(f"  routes_cache: completed {count} entries")
    
    # Process motis_routes.db (PT routes)
    if os.path.exists(args.motis_db):
        print(f"Processing MOTIS routes: {args.motis_db}")
        
        try:
            motis_cache = DiskCache(args.motis_db, read_only=True)
        except Exception as e:
            print(f"Failed to open MOTIS DB: {e}")
            return
        
        count = 0
        
        # Get total count for progress
        total_count = motis_cache.count()
        print(f"  MOTIS DB has {total_count} entries")
        
        for key, value in motis_cache.items():
            if args.limit and stats["processed"] >= args.limit:
                break
            
            if value.get("status") != "ok":
                stats["skipped"] += 1
                continue
            
            mode = value.get("mode", "pt")
            duration_s = value.get("duration_s")
            distance_m = value.get("distance_m")
            coords = value.get("geometry_coords")
            
            # Fix coordinate scaling issue (MOTIS returns x10 coordinates)
            if coords and len(coords) > 0:
                first_coord = coords[0]
                if first_coord[0] > 100:  # Likely scaled
                    coords = [[c[0] / 10, c[1] / 10] for c in coords]
            
            if not coords or len(coords) < 2:
                result = {
                    "mode": mode,
                    "duration_s": duration_s,
                    "distance_m": distance_m,
                    "modes_used": value.get("modes_used", []),
                    "transfers": value.get("transfers", 0),
                    "points": None
                }
            else:
                # Calculate speed and spacing
                speed_kmh = get_mode_speed(mode, duration_s, distance_m)
                spacing_m = calculate_spacing(speed_kmh, args.time_resolution)
                
                # Resample geometry
                resampled = resample_geometry(coords, spacing_m, duration_s, distance_m)
                
                result = {
                    "mode": mode,
                    "duration_s": duration_s,
                    "distance_m": distance_m,
                    "modes_used": value.get("modes_used", []),
                    "transfers": value.get("transfers", 0),
                    "speed_kmh": speed_kmh,
                    "spacing_m": spacing_m,
                    "points": resampled,
                    "original_points": len(coords),
                    "simplified_points": len(resampled) if resampled else 0
                }
                
                if resampled:
                    stats["with_geometry"] += 1
                    if len(resampled) < len(coords):
                        stats["simplified"] += 1
            
            out_cache.set(key, result)
            
            stats["by_mode"][mode] = stats["by_mode"].get(mode, 0) + 1
            stats["processed"] += 1
            count += 1
            
            if count % 10000 == 0:
                pct = (count / total_count * 100) if total_count else 0
                print(f"  motis_routes: processed {count} entries ({pct:.1f}%)")
        
        motis_cache.close()
        out_cache.flush()
        print(f"  motis_routes: completed {count} entries")
    
    # Close geometry lookup if open
    if geom_cache:
        geom_cache.close()
    
    out_cache.close()
    
    print("Done. Statistics:")
    print(f"  Total processed: {stats['processed']}")
    print(f"  With geometry: {stats['with_geometry']}")
    print(f"  Simplified: {stats['simplified']}")
    print(f"  Skipped: {stats['skipped']}")


if __name__ == "__main__":
    main()
