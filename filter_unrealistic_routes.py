#!/usr/bin/env python3
"""
Filter Unrealistic Routes - Step 6 of ABMobility Pipeline
==========================================================

Claude prompt: "Remove routes exceeding realistic distance/duration thresholds 
to ensure simulation uses only plausible travel patterns."

Filters:
- Walking: max 20 km (4 hours)
- Biking: max 50 km (3.3 hours)
- Car: max 300 km (daily trip limit)
- PT: max 100 km (reasonable commute)

Usage:
    python filter_unrealistic_routes.py --input routes_simplified.db --output routes_filtered.db
"""

import argparse
import os
from pipeline_utils import DiskCache, MAX_DISTANCES, MAX_DURATIONS


def is_realistic(route: dict) -> bool:
    """
    Claude prompt: "Check if a route is realistic based on distance and 
    duration thresholds for each mode."
    """
    mode = (route.get("mode") or "foot").lower()
    distance_m = route.get("distance_m", 0)
    duration_s = route.get("duration_s", 0)
    
    # Check distance threshold
    dist_limit = MAX_DISTANCES.get(mode, 100000)
    if distance_m > dist_limit:
        return False
    
    # Check duration threshold
    dur_limit = MAX_DURATIONS.get(mode, 5 * 3600)
    if duration_s > dur_limit:
        return False
    
    return True


def main():
    parser = argparse.ArgumentParser(description="Filter unrealistic routes")
    parser.add_argument("--input", default="out_precompute/routes_simplified.db")
    parser.add_argument("--output", default="out_precompute/routes_filtered.db")
    parser.add_argument("--batch-size", type=int, default=10000)
    args = parser.parse_args()
    
    if not os.path.exists(args.input):
        print(f"Error: Input DB not found: {args.input}")
        return 1
    
    print(f"Filtering routes from {args.input}")
    print(f"Creating filtered DB: {args.output}")
    
    # Create output DB
    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    if os.path.exists(args.output):
        os.remove(args.output)
    
    # Open databases
    src_cache = DiskCache(args.input, read_only=True)
    out_cache = DiskCache(args.output)
    
    # Filter routes
    total = 0
    kept = 0
    filtered = 0
    batch_count = 0
    
    for key, value in src_cache.items():
        total += 1
        
        if is_realistic(value):
            out_cache.set(key, value)
            kept += 1
            batch_count += 1
            
            if batch_count >= args.batch_size:
                out_cache.flush()
                batch_count = 0
        else:
            filtered += 1
        
        if total % 100000 == 0:
            pct = (kept / total * 100) if total > 0 else 0
            print(f"  Processed {total:,} routes: {kept:,} kept ({pct:.1f}%), {filtered:,} filtered")
    
    # Final commit and cleanup
    out_cache.flush()
    src_cache.close()
    out_cache.close()
    
    # Summary
    pct_kept = (kept / total * 100) if total > 0 else 0
    print(f"\nDone!")
    print(f"  Total routes: {total:,}")
    print(f"  Kept: {kept:,} ({pct_kept:.1f}%)")
    print(f"  Filtered: {filtered:,} ({100-pct_kept:.1f}%)")


if __name__ == "__main__":
    exit(main())
