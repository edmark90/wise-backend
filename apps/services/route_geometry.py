"""Shared road-route geometry for the website preview and the citizen app.

One OSRM result is saved per exact ordered coordinate chain and is
reused by every later viewer. A chain only changes when an admin edits a route
or moves a stop, so citizens opening schedules never spend routing quota.

All geometry stays on the backend; no routing API key is exposed to either
client.
"""

import json
import os
import threading
import time as _time
import urllib.error
import urllib.request
from datetime import date, datetime, time
from hashlib import sha256
from typing import List, Optional, Sequence, Tuple

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from apps.database import Base, engine
from apps.models.route_geometry import RouteGeometry

# OSRM routing engine (self-hosted, no API key, no quotas).
OSRM_BASE_URL = os.getenv("OSRM_BASE_URL", "http://localhost:5000")
OSRM_FALLBACK_URL = os.getenv("OSRM_FALLBACK_URL", "https://router.project-osrm.org")
OSRM_PROFILE = "driving"
OSRM_TIMEOUT_SECONDS = 15

# Dispatch depot: Arandia Street, Barangay Tunasan, Muntinlupa City.
# Leaflet-style [latitude, longitude]; routing coordinates are [lng, lat].
DEPOT = {
    "name": "Tunasan Dispatch Depot",
    "address": "Arandia Street, Barangay Tunasan, Muntinlupa City",
    "coord": (14.384538, 121.051391),
}

LatLng = Tuple[float, float]

_table_ready = False
_table_lock = threading.Lock()


class RoutingUnavailable(Exception):
    """Raised when live road geometry cannot be calculated right now."""


# ---------------------------------------------------------------------------
# Persistence
# ---------------------------------------------------------------------------

def ensure_geometry_table() -> None:
    """Create the cache table on first use (idempotent, no startup migration)."""
    global _table_ready
    if _table_ready:
        return
    with _table_lock:
        if _table_ready:
            return
        Base.metadata.create_all(
            bind=engine, tables=[RouteGeometry.__table__], checkfirst=True
        )
        _table_ready = True


def chain_hash(coordinates: Sequence[Sequence[float]]) -> str:
    """Stable hash of an ordered [longitude, latitude] chain for the driving profile."""
    canonical = [
        [round(float(c[0]), 6), round(float(c[1]), 6)] for c in coordinates
    ]
    raw = json.dumps(canonical, separators=(",", ":")) + "|" + OSRM_PROFILE
    return sha256(raw.encode("utf-8")).hexdigest()


def get_cached_geometry(db: Optional[Session], key: str) -> Optional[RouteGeometry]:
    if db is None:
        return None
    try:
        ensure_geometry_table()
        return (
            db.query(RouteGeometry)
            .filter(RouteGeometry.chain_hash == key)
            .first()
        )
    except SQLAlchemyError as exc:  # cache must never break the preview
        db.rollback()
        print(f"[route-geometry] cache read skipped: {exc}")
        return None


def _extract_osrm_legs(route: dict) -> List[List[List[float]]]:
    """Extract ordered [[lng, lat], ...] road points for each leg from OSRM steps."""
    legs = []
    for leg in route.get("legs", []):
        pts = []
        for step in leg.get("steps", []):
            coords = (step.get("geometry") or {}).get("coordinates") or []
            for c in coords:
                if not pts or pts[-1] != c:
                    pts.append(c)
        if len(pts) >= 2:
            legs.append(pts)
    return legs


def _extract_osrm_leg_roads(route: dict) -> List[List[str]]:
    """Extract ordered, deduplicated road/street names per leg from OSRM steps."""
    leg_roads: List[List[str]] = []
    for leg in route.get("legs", []):
        roads: List[str] = []
        for step in leg.get("steps", []):
            raw_name = (step.get("name") or "").strip()
            raw_ref = (step.get("ref") or "").strip()
            label = (
                raw_name
                if raw_name and raw_name.lower() not in ("unnamed", "unnamed road")
                else raw_ref
            )
            if not label or label.lower() in ("unnamed", "unnamed road"):
                continue
            if not roads or roads[-1].lower() != label.lower():
                roads.append(label)
        leg_roads.append(roads)
    return leg_roads


def save_geometry(
    db: Optional[Session],
    key: str,
    ors_geojson: dict,
    waypoints: Sequence[Sequence[float]],
    schedule_id: Optional[int] = None,
    legs_override: Optional[List[List[LatLng]]] = None,
) -> Optional[RouteGeometry]:
    """Persist a successful ORS result, reusing the row if another request won the race."""
    if db is None:
        return None
    try:
        ensure_geometry_table()
        existing = (
            db.query(RouteGeometry)
            .filter(RouteGeometry.chain_hash == key)
            .first()
        )
        if existing:
            return existing

        feature = _feature_from_geojson(ors_geojson) or {}
        props = feature.get("properties") or {}
        legs_from_props = props.get("legs")

        latlngs = _latlngs_from_geojson(ors_geojson)
        if legs_override:
            legs = legs_override
        elif legs_from_props:
            legs = [[(float(pt[1]), float(pt[0])) for pt in leg] for leg in legs_from_props]
        else:
            legs = split_route_into_legs(latlngs, waypoints) if latlngs else None

        summary = props.get("summary") or {}

        row = RouteGeometry(
            chain_hash=key,
            schedule_id=schedule_id,
            ors_response=json.dumps(ors_geojson),
            legs=json.dumps(_legs_to_geojson(legs)) if legs else None,
            distance_meters=_int_or_none(summary.get("distance")),
            duration_seconds=_int_or_none(summary.get("duration")),
            provider="osrm",
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row
    except IntegrityError:
        # Another concurrent request inserted the same chain_hash first; reuse it cleanly.
        db.rollback()
        try:
            return (
                db.query(RouteGeometry)
                .filter(RouteGeometry.chain_hash == key)
                .first()
            )
        except SQLAlchemyError:
            db.rollback()
            return None
    except SQLAlchemyError as exc:  # losing the cache is fine; the response is not
        db.rollback()
        print(f"[route-geometry] cache write skipped: {exc}")
        return None


# ---------------------------------------------------------------------------
# OpenRouteService / OSRM Proxy
# ---------------------------------------------------------------------------

def fetch_osrm_geojson(
    coordinates: Sequence[Sequence[float]],
    timeout: int = OSRM_TIMEOUT_SECONDS,
) -> dict:
    """Call OSRM with retry and fallback, returning ORS-compatible GeoJSON FeatureCollection."""
    coord_str = ";".join(f"{c[0]},{c[1]}" for c in coordinates)

    urls_to_try = [OSRM_BASE_URL]
    if OSRM_FALLBACK_URL and OSRM_FALLBACK_URL != OSRM_BASE_URL:
        urls_to_try.append(OSRM_FALLBACK_URL)

    last_error = None
    data = None

    for base_url in urls_to_try:
        for attempt in range(1, 3):
            url = (
                f"{base_url}/route/v1/{OSRM_PROFILE}/{coord_str}"
                f"?geometries=geojson&overview=full&steps=true"
            )
            req = urllib.request.Request(url, method="GET")
            req.add_header("Accept", "application/json")
            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    data = json.loads(resp.read())
                if data and data.get("code") == "Ok" and data.get("routes"):
                    break
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")
                last_error = f"OSRM error ({exc.code}): {detail[:300]}"
            except urllib.error.URLError as exc:
                last_error = f"Could not reach OSRM ({base_url}): {exc.reason}"
            except Exception as exc:
                last_error = f"OSRM request error: {exc}"

            if attempt < 2:
                _time.sleep(0.4)

        if data and data.get("code") == "Ok" and data.get("routes"):
            break

    if not data or data.get("code") != "Ok" or not data.get("routes"):
        raise RoutingUnavailable(last_error or "OSRM returned no route")

    route = data["routes"][0]
    geom = route.get("geometry", {})
    coords = geom.get("coordinates", [])  # OSRM: [lng, lat]
    legs_coords = _extract_osrm_legs(route)
    leg_roads = _extract_osrm_leg_roads(route)

    # Convert to ORS-compatible GeoJSON FeatureCollection so clients need no change.
    geojson = {
        "type": "FeatureCollection",
        "features": [{
            "type": "Feature",
            "geometry": {
                "type": "LineString",
                "coordinates": coords,
            },
            "properties": {
                "summary": {
                    "distance": route.get("distance"),
                    "duration": route.get("duration"),
                },
                "legs": legs_coords if legs_coords else None,
                "leg_roads": leg_roads,
            }
        }]
    }
    return geojson


def get_or_create_geometry(
    db: Optional[Session],
    coordinates: Sequence[Sequence[float]],
    schedule_id: Optional[int] = None,
) -> dict:
    """Return saved ORS GeoJSON for this chain, calculating it only on a miss."""
    key = chain_hash(coordinates)
    cached = get_cached_geometry(db, key)
    if cached is not None:
        try:
            return json.loads(cached.ors_response)
        except (TypeError, ValueError):
            # Drop a corrupt row so the fresh result can replace it.
            try:
                db.delete(cached)
                db.commit()
            except SQLAlchemyError:
                db.rollback()

    ors_geojson = fetch_osrm_geojson(coordinates)
    # Waypoints for leg splitting are internally [lat, lng], like the geometry.
    latlng_waypoints = [(float(c[1]), float(c[0])) for c in coordinates]
    save_geometry(db, key, ors_geojson, latlng_waypoints, schedule_id=schedule_id)
    return ors_geojson


# ---------------------------------------------------------------------------
# GeoJSON helpers
# ---------------------------------------------------------------------------

def _feature_from_geojson(payload: dict) -> Optional[dict]:
    if not isinstance(payload, dict):
        return None
    features = payload.get("features")
    if isinstance(features, list) and features:
        return features[0]
    if payload.get("geometry"):
        return payload
    return None


def _latlngs_from_geojson(payload: dict) -> List[LatLng]:
    feature = _feature_from_geojson(payload) or {}
    geometry = feature.get("geometry") or {}
    coords = geometry.get("coordinates") or []
    if geometry.get("type") != "LineString":
        return []
    try:
        return [(float(c[1]), float(c[0])) for c in coords if len(c) >= 2]
    except (TypeError, ValueError, IndexError):
        return []


def _legs_to_geojson(legs: Optional[List[List[LatLng]]]) -> List[List[List[float]]]:
    """Convert [lat, lng] legs to GeoJSON [lng, lat] rings for the mobile client."""
    if not legs:
        return []
    return [[[lng, lat] for (lat, lng) in leg] for leg in legs]


def _int_or_none(value) -> Optional[int]:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _find_nearest_vertex_index(
    latlngs: Sequence[LatLng], target: LatLng, from_index: int
) -> int:
    best_idx = max(0, from_index)
    best_dist = float("inf")
    start_search = max(0, from_index - 3)
    for i in range(start_search, len(latlngs)):
        d_lat = latlngs[i][0] - target[0]
        d_lng = latlngs[i][1] - target[1]
        dist = d_lat * d_lat + d_lng * d_lng
        if dist < best_dist:
            best_dist = dist
            best_idx = i
    return max(from_index, best_idx)


def split_route_into_legs(
    latlngs: Sequence[LatLng], waypoints: Sequence[LatLng]
) -> List[List[LatLng]]:
    """Cut one road polyline into stop-to-stop legs at the scheduled waypoints."""
    if not latlngs or len(latlngs) < 2:
        return []
    if not waypoints or len(waypoints) < 2:
        return [list(latlngs)]

    cuts = [0]
    cursor = 0
    total_waypoints = len(waypoints)
    for w in range(1, total_waypoints - 1):
        idx = _find_nearest_vertex_index(latlngs, waypoints[w], cursor)
        cut_point = max(cursor, min(idx, len(latlngs) - 1))
        cuts.append(cut_point)
        cursor = cut_point
    cuts.append(len(latlngs) - 1)

    legs = []
    for i in range(len(cuts) - 1):
        start, end = cuts[i], cuts[i + 1]
        if start == end:
            legs.append([latlngs[start], latlngs[start]])
        else:
            legs.append(list(latlngs[start:end + 1]))
    return legs


# ---------------------------------------------------------------------------
# Per-leg road rerouting helpers (stop pins never move)
# ---------------------------------------------------------------------------

def build_routing_chain(
    waypoints: Sequence[LatLng], via_points: Optional[Sequence[dict]]
) -> Tuple[List[LatLng], List[int]]:
    """Insert per-leg via points between consecutive stop waypoints.

    Returns the full routing chain and, for each stop-to-stop leg, how many
    router hops it spans (1 if default, 2 if dragged onto another road).
    """
    by_leg = {}
    for v in via_points or []:
        by_leg.setdefault(int(v["leg"]), []).append((float(v["lat"]), float(v["lng"])))

    chain: List[LatLng] = [tuple(waypoints[0])] if waypoints else []
    groups: List[int] = []
    for k in range(len(waypoints) - 1):
        vias = by_leg.get(k, [])
        chain.extend(vias)
        chain.append(tuple(waypoints[k + 1]))
        groups.append(len(vias) + 1)
    return chain, groups


def merge_chain_legs(legs, group_sizes: Sequence[int]):
    """Merge router hops back into 1:1 stop-to-stop legs."""
    if not legs or not group_sizes:
        return legs
    if len(legs) == len(group_sizes):
        return legs
    if len(legs) != sum(group_sizes):
        return None
    merged = []
    i = 0
    for size in group_sizes:
        combined = []
        for leg in legs[i:i + size]:
            for pt in leg:
                if not combined or list(combined[-1]) != list(pt):
                    combined.append(pt)
        merged.append(combined)
        i += size
    return merged


def merge_chain_leg_roads(leg_roads, group_sizes: Sequence[int]) -> List[List[str]]:
    if not isinstance(leg_roads, list):
        return []
    cleaned = [
        [str(r) for r in leg if isinstance(r, str) and r.strip()]
        if isinstance(leg, list)
        else []
        for leg in leg_roads
    ]
    if not group_sizes or len(cleaned) == len(group_sizes):
        return cleaned
    if len(cleaned) != sum(group_sizes):
        return []
    merged: List[List[str]] = []
    i = 0
    for size in group_sizes:
        roads: List[str] = []
        for leg in cleaned[i:i + size]:
            for name in leg:
                if not roads or roads[-1].lower() != name.lower():
                    roads.append(name)
        merged.append(roads)
        i += size
    return merged


# ---------------------------------------------------------------------------
# Schedule payload (shared read model for mobile)
# ---------------------------------------------------------------------------

def _schedule_stops(schedule) -> List[dict]:
    stops = sorted(
        getattr(schedule, "stops", None) or [], key=lambda s: s.sequence or 0
    )
    if stops:
        result = []
        for st in stops:
            when = st.collection_time or schedule.collection_time
            result.append(
                {
                    "id": st.id,
                    "barangay": st.barangay,
                    "street": st.street or "",
                    "sequence": st.sequence or 1,
                    "collection_time": _time_text(when),
                    "status": st.status or schedule.status or "Upcoming",
                }
            )
        return result

    # Legacy assignment without child stops.
    return [
        {
            "id": schedule.id,
            "barangay": schedule.barangay or "",
            "street": schedule.zone or "",
            "sequence": 1,
            "collection_time": _time_text(schedule.collection_time),
            "status": schedule.status or "Upcoming",
        }
    ]


def _time_text(value) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, time):
        return value.strftime("%H:%M:%S")
    return str(value)


def _date_text(value) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, (date, datetime)):
        return value.strftime("%Y-%m-%d")
    return str(value)


def build_schedule_route(db: Session, schedule, apply_statuses=None) -> dict:
    """Build the geometry read model for one schedule assignment.

    Never raises for a missing route: an assignment with no resolvable stops or
    a temporarily unavailable routing service still returns its stop list, so
    the app can explain the situation instead of showing a blank map.
    """
    from apps.services.map_coordinates import resolve_stop_coords

    if apply_statuses is not None:
        apply_statuses([schedule])

    warnings: List[str] = []
    stops = _schedule_stops(schedule)

    valid_coords: List[LatLng] = []
    for idx, stop in enumerate(stops):
        resolved = resolve_stop_coords(stop["barangay"], stop["street"])
        coord = resolved["coord"]
        if coord is None:
            stop["latitude"] = None
            stop["longitude"] = None
            stop["is_exact"] = False
            stop["waypoint_index"] = None
            warnings.append(
                f"Stop {idx + 1} ({stop['barangay']}): "
                + (resolved.get("reason") or "Missing coordinates.")
            )
            continue

        stop["latitude"] = coord[0]
        stop["longitude"] = coord[1]
        stop["is_exact"] = bool(resolved["is_exact"])
        valid_coords.append(coord)
        stop["waypoint_index"] = len(valid_coords)  # depot is waypoint 0
        if resolved.get("is_approximate") and resolved.get("reason"):
            warnings.append(f"Stop {idx + 1}: {resolved['reason']}")

    waypoints: List[LatLng] = [DEPOT["coord"]] + valid_coords
    payload = {
        "schedule_id": schedule.id,
        "truck_number": schedule.truck_number or "",
        "route_name": schedule.route_name or f"{schedule.barangay} Route",
        "starting_point": schedule.starting_point or schedule.zone or "",
        "collection_date": _date_text(schedule.collection_date),
        "collection_time": _time_text(schedule.collection_time),
        "status": schedule.status or "Upcoming",
        "depot": {
            "name": DEPOT["name"],
            "address": DEPOT["address"],
            "latitude": DEPOT["coord"][0],
            "longitude": DEPOT["coord"][1],
        },
        "stops": stops,
        "geometry": None,
        "legs": None,
        "leg_roads": [],
        "is_segmented": False,
        "distance_meters": None,
        "duration_seconds": None,
        "message": None,
        "warnings": warnings,
    }

    if len(waypoints) < 2:
        payload["message"] = (
            "No collection stop has usable coordinates, so a road route cannot be drawn."
        )
        return payload

    # Apply per-leg road via points if the admin dragged a stop-to-stop segment.
    from apps.services.route_adjustments import get_via_points

    via_points = get_via_points(db, schedule.id, _schedule_stops(schedule))
    chain, groups = build_routing_chain(waypoints, via_points)

    coordinates = [[lng, lat] for (lat, lng) in chain]
    key = chain_hash(coordinates)
    cached = get_cached_geometry(db, key)

    ors_geojson = None
    if cached is not None:
        try:
            ors_geojson = json.loads(cached.ors_response)
        except (TypeError, ValueError):
            try:
                db.delete(cached)
                db.commit()
            except SQLAlchemyError:
                db.rollback()
            cached = None
            ors_geojson = None

    is_fresh = False
    if ors_geojson is None:
        try:
            ors_geojson = fetch_osrm_geojson(coordinates)
        except RoutingUnavailable as exc:
            payload["message"] = (
                "Saved road route is not available and the routing service "
                f"could not be reached ({exc}). Stops are still shown."
            )
            return payload
        is_fresh = True

    feature = _feature_from_geojson(ors_geojson) or {}
    props = feature.get("properties") or {}
    payload["geometry"] = feature.get("geometry")
    expected_legs = len(waypoints) - 1

    if cached is not None and cached.legs:
        try:
            row_legs = json.loads(cached.legs)
        except (TypeError, ValueError):
            row_legs = None
        if isinstance(row_legs, list) and len(row_legs) == expected_legs:
            payload["legs"] = row_legs

    stop_legs = None
    if not payload.get("legs"):
        raw_legs = props.get("legs")
        if raw_legs:
            try:
                latlng_legs = [[(float(pt[1]), float(pt[0])) for pt in leg] for leg in raw_legs]
            except (TypeError, ValueError, IndexError):
                latlng_legs = None
            stop_legs = merge_chain_legs(latlng_legs, groups) if latlng_legs else None
        if not stop_legs or len(stop_legs) != expected_legs:
            latlngs = _latlngs_from_geojson(ors_geojson)
            stop_legs = split_route_into_legs(latlngs, waypoints) if latlngs else None
        if stop_legs:
            payload["legs"] = _legs_to_geojson(stop_legs)
            if cached is not None:
                try:
                    cached.legs = json.dumps(payload["legs"])
                    db.commit()
                except SQLAlchemyError:
                    db.rollback()

    payload["leg_roads"] = merge_chain_leg_roads(props.get("leg_roads"), groups)

    summary = props.get("summary") or {}
    payload["distance_meters"] = (
        cached.distance_meters if cached is not None and cached.distance_meters is not None
        else _int_or_none(summary.get("distance"))
    )
    payload["duration_seconds"] = (
        cached.duration_seconds if cached is not None and cached.duration_seconds is not None
        else _int_or_none(summary.get("duration"))
    )

    if is_fresh:
        save_geometry(
            db, key, ors_geojson, chain, schedule_id=schedule.id, legs_override=stop_legs
        )

    payload["is_segmented"] = bool(payload.get("legs") or payload.get("geometry"))
    if not payload["is_segmented"] and len(waypoints) >= 2:
        warnings.append(
            "Road geometry could not be matched to the scheduled stops; "
            "the app will draw direct stop-to-stop lines."
        )
    return payload
