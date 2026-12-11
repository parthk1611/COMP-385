"""Load the saved seven-day research model and rank current Ontario cell-days."""

import csv
import hashlib
import io
import json
from datetime import date, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

import joblib
import numpy as np
import pandas as pd
from scipy.special import expit, logit
from threadpoolctl import threadpool_limits

from .outlook_weather import MODEL, VERSION, digest, locations

REGIONS = ("All Ontario", "Northwest", "Northeast", "South (below 46 N)")
LANDSCAPE = [
    "scanfi_2020_closure_sample_mean_pct",
    "scanfi_2020_canopy_weighted_conifer_pct",
    "scanfi_species_valid_fraction",
    "terrain_elevation_mean_m",
    "terrain_slope_deg",
    "terrain_coverage_fraction",
]
FEATURES = [
    "seasonal_probability",
    "season_sin",
    "season_cos",
    "longitude",
    "latitude",
    "temp",
    "rh",
    "rain",
    "wind",
    "hours",
    "lead",
    "weather_complete",
    "prior_rain_7d_mm",
    "prior_rain_coverage_days",
    *LANDSCAPE,
]


def today_in_ontario(now=None):
    clock = now or datetime.now(ZoneInfo("America/Toronto"))
    if clock.tzinfo is None:
        raise ValueError("A timezone-aware clock is required")
    return clock.astimezone(ZoneInfo("America/Toronto")).date()


def day_index(day):
    return (date(2000, day.month, day.day) - date(2000, 1, 1)).days


@lru_cache(maxsize=2)
def load_artifacts(workspace, manifest_mtime):
    folder = Path(workspace) / "data/processed/ontario_range_v1"
    manifest = json.loads((folder / "runtime_manifest.json").read_text())
    for name, expected in manifest["sha256"].items():
        if Path(name).name != name:
            raise ValueError("Invalid runtime artifact name")
        with (folder / name).open("rb") as handle:
            if hashlib.file_digest(handle, "sha256").hexdigest() != expected:
                raise ValueError("Prediction artifacts differ from the saved model")
    grid = pd.read_parquet(folder / "grid.parquet")
    rates = np.load(folder / "seasonal_2026.npy", allow_pickle=False)
    if grid.grid_id.duplicated().any() or rates.shape != (366, len(grid)):
        raise ValueError("Model and grid do not align")
    if not np.isfinite(rates).all() or (rates < 0).any() or (rates > 1).any():
        raise ValueError("Model probabilities are invalid")
    return grid, rates, manifest


def artifacts(workspace):
    path = Path(workspace) / "data/processed/ontario_range_v1/runtime_manifest.json"
    return load_artifacts(str(workspace), path.stat().st_mtime_ns)


def probability_logits(probability):
    p = np.asarray(probability, dtype=float)
    if not np.isfinite(p).all() or ((p < 0) | (p > 1)).any():
        raise ValueError("Invalid probability")
    return logit(np.clip(p, 1e-12, 1 - 1e-12))


def apply_calibration(calibrator, probability):
    return expit(calibrator["slope"] * probability_logits(probability) + calibrator["intercept"])


def terrain_path(workspace):
    name = "data/interim/cdem_terrain_10km_summary.csv"
    terrain = Path(workspace) / name
    if terrain.exists():
        return terrain
    legacy_terrain = Path(workspace) / "team_repository" / name
    if legacy_terrain.exists():
        return legacy_terrain
    return Path(__file__).resolve().parents[2] / name


def enrich_grid(grid, workspace):
    path = terrain_path(workspace)
    if not path.exists():
        return grid
    terrain = pd.read_csv(path)
    if (
        terrain.grid_id.duplicated().any()
        or not terrain.terrain_source_vintage_end_year.le(2011).all()
    ):
        raise ValueError("Legacy static terrain contract changed")
    columns = ["terrain_elevation_mean_m", "terrain_slope_deg", "terrain_coverage_fraction"]
    return grid.join(terrain.set_index("grid_id")[columns], on="grid_id", validate="one_to_one")


def with_rain_history(weather):
    """Use only rainfall forecasts whose reference bound precedes the same issue day."""
    weather = weather.copy()
    keys = pd.MultiIndex.from_frame(weather[["site", "date", "lead"]])
    valid = (
        weather.hours.eq(weather.expected_hours)
        & weather.time_safe.eq(True)
        & np.isfinite(weather.rain)
    )
    source = pd.Series(weather.rain.where(valid).to_numpy(), index=keys)
    totals, coverage = np.zeros(len(weather)), np.zeros(len(weather), dtype=int)
    for lag in range(1, 8):
        prior_dates = (pd.to_datetime(weather.date) - pd.Timedelta(days=lag)).dt.strftime(
            "%Y-%m-%d"
        )
        prior_leads = np.maximum(1, weather.lead.to_numpy() - lag)
        prior_keys = pd.MultiIndex.from_arrays([weather.site, prior_dates, prior_leads])
        values = source.reindex(prior_keys).to_numpy()
        totals += np.nan_to_num(values, nan=0.0)
        coverage += np.isfinite(values)
    weather["prior_rain_7d_mm"] = np.where(coverage == 7, totals, np.nan)
    weather["prior_rain_coverage_days"] = coverage
    return weather


def feature_frame(grid, baseline, weather, day, lead):
    ids, _ = locations(grid)
    part = weather[(weather.date == str(day)[:10]) & weather.lead.eq(lead)]
    if part.duplicated("site").any():
        raise ValueError("Duplicate weather location")
    x = part.set_index("site").reindex(ids).reset_index(drop=True)
    complete = x.hours.eq(x.expected_hours) & x.time_safe.eq(True)
    frame = grid[["longitude", "latitude"]].reset_index(drop=True).copy()
    frame["seasonal_probability"] = baseline
    angle = 2 * np.pi * pd.Timestamp(day).dayofyear / 365.25
    frame["season_sin"], frame["season_cos"] = np.sin(angle), np.cos(angle)
    for name in ["temp", "rh", "rain", "wind", "hours"]:
        frame[name] = x[name].where(complete)
    frame["lead"], frame["weather_complete"] = lead, complete.astype(int)
    frame["prior_rain_7d_mm"] = x["prior_rain_7d_mm"]
    frame["prior_rain_coverage_days"] = x["prior_rain_coverage_days"]
    for name in LANDSCAPE:
        frame[name] = grid[name].to_numpy() if name in grid else np.nan
    return frame[FEATURES].astype("float32")


def calibrated(model, mapping, frame, blend=1.0):
    raw = model.predict_proba(frame[FEATURES])[:, 1]
    probability = apply_calibration(mapping, raw) if mapping else raw
    return blend * probability + (1 - blend) * frame.seasonal_probability.to_numpy()


def parse_query(query, now=None):
    if set(query) - {"region", "view", "date"} or any(len(v) != 1 for v in query.values()):
        raise ValueError("The outlook always covers seven days; only area and map view can change")
    region = query.get("region", ["All Ontario"])[0]
    if region not in REGIONS or query.get("view", ["range"])[0] not in ("range", "day"):
        raise ValueError("Unknown area or map view")
    start = today_in_ontario(now)
    end = start + timedelta(days=6)
    selected = date.fromisoformat(query.get("date", [start.isoformat()])[0])
    if not start <= selected <= end:
        raise ValueError("Choose one of the seven outlook days")
    return start, end, region, selected


@lru_cache(maxsize=4)
def checked_file(folder, manifest_text, model=False):
    meta = json.loads(manifest_text)
    if meta["contract"] != VERSION or Path(meta["file"]).name != meta["file"]:
        raise OSError("Seven-day artifact contract changed")
    path = Path(folder) / meta["file"]
    if digest(path) != meta["sha256"]:
        raise OSError("Seven-day artifact checksum differs from its receipt")
    value = joblib.load(path) if model else pd.read_parquet(path)
    if model and (
        value.get("features") != FEATURES
        or value.get("contract") != VERSION
        or value.get("operationally_validated") is not False
    ):
        raise OSError("Seven-day model input contract changed")
    return value


def saved_inputs(workspace, now):
    folder = Path(workspace) / "data/processed/ontario_7day_v1"
    current = folder / "current.json"
    weather, meta = pd.DataFrame(), {"sites": 0, "status": "not_collected"}
    if current.exists():
        text = current.read_text()
        meta = json.loads(text)
        weather = checked_file(str(folder), text).copy()
        required = {
            "site",
            "date",
            "lead",
            "hours",
            "expected_hours",
            "time_safe",
            "received_at",
            "temp",
            "rh",
            "rain",
            "wind",
            "model",
            "contract",
        }
        if (
            not required <= set(weather)
            or weather.duplicated(["site", "date", "lead"]).any()
            or not weather.model.eq(MODEL).all()
            or not weather.contract.eq(VERSION).all()
        ):
            raise OSError("Saved seven-day weather is incompatible")
        receipt = pd.to_datetime(weather.received_at, utc=True)
        fresh = (now - receipt).dt.total_seconds().between(0, 21600)
        valid = (
            np.isfinite(weather[["temp", "rh", "rain", "wind"]]).all(axis=1)
            & weather.temp.between(-90, 60)
            & weather.rh.between(0, 100)
            & weather.rain.ge(0)
            & weather.wind.ge(0)
            & weather.time_safe.eq(True)
        )
        weather.loc[~(fresh & valid), "hours"] = 0
        weather = with_rain_history(weather)
    bundle, model_meta = None, {"model": "historical seasonal baseline", "ranking_improved": False}
    model_path = folder / "model.json"
    if model_path.exists():
        text = model_path.read_text()
        model_meta = json.loads(text)
        expected_terrain = model_meta.get("terrain_sha256")
        if expected_terrain:
            terrain = terrain_path(workspace)
            if not terrain.exists() or digest(terrain) != expected_terrain:
                raise OSError("Static terrain differs from the trained model checksum")
        # Check integrity even when a candidate did not pass the ranking gate.
        bundle = checked_file(str(folder), text, model=True)
    return weather, meta, bundle, model_meta


def shortlist(frame, metric):
    frame = frame.sort_values([metric, "grid_id"], ascending=[False, True]).reset_index(drop=True)
    frame["priority"] = np.arange(len(frame)) < max(1, int(np.ceil(len(frame) * 0.01)))
    return frame


def predict_cells(grid, rates, weather, bundle, start):
    frames = []
    for offset in range(7):
        day = start + timedelta(days=offset)
        baseline = rates[day_index(day)].astype(float)
        probability, used = baseline.copy(), np.zeros(len(grid), dtype=bool)
        x = None
        if not weather.empty:
            x = feature_frame(grid, baseline, weather, str(day), offset + 1)
            if bundle is not None:
                used = x.weather_complete.eq(1).to_numpy()
                if used.any():
                    with threadpool_limits(limits=4):
                        probability[used] = calibrated(
                            bundle["model"], bundle["calibrator"], x.loc[used], bundle["blend"]
                        )
        part = grid[["grid_id", "longitude", "latitude", "region", "landscape_complete"]].copy()
        part["probability"], part["historical_probability"], part["weather_days_used"] = (
            probability,
            baseline,
            used.astype(int),
        )
        part["date"], part["lead"] = str(day), offset + 1
        part["method"] = np.where(
            used, "weather_plus_history_research", "historical_seasonal_estimate"
        )
        for field in ["temp", "rh", "rain", "wind", "prior_rain_7d_mm", "prior_rain_coverage_days"]:
            part[field] = x[field].to_numpy() if x is not None else np.nan
        frames.append(shortlist(part, "probability"))
    return pd.concat(frames, ignore_index=True)


def daily_summary(cells, weather, meta, region):
    selected = cells[cells.region.eq(region)] if region != "All Ontario" else cells
    rows = []
    for text, part in selected.groupby("date", sort=True):
        day, lead = date.fromisoformat(text), int(part.lead.iloc[0])
        used = int(part.weather_days_used.sum())
        weather_part = (
            weather[weather.date.eq(text) & weather.lead.eq(lead)] if not weather.empty else weather
        )
        complete = (
            int(
                (
                    weather_part.hours.eq(weather_part.expected_hours)
                    & weather_part.time_safe.eq(True)
                ).sum()
            )
            if len(weather_part)
            else 0
        )
        status = (
            "available"
            if complete == meta["sites"] and complete
            else "partial"
            if complete
            else "unavailable"
        )
        rows.append(
            {
                "date": text,
                "cells": len(part),
                "expected_positive_cell_days": float(part.probability.sum()),
                "highest_cell_probability": float(part.probability.max()),
                "weather_cells_used": used,
                "historical_expected_positive_cell_days": float(part.historical_probability.sum()),
                "method": "weather_plus_history_research"
                if used
                else "historical_seasonal_estimate",
                "outside_evaluated_season": bool(used and day.month not in range(5, 11)),
                "fallback_reason": None
                if used
                else "Matching weather model unavailable"
                if complete
                else "Weather missing or stale",
                "weather": {
                    "status": status,
                    "complete_sites": complete,
                    "total_sites": meta["sites"],
                },
            }
        )
    return rows


def range_cells(grid, combined):
    cells = grid[["grid_id", "longitude", "latitude", "region", "landscape_complete"]].copy()
    totals = combined.groupby("grid_id").agg(
        expected_positive_days=("probability", "sum"),
        weather_days_used=("weather_days_used", "sum"),
        historical_expected_positive_days=("historical_probability", "sum"),
        candidate_expected_positive_days=("candidate_probability", "sum"),
        candidate_weather_days_used=("candidate_weather_days_used", "sum"),
    )
    cells = cells.join(totals, on="grid_id", validate="one_to_one")
    cells["method"] = np.where(
        cells.weather_days_used.gt(0),
        "weather_plus_history_research",
        "historical_seasonal_estimate",
    )
    return shortlist(cells, "expected_positive_days")


def model_notice(rows, model):
    weather_days = sum(row["weather_cells_used"] > 0 for row in rows)
    ready = sum(row["weather"]["status"] == "available" for row in rows)
    note = f"Weather ready on {ready} of 7 days; used in estimates on {weather_days} of 7. "
    if weather_days:
        note += "Experimental weather + history estimates are active. "
        if not model["ranking_improved"]:
            note += "Development replacement checks did not pass; an accuracy improvement is not established. "
        elif not model.get("all_metrics_improved"):
            note += "Probability accuracy has not passed all development checks. "
    if weather_days < 7:
        note += (
            "Cells and days without usable weather or a matching model use historical estimates. "
        )
    if any(row["outside_evaluated_season"] for row in rows):
        note += "These dates are outside the May–October evaluation season. "
    note += "Higher rank does not mean a fire is likely. Research estimates; live accuracy is unmeasured. Today includes hours already elapsed."
    return note


def outlook(workspace, query, now=None, *, all_days=False):
    start, end, region, selected = parse_query(query, now)
    clock = pd.Timestamp(now or pd.Timestamp.now(tz="UTC"))
    grid, rates, _ = artifacts(workspace)
    grid = enrich_grid(grid, workspace)
    weather, meta, bundle, model = saved_inputs(workspace, clock)
    combined = predict_cells(grid, rates, weather, bundle, start)
    combined["candidate_probability"] = combined.probability
    combined["candidate_weather_days_used"] = combined.weather_days_used
    combined["candidate_outside_evaluated_season"] = combined.candidate_weather_days_used.gt(
        0
    ) & ~pd.to_datetime(combined.date).dt.month.between(5, 10)
    rows = daily_summary(combined, weather, meta, region)
    if all_days:
        cells = combined
    elif query.get("view", ["range"])[0] == "day":
        cells = combined[combined.date.eq(str(selected))].copy()
    else:
        cells = range_cells(grid, combined)
    cells = cells[cells.region.eq(region)] if region != "All Ontario" else cells
    identity = model.get("training_fingerprint", "")
    result_path = (
        Path(workspace) / "reports/ontario_7day_v1/experiments" / identity[:12] / "results.json"
    )
    results = json.loads(result_path.read_text()) if result_path.exists() else None
    daily = {
        "start": str(start),
        "end": str(end),
        "days": 7,
        "offset": 0,
        "page_days": 7,
        "has_next": False,
        "region": region,
        "rows": rows,
        "requested_model": "weather",
        "model": model,
        "model_notice": model_notice(rows, model),
        "weather_source": "Open-Meteo GFS",
        "forecast_received_at": meta.get("received_at"),
        "comparison": results,
        "estimate_summary": {
            "weather_days_used": sum(row["weather_cells_used"] > 0 for row in rows),
            "outside_evaluated_season": any(row["outside_evaluated_season"] for row in rows),
        },
        "selection_policy": "experimental_weather_plus_history",
        "operationally_validated": False,
        "current_day_partly_elapsed": True,
        "priority_definition": "Highest 1% of Ontario cells by estimated score, relative ranking only",
    }
    return daily, cells.reset_index(drop=True)


def daily_csv(result):
    text = io.StringIO()
    writer = csv.writer(text)
    writer.writerow(
        [
            "date",
            "region",
            "cells",
            "expected_positive_cell_days",
            "highest_cell_probability",
            "method",
            "weather_cells_used",
            "historical_expected_positive_cell_days",
            "outside_evaluated_season",
        ]
    )
    for row in result["rows"]:
        writer.writerow(
            [
                row["date"],
                result["region"],
                row["cells"],
                row["expected_positive_cell_days"],
                row["highest_cell_probability"],
                row["method"],
                row["weather_cells_used"],
                row["historical_expected_positive_cell_days"],
                row["outside_evaluated_season"],
            ]
        )
    return text.getvalue()
