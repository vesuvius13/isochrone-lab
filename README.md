# Isochrone Lab 🗺️

An interactive tool that answers two questions on one map:

1. **Is this spot a "15-minute city"?** — drop a pin, pick walk/bike/drive + a time budget, and get a true travel-time reachability polygon plus a transparent 0–100 amenity score (groceries, schools, healthcare, transit, dining, parks) from live OpenStreetMap data.
2. **Google vs TomTom** — run the *same* query against Google's new **Isochrones API** and TomTom's **Reachable Range API**, overlay both, and see how much they actually agree (area + intersection-over-union).

Two providers, two very different geometry philosophies, one honest comparison.

![screenshot placeholder — drop your own PNG/GIF here for the LinkedIn post]

---

## Why it's interesting (the engineering story)

| | Google Isochrones API | TomTom Reachable Range API |
|---|---|---|
| Endpoint | `POST isochrones.googleapis.com/v1/isochrones:generate` | `GET api.tomtom.com/routing/1/calculateReachableRange/…` |
| Geometry | GeoJSON **MultiPolygon** (models bridges, holes, disconnected pockets) | Single boundary, **≤50 vertices** (smoothed) |
| Traffic | `TRAFFIC_AWARE` (drive) uses live/predictive traffic | `traffic=true` (drive) |
| Limits | Drive ≤60 min · walk/bike ≤120 min | time or energy budget |

The backend **normalizes both to GeoJSON**, computes geodesic area on the WGS84 ellipsoid (`pyproj.Geod`, not flat-earth math), and reports how much the two providers overlap — the kind of head-to-head a mapping engineer can defend in a review.

## Architecture

```
browser (Leaflet)  ──►  FastAPI backend  ──►  Google Isochrones API
                                          ├─►  TomTom Reachable Range API
                                          └─►  Overpass (OpenStreetMap amenities)
```

Keys live server-side in `.env` and are **never shipped to the browser** — the frontend only ever talks to your own backend.

## Run it

```bash
cd isochrone-lab
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # then paste your two API keys
uvicorn app:app --reload --port 8000
```

Open http://localhost:8000 — search an address or click the map, choose a provider, hit **Generate**.

### Getting keys
- **Google** — in a Google Cloud project with billing, enable the **Isochrones API** (currently Preview). Uses the `X-Goog-Api-Key` header.
- **TomTom** — create a key at [developer.tomtom.com](https://developer.tomtom.com) with the **Routing API** enabled.

## API

| Route | Body | Returns |
|---|---|---|
| `POST /api/isochrone` | `{lat,lng,minutes,mode,provider,traffic_aware}` | normalized GeoJSON + area |
| `POST /api/score` | `{geojson}` | 15-min-city score + per-category counts |
| `POST /api/compare` | `{lat,lng,minutes,mode}` | both providers + IoU agreement |

`mode ∈ {walk, bike, drive}` · `provider ∈ {google, tomtom}`

## Notes
- Google Isochrones API is in Preview and may change.
- Overpass is a free shared service — be gentle; large drive isochrones can be slow.
- Amenity scoring depends on OSM completeness, which varies by region.
