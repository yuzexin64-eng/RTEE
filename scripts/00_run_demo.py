
from __future__ import annotations

import argparse
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import tempfile

import numpy as np
import pandas as pd

LOGGER = logging.getLogger("rtee_emissions")
BINS = tuple(f"Bin{i}" for i in range(1, 24))
POLLUTANTS = ("CO", "HC", "NOx", "PM2.5", "CO2")


def _numeric(df: pd.DataFrame, columns: tuple[str, ...], name: str) -> np.ndarray:
    missing = set(columns).difference(df.columns)
    if missing:
        raise ValueError(f"{name}: missing columns {sorted(missing)}")
    values = df.loc[:, list(columns)].apply(pd.to_numeric, errors="coerce").to_numpy(float)
    if not np.isfinite(values).all() or (values < 0).any():
        raise ValueError(f"{name}: {columns} must be finite and nonnegative")
    return values


def resolve_columns(raw: pd.DataFrame, speed: str, vehicle: str,
                    timestamp: str) -> tuple[str, str, str]:
    return tuple(
        alternate if requested == primary and requested not in raw and alternate in raw
        else requested
        for requested, primary, alternate in (
            (speed, "speed", "speed_kmh"),
            (vehicle, "plate_id", "plate_id_hash"),
            (timestamp, "timestamp", "timestamp_rounded"),
        )
    )


@dataclass(frozen=True)
class EmissionTables:
    means: np.ndarray
    spreads: np.ndarray
    frequencies: np.ndarray
    rates: np.ndarray  

    @classmethod
    def load(cls, emission_rates: Path | str, bin_frequency: Path | str) -> "EmissionTables":
        er = pd.read_csv(emission_rates, encoding="utf-8-sig")
        ref = pd.read_csv(bin_frequency, encoding="utf-8-sig")
        er.columns = er.columns.str.strip()
        ref.columns = ref.columns.str.strip()
        if er.columns.duplicated().any() or ref.columns.duplicated().any():
            raise ValueError("Reference tables contain duplicate column names")
        if "Bin" not in er:
            raise ValueError("Emissionrate.csv: missing Bin column")

        def canonical_bin(value: object) -> str:
            match = re.fullmatch(r"(?:bin)?\s*(\d+)(?:\.0+)?", str(value).strip(), re.I)
            if match is None:
                raise ValueError(f"Invalid emission-rate Bin value: {value!r}")
            return f"Bin{int(match.group(1))}"

        er["Bin"] = er["Bin"].map(canonical_bin)
        if er["Bin"].duplicated().any() or set(er["Bin"]) != set(BINS):
            raise ValueError("Emissionrate.csv must contain exactly one row for each Bin1..Bin23")
        er = er.set_index("Bin").loc[list(BINS)]
        rates = _numeric(er, POLLUTANTS, "Emissionrate.csv (g/s)")
        if ref.empty:
            raise ValueError("Binfrequency.csv is empty")
        stats = _numeric(ref, ("vmean", "vsd"), "Binfrequency.csv speed statistics (m/s)")
        frequencies = _numeric(ref, BINS, "Binfrequency.csv frequencies")
        if (frequencies.sum(axis=1) <= 0).any():
            raise ValueError("Binfrequency.csv contains a row with zero total frequency")
        # Preserve the original table values; normalize only after weighted pooling.
        order = np.argsort(stats[:, 0], kind="stable")
        return cls(stats[order, 0], stats[order, 1], frequencies[order], rates)


def interval_weights(mean: float, sd: float, ref_means: np.ndarray,
                     ref_sds: np.ndarray) -> np.ndarray:
    upper, lower = mean + 2.0 * sd, mean - 2.0 * sd
    width = upper - lower
    if width <= 1e-12 * max(1.0, abs(mean)):
        return np.ones(len(ref_means), dtype=float)
    vu, vl = ref_means + 2.0 * ref_sds, ref_means - 2.0 * ref_sds
    ref_width = vu - vl
    weights = np.zeros(len(ref_means), dtype=float)
    point = ref_width <= 1e-12 * np.maximum(1.0, np.abs(ref_means))
    regular = ~point
    overlap = np.maximum(0.0, np.minimum(vu, upper) - np.maximum(vl, lower))
    weights[regular] = overlap[regular] / width
    containing = regular & (vu > upper) & (vl < lower)
    weights[containing] = width / ref_width[containing]
    if not np.isfinite(weights).all():
        raise ValueError("Non-finite interval weights")
    return np.clip(weights, 0.0, 1.0)


def estimate_rate(speeds_m_s: np.ndarray, tables: EmissionTables,
                  unmatched: str = "error") -> tuple[np.ndarray, str]:
    """Return five mean rates (g/s) and an explicit reference-matching status."""
    mean, sd = float(speeds_m_s.mean()), float(speeds_m_s.std(ddof=0))
    lower, upper = mean - 2.0 * sd, mean + 2.0 * sd
    first = int(np.searchsorted(tables.means, lower, side="left"))
    last = int(np.searchsorted(tables.means, upper, side="right"))
    method = "mean_plus_minus_2sd"
    if first == last:
        if unmatched != "nearest":
            raise ValueError(
                f"No reference match: mean={mean:.8g} m/s, sd={sd:.8g} m/s. "
                "Check input speed units/reference coverage; --unmatched nearest "
                "explicitly permits a nearest-mean approximation."
            )
        distance = np.abs(tables.means - mean)
        ids = np.flatnonzero(np.isclose(distance, distance.min(), rtol=0.0, atol=1e-12))
        weights = np.ones(len(ids))
        method = "nearest_mean_explicit_approximation"
    else:
        ids = np.arange(first, last)
        weights = interval_weights(mean, sd, tables.means[ids], tables.spreads[ids])
    pooled = weights @ tables.frequencies[ids]
    total = float(pooled.sum())
    if not np.isfinite(total) or total <= 0.0:
        raise ValueError(f"Invalid frequency normalization: mean={mean}, sd={sd}, sum={total}")
    frequencies = pooled / total
    rate = frequencies @ tables.rates
    if not np.isfinite(rate).all() or (rate < 0).any():
        raise ValueError("Invalid calculated emission rate")
    return rate, method


def calculate_emissions(
    raw: pd.DataFrame, tables: EmissionTables, *, speed_column: str = "speed",
    speed_unit: str = "km/h", vehicle_column: str = "plate_id",
    timestamp_column: str = "timestamp", window_records: int = 30,
    sample_seconds: float = 60.0, time_mode: str = "fixed",
    max_gap_seconds: float = 300.0, unmatched: str = "error", include_idle: bool = False,
) -> pd.DataFrame:

    if window_records < 1 or not np.isfinite(sample_seconds) or sample_seconds <= 0:
        raise ValueError("window_records and sample_seconds must be positive")
    if not np.isfinite(max_gap_seconds) or max_gap_seconds <= 0:
        raise ValueError("max_gap_seconds must be finite and positive")
    if time_mode not in ("fixed", "timestamp") or unmatched not in ("error", "nearest"):
        raise ValueError("Invalid time_mode or unmatched policy")
    if speed_unit not in ("km/h", "m/s"):
        raise ValueError("speed_unit must be km/h or m/s")
    speed_column, vehicle_column, timestamp_column = resolve_columns(
        raw, speed_column, vehicle_column, timestamp_column
    )
    result = raw.copy()
    speeds = _numeric(result, (speed_column,), "GPS speed")[:, 0]
    if speed_unit == "km/h":
        speeds = speeds / 3.6
    n = len(result)
    grams = np.zeros((n, len(POLLUTANTS)), dtype=float)
    durations = np.zeros(n, dtype=float)
    segments = np.zeros(n, dtype=np.int64)
    methods = np.full(n, "", dtype=object)
    timestamps = None
    if timestamp_column in result:
        timestamps = pd.to_datetime(result[timestamp_column], errors="raise")
        if timestamps.isna().any():
            raise ValueError("GPS timestamp contains missing values")
    elif time_mode == "timestamp":
        raise ValueError(f"timestamp mode requires column {timestamp_column!r}")

    if vehicle_column in result:
        ids = result[vehicle_column]
        if ids.isna().any() or ids.astype(str).str.strip().eq("").any():
            raise ValueError("GPS vehicle identifier contains missing/empty values")
        groups = pd.DataFrame({"vehicle": ids.to_numpy()}).groupby("vehicle", sort=False).indices.values()
    else:
        groups = [np.arange(n)]

    segment_id = 0
    for positions in groups:
        positions = np.asarray(positions, dtype=np.int64)
        if len(positions) == 0:
            continue
        if timestamps is not None:
            order = np.argsort(timestamps.iloc[positions].to_numpy(), kind="stable")
            positions = positions[order]
            delta = timestamps.iloc[positions].diff().dt.total_seconds().to_numpy()
            if np.any(delta[1:] <= 0):
                raise ValueError("Duplicate/non-increasing timestamps within one vehicle")
            if time_mode == "fixed" and not np.allclose(delta[1:], sample_seconds, rtol=0, atol=1e-6):
                raise ValueError(
                    "Irregular timestamps in fixed-sampling mode. Check sample_seconds, "
                    "resample the input, or choose --time-mode timestamp."
                )
        else:
            delta = np.full(len(positions), sample_seconds)
        if time_mode == "fixed":
            durations[positions] = sample_seconds
            starts = np.array([0, len(positions)], dtype=int)
        else:
            breaks = np.flatnonzero(delta[1:] > max_gap_seconds) + 1
            starts = np.r_[0, breaks, len(positions)]
            elapsed = np.nan_to_num(delta, nan=0.0)
            elapsed[breaks] = 0.0
            durations[positions] = elapsed

        for run_start, run_end in zip(starts[:-1], starts[1:]):
            for start in range(int(run_start), int(run_end), window_records):
                points = positions[start:min(start + window_records, int(run_end))]
                segment_id += 1
                segments[points] = segment_id
                if np.all(speeds[points] == 0.0) and not include_idle:
                    methods[points] = "stationary_window_zero"
                    continue
                try:
                    rate, method = estimate_rate(speeds[points], tables, unmatched)
                except ValueError as exc:
                    raise ValueError(f"Segment {segment_id}, input row {points[0] + 2}: {exc}") from exc
                grams[points] = durations[points, None] * rate[None, :]
                methods[points] = method
                zero_duration = points[durations[points] == 0]
                methods[zero_duration] = method + ";no_observed_interval"

    for i, pollutant in enumerate(POLLUTANTS):
        result[pollutant] = grams[:, i]
    result["speed_m_s"] = speeds
    result["emission_duration_s"] = durations
    result["emission_segment_id"] = segments
    result["emission_match"] = methods
    result["emission_time_mode"] = time_mode
    result["emission_rate_set"] = "single_supplied_rate_table"
    return result


def write_csv_atomic(frame: pd.DataFrame, destination: Path, overwrite: bool) -> None:
    if destination.exists() and not overwrite:
        raise FileExistsError(f"Output exists: {destination}; use --overwrite to replace it")
    destination.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=destination.name + ".", suffix=".tmp", dir=destination.parent)
    os.close(handle)
    try:
        frame.to_csv(temporary, index=False, encoding="utf-8-sig")
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source_group = parser.add_mutually_exclusive_group()
    source_group.add_argument("--input-dir", type=Path)
    source_group.add_argument("--input-file", type=Path)
    parser.add_argument("--output-dir", type=Path, default=Path("carbon_emission"))
    parser.add_argument("--emission-rates", type=Path, default=Path("Emissionrate.csv"))
    parser.add_argument("--bin-frequency", type=Path, default=Path("Binfrequency.csv"))
    parser.add_argument("--speed-column", default="speed")
    parser.add_argument("--speed-unit", choices=("km/h", "m/s"), default="km/h")
    parser.add_argument("--vehicle-column", default="plate_id")
    parser.add_argument("--timestamp-column", default="timestamp")
    parser.add_argument("--window-records", type=int, default=30)
    parser.add_argument("--sample-seconds", type=float, default=60.0)
    parser.add_argument("--time-mode", choices=("fixed", "timestamp"), default="fixed")
    parser.add_argument("--max-gap-seconds", type=float, default=300.0)
    parser.add_argument("--unmatched", choices=("error", "nearest"), default="error")
    parser.add_argument("--include-idle", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    parameters = {args.emission_rates.resolve(), args.bin_frequency.resolve()}
    if args.input_file is not None:
        if not args.input_file.is_file() or args.input_file.suffix.lower() != ".csv":
            parser.error(f"Input CSV does not exist: {args.input_file}")
        if args.input_file.resolve() in parameters:
            parser.error("A reference table cannot be used as the trajectory input")
        paths = [args.input_file]
    else:
        input_dir = args.input_dir or Path("GPS_Data_demo")
        if not input_dir.is_dir():
            parser.error(f"Input directory does not exist: {input_dir}")
        if input_dir.resolve() == args.output_dir.resolve():
            parser.error("Input and output directories must differ")
        paths = sorted(p for p in input_dir.iterdir()
                       if p.is_file() and p.suffix.lower() == ".csv" and p.resolve() not in parameters)
    if not paths:
        parser.error("No trajectory CSV files found (parameter tables are excluded)")
    if any((args.output_dir / source.name).resolve() == source.resolve() for source in paths):
        parser.error("An output file would overwrite its trajectory input")
    try:
        tables = EmissionTables.load(args.emission_rates, args.bin_frequency)
        LOGGER.info("Loaded %d reference distributions; using one supplied rate set", len(tables.means))
        for source in paths:
            raw = pd.read_csv(source, encoding="utf-8-sig")
            speed_column, vehicle_column, timestamp_column = resolve_columns(
                raw, args.speed_column, args.vehicle_column, args.timestamp_column
            )
            if vehicle_column not in raw:
                LOGGER.warning("%s: no %s; assuming one vehicle per file", source.name, vehicle_column)
            if args.time_mode == "fixed" and timestamp_column not in raw:
                LOGGER.warning("%s: no timestamps; assuming %.6g s per row", source.name, args.sample_seconds)
            result = calculate_emissions(
                raw, tables, speed_column=speed_column, speed_unit=args.speed_unit,
                vehicle_column=vehicle_column, timestamp_column=timestamp_column,
                window_records=args.window_records, sample_seconds=args.sample_seconds,
                time_mode=args.time_mode, max_gap_seconds=args.max_gap_seconds,
                unmatched=args.unmatched, include_idle=args.include_idle,
            )
            destination = args.output_dir / source.name
            write_csv_atomic(result, destination, args.overwrite)
            LOGGER.info("%s -> %s; rows=%d, CO2=%.6f g, matching=%s", source.name,
                        destination, len(result), result["CO2"].sum(),
                        result["emission_match"].value_counts().to_dict())
    except (ValueError, OSError, KeyError) as exc:
        parser.exit(1, f"ERROR: {exc}\n")


if __name__ == "__main__":
    main()
