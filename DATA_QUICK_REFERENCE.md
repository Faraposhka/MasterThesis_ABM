# Data Files - Quick Reference
**Last Updated**: 2026-11-29

## 📊 Data Size Summary
- **Input Data** (`data/`): 421.61 MB
  - Essential: 192.59 MB (must source externally)
  - Reference: 229 MB (optional enhancements)
- **Generated Output** (`out_precompute/`): 54.6 GB (regenerable)
  - Core pipeline outputs (Step 1-3): 110 MB (regenerate in 2 hours)
  - Route caches (Step 4-5): 53.4 GB (regenerate in 24 hours with services)
- **Repository Size**: ~20 MB (code + samples + config)

---

## 🎯 For Quick Start (Testing with Samples)

| Step | Input | Sample Available | Size | Action |
|------|-------|-------------------|------|--------|
| 1 | `sbg_buildings.geojson` | — | 42 MB | Download full |
| 1 | `sbg_pop_density.tif` | ✓ | 1.6 MB | Use full |
| 1 | `sbg_age_gender.csv` | ✓ | 0.05 MB | Use full |
| 2 | `stat_hh/*` | ✓ | — | In repo |
| 3 | `indfile_suf.csv` | ✓ | 3.9 MB | Use full |
| 3 | `efile_suf.csv` | ✓ **sample** | **0.74 MB** | Use efile_suf_sample.csv |
| 3 | `ddfile_suf.csv` | ✓ | 1.5 MB | Use full |

---

## 🔧 Essential Files for Pipeline

### MUST HAVE (Pipeline Won't Run Without These)
```
data/
├── sbg_buildings.geojson          (42 MB) - Building footprints
├── sbg_pop_density.tif            (1.6 MB) - Density raster
├── sbg_age_gender.csv             (0.05 MB) - Demographics
├── indfile_suf.csv                (3.9 MB) - HETUS people
├── efile_suf.csv                  (139 MB) - HETUS diaries
└── ddfile_suf.csv                 (1.5 MB) - Diary metadata
```
**Total**: 192.6 MB | **Source**: External (HETUS, OSM, census)

### OPTIONAL (Enhance Results But Pipeline Works Without)
```
data/
├── points_at.geojson              (126 MB) - Austria POIs
├── points_sbg.geojson             (43 MB) - Salzburg POIs
├── buildings_stadt.geojson        (11 MB) - City center
├── buildings_umbgebung.geojson    (30 MB) - Surroundings
└── pop_density.tif                (24 MB) - Austria raster
```
**Total**: 229 MB | **Use**: Optional enhancements to workplace assignment

---

## 📁 Sample Files Available (In Repository)

| Original | Sample | Reduction | Use For |
|----------|--------|-----------|---------|
| `efile_suf.csv` (139 MB) | `efile_suf_sample.csv` (0.74 MB) | 10K rows | Pipeline testing |
| `points_at.geojson` (126 MB) | `points_at_sample.geojson` (12 MB) | 5% features | POI reference testing |
| `points_sbg.geojson` (43 MB) | `points_sbg_sample.geojson` (13 MB) | 10% features | Local POI testing |
| `buildings_umbgebung.geojson` (30 MB) | `buildings_umbgebung_sample.geojson` (49 MB)* | 20% features | Surrounding area testing |

**Note**: * GeoJSON sample inflated due to JSON serialization

---

## 🔄 Pipeline Outputs (Auto-Generated, Don't Commit)

### Core Outputs (Regenerate in ~2 hours)
```
out_precompute/
├── people.csv                              (12 MB) - Step 1
├── buildings_assigned.geojson              (45 MB) - Step 1
├── households.csv                          (6 MB) - Step 2
├── people_with_household_and_attrs.csv     (44 MB) - Step 2
├── workplaces_assigned.csv                 (6 MB) - Step 2
├── persons_with_episodes.csv               (416 MB) - Step 3
├── trips.csv                               (201 MB) - Step 3
└── route_queries.csv                       (201 MB) - Step 3
```

### Route Caches (Regenerate in ~24 hours, needs services)
```
out_precompute/
├── motis_routes.db                         (18.5 GB) - PT routes
├── routes_geometry.db                      (18 GB) - OSRM routes
├── routes_simplified.db                    (10 GB) - Simplified
└── routes_filtered.db                      (7 GB) - Filtered
```

**Rule**: Delete all `out_precompute/` files and regenerate via pipeline when needed

---

## 🚀 Quick Commands

### Setup (First Time)
```bash
# 1. Clone repo
git clone <repo>
cd Masterarbeit

# 2. Source external data (obtain from HETUS/OSM)
# Place in data/ folder:
# - efile_suf.csv (139 MB)
# - indfile_suf.csv (3.9 MB)
# - ddfile_suf.csv (1.5 MB)
# - sbg_buildings.geojson (42 MB)
# - sbg_pop_density.tif (1.6 MB)
# - sbg_age_gender.csv (0.05 MB)

# 3. Configure routing services in config.yml
# - OSRM endpoint (car/bike/foot)
# - MOTIS endpoint (public transit)
```

### Test with Samples
```bash
# Edit run_pipeline.py to use *_sample.* files
# Then run:
python run_pipeline.py --step 1 --dry-run
```

### Full Production Run
```bash
python run_pipeline.py --all --config config.yml
# Outputs in out_precompute/
# GAMA inputs in master_thesis/includes/
```

### Cleanup Large Caches
```bash
# After GAMA export, safe to delete:
rm out_precompute/motis_routes.db
rm out_precompute/routes_geometry.db
rm out_precompute/routes_simplified.db
# Keep routes_filtered.db for GAMA simulation
```

---

## 📋 File Purpose Reference

| File | Used By | Why | Size |
|------|---------|-----|------|
| `efile_suf.csv` | Step 3 | Diary time-use data | 139 MB |
| `sbg_buildings.geojson` | Step 1, 2 | Home/work locations | 42 MB |
| `indfile_suf.csv` | Step 3 | Diary person metadata | 3.9 MB |
| `sbg_pop_density.tif` | Step 1 | Population weighting | 1.6 MB |
| `ddfile_suf.csv` | Step 3 | Activity decoding | 1.5 MB |
| `sbg_age_gender.csv` | Step 1 | Population synthesis | 0.05 MB |
| `points_*.geojson` | Optional Step 2 | Workplace enrichment | 169 MB |
| `buildings_*.geojson` | Optional | Reference/analysis | 41 MB |
| `pop_density.tif` | Optional | Reference | 24 MB |

---

## ⚠️ Common Issues

**Q: "File not found" error**  
A: Download required input files from HETUS/OSM and place in `data/` folder

**Q: Disk space error (50+ GB)**  
A: Route caches are regenerable. Delete and re-run:
```bash
rm out_precompute/*.db
rm out_precompute/*.db-shm out_precompute/*.db-wal
```

**Q: Routing service error (Step 4)**  
A: Ensure OSRM and MOTIS are running, verify URLs in config.yml

**Q: "Database locked" error**  
A: Don't run Step 4a and 4b simultaneously; run sequentially

**Q: Want smaller test dataset**  
A: Use `*_sample.csv` / `*_sample.geojson` files and modify run_pipeline.py paths

---

## 🔗 Related Documentation

- **Full Details**: `DATA_MANIFEST.md` (file descriptions, sources)
- **Analysis Report**: `DATA_ANALYSIS_REPORT.md` (detailed breakdown)
- **Pipeline Info**: `PIPELINE_VERIFICATION.md` (script status)
- **Config**: `config.yml` (service URLs, thresholds)

---

**Repository Strategy**: Minimal git repo (~20 MB) + external data sources + regenerable outputs = clean, maintainable project structure.
