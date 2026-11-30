#!/usr/bin/env python3
"""
Pipeline Shared Utilities - ABMobility
======================================

Claude prompt: "Create reusable utilities for a spatial mobility pipeline including 
distance calculations, route filtering constants, and an efficient SQLite-backed 
caching system for route geometries."

Contains:
  - DiskCache: Thread-safe SQLite key-value store for route data
  - Spatial helpers: haversine distance calculations  
  - Route filtering constants: realistic max distances and durations by mode
  - Path conventions: standardized directory layout
"""

import json
import math
import os
import sqlite3
import threading
from typing import Any, Iterator, Optional, Tuple

# ═══════════════════════════════════════════════════════════════════════════════
# Path conventions
# ═══════════════════════════════════════════════════════════════════════════════

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
OUT_DIR = os.path.join(BASE_DIR, "out_precompute")
DATA_DIR = os.path.join(BASE_DIR, "data")
GAMA_INCLUDES_DIR = os.path.join(BASE_DIR, "master_thesis", "includes")
GAMA_RESULTS_DIR = os.path.join(BASE_DIR, "master_thesis", "results")
GAMA_FIGURES_DIR = os.path.join(GAMA_RESULTS_DIR, "figures")

# ═══════════════════════════════════════════════════════════════════════════════
# Geometry utilities
# ═══════════════════════════════════════════════════════════════════════════════

def decode_polyline(polyline_str: str, precision: int = 5) -> list:
    """Decode Google-encoded polyline. OSRM uses precision=5, MOTIS uses 6."""
    index, lat, lng = 0, 0, 0
    coordinates = []
    changes = {'latitude': 0, 'longitude': 0}
    factor = 10 ** precision

    while index < len(polyline_str):
        for unit in ['latitude', 'longitude']:
            shift, result = 0, 0
            while True:
                byte = ord(polyline_str[index]) - 63
                index += 1
                result |= (byte & 0x1f) << shift
                shift += 5
                if byte < 0x20:
                    break
            changes[unit] = ~(result >> 1) if (result & 1) else (result >> 1)
        lat += changes['latitude']
        lng += changes['longitude']
        coordinates.append((lng / factor, lat / factor))
    return coordinates

# ═══════════════════════════════════════════════════════════════════════════════
# Route constants - Based on empirical journey analysis
# ═══════════════════════════════════════════════════════════════════════════════

MAX_DISTANCES = {
    "foot": 20_000,       # 20 km
    "walk": 20_000,
    "bike": 50_000,       # 50 km
    "bicycle": 50_000,
    "car": 300_000,       # 300 km
    "driving": 300_000,
    "pt": 100_000,        # 100 km
    "transit": 100_000,
}

MAX_DURATIONS = {
    "foot": 4 * 3600,     # 4 hours
    "walk": 4 * 3600,
    "bike": 4 * 3600,
    "bicycle": 4 * 3600,
    "car": 5 * 3600,      # 5 hours
    "driving": 5 * 3600,
    "pt": 3 * 3600,       # 3 hours (public transport)
    "transit": 3 * 3600,
}

DEFAULT_SPEEDS = {
    "foot": 5.0,          # km/h
    "walk": 5.0,
    "bike": 15.0,
    "bicycle": 15.0,
    "car": 40.0,
    "driving": 40.0,
    "pt": 25.0,
    "transit": 25.0,
}

MODE_ALIASES = {
    "foot": "foot", "walk": "foot", "walking": "foot",
    "bike": "bike", "bicycle": "bike", "cycling": "bike",
    "car": "car", "driving": "car", "auto": "car",
    "pt": "pt", "transit": "pt", "public_transport": "pt",
}

# ═══════════════════════════════════════════════════════════════════════════════
# Spatial calculations
# ═══════════════════════════════════════════════════════════════════════════════

def haversine_km(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """
    Claude prompt: "Compute great-circle distance between WGS84 coordinates using 
    the haversine formula."
    
    Returns distance in kilometres.
    """
    R = 6371.0
    lat1, lon1, lat2, lon2 = map(math.radians, [lat1, lon1, lat2, lon2])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def haversine_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    """Great-circle distance between two WGS84 points in metres."""
    return haversine_km(lon1, lat1, lon2, lat2) * 1000.0

# ═══════════════════════════════════════════════════════════════════════════════
# DiskCache — High-performance SQLite key→JSON store
# ═══════════════════════════════════════════════════════════════════════════════

class DiskCache:
    """
    Claude prompt: "Build a thread-safe, SQLite-backed cache for storing millions 
    of route geometries with batched writes for performance, supporting both 
    read-only and read-write modes."
    
    Thread-safe, SQLite-backed key→JSON-value cache with batched writes.

    Usage:
        with DiskCache("routes.db") as cache:
            cache.set("key1", {"distance": 123})
            val = cache.get("key1")

        # Read-only access:
        with DiskCache("routes.db", read_only=True) as cache:
            for k, v in cache.items():
                ...
    """

    def __init__(self, path: str, read_only: bool = False, batch_size: int = 5000):
        self.path = path
        self.read_only = read_only
        self._batch_size = batch_size
        self._batch: list = []
        self._lock = threading.Lock()

        mode = "ro" if read_only else "rwc"
        uri = f"file:{path}?mode={mode}"
        self.conn = sqlite3.connect(uri, uri=True, check_same_thread=False, timeout=60)

        if read_only:
            self.conn.execute("PRAGMA cache_size=-100000")  # ~100 MB
            self.conn.execute("PRAGMA temp_store=MEMORY")
        else:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA cache_size=-100000")
            self.conn.execute("PRAGMA temp_store=MEMORY")
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS cache (k TEXT PRIMARY KEY, v TEXT)"
            )
            self.conn.commit()

    # ── context manager ───────────────────────────────────────────────────────

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ── single-key operations ─────────────────────────────────────────────────

    def get(self, key: str) -> Optional[Any]:
        with self._lock:
            row = self.conn.execute("SELECT v FROM cache WHERE k=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def set(self, key: str, value: Any) -> None:
        s = json.dumps(value, ensure_ascii=False)
        with self._lock:
            self._batch.append((key, s))
            if len(self._batch) >= self._batch_size:
                self._flush_locked()

    def exists(self, key: str) -> bool:
        with self._lock:
            row = self.conn.execute(
                "SELECT 1 FROM cache WHERE k=? LIMIT 1", (key,)
            ).fetchone()
        return row is not None

    def __contains__(self, key: str) -> bool:
        return self.exists(key)

    # ── bulk operations ───────────────────────────────────────────────────────

    def keys(self) -> list:
        with self._lock:
            return [r[0] for r in self.conn.execute("SELECT k FROM cache").fetchall()]

    def count(self) -> int:
        with self._lock:
            return self.conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0]

    def __len__(self) -> int:
        return self.count()

    def items(self) -> Iterator[Tuple[str, Any]]:
        """Stream all key-value pairs (opens a separate read connection)."""
        conn2 = sqlite3.connect(self.path, timeout=60)
        conn2.execute("PRAGMA cache_size=-50000")
        cur = conn2.cursor()
        cur.execute("SELECT k, v FROM cache")
        try:
            while True:
                row = cur.fetchone()
                if row is None:
                    break
                try:
                    yield row[0], json.loads(row[1])
                except json.JSONDecodeError:
                    continue
        finally:
            conn2.close()

    def delete(self, key: str) -> None:
        with self._lock:
            self.conn.execute("DELETE FROM cache WHERE k=?", (key,))
            self.conn.commit()

    # ── flush / close ─────────────────────────────────────────────────────────

    def flush(self) -> None:
        with self._lock:
            self._flush_locked()

    def _flush_locked(self) -> None:
        if not self._batch:
            return
        self.conn.executemany(
            "INSERT OR REPLACE INTO cache (k, v) VALUES (?, ?)", self._batch
        )
        self.conn.commit()
        self._batch.clear()

    def close(self) -> None:
        try:
            self.flush()
            self.conn.close()
        except Exception:
            pass

    def __repr__(self) -> str:
        try:
            n = self.count()
        except Exception:
            n = "?"
        return f"DiskCache({self.path!r}, entries={n})"
