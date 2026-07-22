"""
Production-readiness stress test for YaqadhaDZ.

Run directly: python test_production_readiness.py

Validates:
  1. All 58 wilayas are loaded properly with valid, unique coordinates.
  2. A fire in a complex mountainous region (Tizi Ouzou / Jijel corridor)
     produces a hazard polygon whose accepted evacuation route successfully
     avoids it, routed to a genuinely safe hub.
  3. The pure vector-escape fallback engages cleanly — without raising —
     when the OSRM API is mocked as unreachable.

Deliberately dependency-light (plain asserts, no pytest) to match the
project's zero-cost-infrastructure philosophy. Tests 2 and 3 make real
network calls to the public OSRM server / a deliberately unreachable host.
"""
from __future__ import annotations

import asyncio
import sys

from shapely.geometry import LineString, Point

import config
import hazard_engine
import routing_engine


def _fail(message: str) -> None:
    raise AssertionError(message)


async def test_wilaya_registry() -> None:
    print("\n[1/3] Verifying full 58-wilaya registry...")
    points = config.SAFE_ASSEMBLY_POINTS

    if len(points) != 58:
        _fail(f"Expected 58 wilaya capitals, found {len(points)}")

    codes = sorted(p["code"] for p in points)
    if codes != list(range(1, 59)):
        _fail(f"Wilaya codes are not a clean 1..58 sequence: {codes}")

    required_southern = {
        "تيميمون", "برج باجي مختار", "أولاد جلال", "بني عباس", "عين صالح",
        "عين قزام", "تقرت", "جانت", "المغير", "المنيعة",
    }
    missing = required_southern - {p["name"] for p in points}
    if missing:
        _fail(f"Missing southern wilayas: {missing}")

    bbox = config.ALGERIA_BBOX
    out_of_bounds = [
        p for p in points
        if not (bbox["ymin"] <= p["lat"] <= bbox["ymax"] and bbox["xmin"] <= p["lon"] <= bbox["xmax"])
    ]
    if out_of_bounds:
        _fail(f"Wilaya capitals outside Algeria bbox: {[p['name'] for p in out_of_bounds]}")

    seen_coords: set[tuple[float, float]] = set()
    for p in points:
        key = (round(p["lat"], 3), round(p["lon"], 3))
        if key in seen_coords:
            _fail(f"Duplicate coordinates detected for {p['name']}")
        seen_coords.add(key)

    print("    OK — 58/58 wilayas loaded, codes 1-58 intact, all coordinates within Algeria's bbox and unique.")


async def test_mountainous_hazard_routing() -> None:
    print("\n[2/3] Simulating a fire in the Tizi Ouzou / Jijel mountain corridor...")
    # Kabylie forest belt, strong westerly wind driving smoke east toward Jijel.
    fire_lat, fire_lon = 36.62, 4.85
    wind_deg, wind_speed_kmh = 270.0, 45.0  # wind FROM the west -> smoke drifts east

    hazard = hazard_engine.build_hazard_zone(fire_lat, fire_lon, wind_deg, wind_speed_kmh)
    if not hazard.polygon.is_valid:
        _fail("Hazard polygon is not a valid geometry")

    # Citizen south of the fire core, off the direct east-drifting plume axis.
    user_lat, user_lon = 36.55, 4.80

    route = await routing_engine.get_safe_route(user_lat, user_lon, hazard)

    if route.is_fallback:
        _fail(
            "Expected a real OSRM route in the mountain-corridor scenario, got the vector "
            "fallback instead (public OSRM may be unreachable from this environment)"
        )

    route_line = LineString([(lon, lat) for lat, lon in route.coordinates])
    if route_line.intersects(hazard.polygon):
        _fail("Accepted route intersects the hazard polygon — hazard avoidance failed")

    dest = next(p for p in config.SAFE_ASSEMBLY_POINTS if p["name"] == route.destination_name)
    if hazard.polygon.contains(Point(dest["lon"], dest["lat"])):
        _fail(f"Selected destination hub {route.destination_name} is inside the hazard polygon")

    print(
        f"    OK — routed to {route.destination_name} ({route.distance_km:.1f} km, "
        f"{route.duration_min:.0f} min); route geometry does not cross the hazard polygon."
    )


async def test_osrm_fallback() -> None:
    print("\n[3/3] Forcing OSRM offline to verify the vector-escape fallback...")
    original_base_url = config.OSRM_BASE_URL
    original_retries = config.OSRM_MAX_RETRIES
    original_backoff = config.OSRM_BACKOFF_BASE_SECONDS
    try:
        # Unreachable local port + trimmed retry/backoff so the test stays fast
        # while still exercising the real retry code path.
        config.OSRM_BASE_URL = "http://127.0.0.1:1/route/v1/driving"
        config.OSRM_MAX_RETRIES = 2
        config.OSRM_BACKOFF_BASE_SECONDS = 0.1

        fire_lat, fire_lon = 36.72, 4.10
        hazard = hazard_engine.build_hazard_zone(fire_lat, fire_lon, wind_deg=0.0, wind_speed_kmh=40.0)
        user_lat, user_lon = 36.80, 4.05

        route = await routing_engine.get_safe_route(user_lat, user_lon, hazard)

        if not route.is_fallback:
            _fail("Expected the vector-escape fallback with OSRM unreachable, got a real route")
        if not route.escape_direction_text:
            _fail("Fallback route is missing a compass escape direction")
        if len(route.coordinates) != 2:
            _fail("Fallback route should be a simple two-point vector, got a different shape")

        print(
            f"    OK — fallback engaged cleanly (no unhandled exception): head "
            f"{route.escape_direction_text}, {route.distance_km:.0f} km."
        )
    finally:
        config.OSRM_BASE_URL = original_base_url
        config.OSRM_MAX_RETRIES = original_retries
        config.OSRM_BACKOFF_BASE_SECONDS = original_backoff


async def main() -> int:
    print("=" * 70)
    print("YaqadhaDZ - Production Readiness Stress Test")
    print("=" * 70)

    tests = [
        ("Full 58-wilaya registry", test_wilaya_registry),
        ("Mountainous hazard avoidance routing", test_mountainous_hazard_routing),
        ("OSRM outage -> vector fallback", test_osrm_fallback),
    ]

    failures: list[tuple[str, str]] = []
    for name, test_fn in tests:
        try:
            await test_fn()
        except AssertionError as exc:
            failures.append((name, str(exc)))
            print(f"    FAILED — {exc}")
        except Exception as exc:  # unexpected crash inside a test itself
            failures.append((name, f"unexpected error: {exc!r}"))
            print(f"    ERROR — {exc!r}")

    print("\n" + "=" * 70)
    if failures:
        print(f"RESULT: {len(failures)}/{len(tests)} test(s) FAILED")
        for name, reason in failures:
            print(f"  - {name}: {reason}")
        return 1

    print(f"RESULT: all {len(tests)} test(s) PASSED — system is production ready.")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
