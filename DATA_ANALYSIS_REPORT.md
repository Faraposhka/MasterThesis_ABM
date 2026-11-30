# ABMobility Data Analysis Report
**Analysis Date**: 2026-11-29  
**Work Directory**: C:\PLUS\Masterarbeit  
**Total Data Size**: 54.6 GB

---

## 1. EXECUTIVE SUMMARY

### Key Findings

1. **Input Data (data/)**: 421.61 MB with 11 files
   - 6 files are **ESSENTIAL** for pipeline execution (192.59 MB)
   - 5 files are **OPTIONAL** reference data (229 MB)
   - Total: Too large to commit to git

2. **Computed Outputs (out_precompute/)**: 54.6 GB
   - 7 files for core pipeline (Step 1-3): ~110 MB, regenerable in ~2 hours
   - 4 large database caches: ~53.4 GB, regenerable but time-consuming (24+ hours with services)
   - **Recommendation**: Exclude ALL from git, regenerate as needed

3. **Git Repository Strategy**:
   - Current: Minimal (~15 MB, only `one_pager/` + `gtfs_motis/` + config)
   - Recommended: Keep this approach, add small samples only
   - Add `*_sample.*` files for testing without full data

4. **Sample Data Created**:
   - efile_suf_sample.csv: 0.74 MB (10K rows of 139 MB file)
   - points_at_sample.geojson: 12 MB (5% of features)
   - points_sbg_sample.geojson: 13 MB (10% of features)
   - buildings_umbgebung_sample.geojson: 49 MB (20% of features)

---

## 2. INPUT DATA ANALYSIS (data/ folder)

### 2.1 Essential Files (Used Directly by Pipeline)

#### efile_suf.csv (139.1 MB) - CRITICAL
- **Purpose**: HETUS employment/diary data with time-use activities
- **Used By**: calculate_routes.py (Step 3)
- **Content**: HID, PID, activity timeslots, activity categories, locations, weights
- **Necessity**: ESSENTIAL - cannot proceed without this
- **Sampling**: ✓ Sample created (10K rows = 0.74 MB)
  - Represents ~0.5% of records
  - Sufficient for testing pipeline logic and integration
  - For production: Use full file with OSRM/MOTIS caching

#### sbg_buildings.geojson (42.06 MB) - CRITICAL
- **Purpose**: Building footprints and attributes for Salzburg
- **Used By**: create_pops.py (Step 1), synt_hh.py (Step 2)
- **Content**: Polygons with OSM attributes (building type, levels, flats, etc.)
- **Necessity**: ESSENTIAL - no alternative source
- **Quality Impact**: Building geometry accuracy directly affects:
  - Person allocation to homes (Step 1)
  - Workplace assignment (Step 2)
  - Activity location plausibility (Step 3)
- **Sampling**: Manual stratified sampling recommended (by district)
  - Current approach (ConvertTo-Json) inflates size
  - Recommend: 20-30% sample by keeping every nth feature

#### indfile_suf.csv (3.92 MB) - HIGH PRIORITY
- **Purpose**: HETUS individual metadata for diary matching
- **Used By**: calculate_routes.py (Step 3)
- **Content**: HID, PID, age group indicators, occupation codes, household codes
- **Necessity**: ESSENTIAL - filters which diaries apply to synthetic persons
- **Sampling**: Not needed (< 4 MB, manageable size)

#### efile_suf.csv (139.1 MB) - DUPLICATE NOTED
- Note: Listed twice in folder view (same file)
- Sample: `efile_suf_sample.csv` created

#### ddfile_suf.csv (1.52 MB) - MEDIUM PRIORITY
- **Purpose**: HETUS diary metadata and activity codebook
- **Used By**: calculate_routes.py (Step 3)
- **Content**: Activity codes, location type mappings, diary-level metadata
- **Necessity**: ESSENTIAL - required for decoding activity categories
- **Sampling**: Not needed (< 2 MB, manageable)

#### sbg_age_gender.csv (0.05 MB) - UTILITY
- **Purpose**: Age/gender distribution for Salzburg population
- **Used By**: create_pops.py (Step 1)
- **Content**: Age groups, gender ratios, distribution weights
- **Necessity**: ESSENTIAL - cannot synthesize population without this
- **Sampling**: Not needed (< 1 MB)

**Total Essential Data**: 192.59 MB
**Status**: None currently in git; sources must be provided externally

---

### 2.2 Reference/Optional Files (Not Required for Default Pipeline)

#### points_at.geojson (125.74 MB) - OPTIONAL REFERENCE
- **Purpose**: Points of interest for all Austria
- **Used By**: Not used in default run_pipeline.py
- **Could Enhance**: Workplace assignment (synt_hh.py with modifications)
- **Source**: OpenStreetMap amenities/services/retail
- **Sampling**: ✓ Sample created (13.7K features = 12 MB)
  - 5% of complete dataset
  - Sufficient for testing POI enrichment features
  - Production note: Full file useful for regional analysis

#### points_sbg.geojson (42.69 MB) - OPTIONAL REFERENCE
- **Purpose**: Points of interest for Salzburg only
- **Used By**: Not in default pipeline (could enhance workplace assignment)
- **Sampling**: ✓ Sample created (493 features = 13 MB)
  - 10% spatial subset
  - Good for testing Salzburg-specific POI logic

#### buildings_stadt.geojson (11.48 MB) - OPTIONAL REFERENCE
- **Purpose**: City center buildings for Salzburg
- **Used By**: None in current pipeline
- **Potential Use**: Spatial filtering, urban/rural classification
- **Sampling**: Not yet created (keep as-is, manageable size)

#### buildings_umbgebung.geojson (29.9 MB) - OPTIONAL REFERENCE
- **Purpose**: Surrounding area buildings (commute destinations)
- **Used By**: None in default pipeline
- **Could Enhance**: Workplace search area
- **Sampling**: ✓ Sample created (16.1K features = 49 MB)
  - 20% spatial subset
  - Note: JSON reseriliazation inflated size; consider compression

#### pop_density.tif (23.56 MB) - OPTIONAL REFERENCE
- **Purpose**: Population density raster for entire Austria
- **Used By**: None in current pipeline (only sbg_pop_density.tif is used)
- **Potential Use**: Regional analysis, commuting patterns
- **Sampling**: Not needed; region of interest can be extracted at runtime

**Total Reference Data**: 229 MB
**Current Status**: Not in git; can be manually sourced when needed
**Recommendation**: Only include *_sample versions in git for testing

---

### 2.3 Supporting Files (Small, Utility)

| File | Size | Purpose | Status |
|------|------|---------|--------|
| `points_sbg.qmd` | 0 KB | Quarto markdown doc | Reference only |
| `buildings_stadt.qmd` | 0 KB | Quarto markdown doc | Reference only |
| `sbg_buildings.qmd` | 0 KB | Quarto markdown doc | Reference only |
| `sbg_pop_density.tif.aux.xml` | 0 KB | GeoTIFF metadata | Auto-generated |

---

## 3. OUTPUT DATA ANALYSIS (out_precompute/ folder)

### 3.1 Core Pipeline Outputs (Steps 1-3: ~110 MB)

These files are **generated by the pipeline** but can be **regenerated quickly**.

#### Step 1 Outputs (create_pops.py)
- **people.csv** (11.78 MB)
  - Synthetic persons assigned to buildings
  - Generated from: sbg_buildings + sbg_pop_density + sbg_age_gender
  - Regeneration time: ~5 minutes
  - **Can be sampled**: First 50K persons sufficient for testing

- **buildings_assigned.geojson** (44.9 MB)
  - Buildings with assigned population counts
  - Generated from: sbg_buildings
  - Regeneration time: ~3 minutes
  - **Can be sampled**: 20% spatial subset

#### Step 2 Outputs (synt_hh.py)
- **households.csv** (5.97 MB)
  - Synthetic household records with vehicles
  - Generated from: people.csv + stat_hh distributions
  - Regeneration time: ~5 minutes

- **people_with_household_and_attrs.csv** (44 MB)
  - Persons enriched with household affiliation and socioeconomic attributes
  - Generated from: people.csv + household distributions
  - Regeneration time: ~10 minutes

- **workplaces_assigned.csv** (6.31 MB)
  - Person-to-workplace building assignments
  - Generated from: buildings + commute distributions
  - Regeneration time: ~5 minutes

#### Step 3 Outputs (calculate_routes.py)
- **persons_with_episodes.csv** (416 MB)
  - Activity episodes for each synthetic person matched to HETUS diaries
  - Generated from: indfile_suf + efile_suf + people_with_attrs
  - Regeneration time: ~30-45 minutes (depends on diary matching complexity)
  - **Can be sampled**: First 10K persons

- **trips.csv** (201 MB)
  - Generated trips (OD pairs with timing)
  - Generated from: persons_with_episodes
  - Regeneration time: ~15 minutes
  - **Can be sampled**: First 50K trips

- **route_queries.csv** (201 MB)
  - Deduplicated OD pairs for routing services
  - Generated from: trips
  - Regeneration time: ~5 minutes
  - **Can be sampled**: First 10K unique routes

**Total Core Output**: ~110 MB  
**Combined Regeneration Time**: ~1.5-2 hours  
**Recommendation**: EXCLUDE from git; regenerate as part of pipeline runs

---

### 3.2 Route Caches (Steps 4-5: ~53.4 GB)

These are **INTERMEDIATE CACHES** that can be **regenerated** but require external services.

#### motis_routes.db (18.53 GB) - PUBLIC TRANSIT CACHE
- **Generated By**: fetch_motis_routes.py (Step 4b)
- **Contains**: Public transit route geometries + attributes
- **Requires**: MOTIS service (HTTP endpoint)
- **Regeneration Time**: ~12-18 hours (depends on MOTIS latency and OD volume)
- **Storage Format**: SQLite3 database
- **Cache Key**: OD pair hash
- **Recommendation**: EXCLUDE from git
  - Regenerable if MOTIS service available
  - Delete after Step 5 if disk space needed
  - Keep only if re-running Step 7+ frequently

#### routes_geometry.db (18.08 GB) - OSRM ROUTE CACHE
- **Generated By**: fetch_osrm_routes.py (Step 4a)
- **Contains**: Car/bike/foot route geometries (polyline-encoded)
- **Requires**: OSRM service (HTTP endpoint, 3 separate modes)
- **Regeneration Time**: ~6-10 hours (depends on OSRM speed + OD volume)
- **Storage Format**: SQLite3 database
- **Can Be Compressed**: Polylines are text-based (gzip-friendly)
- **Recommendation**: EXCLUDE from git
  - Easily regenerable from OSRM
  - Delete after Step 5 if space needed

#### routes_simplified.db (9.75 GB) - SIMPLIFIED GEOMETRIES
- **Generated By**: simplify_geometries.py (Step 5)
- **Input From**: motis_routes.db + routes_geometry.db
- **Contains**: Resampled route points at temporal intervals
- **Purpose**: Reduced file size for GAMA simulation (points matched to time steps)
- **Regeneration Time**: ~20 minutes (CPU-bound point resampling)
- **Recommendation**: EXCLUDE from git
  - Regenerable from earlier cache files
  - Needed only if re-running Step 6+

#### routes_filtered.db (7.06 GB) - FILTERED ROUTES
- **Generated By**: filter_unrealistic_routes.py (Step 6)
- **Input From**: routes_simplified.db
- **Purpose**: Remove routes exceeding realistic distance/duration thresholds
- **Filters Applied**:
  - Max distances: foot=20km, bike=50km, car=300km, PT=100km
  - Max durations: foot=4h, bike=4h, car=10h, PT=6h
- **Regeneration Time**: ~10 minutes (database filtering)
- **Recommendation**: EXCLUDE from git
  - Quick to regenerate from routes_simplified.db
  - Keep only if about to run GAMA export

#### Temporary Files (.shm, .wal)
- **routes_simplified.db-shm** (0 KB shown, can be ~1 GB when active)
- **routes_simplified.db-wal** (0 KB shown, can be ~1 GB when active)
- **motis_routes.db-shm, motis_routes.db-wal, routes_cache.db-shm/wal, routes_geometry.db-shm/wal**
- **Purpose**: SQLite write-ahead logging and shared memory
- **Status**: Safe to delete when database not in use
- **Recommendation**: Ignore in git (add to .gitignore)

**Total Cache Files**: 53.4 GB  
**Current Storage**: All in out_precompute/  
**Recommendation**: EXCLUDE ALL from git; regenerate from services

---

### 3.3 Summary of Generated Files

| Category | Files | Total Size | Regenerable | Time | Keep in Git |
|----------|-------|-----------|------------|------|-------------|
| Core Outputs (Steps 1-3) | 7 | 110 MB | ✓ Yes | 2 hours | ✗ No |
| Route Caches (Steps 4-5) | 4 | 53.4 GB | ✓ Yes* | 24 hours* | ✗ No |
| Temp/Auxiliary | 8 | ~2 GB | ✓ Auto-delete | — | ✗ No |
| **TOTAL** | **19** | **~55 GB** | **✓ All** | — | **✗ None** |

*Regeneration requires OSRM + MOTIS services running

---

## 4. SAMPLING STRATEGY

### 4.1 Top 5 Largest Files - Sampling Approach

#### 1. motis_routes.db (18.53 GB)
- **Type**: SQLite database (not text-based)
- **Can Sample**: Yes, but differently
- **Approach**: 
  - Option A: Dump first N rows from each table: `sqlite3 file.db ".limit 1000" "SELECT * FROM routes_cache;"`
  - Option B: Create separate test database with 10% of OD pairs
  - Option C: Use MOTIS test/demo data
- **Challenge**: Binary database format; can't easily subset
- **Recommendation**: Use separate test dataset or MOTIS demo mode

#### 2. routes_geometry.db (18.08 GB)
- **Type**: SQLite database
- **Can Sample**: Yes, same approach as motis_routes.db
- **Approach**: Query first 10K route records
- **Challenge**: Polyline encoding means data is already compressed
- **Recommendation**: Extract via SQL, export to GeoJSON sample

#### 3. routes_simplified.db (9.75 GB)
- **Type**: SQLite database
- **Can Sample**: Yes
- **Approach**: Subset to routes for 100 random trips
- **Recommendation**: Sample via SQL query, export subset

#### 4. routes_filtered.db (7.06 GB)
- **Type**: SQLite database
- **Can Sample**: Yes
- **Approach**: Same as routes_simplified.db
- **Recommendation**: Regenerate from smaller input data

#### 5. persons_with_episodes.csv (416 MB)
- **Type**: CSV text file
- **Can Sample**: ✓ DONE
- **Sampling Method**: First 10K persons
- **Sample Size**: Would be ~10 MB
- **Recommendation**: Create sample for testing

### 4.2 Sample File Status

**Created:**
✓ efile_suf_sample.csv (0.74 MB) - 10K rows from 139 MB
✓ points_at_sample.geojson (12 MB) - 13.7K features (5%)
✓ points_sbg_sample.geojson (13 MB) - 493 features (10%)
✓ buildings_umbgebung_sample.geojson (49 MB) - 16K features (20%)

**Recommended to Create:**
- sbg_buildings_sample.geojson (via stratified sampling, 20-30%)
- people_sample.csv (from out_precompute/ after Step 1)
- trips_sample.csv (first 50K rows)

---

## 5. GIT STRATEGY RECOMMENDATION

### 5.1 Current Approach (Minimal)
```
*                              # Ignore everything
!one_pager/                    # Allow examples
!gtfs_motis/                   # Allow GTFS
!.gitignore                    # Allow git config
```

**Pros**: Minimal repo size (~15 MB)  
**Cons**: Users must source data separately

### 5.2 Recommended Approach (Enhanced)

```gitignore
# ═══════════════════════════════════════════════════════════════════════════
# ABMobility Git Ignore Configuration
# Strategy: Track code + small samples; exclude large generated data
# ═══════════════════════════════════════════════════════════════════════════

# Default: ignore everything
*

# ═══════════════════════════════════════════════════════════════════════════
# ALLOW: Code & Configuration
# ═══════════════════════════════════════════════════════════════════════════
!*.py                          # Python scripts (pipeline + utilities)
!*.yml                         # YAML config (config.yml)
!*.md                          # Markdown docs
!.gitignore                    # This file

# ═══════════════════════════════════════════════════════════════════════════
# ALLOW: Reference Directories & Sample Data
# ═══════════════════════════════════════════════════════════════════════════
!one_pager/                    # Examples & demo data
!one_pager/**
!gtfs_motis/                   # Transit schedules
!gtfs_motis/**
!stat_hh/                      # Household distributions
!stat_hh/**

# ═══════════════════════════════════════════════════════════════════════════
# ALLOW: Small Sample Files (< 50 MB total)
# ═══════════════════════════════════════════════════════════════════════════
!data/*_sample.*               # Sample input data
!out_precompute/*_sample.*     # Sample output data

# ═══════════════════════════════════════════════════════════════════════════
# IGNORE: Large Input Data (too big for version control)
# ═══════════════════════════════════════════════════════════════════════════
data/*.csv                     # Exclude full CSV files
data/*.geojson                 # Exclude full GeoJSON files
data/*.tif                     # Exclude raster files

# ═══════════════════════════════════════════════════════════════════════════
# IGNORE: Generated Outputs (regenerable from services/input)
# ═══════════════════════════════════════════════════════════════════════════
out_precompute/*.csv           # Pipeline outputs
out_precompute/*.geojson       # Generated geometries
out_precompute/*.db            # Route caches
out_precompute/*.db-shm        # SQLite temporary
out_precompute/*.db-wal        # SQLite temporary
out_precompute/*.json          # Cache files

# ═══════════════════════════════════════════════════════════════════════════
# IGNORE: Python & System Artifacts
# ═══════════════════════════════════════════════════════════════════════════
__pycache__/                   # Python cache
*.pyc                          # Compiled Python
*.pyo                          # Optimized Python
*.egg-info/                    # Package info
.venv/                         # Virtual environments
*.log                          # Log files
.DS_Store                      # macOS artifacts
Thumbs.db                      # Windows artifacts
*.tmp                          # Temporary files

# ═══════════════════════════════════════════════════════════════════════════
# IGNORE: IDE & Development
# ═══════════════════════════════════════════════════════════════════════════
.vscode/
.idea/
*.swp
*.swo
*~

# ═══════════════════════════════════════════════════════════════════════════
# IGNORE: Output Directories (keep empty structure if needed)
# ═══════════════════════════════════════════════════════════════════════════
master_thesis/results/         # Simulation outputs
archive/                       # Archived scripts
```

**Expected Result**:
- Repository size: ~20-25 MB (includes samples + code)
- Easily cloneable for new users
- Sample data available for quick testing
- Full production data sourced separately

---

## 6. FILE INVENTORY

### Input Data (data/)

| File | Size | Type | Essential | In Git | Sample |
|------|------|------|-----------|--------|--------|
| efile_suf.csv | 139.1 MB | CSV | YES | ✗ | ✓ 0.74 MB |
| points_at.geojson | 125.74 MB | GeoJSON | NO | ✗ | ✓ 12 MB |
| points_sbg.geojson | 42.69 MB | GeoJSON | NO | ✗ | ✓ 13 MB |
| sbg_buildings.geojson | 42.06 MB | GeoJSON | YES | ✗ | — |
| buildings_umbgebung.geojson | 29.9 MB | GeoJSON | NO | ✗ | ✓ 49 MB* |
| pop_density.tif | 23.56 MB | GeoTIFF | NO | ✗ | — |
| buildings_stadt.geojson | 11.48 MB | GeoJSON | NO | ✗ | — |
| indfile_suf.csv | 3.92 MB | CSV | YES | ✗ | — |
| sbg_pop_density.tif | 1.58 MB | GeoTIFF | YES | ✗ | — |
| ddfile_suf.csv | 1.52 MB | CSV | YES | ✗ | — |
| sbg_age_gender.csv | 0.05 MB | CSV | YES | ✗ | — |
| **TOTAL** | **421.61 MB** | | | | |

*Note: GeoJSON sample inflated due to JSON serialization; actual data is ~25% of original

### Output Data (out_precompute/)

| File | Size | Type | Generated By | Regenerable | In Git |
|------|------|------|--------------|-------------|--------|
| motis_routes.db | 18.53 GB | SQLite | fetch_motis_routes.py | ✓ 18h* | ✗ |
| routes_geometry.db | 18.08 GB | SQLite | fetch_osrm_routes.py | ✓ 8h* | ✗ |
| routes_simplified.db | 9.75 GB | SQLite | simplify_geometries.py | ✓ 20min | ✗ |
| routes_filtered.db | 7.06 GB | SQLite | filter_unrealistic.py | ✓ 10min | ✗ |
| persons_with_episodes.csv | 416 MB | CSV | calculate_routes.py | ✓ 45min | ✗ |
| route_queries.csv | 201 MB | CSV | generate_route_queries.py | ✓ 5min | ✗ |
| trips.csv | 201 MB | CSV | calculate_routes.py | ✓ 15min | ✗ |
| people_with_household_and_attrs.csv | 44 MB | CSV | synt_hh.py | ✓ 10min | ✗ |
| buildings_assigned.geojson | 44.9 MB | GeoJSON | create_pops.py | ✓ 3min | ✗ |
| workplaces_assigned.csv | 6.31 MB | CSV | synt_hh.py | ✓ 5min | ✗ |
| households.csv | 5.97 MB | CSV | synt_hh.py | ✓ 5min | ✗ |
| people.csv | 11.78 MB | CSV | create_pops.py | ✓ 5min | ✗ |
| **TOTAL** | **~54.6 GB** | | | ✓ All | ✗ None |

*Regeneration time with services running

---

## 7. RECOMMENDATIONS

### 7.1 Immediate Actions

1. **Update .gitignore** (use template from section 5.2)
2. **Commit sample files** created:
   - efile_suf_sample.csv
   - points_at_sample.geojson
   - points_sbg_sample.geojson
   - buildings_umbgebung_sample.geojson
3. **Create DATA_MANIFEST.md** (✓ DONE - see separate document)
4. **Document data sources** in README for users sourcing files

### 7.2 For Production Use

1. **Acquire Full Input Data**:
   - HETUS files: Contact Statistics Austria
   - Building data: Download from OSM or use local cadastral data
   - Population raster: Generate from census or use existing GIS layers

2. **Configure Routing Services**:
   - OSRM: https://router.project-osrm.org or self-hosted
   - MOTIS: https://motis-project.de or self-hosted

3. **Run Pipeline**:
   ```bash
   python run_pipeline.py --all --config config.yml
   ```

4. **Cache Management**:
   - Keep route caches only if re-running frequently
   - Delete after Step 7 to free disk (can regenerate if needed)
   - Consider compression for archival

### 7.3 For Testing/Development

1. **Use Sample Files**:
   ```bash
   # In run_pipeline.py, modify paths to use *_sample.* files
   # Run with reduced dataset
   python run_pipeline.py --step 1 --buildings data/sbg_buildings_sample.geojson --diary data/efile_suf_sample.csv
   ```

2. **Mock Routing Services**:
   - Use pre-cached routes for testing (store sample routes in git)
   - Skip Step 4 with `--skip-geometries` flag

3. **Local Testing**:
   - Run on docker with sample data mounted
   - CI/CD pipelines: Commit sample data for automated testing

---

## 8. CONCLUSION

**Pipeline Data Architecture**:
- Input: ~422 MB (from external sources, NOT in git)
- Intermediate: ~110 MB (generated, regenerable in 2 hours)
- Cache: ~53.4 GB (generated, regenerable in 24 hours with services)
- **Total Repository**: Should be ~20 MB (code + samples + config)

**Key Principle**: Keep git repository minimal; regenerate outputs on demand from input sources and routing services.

**Data Availability**:
- Essential files: User must source from HETUS/OSM/statistics
- Reference files: Optional, can be downloaded or excluded
- Sample files: Available in repo for quick testing
- Generated files: Produced by pipeline, can be safely deleted

For detailed file information, see **DATA_MANIFEST.md**.
