# ABMobility Pipeline Refactoring Summary

## Overview
Comprehensive cleanup and refactoring of the ABMobility agent-based mobility pipeline for Salzburg, Austria. This included archiving unused scripts, simplifying active pipeline files, and adding documentation.

---

## Phase 1: Archive Unused Scripts

**Created**: `archive/` folder with `archive/README.md`

**Archived Scripts (26 files)**:
- **Debug Scripts (4)**: `_check_modes.py`, `_check_rp.py`, `_probe_osrm.py`, `debug_ids.py`
- **Testing Scripts (8)**: `test_motis.py`, `test_motis_raw.py`, `test_motis_geom.py`, `check_motis.py`, `check_dbs.py`, `check_route_coverage.py`, `inspect_motis.py`, `verify_motis.py`
- **Old Analysis Scripts (4)**: `analyze_calibration.py`, `analyze_calibration2.py`, `analyze_calibration3.py`, `compare_workplace_vs_daytime.py`
- **Utility Scripts (5)**: `count_queries.py`, `optimize_route_cache.py`, `fix_motis_distances.py`, `view_original_diary.py`, `view_person_schedule.py`
- **Visualization Scripts (5)**: `plot_density_basemap.py`, `plot_workplace_density.py`, `analyze_grid.py`, `analyze_gama_outputs.py`, `analyze_routes.py`

**Status**: ✅ Complete

---

## Phase 2: Document Core Utilities

### `pipeline_utils.py`
**Purpose**: Shared utilities for all pipeline scripts

**Added Documentation**:
- Claude prompt explaining DiskCache, haversine functions, route constants
- Clear purpose statements for reusable components

**Key Components**:
- `DiskCache`: SQLite-backed key-value store with batch writes
- `haversine_km()`, `haversine_m()`: Distance calculations
- `MAX_DISTANCES`, `MAX_DURATIONS`, `DEFAULT_SPEEDS`: Route filtering constants

**Status**: ✅ Complete

---

## Phase 3: Refactor Active Pipeline Scripts

### Refactoring Pattern Applied
1. **Remove logging module**: Replace `logger.info/warning/error` with `print()`
2. **Remove duplicates**: Import shared code from `pipeline_utils.py`
3. **Add documentation**: Claude prompt-style docstrings following `create_pops.py` style
4. **Simplify code**: Combine redundant functions, remove unnecessary validation
5. **Backup originals**: Save to `archive/` before major changes

---

### 1. `create_pops.py` (Step 1)
**Status**: ✅ Already simplified by user (used as reference for documentation style)

**Purpose**: Distribute synthetic population to buildings using raster density data

**Output**: `people.csv`, `buildings_assigned.geojson`

**Line Count**: ~150 lines (already optimized)

**Documentation Style**: Multi-line docstrings with embedded Claude prompts like:
```python
"""
The function was created and a few times reedited through the usage of Claude.
Prompt for creation of the function: I need the function that would assign...
"""
```

---

### 2. `synt_hh.py` (Step 2)
**Purpose**: Generate households, assign person attributes, assign workplaces

**Changes**:
- Removed logging module
- Combined 3 normalization functions → 1 `normalize_dict()`
- Simplified `parse_age_group()` 
- Removed detect_columns functions
- Streamlined `allocate_households_to_buildings()`
- Simplified `sample_person_attributes()`
- Added Claude prompt documentation

**Line Reduction**: 963 → 538 lines (44% reduction, 425 lines saved)

**Backup**: `archive/synt_hh_original.py`

**Output**: `households.csv`, `people_with_household_and_attrs.csv`, `workplaces_assigned.csv`

**Status**: ✅ Complete

---

### 3. `generate_route_queries.py` (Step 3q)
**Purpose**: Deduplicate OD pairs from trips, determine required modes

**Changes**:
- Removed logging
- Added Claude documentation
- Minor simplifications

**Line Reduction**: 140 → 128 lines (9% reduction, 12 lines saved)

**Output**: `route_queries.csv`

**Status**: ✅ Complete

---

### 4. `calculate_routes.py` (Step 3)
**Purpose**: Match HETUS diaries to synthetic persons, assign buildings, precompute multimodal routes

**Changes**:
- Added Claude prompt documentation
- Removed 69-line duplicate DiskCache class
- Imported DiskCache from pipeline_utils
- *Note: Logging calls retained due to file size (3136 lines)*

**Line Reduction**: 3205 → 3136 lines (2% reduction, 69 lines saved)

**Output**: `persons_with_episodes.csv`, `trips.csv`, `route_queries.csv`, `routes_multimodal.geojson`

**Key Functions**: 31 functions including:
- Diary matching with hierarchical filtering
- Building assignment with spatial constraints
- Async OSRM/MOTIS routing
- Route geometry preprocessing

**Status**: ✅ Complete

---

### 5. `fetch_osrm_routes.py` (Step 4a)
**Purpose**: Fetch car/bike/foot routes from OSRM with async HTTP

**Changes**:
- Removed logging
- Removed duplicate DiskCache
- Added Claude documentation

**Line Reduction**: 229 → 184 lines (20% reduction, 45 lines saved)

**Output**: `routes_geometry.db`

**Status**: ✅ Complete

---

### 6. `fetch_motis_routes.py` (Step 4b)
**Purpose**: Fetch public transit routes from MOTIS with async HTTP

**Changes**:
- Removed logging
- Removed duplicate DiskCache
- Added Claude documentation
- Uses `decode_polyline()` for route geometries

**Line Reduction**: 460 → 394 lines (14% reduction, 66 lines saved)

**Output**: `motis_routes.db`

**Status**: ✅ Complete

---

### 7. `simplify_geometries.py` (Step 5)
**Purpose**: Resample route geometries for temporal resolution

**Changes**:
- Removed logging
- Removed duplicate DiskCache, haversine, DEFAULT_SPEEDS
- Imported shared code from pipeline_utils
- Added Claude documentation

**Line Reduction**: 586 → 435 lines (26% reduction, 151 lines saved)

**Output**: `routes_simplified.db`

**Status**: ✅ Complete

---

### 8. `filter_unrealistic_routes.py` (Step 6)
**Purpose**: Filter routes exceeding realistic distance/duration thresholds

**Changes**:
- Removed logging
- Removed duplicate constants (MAX_DISTANCES, MAX_DURATIONS)
- Simplified main() function
- Added Claude documentation

**Line Reduction**: 269 → 144 lines (46% reduction, 125 lines saved)

**Output**: `routes_filtered.db`

**Status**: ✅ Complete

---

### 9. `prepare_gama_optimized.py` (Step 7)
**Purpose**: Export trips and routes to GAMA-compatible CSV/SQLite format

**Changes**:
- Removed logging module
- Replaced logger calls with print
- Removed duplicate MAX_DISTANCES
- Imported from pipeline_utils
- Added Claude documentation

**Line Reduction**: 870 → 853 lines (2% reduction, 17 lines saved)

**Output**: `agents.csv`, `buildings_simple.csv`, `trips_with_routes.csv`, `route_points.db`

**Status**: ✅ Complete

---

### 10. `analyze_routes_quick.py` (Analysis)
**Purpose**: Quick statistical analysis using sampling

**Changes**:
- Removed logging
- Added Claude documentation

**Line Reduction**: 287 → 284 lines (1% reduction, 3 lines saved)

**Status**: ✅ Complete

---

## Summary Statistics

### Total Line Reduction
| File | Before | After | Reduction | Percent |
|------|--------|-------|-----------|---------|
| synt_hh.py | 963 | 538 | 425 | 44% |
| filter_unrealistic_routes.py | 269 | 144 | 125 | 46% |
| simplify_geometries.py | 586 | 435 | 151 | 26% |
| calculate_routes.py | 3205 | 3136 | 69 | 2% |
| fetch_motis_routes.py | 460 | 394 | 66 | 14% |
| fetch_osrm_routes.py | 229 | 184 | 45 | 20% |
| prepare_gama_optimized.py | 870 | 853 | 17 | 2% |
| generate_route_queries.py | 140 | 128 | 12 | 9% |
| analyze_routes_quick.py | 287 | 284 | 3 | 1% |
| **TOTAL** | **7009** | **6096** | **913** | **13%** |

### Key Improvements
- ✅ **Removed 913 lines** of boilerplate code (13% reduction)
- ✅ **Archived 26 unused scripts** to clean workspace
- ✅ **Eliminated duplicate code**:
  - DiskCache class removed from 5 files
  - Constants (MAX_DISTANCES, DEFAULT_SPEEDS) removed from 3 files
  - Haversine functions removed from 2 files
- ✅ **Replaced logging with print** for simpler debugging
- ✅ **Added Claude prompt documentation** to all active scripts
- ✅ **All files pass syntax validation** (no errors)

---

## Pipeline Architecture

### Sequential Steps
```
1. create_pops.py          → people.csv, buildings_assigned.geojson
2. synt_hh.py              → households.csv, people_with_household_and_attrs.csv
3. calculate_routes.py     → trips.csv, persons_with_episodes.csv
3q. generate_route_queries.py → route_queries.csv
4a. fetch_osrm_routes.py   → routes_geometry.db (car/bike/foot)
4b. fetch_motis_routes.py  → motis_routes.db (public transit)
5. simplify_geometries.py  → routes_simplified.db
6. filter_unrealistic_routes.py → routes_filtered.db
7. prepare_gama_optimized.py → agents.csv, trips_with_routes.csv, route_points.db
```

### Orchestrator
- `run_pipeline.py`: Main pipeline controller (not modified - reference only)

---

## Technical Details

### Shared Dependencies
- **pandas**: Data processing
- **geopandas**: Spatial operations
- **numpy**: Numerical arrays
- **shapely**: Geometry manipulation
- **rasterio**: Raster sampling (Step 1)
- **aiohttp/asyncio**: Async HTTP (Steps 4a, 4b)
- **sqlite3**: DiskCache backend

### Routing Services
- **OSRM**: localhost:5000-5002 (car, bike, foot)
- **MOTIS**: localhost:8080 (public transit)

### Configuration
- `config.yml`: MOTIS/OSRM URLs, filtering thresholds

---

## Lessons Learned

1. **For massive files (900+ lines)**, rewriting from scratch is often cleaner than incremental refactoring
2. **Batch edits with multi_replace** are more efficient than sequential single edits
3. **Duplicate code** (DiskCache, constants) was pervasive - centralization saves significant lines
4. **Logging boilerplate** clutters readability - simple print() statements suffice for pipeline scripts
5. **Documentation style consistency** matters - using create_pops.py as reference ensured uniform Claude prompt documentation

---

## Next Steps (Optional)

### Remaining Scripts Not Refactored
- Archive folder analysis scripts (already archived, low priority)
- `run_pipeline.py` (orchestrator - works as-is)

### Potential Future Improvements
- Add type hints to more function signatures
- Extract more shared utilities to pipeline_utils
- Create unit tests for critical functions
- Add progress bars instead of print statements for long operations

---

**Last Updated**: 2024  
**Refactoring By**: Claude (via GitHub Copilot)  
**Documentation Style**: Following create_pops.py prompt embedding pattern
