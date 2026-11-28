from sqlalchemy import Column, DateTime, Integer, String, Text
from sqlalchemy.sql import func

from apps.database import Base


class RouteViaAdjustment(Base):
    """Per-leg road adjustment when an admin drags a stop-to-stop line to another road.

    Stop pins never move: each entry specifies one via point on a specific leg
    (0 = Depot -> Stop 1, 1 = Stop 1 -> Stop 2, 2 = Stop 2 -> Stop 3, ...),
    shifting only that segment onto the chosen road. ``stops_signature`` records
    the stop list it was drawn for, so editing stops discards stale adjustments.
    """

    __tablename__ = "route_via_adjustments"

    id = Column(Integer, primary_key=True, index=True)
    schedule_id = Column(Integer, nullable=False, unique=True, index=True)
    stops_signature = Column(Text, nullable=False)
    via_points = Column(Text, nullable=False)  # JSON [{"leg", "lat", "lng"}]
    updated_by = Column(Integer, nullable=True)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class ApprovedStopLocation(Base):
    """A stop location an admin reviewed and approved despite a boundary flag."""

    __tablename__ = "approved_stop_locations"

    id = Column(Integer, primary_key=True, index=True)
    location_key = Column(String(255), nullable=False, unique=True, index=True)
    barangay = Column(String(120), nullable=False)
    street = Column(String(255), nullable=False, default="")
    approved_by = Column(Integer, nullable=True)
    approved_by_name = Column(String(150), nullable=True)
    approved_at = Column(DateTime, server_default=func.now())
