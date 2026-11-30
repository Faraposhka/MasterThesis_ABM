# MasterThesis_ABM

Agent-based mobility simulation for Salzburg using HETUS data, OpenStreetMap, and routing services.

## Overview

This repository contains tools and documentation for a Master's Thesis project implementing an agent-based model (ABM) of mobility patterns in Salzburg, Austria. The pipeline processes time-use survey data, synthesizes household activities, generates trips, and simulates routing using OSRM and MOTIS services.

## Quick Start

1. **Clone the repository**
   ```bash
   git clone https://github.com/Faraposhka/MasterThesis_ABM.git
   cd MasterThesis_ABM
   ```

2. **Install dependencies** (see requirements.txt or setup section)

3. **Read the documentation**
   - Start with: `DATA_QUICK_REFERENCE.md` (2-minute overview)
   - Full guide: `DATA_MANIFEST.md` (file inventory and sources)
   - Technical: `DATA_ANALYSIS_REPORT.md` (detailed analysis)

4. **Prepare data**
   - Download required input files from sources listed in DATA_MANIFEST.md
   - Place files in the `data/` directory

5. **Configure services**
   - Edit `config.yml` with OSRM and MOTIS endpoints
   - See DATA_QUICK_REFERENCE.md for details

6. **Run the pipeline**
   ```bash
   python run_pipeline.py --all --config config.yml
   ```

## Repository Structure

```
├── run_pipeline.py              # Main orchestrator script
├── pipeline_utils.py            # Shared utilities
├── config.yml                   # Service configuration
│
├── Scripts (Steps 1-7):
│   ├── create_pops.py          # Step 1: Create population
│   ├── synt_hh.py              # Step 2: Synthesize households
│   ├── calculate_routes.py      # Step 3: Generate trips & cache routes
│   ├── generate_route_queries.py # Step 3q: Route query preparation
│   ├── fetch_osrm_routes.py    # Step 4a: Fetch car/bike/foot routes
│   ├── fetch_motis_routes.py   # Step 4b: Fetch transit routes
│   ├── simplify_geometries.py  # Step 5: Optimize geometries
│   ├── filter_unrealistic_routes.py # Step 6: Validate routes
│   └── prepare_gama_optimized.py # Step 7: Format for GAMA
│
├── Analysis Scripts (optional):
│   ├── analyze_gama_outputs.py
│   ├── analyze_routes.py
│   └── analyze_routes_quick.py
│
├── Documentation:
│   ├── DATA_README.md                    # Navigation guide
│   ├── DATA_QUICK_REFERENCE.md          # Quick start (2 min read)
│   ├── DATA_MANIFEST.md                 # File inventory
│   ├── DATA_ANALYSIS_REPORT.md          # Technical analysis
│   ├── DATA_PROJECT_COMPLETION.md       # Project summary
│   ├── DATA_ANALYSIS_SUMMARY.txt        # Detailed breakdown
│   ├── PIPELINE_VERIFICATION.md         # Verification report
│   └── REFACTORING_SUMMARY.md           # Code history
│
├── data/                        # Input data directory
│   ├── efile_suf_sample.csv    # Sample diary data (10K records)
│   ├── points_*_sample.geojson # Sample POI data
│   └── buildings_*_sample.geojson # Sample building footprints
│
├── out_precompute/             # Pipeline output directory
├── one_pager/                  # Demonstration data
├── gtfs_motis/                 # Transit schedules
├── stat_hh/                    # Household distributions
└── master_thesis/              # GAMA simulation outputs
```

## Pipeline Overview

The pipeline consists of 7 sequential steps plus an orchestrator:

1. **create_pops.py** - Create population objects from buildings and demographics
2. **synt_hh.py** - Synthesize households with activity chains
3. **calculate_routes.py** - Match HETUS activities to trips and cache routes
4. **fetch_osrm_routes.py & fetch_motis_routes.py** - Fetch actual route geometries
5. **simplify_geometries.py** - Optimize geometry complexity
6. **filter_unrealistic_routes.py** - Validate route feasibility
7. **prepare_gama_optimized.py** - Format for GAMA simulation

**Execution time:**
- Steps 1-3: ~2 hours
- Steps 4-5: ~24 hours (depends on service availability)
- Steps 6-7: <1 hour

## Data Requirements

The pipeline requires:

**Essential Input (193 MB):**
- HETUS diary data (efile_suf.csv)
- Building footprints (OpenStreetMap)
- POI data (OpenStreetMap)
- Household distributions (StatAustria)

**Optional Reference (229 MB):**
- Surrounding area buildings
- Alternative POI sources

**Generated Outputs (54.6 GB):**
- Population files (CSV)
- Route caches (SQLite databases)
- Geometries (GeoJSON)
- GAMA simulation inputs

See DATA_MANIFEST.md for complete inventory, sources, and acquisition instructions.

## Configuration

Edit `config.yml` to set:
- OSRM service endpoints (car, bike, foot routing)
- MOTIS service endpoint (public transit routing)
- Database paths
- Output directories

Example:
```yaml
osrm:
  car: "http://localhost:5000"
  bike: "http://localhost:5001"
  foot: "http://localhost:5002"

motis:
  url: "http://localhost:9000"

database:
  path: "out_precompute/routes.db"
```

## Documentation Files

| File | Purpose | Read Time |
|------|---------|-----------|
| DATA_QUICK_REFERENCE.md | Quick start guide | 2 min |
| DATA_MANIFEST.md | Complete file inventory | 10 min |
| DATA_ANALYSIS_REPORT.md | Technical analysis | 15 min |
| DATA_README.md | Navigation guide | 5 min |
| DATA_PROJECT_COMPLETION.md | Project summary | 10 min |
| PIPELINE_VERIFICATION.md | Code verification | 5 min |
| REFACTORING_SUMMARY.md | Code history | 10 min |

## Testing

To test with sample data (15 minutes):

```bash
python run_pipeline.py --step 1 --buildings data/buildings_umbgebung_sample.geojson
```

This processes sample data only, allowing rapid validation without full data.

## Code Quality

- All 14 Python scripts have been syntax-validated
- Code follows consistent formatting and style
- Error handling implemented throughout
- Utility functions shared in pipeline_utils.py

## Dependencies

Python 3.7+

Required packages (see requirements if present):
- geopandas
- pandas
- shapely
- requests
- sqlalchemy
- pyyaml

## Troubleshooting

**Large files excluded from repository:**
- sbg_buildings_sample.geojson (101 MB)
- gtfs_motis/oebb.zip (165 MB)

Download these separately if needed. See DATA_MANIFEST.md for sources.

**Routing services down:**
- Steps 4a-4b will fail if OSRM/MOTIS unavailable
- Configure alternative endpoints in config.yml
- Route caches are persistent; rerun step 4 to retry

**Out of disk space:**
- Route cache (out_precompute/*.db) can safely be deleted
- Pipeline can regenerate if needed
- Reclaims 53+ GB

## Support

For detailed information, see:
- DATA_MANIFEST.md - What data is needed
- DATA_ANALYSIS_REPORT.md - How the pipeline works
- DATA_QUICK_REFERENCE.md - Common tasks and commands

## Repository Status

- Code: Verified and tested
- Documentation: Comprehensive
- Sample data: Ready for testing
- Pipeline: Ready to run

## Notes

This repository is code-focused (compact footprint). Users must:
1. Source external data (HETUS, OpenStreetMap, etc.)
2. Configure routing services (OSRM, MOTIS)
3. Run pipeline to generate outputs

See documentation for step-by-step instructions.
