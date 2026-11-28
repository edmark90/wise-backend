"""Admin route adjustments: per-leg road rerouting and boundary stop approvals.

Each dragged stop-to-stop leg stores one road via point (moving that leg cleanly
onto the chosen road while keeping all stop pins and other legs unchanged).
Approvals clear boundary review flags for verified stops. Both tables auto-create
on first use so no manual migration is required.
"""

import json
import threading
from typing import Dict, Iterable, List, Optional

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from apps.database import Base, engine
from apps.models.route_adjustment import ApprovedStopLocation, RouteViaAdjustment

MAX_VIA_POINTS = 25

# Generous bounding box around Muntinlupa City to reject invalid coordinates.
_LAT_RANGE = (14.25, 14.60)
_LNG_RANGE = (120.90, 121.25)

_tables_ready = False
_tables_lock = threading.Lock()


class InvalidViaPoints(ValueError):
    """Raised when submitted via points fail validation."""


def ensure_adjustment_tables() -> None:
    global _tables_ready
    if _tables_ready:
        return
    with _tables_lock:
        if _tables_ready:
            return
        Base.metadata.create_all(
            bind=engine,
            tables=[RouteViaAdjustment.__table__, ApprovedStopLocation.__table__],
            checkfirst=True,
        )
        _tables_ready = True


def _norm(value) -> str:
    return " ".join(str(value or "").split()).lower()


def location_key(barangay, street) -> str:
    """Canonical 'barangay|street' key matching the website's stopLocationKey."""
    return (_norm(barangay) + "|" + _norm(street))[:255]


def stops_signature(stops: Iterable[dict]) -> str:
    return ";".join(location_key(s.get("barangay"), s.get("street")) for s in stops)


def sanitize_via_points(raw) -> List[dict]:
    """Validate via points and keep at most one clean road point per leg."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise InvalidViaPoints("via_points must be a list.")
    if len(raw) > MAX_VIA_POINTS:
        raise InvalidViaPoints(f"A route can have at most {MAX_VIA_POINTS} adjusted segments.")

    by_leg: Dict[int, dict] = {}
    for item in raw:
        if not isinstance(item, dict):
            raise InvalidViaPoints("Each via point must be an object.")
        try:
            leg = int(item.get("leg"))
            lat = float(item.get("lat"))
            lng = float(item.get("lng"))
        except (TypeError, ValueError):
            raise InvalidViaPoints("Each via point needs numeric leg, lat and lng.")
        if leg < 0:
            raise InvalidViaPoints("Via point leg cannot be negative.")
        if not (_LAT_RANGE[0] <= lat <= _LAT_RANGE[1] and _LNG_RANGE[0] <= lng <= _LNG_RANGE[1]):
            raise InvalidViaPoints("Dragged road point is too far from Muntinlupa City.")
        # One road point per leg so re-dragging a leg moves it cleanly onto the new road.
        by_leg[leg] = {"leg": leg, "lat": round(lat, 6), "lng": round(lng, 6)}

    return [by_leg[leg] for leg in sorted(by_leg)]


def _load_row(db: Session, schedule_id: int) -> Optional[RouteViaAdjustment]:
    ensure_adjustment_tables()
    return (
        db.query(RouteViaAdjustment)
        .filter(RouteViaAdjustment.schedule_id == schedule_id)
        .first()
    )


def _row_points(row: Optional[RouteViaAdjustment], signature: str) -> List[dict]:
    if row is None or row.stops_signature != signature:
        return []
    try:
        return sanitize_via_points(json.loads(row.via_points or "[]"))
    except (TypeError, ValueError):
        return []


def get_via_points(db: Optional[Session], schedule_id: int, stops: List[dict]) -> List[dict]:
    """Return saved per-leg road via points, or [] if none exist or stops changed."""
    if db is None:
        return []
    try:
        return _row_points(_load_row(db, schedule_id), stops_signature(stops))
    except SQLAlchemyError as exc:
        db.rollback()
        print(f"[route-adjustments] read skipped: {exc}")
        return []


def get_via_points_map(db: Session, schedules) -> Dict[int, List[dict]]:
    from apps.services.route_geometry import _schedule_stops

    ensure_adjustment_tables()
    ids = [s.id for s in schedules]
    if not ids:
        return {}
    rows = (
        db.query(RouteViaAdjustment)
        .filter(RouteViaAdjustment.schedule_id.in_(ids))
        .all()
    )
    by_id = {r.schedule_id: r for r in rows}
    result: Dict[int, List[dict]] = {}
    for schedule in schedules:
        points = _row_points(by_id.get(schedule.id), stops_signature(_schedule_stops(schedule)))
        if points:
            result[schedule.id] = points
    return result


def save_via_points(
    db: Session, schedule_id: int, stops: List[dict], raw_points, user_id: Optional[int]
) -> List[dict]:
    points = sanitize_via_points(raw_points)
    row = _load_row(db, schedule_id)
    if not points:
        if row is not None:
            db.delete(row)
            db.commit()
        return []

    if row is None:
        row = RouteViaAdjustment(
            schedule_id=schedule_id,
            stops_signature=stops_signature(stops),
            via_points=json.dumps(points),
            updated_by=user_id,
        )
        db.add(row)
        try:
            db.commit()
            return points
        except IntegrityError:
            db.rollback()
            row = _load_row(db, schedule_id)
            if row is None:
                raise
    row.stops_signature = stops_signature(stops)
    row.via_points = json.dumps(points)
    row.updated_by = user_id
    db.commit()
    return points


def _approval_dict(row: ApprovedStopLocation) -> dict:
    return {
        "location_key": row.location_key,
        "barangay": row.barangay,
        "street": row.street or "",
        "approved_by_name": row.approved_by_name or "",
        "approved_at": row.approved_at.isoformat() if row.approved_at else None,
    }


def list_approved_locations(db: Session) -> List[dict]:
    ensure_adjustment_tables()
    return [_approval_dict(r) for r in db.query(ApprovedStopLocation).all()]


def approve_location(db: Session, barangay: str, street: str, user) -> dict:
    ensure_adjustment_tables()
    key = location_key(barangay, street)
    row = (
        db.query(ApprovedStopLocation)
        .filter(ApprovedStopLocation.location_key == key)
        .first()
    )
    if row is None:
        row = ApprovedStopLocation(
            location_key=key,
            barangay=(barangay or "").strip()[:120],
            street=(street or "").strip()[:255],
            approved_by=getattr(user, "id", None),
            approved_by_name=(getattr(user, "fullname", None) or "")[:150],
        )
        db.add(row)
        try:
            db.commit()
            db.refresh(row)
        except IntegrityError:
            db.rollback()
            row = (
                db.query(ApprovedStopLocation)
                .filter(ApprovedStopLocation.location_key == key)
                .first()
            )
    return _approval_dict(row)


def revoke_location(db: Session, barangay: str, street: str) -> bool:
    ensure_adjustment_tables()
    row = (
        db.query(ApprovedStopLocation)
        .filter(ApprovedStopLocation.location_key == location_key(barangay, street))
        .first()
    )
    if row is None:
        return False
    db.delete(row)
    db.commit()
    return True
