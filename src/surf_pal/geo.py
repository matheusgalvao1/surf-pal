"""Geo helpers: distance and bounding boxes for station searches."""

from __future__ import annotations

import math

EARTH_RADIUS_KM = 6371.0088


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """Great-circle distance in kilometres."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = phi2 - phi1
    d_lambda = math.radians(lng2 - lng1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def bounding_box(lat: float, lng: float, radius_km: float) -> str:
    """Stormglass ``box`` parameter: ``lat1,lng1:lat2,lng2`` (NE corner : SW corner)."""
    radius_km = max(1.0, radius_km)
    d_lat = radius_km / 111.32
    # Avoid dividing by ~0 near the poles.
    cos_lat = max(math.cos(math.radians(lat)), 0.01)
    d_lng = radius_km / (111.32 * cos_lat)

    north = min(90.0, lat + d_lat)
    south = max(-90.0, lat - d_lat)
    east = lng + d_lng
    west = lng - d_lng
    # Keep the box valid for stormglass by clipping to the coordinate range.
    east = min(180.0, east)
    west = max(-180.0, west)
    return f"{north:.4f},{east:.4f}:{south:.4f},{west:.4f}"
