# ABMobility

**Data Overview & Sample Package**

---

## Project Summary

This project implements an agent-based mobility simulation for the Salzburg region (Stadt Salzburg + Bezirk Salzburg-Umgebung) using a multi-stage data pipeline. A synthetic population of **304,856 agents** generates **~1.78 million trips** across four transport modes (car, public transport, bicycle, walking). The simulation is executed in the **GAMA platform** and produces temporal, modal, and spatial outputs that are validated against the 2022 Salzburg Mobilitätserhebung.

---

## Data Pipeline

```
┌─────────────────────┐     ┌───────────────────────┐     ┌──────────────────────┐
│  1. RAW INPUTS      │ ──► │  2. SYNTHETIC         │ ──► │  3. TRIPS & ROUTES   │
│                     │     │     POPULATION         │     │                      │
│ • Austrian Time Use │     │ • 185,596 households   │     │ • 2.15M trips        │
│   Survey (HETUS)    │     │ • 316,307 persons with │     │ • 2.15M route queries│
│ • Demographic data  │     │   attributes           │     │ • 6.29M cached routes│
│ • Building registry │     │ • 3.58M activity       │     │   (SQLite, 4 modes)  │
│ • Population grid   │     │   episodes             │     │                      │
└─────────────────────┘     │ • Workplace assignments│     └──────────┬───────────┘
                            └───────────────────────┘                │
                                                                     ▼
┌─────────────────────┐     ┌───────────────────────┐     ┌──────────────────────┐
│  6. FIGURES         │ ◄── │  5. SIMULATION        │ ◄── │  4. GAMA MODEL       │
│                     │     │     OUTPUTS            │     │     INPUTS           │
│ • Temporal profiles │     │ • Mode-activity time-  │     │ • 304,856 agents     │
│ • Modal split pie   │     │   series (5-min res.)  │     │ • 2.15M trips with   │
│ • Density maps with │     │ • Mode statistics      │     │   precomputed routes │
│   basemap           │     │   (corrected)          │     │ • 112,111 buildings  │
│ • Distance/duration │     │ • Hourly density grid  │     │   (id, lon, lat)     │
│   CDFs by mode      │     │ • Day/night difference │     │                      │
└─────────────────────┘     └───────────────────────┘     └──────────────────────┘
```

---

## Key Results

| Mode     | Trips     | Share  | Avg Distance (km) | Avg Duration (min) | Avg Speed (km/h) |
|----------|-----------|--------|--------------------|--------------------|-------------------|
| Car      | 747,784   | 41.9%  | 13.4               | 15.7               | 51.3              |
| PT       | 441,530   | 24.8%  | 1.8*               | 37.0               | 2.9*              |
| Bicycle  | 212,089   | 11.9%  | 8.7                | 34.8†              | 15.0†             |
| Walking  | 382,315   | 21.4%  | 11.9               | 43.8               | 16.3              |

*\* PT distance reflects access/egress legs only, not full in-vehicle travel.*
*† Bicycle values after post-hoc temporal compression (factor 0.275).*

---

## Folder Contents — `samples/`

### `1_raw_inputs/`  — Public demographic data
| File | Description | Full dataset |
|------|-------------|--------------|
| `sbg_age_gender_sample.csv` | Salzburg population by year, district, gender, age group | 1,560 records |
| `metadata.yml` | Column definitions, data types, and provenance | — |

> **Note:** The Austrian Time Use Survey (HETUS) microdata (individual records, activity
> episodes, diary days) is not included due to data protection requirements
> (Statistik Austria Scientific Use File license). These files serve as the
> basis for activity schedule generation but cannot be redistributed.

### `2_processed_population/`  — Synthetic population
| File | Description | Full dataset |
|------|-------------|--------------|
| `households_sample.csv` | Generated households with size, children, car ownership | 185,596 households |
| `people_with_attrs_sample.csv` | Persons with sociodemographic attributes, mobility assets | 316,307 persons |
| `persons_with_episodes_sample.csv` | Activity schedules merged onto synthetic persons | 3,582,094 episodes |
| `workplaces_assigned_sample.csv` | Workplace building assignments per worker | — |
| `metadata.yml` | Column definitions and value descriptions | — |

### `3_trips_and_routes/`  — Trip generation & multimodal routing
| File | Description | Full dataset |
|------|-------------|--------------|
| `trips_sample.csv` | Generated trips (origin, destination, departure time, person) | 2,149,983 trips |
| `route_queries_sample.csv` | Routing queries with coordinates & required modes | 2,149,668 queries |
| `routes_cache_sample.csv` | Route results from SQLite cache (mode, distance, duration, speed) | 6,289,109 entries |
| `routes_percentiles_by_mode.csv` | Percentile statistics from 1.57M route sample (complete) | 4 modes |
| `metadata.yml` | Column definitions, units, and cache key format | — |

### `4_gama_inputs/`  — Files loaded by the GAMA simulation
| File | Description | Full dataset |
|------|-------------|--------------|
| `agents_sample.csv` | Agent definitions (id, household, age, gender, assets, home location) | 304,856 agents |
| `trips_with_routes_sample.csv` | Trips with precomputed route durations & distances per mode | 2,149,983 trips |
| `buildings_sample.csv` | Building centroids (id, lon, lat) | 112,111 buildings |
| `metadata.yml` | Column definitions and coordinate reference system | — |

### `5_simulation_outputs/`  — GAMA model results
| File | Description | Notes |
|------|-------------|-------|
| `mode_statistics_corrected.csv` | Aggregate statistics per mode (complete) | Bicycle-corrected |
| `timeseries_sample.csv` | Concurrent travelers by mode at 5-min intervals | 311 timesteps total |
| `density_difference_sample.csv` | Day-minus-night agent density per grid cell | ~1 km grid |
| `metadata.yml` | Column definitions, grid specification, and correction notes | — |

### `6_figures/`  — Publication-ready plots
| File | Description |
|------|-------------|
| `timeseries_corrected.png` | Temporal distribution of concurrent travelers by mode |
| `timeseries_stacked_corrected.png` | Stacked area chart of mode shares over time |
| `modal_split_pie.png` | Modal split pie chart |
| `avg_distance_time_bar.png` | Average distance and duration by mode |
| `density_day_basemap.png` | Daytime (06–20h) agent density on basemap |
| `density_night_basemap.png` | Nighttime (00–04h) agent density on basemap |
| `density_diff_basemap.png` | Day-minus-night density difference map |
| `distance_cdf_by_mode_1p5m.png` | CDF of trip distances by mode (1.57M sample) |
| `duration_cdf_by_mode_1p5m.png` | CDF of trip durations by mode |
| `speed_cdf_by_mode_1p5m.png` | CDF of travel speeds by mode |
| `metadata.yml` | Figure descriptions, axis labels, and color schemes | — |

---

## Study Area

- **Region:** Stadt Salzburg (municipality 50101) + Bezirk Salzburg-Umgebung
- **Population (synthetic):** 304,856 agents in 185,596 households
- **Buildings:** 112,111 geocoded centroids
- **Simulation day:** Representative weekday (24 h, 5-min resolution)
- **Routing engines:** OSRM (car, bicycle, walking), MOTIS (public transport)
- **Simulation platform:** GAMA 1.9.x (agent-based modeling)

---

*Sample files contain 15–40 evenly-spaced rows from the full datasets. All coordinate data is in WGS 84 (EPSG:4326). Each subfolder contains a `metadata.yml` file with complete column definitions, data types, units, and value descriptions.*
