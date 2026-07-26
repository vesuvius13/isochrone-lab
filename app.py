"""
Isochrone Lab — a small FastAPI backend that:
  1. Calls Google's new Isochrones API and TomTom's Reachable Range API,
     normalizing both to GeoJSON so they can be compared apples-to-apples.
  2. Scores any reachable-area polygon as a "15-minute city" using free
     OpenStreetMap (Overpass) amenity data.
  3. Quantifies how much the two providers agree (area + intersection-over-union).

Keys stay server-side (never shipped to the browser). Run with:
    uvicorn app:app --reload --port 8000
"""
from __future__ import annotations

import asyncio
import os
from typing import Any, Literal
from urllib.parse import quote

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from pyproj import Geod
from shapely.geometry import Point, mapping, shape
from shapely.ops import unary_union

load_dotenv()

GOOGLE_KEY = os.getenv("GOOGLE_MAPS_API_KEY", "")
TOMTOM_KEY = os.getenv("TOMTOM_API_KEY", "")

GOOGLE_URL = "https://isochrones.googleapis.com/v1/isochrones:generate"
TOMTOM_URL = "https://api.tomtom.com/routing/1/calculateReachableRange/{lat},{lng}/json"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
# Overpass rejects requests without a User-Agent (returns 406).
OVERPASS_HEADERS = {"User-Agent": "isochrone-lab/1.0 (local demo)"}

GEOD = Geod(ellps="WGS84")  # geodesic area/length on the real ellipsoid

app = FastAPI(title="Isochrone Lab")

# --- travel-mode vocabulary differs between providers ------------------------
GOOGLE_MODE = {"drive": "DRIVE", "bike": "BICYCLE", "walk": "WALK"}
TOMTOM_MODE = {"drive": "car", "bike": "bicycle", "walk": "pedestrian"}

# --- what makes a "15-minute city": OSM tags grouped into human categories ---
# Nodes only: covers the vast majority of POIs and keeps the Overpass query fast
# enough to stay under the public server's timeout (ways/polygons are far heavier).
AMENITY_QUERY = {
    "groceries": 'node["shop"~"supermarket|convenience|greengrocer"]{area}',
    "schools": 'node["amenity"~"school|kindergarten|college|university"]{area}',
    "healthcare": 'node["amenity"~"hospital|clinic|doctors|pharmacy"]{area}',
    "transit": 'node["public_transport"="station"]{area}',
    "dining": 'node["amenity"~"restaurant|cafe|fast_food"]{area}',
    "parks": 'node["leisure"~"park|garden"]{area}',
}
# Same categories, mapped to Google Places (new API) place types.
GOOGLE_PLACES_TYPES = {
    "groceries": ["supermarket", "grocery_store", "convenience_store"],
    "schools": ["school", "primary_school", "secondary_school", "university"],
    "healthcare": ["hospital", "pharmacy", "doctor"],
    "transit": ["bus_station", "train_station", "subway_station", "light_rail_station"],
    "dining": ["restaurant", "cafe", "meal_takeaway"],
    "parks": ["park"],
}
# A category is "well served" once it hits this count; contributes proportionally
# to a 0-100 walkability-style score. Deliberately transparent, not a black box.
CATEGORY_TARGET = {
    "groceries": 3, "schools": 2, "healthcare": 3,
    "transit": 2, "dining": 8, "parks": 3,
}


class IsochroneRequest(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)
    minutes: int = Field(..., ge=1, le=120)
    mode: Literal["drive", "bike", "walk"] = "walk"
    provider: Literal["google", "tomtom"] = "google"
    traffic_aware: bool = False
    # Optional per-request keys entered in the UI; fall back to .env if blank.
    google_key: str | None = None
    tomtom_key: str | None = None


class ScoreRequest(BaseModel):
    geojson: dict[str, Any]
    google_key: str | None = None
    source: Literal["auto", "google", "osm"] = "auto"


# ---------------------------------------------------------------------------
# Provider calls, each normalized to a GeoJSON geometry dict
# ---------------------------------------------------------------------------
async def google_isochrone(req: IsochroneRequest, client: httpx.AsyncClient) -> dict:
    key = (req.google_key or GOOGLE_KEY).strip()
    if not key:
        raise HTTPException(400, "No Google key — paste one in the UI or set GOOGLE_MAPS_API_KEY in .env")
    if req.mode == "drive" and req.minutes > 60:
        raise HTTPException(400, "Google caps DRIVE isochrones at 60 minutes")
    body = {
        "location": {"latitude": req.lat, "longitude": req.lng},
        "travelMode": GOOGLE_MODE[req.mode],
        "travelDirection": "FROM",
        "travelDuration": f"{req.minutes * 60}s",
        "routingPreference": "TRAFFIC_AWARE" if (req.traffic_aware and req.mode == "drive") else "TRAFFIC_UNAWARE",
        "enableSmoothing": True,
        "polygonFidelity": "HIGH",
    }
    r = await client.post(
        GOOGLE_URL,
        json=body,
        headers={"X-Goog-Api-Key": key, "Content-Type": "application/json"},
    )
    if r.status_code != 200:
        raise HTTPException(r.status_code, f"Google error: {r.text[:300]}")
    geo = r.json().get("isochrone", {}).get("geoJson")
    if not geo:
        raise HTTPException(502, "Google returned no geometry")
    return geo


async def tomtom_isochrone(req: IsochroneRequest, client: httpx.AsyncClient) -> dict:
    if req.mode != "drive":
        raise HTTPException(
            400,
            "TomTom's Reachable Range API supports motorized travel only — no walk or bike. "
            "Use Drive to compare, or switch to Google for walk/bike (Google does all three).",
        )
    key = (req.tomtom_key or TOMTOM_KEY).strip()
    if not key:
        raise HTTPException(400, "No TomTom key — paste one in the UI or set TOMTOM_API_KEY in .env")
    params = {
        "key": key,
        "timeBudgetInSec": req.minutes * 60,
        "travelMode": TOMTOM_MODE[req.mode],
    }
    if req.traffic_aware and req.mode == "drive":
        params["traffic"] = "true"
    r = await client.get(TOMTOM_URL.format(lat=req.lat, lng=req.lng), params=params)
    if r.status_code != 200:
        raise HTTPException(r.status_code, f"TomTom error: {r.text[:300]}")
    boundary = r.json().get("reachableRange", {}).get("boundary", [])
    if len(boundary) < 3:
        raise HTTPException(502, "TomTom returned too few boundary points")
    # boundary is a list of {latitude, longitude}; build a closed GeoJSON ring
    ring = [[p["longitude"], p["latitude"]] for p in boundary]
    ring.append(ring[0])  # close the polygon
    return {"type": "Polygon", "coordinates": [ring]}


async def fetch_isochrone(req: IsochroneRequest, client: httpx.AsyncClient) -> dict:
    if req.provider == "google":
        return await google_isochrone(req, client)
    return await tomtom_isochrone(req, client)


# ---------------------------------------------------------------------------
# Geometry helpers
# ---------------------------------------------------------------------------
def area_km2(geom_dict: dict) -> float:
    geom = shape(geom_dict)
    area_m2, _ = GEOD.geometry_area_perimeter(geom)
    return abs(area_m2) / 1_000_000


def poly_string(geom_dict: dict) -> str:
    """Overpass `poly:` filter wants 'lat lon lat lon ...' from the outer ring."""
    geom = shape(geom_dict)
    poly = max(geom.geoms, key=lambda g: g.area) if geom.geom_type == "MultiPolygon" else geom
    coords = list(poly.exterior.coords)
    # Overpass has a practical limit on polygon vertices; downsample big rings.
    if len(coords) > 200:
        step = len(coords) // 200 + 1
        coords = coords[::step]
    return " ".join(f"{lat} {lng}" for lng, lat in coords)


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------
class PlacesUnavailable(Exception):
    """Google Places couldn't be used (key missing, API not enabled, etc.)."""


def _biggest_polygon(geom_dict: dict):
    geom = shape(geom_dict)
    return max(geom.geoms, key=lambda g: g.area) if geom.geom_type == "MultiPolygon" else geom


async def google_places_counts(geom_dict: dict, gkey: str, client: httpx.AsyncClient) -> dict:
    """Count amenities per category via Google Places (new API), then keep only
    those inside the isochrone polygon. Places searches a circle, so we search
    around the centre and filter the results to the true reachable shape."""
    poly = _biggest_polygon(geom_dict)
    c = poly.representative_point()            # a point guaranteed inside the shape
    cx, cy = c.x, c.y                          # lng, lat
    radius = 50.0                              # circle must cover the whole polygon
    for lng, lat in poly.exterior.coords:
        radius = max(radius, GEOD.inv(cx, cy, lng, lat)[2])
    radius = min(radius, 50000.0)              # Places hard cap

    async def one(types: list[str]) -> int:
        body = {
            "includedTypes": types,
            "maxResultCount": 20,              # Places caps a single search at 20
            "locationRestriction": {"circle": {
                "center": {"latitude": cy, "longitude": cx}, "radius": radius}},
        }
        r = await client.post(
            "https://places.googleapis.com/v1/places:searchNearby",
            json=body,
            headers={"X-Goog-Api-Key": gkey,
                     "X-Goog-FieldMask": "places.location",
                     "Content-Type": "application/json"},
        )
        if r.status_code in (401, 403):
            raise PlacesUnavailable("enable the Places API (New) in your Cloud project")
        if r.status_code != 200:
            raise PlacesUnavailable(f"Places returned {r.status_code}: {r.text[:120]}")
        inside = 0
        for p in r.json().get("places", []):
            loc = p.get("location", {})
            if "latitude" in loc and poly.contains(Point(loc["longitude"], loc["latitude"])):
                inside += 1
        return inside

    results = await asyncio.gather(*(one(GOOGLE_PLACES_TYPES[n]) for n in GOOGLE_PLACES_TYPES))
    return dict(zip(GOOGLE_PLACES_TYPES, results))


async def overpass_counts(geom_dict: dict, client: httpx.AsyncClient) -> dict:
    poly = poly_string(geom_dict)
    area_filter = '(poly:"' + poly + '")'
    names = list(AMENITY_QUERY)

    # One combined query: assign each category to a set, then emit a count per
    # set. Single HTTP request instead of six — far gentler on Overpass limits.
    stmts, outs = [], []
    for i, name in enumerate(names):
        stmts.append(AMENITY_QUERY[name].replace("{area}", area_filter) + f"->.s{i};")
        outs.append(f".s{i} out count;")
    body = "[out:json][timeout:60];" + "".join(stmts) + "".join(outs)

    data = None
    for attempt in range(3):  # retry on transient rate-limit / server-busy codes
        r = await client.post(OVERPASS_URL, data={"data": body}, headers=OVERPASS_HEADERS)
        if r.status_code == 200:
            data = r.json()
            break
        if r.status_code in (429, 502, 503, 504) and attempt < 2:
            await asyncio.sleep(3)
            continue
        raise HTTPException(502, f"OpenStreetMap (Overpass) returned {r.status_code} — it's busy/rate-limiting; wait a few seconds and retry.")

    # count elements come back in the same order as the `out count` statements
    totals = [int(e["tags"]["total"]) for e in data.get("elements", []) if e.get("type") == "count"]
    return {name: (totals[i] if i < len(totals) else 0) for i, name in enumerate(names)}


async def score_area(geom_dict: dict, client: httpx.AsyncClient, gkey: str = "",
                     prefer: str = "auto") -> dict:
    """prefer='google' forces Places, 'osm' forces OpenStreetMap, 'auto' uses
    Places when a key is available. Google always falls back to OSM if it fails."""
    want_google = prefer == "google" or (prefer == "auto" and gkey)
    if want_google and not gkey:
        counts = await overpass_counts(geom_dict, client)
        source = "OpenStreetMap (no Google key — add one for Places)"
    elif want_google:
        try:
            counts = await google_places_counts(geom_dict, gkey, client)
            source = "Google Places"
        except PlacesUnavailable as e:
            counts = await overpass_counts(geom_dict, client)
            source = f"OpenStreetMap (Google Places unavailable — {e})"
    else:
        counts = await overpass_counts(geom_dict, client)
        source = "OpenStreetMap"

    # transparent 0-100 score: each category contributes equally, capped at target
    per_cat = {
        name: min(counts.get(name, 0) / CATEGORY_TARGET[name], 1.0)
        for name in CATEGORY_TARGET
    }
    score = round(100 * sum(per_cat.values()) / len(per_cat))
    return {
        "score": score,
        "counts": counts,
        "area_km2": round(area_km2(geom_dict), 2),
        "source": source,
    }


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------
@app.post("/api/isochrone")
async def api_isochrone(req: IsochroneRequest):
    async with httpx.AsyncClient(timeout=60) as client:
        geo = await fetch_isochrone(req, client)
        return {"provider": req.provider, "geojson": geo, "area_km2": round(area_km2(geo), 2)}


class GeocodeRequest(BaseModel):
    q: str
    tomtom_key: str | None = None
    google_key: str | None = None


@app.post("/api/geocode")
async def api_geocode(req: GeocodeRequest):
    """Address search. Tries Google Geocoding first, then TomTom, then Nominatim."""
    reason = None  # remember why a provider failed, to surface if all fail
    async with httpx.AsyncClient(timeout=15) as client:
        # 1) Google Geocoding (separate API from Isochrones — must be enabled)
        gkey = (req.google_key or GOOGLE_KEY).strip()
        if gkey:
            r = await client.get(
                "https://maps.googleapis.com/maps/api/geocode/json",
                params={"address": req.q, "key": gkey},
            )
            data = r.json() if r.status_code == 200 else {}
            if data.get("status") == "OK" and data.get("results"):
                top = data["results"][0]
                loc = top["geometry"]["location"]
                return {"lat": loc["lat"], "lng": loc["lng"],
                        "name": top.get("formatted_address", req.q)}
            if data.get("status") not in (None, "ZERO_RESULTS"):
                reason = (f"Google: {data.get('status')} — "
                          f"{data.get('error_message', 'enable the Geocoding API in your Cloud project')}")

        # 2) TomTom Search
        tkey = (req.tomtom_key or TOMTOM_KEY).strip()
        if tkey:
            r = await client.get(
                f"https://api.tomtom.com/search/2/geocode/{quote(req.q)}.json",
                params={"key": tkey, "limit": 1},
            )
            if r.status_code == 200 and r.json().get("results"):
                top = r.json()["results"][0]
                pos = top["position"]
                return {"lat": pos["lat"], "lng": pos["lon"],
                        "name": top.get("address", {}).get("freeformAddress", req.q)}

        # 3) Nominatim (best-effort; often 403s server-side)
        r = await client.get(
            "https://nominatim.openstreetmap.org/search",
            params={"format": "json", "limit": 1, "q": req.q},
            headers={"User-Agent": "isochrone-lab/1.0 (local demo)"},
        )
        if r.status_code == 200 and r.json():
            top = r.json()[0]
            return {"lat": float(top["lat"]), "lng": float(top["lon"]),
                    "name": top.get("display_name", req.q)}

    raise HTTPException(404, reason or f"No match for “{req.q}”. Try a fuller address.")


@app.post("/api/score")
async def api_score(req: ScoreRequest):
    gkey = (req.google_key or GOOGLE_KEY).strip()
    async with httpx.AsyncClient(timeout=60) as client:
        return await score_area(req.geojson, client, gkey, req.source)


@app.post("/api/compare")
async def api_compare(req: IsochroneRequest):
    """Fetch both providers for the same query and quantify their agreement."""
    async with httpx.AsyncClient(timeout=60) as client:
        g = await google_isochrone(req.model_copy(update={"provider": "google"}), client)
        # TomTom is drive-only; for walk/bike return Google alone with a note.
        if req.mode != "drive":
            return {
                "google": {"geojson": g, "area_km2": round(area_km2(g), 2)},
                "tomtom": None,
                "note": "TomTom's Reachable Range API has no walk/bike mode, so there's "
                        "nothing to compare here — showing Google only. (A real capability "
                        "gap: Google Isochrones does walk, bike and drive.)",
            }
        t = await tomtom_isochrone(req.model_copy(update={"provider": "tomtom"}), client)

    gs, ts = shape(g), shape(t)
    inter = gs.intersection(ts)
    union = unary_union([gs, ts])
    a_i = abs(GEOD.geometry_area_perimeter(inter)[0]) if not inter.is_empty else 0.0
    a_u = abs(GEOD.geometry_area_perimeter(union)[0]) or 1.0
    return {
        "google": {"geojson": g, "area_km2": round(area_km2(g), 2)},
        "tomtom": {"geojson": t, "area_km2": round(area_km2(t), 2)},
        "agreement": {
            "iou_pct": round(100 * a_i / a_u, 1),          # intersection over union
            "intersection_km2": round(a_i / 1_000_000, 2),
            "google_extra_pct": round(100 * (1 - a_i / (abs(GEOD.geometry_area_perimeter(gs)[0]) or 1)), 1),
        },
        "geojson_shapes": {
            "intersection": mapping(inter) if not inter.is_empty else None,
        },
    }


app.mount("/static", StaticFiles(directory="static"), name="static")


@app.get("/")
async def index():
    return FileResponse("static/index.html")
