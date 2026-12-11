"""Six-hour FBP scenarios on the Atlas map."""

import re
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, time, timedelta
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd
import rasterio
import requests
from pyproj import Geod, Transformer
from rasterio.enums import Resampling
from rasterio.errors import RasterioError
from rasterio.io import MemoryFile
from rasterio.transform import from_origin
from rasterio.warp import reproject, transform_bounds

from .outlook_data import outlook as ignition_outlook
from .outlook_data import parse_query

# Both capabilities use the scripts namespace. The outlook service also needs
# capability 2's solver and FWI routines from its separate project directory.
sys.path.append(str(Path(__file__).resolve().parents[2] / "capability_2_fire_spread"))
from scripts.fire_weather_index import bui, daily_codes
from scripts.spread_modeling import simulator

CWFIS = "https://cwfis.cfs.nrcan.gc.ca/geoserver/ows"
GWIS = "https://maps.effis.emergency.copernicus.eu/gwis"
MOISTURE_CODES = ("ffmc", "dmc", "dc")
ZONE = "America/Toronto"
WEATHER = "https://api.open-meteo.com/v1/forecast"
FIELDS = {
    "temperature_2m": "°C",
    "relative_humidity_2m": "%",
    "wind_speed_10m": "km/h",
    "wind_direction_10m": "°",
    "rain": "mm",
    "showers": "mm",
    "snow_depth": "m",
}
HOURS = 6
ATLAS_CELL_COUNT = 3
CACHE_MINUTES = 5
PIXEL = 90
RADIUS = 225
SHAPE = 2 * RADIUS + 1
PROJECT = Transformer.from_crs(4326, 3978, always_xy=True)
GEOGRAPHIC = Transformer.from_crs(3978, 4326, always_xy=True)
GEOD = Geod(ellps="GRS80")


class UnknownOutlookCell(ValueError):
    """The requested grid cell is absent from the selected outlook day."""


def scenario_request(query, now):
    if set(query) - {"date", "grid_id"} or len(query.get("date", [])) != 1:
        raise ValueError("Choose one outlook date.")
    grid_ids = query.get("grid_id")
    grid_id = None
    if grid_ids is not None:
        if len(grid_ids) != 1 or not re.fullmatch(r"ofr10km_-?[0-9]+_-?[0-9]+", grid_ids[0]):
            raise ValueError("Choose one valid outlook grid cell.")
        grid_id = grid_ids[0]
    today, _, _, day = parse_query({"date": query["date"]}, now)
    if day == today:
        issue = now.floor(f"{CACHE_MINUTES}min")
    else:
        issue = pd.Timestamp(datetime.combine(day, time(12)), tz=ZONE).tz_convert("UTC")
    return day, issue, grid_id


def source_index(folder):
    sources = []
    for path in sorted(folder.glob("*.tif")):
        with rasterio.open(path) as source:
            bounds = transform_bounds(source.crs, 3978, *source.bounds, densify_pts=21)
        sources.append((path, bounds))
    return sources


def warped_window(west, north, sources, resampling, nodata):
    transform = from_origin(west, north, PIXEL, PIXEL)
    east, south = west + PIXEL * SHAPE, north - PIXEL * SHAPE
    result = np.full((SHAPE, SHAPE), nodata, dtype="float32")
    for path, (left, bottom, right, top) in sources:
        if right <= west or left >= east or top <= south or bottom >= north:
            continue
        destination = np.full_like(result, nodata)
        with rasterio.open(path) as source:
            reproject(
                rasterio.band(source, 1),
                destination,
                src_transform=source.transform,
                src_crs=source.crs,
                src_nodata=source.nodata,
                dst_transform=transform,
                dst_crs=3978,
                dst_nodata=nodata,
                resampling=resampling,
                num_threads=1,
            )
        valid = destination != nodata
        result[valid] = destination[valid]
    return result


@lru_cache(maxsize=2)
def landscape_indexes(workspace):
    base = workspace / "data/raw/ontario"
    return [source_index(base / folder) for folder in ("fbp/2024", "mrdem_30m")]


@lru_cache(maxsize=12)
def landscape_at(workspace, lon, lat):
    if not (-96 <= lon <= -74 and 41 <= lat <= 57):
        raise ValueError("Start point is outside the Ontario study domain.")
    fuel_index, terrain_index = landscape_indexes(workspace)
    if not fuel_index or not terrain_index:
        raise ValueError("Install the Ontario fuel and terrain rasters to simulate this cell.")
    px, py = PROJECT.transform(lon, lat)
    west = np.floor(px / PIXEL) * PIXEL - RADIUS * PIXEL
    north = np.ceil(py / PIXEL) * PIXEL + RADIUS * PIXEL
    fuel = warped_window(west, north, fuel_index, Resampling.nearest, -9999)
    elevation = warped_window(west, north, terrain_index, Resampling.bilinear, -32767)
    good = np.isfinite(elevation) & (elevation != -32767) & (elevation > -500)
    fuel[~good] = -9999
    coverage = float((good & (fuel != -9999)).mean())
    if coverage < 0.95:
        raise ValueError(f"Landscape coverage is only {coverage:.1%}")
    fuel = fuel.astype(np.int32)
    burnable = np.isin(fuel, list(simulator.MAP_CODES))
    original = (int((north - py) // PIXEL), int((px - west) // PIXEL))
    seed_row, seed_col = original
    if not burnable[seed_row, seed_col]:
        ys, xs = np.where(burnable[seed_row - 3 : seed_row + 4, seed_col - 3 : seed_col + 4])
        distance = (ys - 3) ** 2 + (xs - 3) ** 2
        if not len(distance) or distance.min() > 9:
            raise ValueError(
                "Selected point and its three-cell neighbourhood have no burnable cell"
            )
        closest = int(distance.argmin())
        seed_row, seed_col = seed_row + int(ys[closest]) - 3, seed_col + int(xs[closest]) - 3
    dx = (seed_col - original[1]) * PIXEL
    dy = (original[0] - seed_row) * PIXEL
    origin = west + (seed_col + 0.5) * PIXEL, north - (seed_row + 0.5) * PIXEL
    lon, lat = GEOGRAPHIC.transform(*origin)
    lon_n, lat_n = GEOGRAPHIC.transform(origin[0], origin[1] + 1000)
    convergence = float(GEOD.inv(lon, lat, lon_n, lat_n)[0])
    case = simulator.FireCase(
        fire_id="outlook",
        west=west,
        north=north,
        pixel=PIXEL,
        fuel=fuel,
        fuel_as_mapped=fuel,
        elevation=np.where(good, elevation, 0),
        weather=pd.DataFrame(),
        convergence_deg=convergence,
        ignition_cell=(seed_row, seed_col),
        arrival=pd.DataFrame(),
        observation_times=pd.Series(dtype=float),
    )
    return case, origin, float(np.hypot(dx, dy))


def movement(xs, ys, origin, minimum_reach=simulator.CELL_375_M):
    if not len(xs):
        return {"reach_m": 0.0, "direction_deg": None}
    east = np.asarray(xs) - origin[0]
    north = np.asarray(ys) - origin[1]
    distance = np.hypot(east, north)
    reach = float(distance.max())
    if reach < minimum_reach:
        return {"reach_m": reach, "direction_deg": None}
    outer = distance >= 0.85 * reach
    lon, lat = GEOGRAPHIC.transform(xs[outer], ys[outer])
    seed_lon, seed_lat = GEOGRAPHIC.transform(*origin)
    angles = GEOD.inv(np.full(len(lon), seed_lon), np.full(len(lon), seed_lat), lon, lat)[0]
    heading = np.exp(1j * np.radians(angles)).mean()
    return {
        "reach_m": reach,
        "direction_deg": float(np.degrees(np.angle(heading)) % 360)
        if abs(heading) >= 0.5
        else None,
    }


def frame(arrivals, case, origin, hours):
    reached = arrivals <= hours * 60
    rows, cols = np.nonzero(reached)
    result = movement(
        case.west + (cols + 0.5) * PIXEL,
        case.north - (rows + 0.5) * PIXEL,
        origin,
        minimum_reach=3 * PIXEL,
    )
    return {
        "hours": hours,
        "area_ha": len(rows) * PIXEL * PIXEL / 10000,
        "clipped": bool(reached[[0, -1], :].any() or reached[:, [0, -1]].any()),
        **result,
    }


@lru_cache(maxsize=24)
def moisture_at(lon, lat, day):
    """Sample the three dated CWFIS fields before rolling them with forecast weather."""

    def request_field(name):
        layer = "public:" + name
        params = {
            "service": "WMS",
            "version": "1.3.0",
            "request": "GetFeatureInfo",
            "layers": layer,
            "query_layers": layer,
            "time": day.isoformat(),
            "styles": "",
            "crs": "EPSG:4326",
            "bbox": f"{lat - 0.004},{lon - 0.004},{lat + 0.004},{lon + 0.004}",
            "width": 1,
            "height": 1,
            "i": 0,
            "j": 0,
            "info_format": "application/json",
        }
        response = requests.get(CWFIS, params=params, timeout=(5, 12))
        response.raise_for_status()
        features = response.json()["features"]
        if len(features) != 1:
            raise ValueError("No dated CWFIS fuel moisture for this location.")
        return name, float(features[0]["properties"][name.upper()])

    with ThreadPoolExecutor(max_workers=3) as executor:
        values = dict(executor.map(request_field, MOISTURE_CODES))
    return validate_moisture(values, "CWFIS")


def validate_moisture(values, source):
    if not 0 < values["ffmc"] <= 101 or not all(0 <= values[k] < 2000 for k in ("dmc", "dc")):
        raise ValueError(f"{source} fuel moisture is missing or outside its expected range.")
    return values


@lru_cache(maxsize=24)
def gwis_moisture_at(lon, lat, day):
    """Sample the date-selected ECMWF daily local-noon fields from Copernicus GWIS."""

    def request_field(code):
        params = {
            "service": "WMS",
            "version": "1.1.1",
            "request": "GetMap",
            "layers": f"ecmwf.{code}",
            "srs": "EPSG:4326",
            "bbox": f"{lon - 0.095},{lat - 0.095},{lon + 0.095},{lat + 0.095}",
            "width": 3,
            "height": 3,
            "styles": "",
            "time": day.isoformat(),
            "format": "image/tiff",
        }
        response = requests.get(GWIS, params=params, timeout=(5, 12))
        response.raise_for_status()
        if not response.content.startswith((b"II*\x00", b"MM\x00*")):
            raise ValueError(f"GWIS did not return a GeoTIFF for {code.upper()}.")
        with MemoryFile(response.content) as memory, memory.open() as raster:
            if (
                raster.driver != "GTiff"
                or raster.crs != rasterio.crs.CRS.from_epsg(4326)
                or raster.shape != (3, 3)
                or raster.count != 1
                or np.dtype(raster.dtypes[0]).kind != "f"
                or not np.allclose(raster.xy(1, 1), (lon, lat), rtol=0, atol=1e-6)
            ):
                raise ValueError(f"GWIS returned an unexpected grid for {code.upper()}.")
            data = raster.read(1, masked=True).filled(np.nan)
        # GWIS can return a zero-filled tile without nodata metadata for an unavailable date.
        valid_positive = (data > 0) & (data <= 101 if code == "ffmc" else data < 2000)
        if not np.isfinite(data[1, 1]) or not valid_positive.any():
            raise ValueError(f"GWIS returned no usable value for {code.upper()}.")
        return code, float(data[1, 1])

    with ThreadPoolExecutor(max_workers=3) as executor:
        values = dict(executor.map(request_field, MOISTURE_CODES))
    return validate_moisture(values, "GWIS")


@lru_cache(maxsize=24)
def hourly_weather(lon, lat, clock_bucket):
    response = requests.get(
        WEATHER,
        params={
            "latitude": lat,
            "longitude": lon,
            "models": "gfs_seamless",
            "timezone": "GMT",
            "past_days": 3,
            "forecast_days": 8,
            "hourly": ",".join(FIELDS),
        },
        timeout=(5, 15),
    )
    response.raise_for_status()
    doc = response.json()
    if doc["utc_offset_seconds"] != 0 or any(
        doc["hourly_units"][field] != unit for field, unit in FIELDS.items()
    ):
        raise ValueError("Weather source changed its units or timezone.")
    if abs(doc["latitude"] - lat) > 0.4 or abs(doc["longitude"] - lon) > 0.4:
        raise ValueError("Weather is too far from the starting point.")
    data = pd.DataFrame(doc["hourly"])
    data["time_utc"] = pd.to_datetime(data.pop("time"), utc=True)
    data = data.set_index("time_utc")
    if not data.index.is_unique or data.empty:
        raise ValueError("Weather hours are missing or duplicated.")
    data = data.rename(
        columns={
            "temperature_2m": "temp_c",
            "relative_humidity_2m": "rh_pct",
            "wind_speed_10m": "wind_speed_kmh",
            "wind_direction_10m": "wind_direction_deg",
        }
    )
    data["precip_mm"] = data.pop("rain") + data.pop("showers")
    return data, pd.Timestamp.now(tz="UTC").isoformat()


def roll_moisture(data, seed, noon, issue, offset):
    hours = pd.date_range(noon, (issue + pd.Timedelta(hours=HOURS)).ceil("h"), freq="h")
    weather = data.reindex(hours).rename_axis("time_utc").reset_index()
    if weather.iloc[:, 1:].isna().any().any() or not np.isfinite(weather.iloc[:, 1:]).all().all():
        raise ValueError("Complete hourly weather is unavailable for this date.")
    tests = {
        "temp_c": (-80, 60),
        "rh_pct": (0, 100),
        "wind_speed_kmh": (0, 250),
        "wind_direction_deg": (0, 360),
        "precip_mm": (0, 250),
        "snow_depth": (0, 20),
    }
    if not all(weather[f].between(*bounds).all() for f, bounds in tests.items()):
        raise ValueError("One or more forecast values are invalid.")
    local = weather.time_utc + pd.Timedelta(hours=offset)
    weather["day_of_year"] = local.dt.dayofyear
    moisture = seed.copy()
    ffmc = seed["ffmc"]
    ffmc_history, buildup = [ffmc], [bui(seed["dmc"], seed["dc"])]
    for i, row in enumerate(weather.itertuples(index=False), 0):
        if i == 0:
            continue
        ffmc = simulator.hourly_ffmc(
            row.temp_c, row.rh_pct, row.wind_speed_kmh, row.precip_mm, ffmc
        )
        stamp = local.iloc[i]
        if stamp.hour == 12:
            rain = float(weather.precip_mm.iloc[i - 23 : i + 1].sum())
            moisture = daily_codes(
                row.temp_c, row.rh_pct, row.wind_speed_kmh, rain, stamp.month, moisture
            )
        ffmc_history.append(ffmc)
        buildup.append(bui(moisture["dmc"], moisture["dc"]))
    weather["ffmc"], weather["bui"] = ffmc_history, buildup
    return weather.loc[weather.time_utc.ge(issue.floor("h"))].reset_index(drop=True)


def forecast_at(lon, lat, issue, now):
    offset = -6 if lon <= -90 else -5
    seed_day = (now + pd.Timedelta(hours=offset)).date() - timedelta(days=1)
    noon = pd.Timestamp(datetime.combine(seed_day, time(12 - offset)), tz="UTC")
    try:
        seed = moisture_at(lon, lat, seed_day)
        source = "CWFIS"
    except (requests.RequestException, ValueError, KeyError, TypeError):
        try:
            seed = gwis_moisture_at(lon, lat, seed_day)
            source = "GWIS / ECMWF"
        except (requests.RequestException, RasterioError, ValueError) as error:
            raise ValueError(
                "Starting fuel moisture is unavailable from CWFIS and Copernicus GWIS for this location and date."
            ) from error
    weather, received = hourly_weather(lon, lat, now.floor(f"{CACHE_MINUTES}min"))
    return roll_moisture(weather, seed, noon, issue, offset), received, seed_day, source


def atlas_result(
    grid_id,
    issue,
    case,
    origin,
    seed_shift_m,
    arrivals,
    weather,
    received,
    seed_day,
    moisture_source,
):
    rows, columns = np.nonzero(arrivals <= HOURS * 60)
    minutes = arrivals[rows, columns]
    final = frame(arrivals, case, origin, HOURS)
    pixel_area = case.pixel**2 / 10000
    first = weather.iloc[0]
    return {
        "operational": False,
        "spread": len(rows) > 1,
        "start": {
            "grid_id": grid_id,
            "local_time": issue.tz_convert(ZONE).strftime("%Y-%m-%d %H:%M"),
            "start_utc": issue.isoformat(),
            "hours": HOURS,
            "x_3978": origin[0],
            "y_3978": origin[1],
            "seed_shift_m": seed_shift_m,
            "grid_convergence_deg": case.convergence_deg,
        },
        "fine_cells": {
            "west": case.west,
            "north": case.north,
            "pixel_m": case.pixel,
            "rows": rows.tolist(),
            "cols": columns.tolist(),
            "minutes": minutes.round(3).tolist(),
        },
        "summary": {
            "area_ha": final["area_ha"],
            "head_distance_km": final["reach_m"] / 1000,
            "head_bearing_deg": final["direction_deg"],
            "clipped": final["clipped"],
        },
        "area_by_hour_ha": [
            int(np.count_nonzero(minutes <= hour * 60)) * pixel_area for hour in range(1, HOURS + 1)
        ],
        "weather_at_start": {
            "wind_kmh": float(first.wind_speed_kmh),
            "wind_from_deg": float(first.wind_direction_deg),
            "ffmc": round(float(first.ffmc), 2),
            "bui": round(float(first.bui), 2),
        },
        "hourly_weather": [
            {"wind_kmh": float(row.wind_speed_kmh), "wind_from_deg": float(row.wind_direction_deg)}
            for row in weather.itertuples(index=False)
        ],
        "weather_received": received,
        "moisture_date": seed_day.isoformat(),
        "moisture_source": moisture_source,
    }


def simulate(ground, weather, issue):
    case = replace(ground, weather=weather)
    burned = np.zeros(case.shape, dtype=bool)
    burned[case.ignition_cell] = True
    settings = simulator.Settings(
        ros_scale=1.2, flank_scale=0.25, repair_burn_scar=False, integrate_hourly_travel=True
    )
    return case, simulator.simulate(case, burned, issue, HOURS, settings)


def atlas_outlook(workspace, date_query, now=None):
    now = pd.Timestamp.now(tz="UTC") if now is None else pd.Timestamp(now).tz_convert("UTC")
    day, issue, grid_id = scenario_request(date_query, now)
    _, cells = ignition_outlook(workspace, {"date": [day.isoformat()], "view": ["day"]}, now=now)
    ranked = cells.sort_values(
        ["probability", "grid_id"], ascending=[False, True], ignore_index=True
    )

    def run(entry):
        rank, cell = entry
        scenario = {"rank": rank, "grid_id": cell.grid_id, "probability": float(cell.probability)}
        try:
            ground, origin, seed_shift_m = landscape_at(workspace, cell.longitude, cell.latitude)
            lon, lat = GEOGRAPHIC.transform(*origin)
            weather, received, seed_day, moisture_source = forecast_at(lon, lat, issue, now)
            case, arrivals = simulate(ground, weather, issue)
        except ValueError as error:
            return {**scenario, "message": str(error)}
        except ArithmeticError:
            return {**scenario, "message": "FBP could not calculate a spread rate for this cell."}
        except (OSError, KeyError, TypeError, requests.RequestException):
            return {
                **scenario,
                "message": "Weather, fuel moisture or landscape data could not be loaded.",
            }
        return {
            **scenario,
            "result": atlas_result(
                cell.grid_id,
                issue,
                case,
                origin,
                seed_shift_m,
                arrivals,
                weather,
                received,
                seed_day,
                moisture_source,
            ),
        }

    if grid_id is not None:
        selected = ranked.loc[ranked["grid_id"] == grid_id]
        if selected.empty:
            raise UnknownOutlookCell("This grid cell is not in the outlook for the selected date.")
        cell = next(selected.itertuples(index=False))
        scenarios = [run((int(selected.index[0]) + 1, cell))]
    else:
        highest = ranked.head(ATLAS_CELL_COUNT)
        with ThreadPoolExecutor(max_workers=ATLAS_CELL_COUNT) as executor:
            scenarios = list(executor.map(run, enumerate(highest.itertuples(index=False), start=1)))
    return {"date": day.isoformat(), "scenarios": scenarios}
