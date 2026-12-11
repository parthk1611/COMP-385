"""Project research outlook responses into the simpler viewer contract."""

from datetime import date
from functools import lru_cache
import re

from shapely import box, coverage_union_all
from shapely.geometry import mapping


_CELL_SIZE = 10_000
_GRID_ID = re.compile(r"ofr10km_(-?[0-9]{1,8})_(-?[0-9]{1,8})")
_REGIONS = ("Northwest", "Northeast", "South (below 46 N)")
# The six-hour outlook simulator returns arrival times on this 90 m window.
_SPREAD_HOURS = 6
_SPREAD_PIXEL = 90
_SPREAD_SIDE = 451
_MOISTURE_SOURCES = ("CWFIS", "GWIS / ECMWF")


def _records(upstream, key, maximum):
    items = upstream.get(key) if isinstance(upstream, dict) else None
    if not isinstance(items, list) or not 1 <= len(items) <= maximum:
        raise ValueError(f"Outlook {key} are unavailable.")
    if not all(isinstance(row, dict) for row in items):
        raise ValueError(f"Outlook {key} have an invalid format.")
    return items


def validate_viewer_date(value):
    """Return a canonical calendar date for an outlook request."""
    try:
        if isinstance(value, str) and len(value) == 10 and date.fromisoformat(value).isoformat() == value:
            return value
    except ValueError:
        pass
    raise ValueError("Choose a valid outlook date (YYYY-MM-DD).")


def _grid_corner(value):
    match = _GRID_ID.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError("Choose a valid outlook grid cell.")
    x, y = map(int, match.groups())
    if value != f"ofr10km_{x}_{y}" or x % _CELL_SIZE or y % _CELL_SIZE:
        raise ValueError("Choose a valid outlook grid cell.")
    return x, y


def validate_viewer_grid_id(value):
    """Return a canonical, 10 km-aligned outlook cell ID."""
    _grid_corner(value)
    return value


def _source(weather, total):
    if weather == 0:
        return "history"
    return "weather" if weather == total else "mixed"


def viewer_dates(upstream):
    """Summarize coverage for each available date."""
    days = {}
    for row in _records(upstream, "rows", 7):
        day = validate_viewer_date(row.get("date"))
        total = row.get("cells")
        weather = row.get("weather_cells_used")
        outside_season = row.get("outside_evaluated_season")
        if (
            day in days
            or type(total) is not int
            or type(weather) is not int
            or not 0 <= weather <= total
            or total == 0
            or not isinstance(outside_season, bool)
        ):
            raise ValueError("Outlook coverage is incomplete.")
        days[day] = {"date": day, "source": _source(weather, total), "outsideSeason": outside_season}
    return {"rows": [days[day] for day in sorted(days)]}


@lru_cache(maxsize=2)
def _footprint(corners):
    boundary = coverage_union_all(
        [box(x, y, x + _CELL_SIZE, y + _CELL_SIZE) for x, y in corners]
    )
    if boundary.is_empty or boundary.geom_type not in ("Polygon", "MultiPolygon") or not boundary.is_valid:
        raise ValueError("Outlook grid boundary is unavailable.")
    return mapping(boundary)


def _number_between(value, lower, upper):
    return type(value) in (int, float) and lower <= value <= upper


def viewer_day(upstream, day):
    """Return the projected study footprint and ranked priority cells."""
    day = validate_viewer_date(day)
    corners = set()
    priority_cells = []
    weather_cells = 0
    half_cell = _CELL_SIZE // 2
    for row in _records(upstream, "cells", 20_000):
        grid_id = row.get("grid_id")
        x, y = _grid_corner(grid_id)
        region = row.get("region")
        priority = row.get("priority")
        used_weather = row.get("weather_days_used")
        probability = row.get("probability")
        if (
            row.get("date") != day
            or region not in _REGIONS
            or not isinstance(priority, bool)
            or not _number_between(probability, 0, 1)
            or type(used_weather) is not int
            or used_weather not in (0, 1)
        ):
            raise ValueError("Outlook cells do not match the selected day or grid.")
        if (x, y) in corners:
            raise ValueError("Outlook grid has duplicate cell positions.")
        corners.add((x, y))
        weather_cells += used_weather
        if priority:
            priority_cells.append({
                "id": grid_id, "x": x + half_cell, "y": y + half_cell,
                "region": region, "probability": probability,
            })
    if not priority_cells:
        raise ValueError("Outlook priority areas are unavailable.")
    priority_cells.sort(key=lambda cell: (-cell["probability"], cell["id"]))

    return {
        "date": day,
        "source": _source(weather_cells, len(corners)),
        "outsideSeason": bool(weather_cells and date.fromisoformat(day).month not in range(5, 11)),
        "boundary": _footprint(tuple(sorted(corners))),
        "areas": priority_cells,
    }


def _spread_cells(value):
    if not isinstance(value, dict):
        raise ValueError("The spread simulation did not return its arrival cells.")
    west, north, pixel = value.get("west"), value.get("north"), value.get("pixel_m")
    rows, cols, minutes = value.get("rows"), value.get("cols"), value.get("minutes")
    if (
        not _number_between(west, -10_000_000, 10_000_000)
        or not _number_between(north, -10_000_000, 10_000_000)
        or pixel != _SPREAD_PIXEL
        or not all(isinstance(items, list) for items in (rows, cols, minutes))
        or not 1 <= len(rows) == len(cols) == len(minutes) <= _SPREAD_SIDE ** 2
    ):
        raise ValueError("The spread arrival grid is invalid.")
    cells = set()
    for row, col, minute in zip(rows, cols, minutes):
        if (
            type(row) is not int
            or type(col) is not int
            or not 0 <= row < _SPREAD_SIDE
            or not 0 <= col < _SPREAD_SIDE
            or not _number_between(minute, 0, _SPREAD_HOURS * 60)
            or (row, col) in cells
        ):
            raise ValueError("The spread arrival grid is invalid.")
        cells.add((row, col))
    return {"west": west, "north": north, "pixel_m": pixel, "rows": rows, "cols": cols, "minutes": minutes}


def viewer_spread(upstream, day, grid_id):
    """Keep the original six-hour arrivals, their context, and nothing else."""
    day = validate_viewer_date(day)
    grid_id = validate_viewer_grid_id(grid_id)
    scenario, = _records(upstream, "scenarios", 1)
    if upstream.get("date") != day or scenario.get("grid_id") != grid_id:
        raise ValueError("The scenario does not match the requested date and cell.")
    identity = {"date": day, "gridId": grid_id}
    if scenario.get("result") is None:
        message = scenario.get("message")
        message = " ".join(message.split())[:280] if isinstance(message, str) else ""
        return {
            **identity, "available": False,
            "message": message or "The selected cell’s spread simulation is unavailable.",
        }
    result = scenario["result"]
    if not isinstance(result, dict) or not isinstance(result.get("start"), dict) or not isinstance(result.get("summary"), dict):
        raise ValueError("The spread simulation returned an incomplete result.")
    start = result["start"]
    x, y, hours = start.get("x_3978"), start.get("y_3978"), start.get("hours")
    if (
        start.get("grid_id") != grid_id
        or hours != _SPREAD_HOURS
        or not _number_between(x, -10_000_000, 10_000_000)
        or not _number_between(y, -10_000_000, 10_000_000)
    ):
        raise ValueError("The spread simulation did not return the requested six-hour start.")
    cells = _spread_cells(result.get("fine_cells"))
    area = result["summary"].get("area_ha")
    spread = result.get("spread")
    moisture_source = result.get("moisture_source")
    if (
        not _number_between(area, 0, (_SPREAD_SIDE * _SPREAD_PIXEL) ** 2 / 10_000)
        or not isinstance(spread, bool)
        or moisture_source not in _MOISTURE_SOURCES
    ):
        raise ValueError("The spread simulation returned an invalid summary.")
    return {
        **identity,
        "available": True,
        "spread": spread,
        "start": {"x": x, "y": y, "hours": hours},
        "fine_cells": cells,
        "areaHa": area,
        "moistureSource": moisture_source,
    }
