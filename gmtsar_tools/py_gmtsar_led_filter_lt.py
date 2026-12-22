#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Smooth one GMTSAR LED orbit with a robust position–velocity B-spline fit.

The original positional command-line interface is preserved::

    python py_gmtsar_led_filter_lt.py input.LED output.LED [degree] [seg_seconds] [report.txt]

Positions and measured velocities constrain the same spline.  Final velocities
are the analytic derivative of the fitted position spline, so the output state
vectors remain internally consistent.  Huber IRLS downweights isolated noisy
epochs and rejects extreme outliers.  No package other than NumPy is required.

provided by wafeng, @SYSU, Guangzhou, 2026/07/01

"""

from __future__ import annotations

import argparse
import math
import os
import sys
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import numpy as np

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


# =============================================================================
# GMTSAR LED ASCII I/O
# =============================================================================


def calendar_to_absolute(year: int, day: int, sec: float) -> float:
    """Convert GMTSAR year/day-of-year/second-of-day to continuous Unix seconds."""
    value = datetime(int(year), 1, 1, tzinfo=timezone.utc) + timedelta(
        days=int(day) - 1, seconds=float(sec)
    )
    return (value - EPOCH).total_seconds()


def absolute_to_calendar(value: float) -> Tuple[int, int, float]:
    """Convert continuous Unix seconds back to the GMTSAR calendar fields."""
    epoch = EPOCH + timedelta(seconds=float(value))
    sec = (
        epoch.hour * 3600.0 + epoch.minute * 60.0 + epoch.second
        + epoch.microsecond / 1.0e6
    )
    return epoch.year, epoch.timetuple().tm_yday, sec


@dataclass
class StateVector:
    year: int
    day: int
    sec: float
    x: float
    y: float
    z: float
    x_v: float
    y_v: float
    z_v: float

    def get_timestamp(self) -> float:
        """Return an absolute timestamp; unlike sec-of-day this works past midnight."""
        return calendar_to_absolute(self.year, self.day, self.sec)

    def to_line(self) -> str:
        return (
            f"{self.year:4d} {self.day:3d} {self.sec:.6f} "
            f"{self.x:.6f} {self.y:.6f} {self.z:.6f} "
            f"{self.x_v:.6f} {self.y_v:.6f} {self.z_v:.6f}"
        )


def atomic_write_text(filename: Path, text: str) -> None:
    """Write beside the destination and replace it only after a complete write."""
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{filename.name}.", suffix=".tmp", dir=str(filename.parent)
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, filename)
    except Exception:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise


class LEDFile:
    """Read and write the five-column-header GMTSAR LED representation."""

    def __init__(self, filename: str):
        self.filename = filename
        self.header_line = ""
        self.number_of_sv = 0
        self.start_year = 0
        self.start_day = 0
        self.start_sec = 0.0
        self.time_interval = 0.0
        self.state_vectors: List[StateVector] = []
        self._read_file()

    def _read_file(self) -> None:
        with open(self.filename, "r", encoding="utf-8") as stream:
            lines = [line.strip() for line in stream if line.strip()]
        if not lines:
            raise ValueError(f"empty LED file: {self.filename}")

        self.header_line = lines[0]
        header = self.header_line.split()
        if len(header) < 5:
            raise ValueError("LED header must be: n year day start_sec dt")
        self.number_of_sv = int(header[0])
        self.start_year, self.start_day = int(header[1]), int(header[2])
        self.start_sec, self.time_interval = float(header[3]), float(header[4])

        for line_number, line in enumerate(lines[1:], start=2):
            parts = line.split()
            if len(parts) < 9:
                raise ValueError(
                    f"{self.filename}:{line_number}: state vector has fewer than 9 columns"
                )
            values = [float(item) for item in parts[:9]]
            if not np.all(np.isfinite(values)):
                raise ValueError(f"{self.filename}:{line_number}: non-finite value")
            self.state_vectors.append(
                StateVector(
                    int(values[0]), int(values[1]), values[2],
                    values[3], values[4], values[5],
                    values[6], values[7], values[8],
                )
            )

        if len(self.state_vectors) != self.number_of_sv:
            print(
                f"Warning: header declares {self.number_of_sv} vectors, "
                f"read {len(self.state_vectors)}; using the actual count."
            )
            self.number_of_sv = len(self.state_vectors)
        if self.number_of_sv == 0:
            raise ValueError("LED contains no state vectors")
        times = np.asarray([sv.get_timestamp() for sv in self.state_vectors])
        if np.any(np.diff(times) <= 0.0):
            raise ValueError("state-vector times must be strictly increasing")

    def write_file(self, filename: str) -> None:
        header = (
            f"{self.number_of_sv} {self.start_year} {self.start_day} "
            f"{self.start_sec:.6f} {self.time_interval:.6f}\n"
        )
        body = "".join(sv.to_line() + "\n" for sv in self.state_vectors)
        atomic_write_text(Path(filename), header + body)

    def get_times(self) -> np.ndarray:
        """Return continuous seconds relative to the first epoch."""
        absolute = np.asarray([sv.get_timestamp() for sv in self.state_vectors])
        return absolute - absolute[0]

    def get_positions(self) -> np.ndarray:
        return np.asarray([[sv.x, sv.y, sv.z] for sv in self.state_vectors])

    def get_velocities(self) -> np.ndarray:
        return np.asarray([[sv.x_v, sv.y_v, sv.z_v] for sv in self.state_vectors])

    def set_positions(self, positions: np.ndarray) -> None:
        for sv, position in zip(self.state_vectors, positions):
            sv.x, sv.y, sv.z = (float(value) for value in position)

    def set_velocities(self, velocities: np.ndarray) -> None:
        for sv, velocity in zip(self.state_vectors, velocities):
            sv.x_v, sv.y_v, sv.z_v = (float(value) for value in velocity)

    def __len__(self) -> int:
        return len(self.state_vectors)


# =============================================================================
# Clamped B-spline and robust joint fit
# =============================================================================


def build_knots(t0: float, t1: float, nseg: int, degree: int) -> np.ndarray:
    interior = np.linspace(t0, t1, nseg + 1)[1:-1]
    return np.concatenate(
        (np.repeat(t0, degree + 1), interior, np.repeat(t1, degree + 1))
    )


def basis_row(knots: np.ndarray, nctrl: int, degree: int, value: float) -> np.ndarray:
    """Cox–de Boor recursion, including the clamped right endpoint."""
    last = knots[-1]
    m = len(knots) - 1
    basis = np.zeros(m, dtype=float)
    for i in range(m):
        if (knots[i] <= value < knots[i + 1]) or (
            value >= last and knots[i] < last and knots[i + 1] >= last
        ):
            basis[i] = 1.0
    for current_degree in range(1, degree + 1):
        for i in range(m - current_degree):
            left = right = 0.0
            den_left = knots[i + current_degree] - knots[i]
            den_right = knots[i + current_degree + 1] - knots[i + 1]
            if den_left > 0.0:
                left = (value - knots[i]) / den_left * basis[i]
            if den_right > 0.0:
                right = (
                    (knots[i + current_degree + 1] - value)
                    / den_right * basis[i + 1]
                )
            basis[i] = left + right
    return basis[:nctrl]


def basis_matrix(
    knots: np.ndarray, nctrl: int, degree: int, times: np.ndarray
) -> np.ndarray:
    return np.asarray([basis_row(knots, nctrl, degree, float(t)) for t in times])


@dataclass
class Spline:
    knots: np.ndarray
    degree: int
    coefficients: np.ndarray
    origin: np.ndarray

    def evaluate(self, times: np.ndarray, derivative: int = 0) -> np.ndarray:
        times = np.atleast_1d(np.asarray(times, dtype=float))
        knots = self.knots.copy()
        degree = self.degree
        coefficients = self.coefficients.copy()
        if derivative < 0 or derivative > degree:
            raise ValueError("unsupported spline derivative order")
        for _ in range(derivative):
            count = len(coefficients) - 1
            denominator = np.asarray(
                [knots[i + degree + 1] - knots[i + 1] for i in range(count)]
            )
            if np.any(denominator <= 0.0):
                raise ValueError("invalid knot interval during differentiation")
            coefficients = (
                degree * np.diff(coefficients, axis=0) / denominator[:, None]
            )
            knots = knots[1:-1]
            degree -= 1
        design = basis_matrix(knots, len(coefficients), degree, times)
        result = design @ coefficients
        if derivative == 0:
            result = result + self.origin
        return result


def evaluate_with_taylor(
    spline: Spline, times: np.ndarray
) -> Tuple[np.ndarray, np.ndarray]:
    """Evaluate inside the fitted arc and use constant-acceleration Taylor extension outside.

    B-spline basis functions are undefined beyond their clamped knot domain.  A
    second-order endpoint model provides short, dynamically coherent extension:
    r = r0 + v0*dt + a0*dt^2/2 and v = v0 + a0*dt.
    """
    times = np.atleast_1d(np.asarray(times, dtype=float))
    t0, t1 = float(spline.knots[0]), float(spline.knots[-1])
    position = np.zeros((len(times), 3), dtype=float)
    velocity = np.zeros((len(times), 3), dtype=float)
    inside = (times >= t0) & (times <= t1)
    if np.any(inside):
        position[inside] = spline.evaluate(times[inside])
        velocity[inside] = spline.evaluate(times[inside], derivative=1)

    for mask, endpoint in ((times < t0, t0), (times > t1, t1)):
        if not np.any(mask):
            continue
        epoch = np.asarray([endpoint])
        endpoint_position = spline.evaluate(epoch)[0]
        endpoint_velocity = spline.evaluate(epoch, derivative=1)[0]
        if spline.degree >= 2:
            acceleration = spline.evaluate(epoch, derivative=2)[0]
        else:
            acceleration = np.zeros(3, dtype=float)
        delta = times[mask] - endpoint
        position[mask] = (
            endpoint_position + delta[:, None] * endpoint_velocity
            + 0.5 * delta[:, None] ** 2 * acceleration
        )
        velocity[mask] = endpoint_velocity + delta[:, None] * acceleration
    return position, velocity


def make_output_times(
    times: np.ndarray, extend_seconds: float
) -> Tuple[np.ndarray, float, int]:
    """Keep original epochs and prepend/append a uniform GMTSAR-compatible grid."""
    if not np.isfinite(extend_seconds) or extend_seconds < 0.0:
        raise ValueError("extend_seconds must be a finite value >= 0")
    differences = np.diff(times)
    step = float(np.median(differences))
    tolerance = max(1.0e-6, step * 1.0e-6)
    if step <= 0.0 or not np.allclose(differences, step, atol=tolerance, rtol=0.0):
        raise ValueError("extension requires uniformly sampled input state vectors")
    if extend_seconds == 0.0:
        return times.copy(), step, 0
    count_each_side = max(1, int(math.ceil(extend_seconds / step - 1.0e-12)))
    output = times[0] + step * np.arange(
        -count_each_side, len(times) + count_each_side, dtype=float
    )
    return output, step, count_each_side


def component_stats(residual: np.ndarray) -> Dict[str, object]:
    return {
        "component_rms": np.sqrt(np.mean(residual**2, axis=0)),
        "component_max_abs": np.max(np.abs(residual), axis=0),
        "vector_rms": float(np.sqrt(np.mean(np.sum(residual**2, axis=1)))),
        "vector_max": float(np.max(np.linalg.norm(residual, axis=1))),
    }


def huber_weights(residual: np.ndarray, sigma: float, huber: float) -> np.ndarray:
    normalized = np.linalg.norm(residual, axis=1) / sigma
    robust_scale = max(1.0, 1.4826 * float(np.median(normalized)))
    scaled = normalized / robust_scale
    weights = np.ones(len(scaled), dtype=float)
    mask = scaled > huber
    weights[mask] = huber / scaled[mask]
    # Extreme endpoints otherwise retain a linear influence under Huber loss.
    weights[scaled > 3.0 * huber] = 0.0
    return weights


def fit_spline(
    position: np.ndarray,
    velocity: np.ndarray,
    times: np.ndarray,
    degree: int = 5,
    seg_seconds: float = 120.0,
    sigma_position: float = 1.0,
    sigma_velocity: float = 0.1,
    huber: float = 2.5,
    iterations: int = 8,
) -> Tuple[Spline, Dict[str, object]]:
    """Fit all three ECEF components with shared position/velocity epoch weights."""
    if not 1 <= degree <= 9:
        raise ValueError("degree must be between 1 and 9")
    if min(sigma_position, sigma_velocity, seg_seconds, huber) <= 0.0:
        raise ValueError("seg_seconds, sigmas and huber must be positive")
    if iterations < 1:
        raise ValueError("iterations must be at least 1")
    if not (
        np.all(np.isfinite(position))
        and np.all(np.isfinite(velocity))
        and np.all(np.isfinite(times))
    ):
        raise ValueError("fit input contains NaN or Inf")

    t0, t1 = float(times[0]), float(times[-1])
    span = t1 - t0
    if span <= 0.0 or np.any(np.diff(times) <= 0.0):
        raise ValueError("fit times must be strictly increasing")
    nseg = max(1, int(math.floor(span / seg_seconds + 0.5)))
    nctrl = nseg + degree
    if len(times) < nctrl + 2:
        nseg = max(1, len(times) - degree - 2)
        nctrl = nseg + degree
    if len(times) < nctrl + 2:
        raise ValueError("too few state vectors for the selected spline degree")

    knots = build_knots(t0, t1, nseg, degree)
    pos_design = basis_matrix(knots, nctrl, degree, times)
    origin = np.mean(position, axis=0)

    # Construct velocity design directly from the original control coefficients.
    vel_knots = knots[1:-1]
    vel_degree = degree - 1
    vel_basis = basis_matrix(vel_knots, nctrl - 1, vel_degree, times)
    denominator = np.asarray(
        [knots[i + degree + 1] - knots[i + 1] for i in range(nctrl - 1)]
    )
    difference = np.zeros((nctrl - 1, nctrl), dtype=float)
    for i in range(nctrl - 1):
        difference[i, i] = -degree / denominator[i]
        difference[i, i + 1] = degree / denominator[i]
    vel_design = vel_basis @ difference

    design = np.vstack((pos_design / sigma_position, vel_design / sigma_velocity))
    observations = np.vstack(
        ((position - origin) / sigma_position, velocity / sigma_velocity)
    )
    weights = np.ones(2 * len(times), dtype=float)

    # Reduce the leverage of low-quality LED endpoints during initialization only.
    edge_trim = min(10, max(1, len(times) // 10))
    initial_weights = np.ones(2 * len(times), dtype=float)
    initial_weights[:edge_trim] = 0.0
    initial_weights[len(times) - edge_trim : len(times)] = 0.0
    initial_weights[len(times) : len(times) + edge_trim] = 0.0
    initial_weights[-edge_trim:] = 0.0
    root = np.sqrt(initial_weights)[:, None]
    coefficients = np.linalg.lstsq(design * root, observations * root, rcond=None)[0]

    for _ in range(iterations):
        pos_residual = position - (pos_design @ coefficients + origin)
        vel_residual = velocity - vel_design @ coefficients
        new_weights = np.concatenate(
            (
                huber_weights(pos_residual, sigma_position, huber),
                huber_weights(vel_residual, sigma_velocity, huber),
            )
        )
        weighted = np.sqrt(new_weights)[:, None]
        new_coefficients = np.linalg.lstsq(
            design * weighted, observations * weighted, rcond=None
        )[0]
        converged = (
            np.max(np.abs(new_weights - weights)) < 1.0e-4
            and np.max(np.abs(new_coefficients - coefficients)) < 1.0e-6
        )
        weights, coefficients = new_weights, new_coefficients
        if converged:
            break

    spline = Spline(knots, degree, coefficients, origin)
    fitted_position = spline.evaluate(times)
    fitted_velocity = spline.evaluate(times, derivative=1)
    position_weights = weights[: len(times)]
    velocity_weights = weights[len(times) :]
    position_inliers = position_weights > 0.1
    velocity_inliers = velocity_weights > 0.1
    if min(np.sum(position_inliers), np.sum(velocity_inliers)) < nctrl:
        raise ValueError("too few effective epochs after robust screening")

    diagnostics: Dict[str, object] = {
        "segments": nseg,
        "control_points": nctrl,
        "initial_edge_trim_per_side": edge_trim,
        "position_weights": position_weights,
        "velocity_weights": velocity_weights,
        "position_residual": component_stats(position - fitted_position),
        "velocity_residual": component_stats(velocity - fitted_velocity),
        "position_inlier_residual": component_stats(
            (position - fitted_position)[position_inliers]
        ),
        "velocity_inlier_residual": component_stats(
            (velocity - fitted_velocity)[velocity_inliers]
        ),
        "position_inlier_epochs": int(np.sum(position_inliers)),
        "velocity_inlier_epochs": int(np.sum(velocity_inliers)),
        "downweighted_position_epochs": int(np.sum(position_weights < 0.999)),
        "downweighted_velocity_epochs": int(np.sum(velocity_weights < 0.999)),
        "rejected_position_epochs": int(np.sum(position_weights == 0.0)),
        "rejected_velocity_epochs": int(np.sum(velocity_weights == 0.0)),
    }
    return spline, diagnostics


# =============================================================================
# Public filtering entry point
# =============================================================================


def filter_orbit(
    input_led: str,
    output_led: str,
    degree: int = 5,
    seg_seconds: float = 120.0,
    report: Optional[str] = None,
    sigma_position: float = 1.0,
    sigma_velocity: float = 0.1,
    huber: float = 2.5,
    iterations: int = 8,
    extend_seconds: float = 0.0,
) -> bool:
    """Smooth one LED and optionally extend both ends with endpoint Taylor models."""
    started = time.time()
    try:
        led = LEDFile(input_led)
        n_input = len(led)
        if n_input < degree + 3:
            raise ValueError(
                f"only {n_input} vectors; degree {degree} needs at least {degree + 3}"
            )
        times = led.get_times()
        positions = led.get_positions()
        velocities = led.get_velocities()
        spline, diagnostics = fit_spline(
            positions, velocities, times, degree, seg_seconds,
            sigma_position, sigma_velocity, huber, iterations,
        )
        new_positions = spline.evaluate(times)
        new_velocities = spline.evaluate(times, derivative=1)
        if extend_seconds == 0.0:
            output_times = times.copy()
            output_step = led.time_interval
            extension_points = 0
            output_positions, output_velocities = new_positions, new_velocities
        else:
            output_times, output_step, extension_points = make_output_times(
                times, extend_seconds
            )
            output_positions, output_velocities = evaluate_with_taylor(
                spline, output_times
            )
        if not np.all(np.isfinite(output_positions)) or not np.all(np.isfinite(output_velocities)):
            raise ValueError("output contains NaN or Inf")
        input_start_absolute = led.state_vectors[0].get_timestamp()
    except Exception as error:
        print(f"py_gmtsar_led_filter_lt: {error}")
        return False

    span = float(times[-1] - times[0])
    nseg = int(diagnostics["segments"])
    nctrl = int(diagnostics["control_points"])
    print(f"{n_input} state vectors, continuous span {span:.3f} s")
    print(
        f"degree-{degree} spline: {nseg} segment(s), {nctrl} control points; "
        f"position/velocity joint IRLS"
    )
    print(
        f"effective epochs: position {diagnostics['position_inlier_epochs']}/{n_input}, "
        f"velocity {diagnostics['velocity_inlier_epochs']}/{n_input}; "
        f"rejected: position {diagnostics['rejected_position_epochs']}, "
        f"velocity {diagnostics['rejected_velocity_epochs']}"
    )
    if extension_points:
        print(
            f"Taylor extension: {extension_points} point(s) per side, "
            f"{extension_points * output_step:.3f} s per side, "
            f"output {len(output_times)} vectors at {output_step:.6f} s spacing"
        )

    names = ("X", "Y", "Z")
    for label, key in (("all epochs", "position_residual"), ("effective epochs", "position_inlier_residual")):
        pos_stats = diagnostics[key]
        vel_key = key.replace("position", "velocity")
        vel_stats = diagnostics[vel_key]
        print(f"\nunfiltered minus filtered ({label}):")
        print("  comp   pos RMS (m)   pos max (m)   vel RMS (m/s)   vel max (m/s)")
        for component in range(3):
            print(
                f"   {names[component]}   {pos_stats['component_rms'][component]:11.4f}   "
                f"{pos_stats['component_max_abs'][component]:11.4f}   "
                f"{vel_stats['component_rms'][component]:13.5f}   "
                f"{vel_stats['component_max_abs'][component]:13.5f}"
            )
        print(
            f"  3D residual RMS: position {pos_stats['vector_rms']:.4f} m, "
            f"velocity {vel_stats['vector_rms']:.5f} m/s"
        )

    try:
        if extension_points:
            calendar = [
                absolute_to_calendar(input_start_absolute + value)
                for value in output_times
            ]
            led.state_vectors = [
                StateVector(
                    year, day, sec,
                    float(position[0]), float(position[1]), float(position[2]),
                    float(velocity[0]), float(velocity[1]), float(velocity[2]),
                )
                for (year, day, sec), position, velocity in zip(
                    calendar, output_positions, output_velocities
                )
            ]
            led.number_of_sv = len(led.state_vectors)
            led.start_year, led.start_day, led.start_sec = calendar[0]
            led.time_interval = output_step
        else:
            led.set_positions(output_positions)
            led.set_velocities(output_velocities)
        led.write_file(output_led)
        print(f"\nfiltered LED written: {output_led}")

        if report:
            lines = [
                "# py_gmtsar_led_filter_lt report — unfiltered minus filtered",
                f"# degree={degree} segments={nseg} control_points={nctrl} "
                f"vectors={n_input} span_s={span:.6f}",
                f"# sigma_position_m={sigma_position} sigma_velocity_ms={sigma_velocity} "
                f"huber={huber} iterations={iterations}",
                f"# extend_seconds={extend_seconds} extension_points_per_side={extension_points} "
                f"output_vectors={len(output_times)}",
                f"# effective_position_epochs={diagnostics['position_inlier_epochs']} "
                f"effective_velocity_epochs={diagnostics['velocity_inlier_epochs']}",
                "# t_rel_s  dX_m  dY_m  dZ_m  dVX_ms  dVY_ms  dVZ_ms",
            ]
            pos_residual = positions - new_positions
            vel_residual = velocities - new_velocities
            for index in range(n_input):
                lines.append(
                    f"{times[index]:.6f} "
                    + " ".join(f"{value:.6f}" for value in pos_residual[index])
                    + " "
                    + " ".join(f"{value:.6f}" for value in vel_residual[index])
                )
            atomic_write_text(Path(report), "\n".join(lines) + "\n")
            print(f"residual report written: {report}")
    except Exception as error:
        print(f"py_gmtsar_led_filter_lt: cannot write output: {error}")
        return False

    print(f"time elapsed {(time.time() - started):.2f} s")
    return True


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Robust position–velocity B-spline smoothing for one GMTSAR LED file."
    )
    parser.add_argument("input_led", help="input LED")
    parser.add_argument("output_led", help="output LED; may equal input for atomic in-place smoothing")
    parser.add_argument("degree", nargs="?", type=int, default=5, help="spline degree (default: 5)")
    parser.add_argument("seg_seconds", nargs="?", type=float, default=120.0, help="segment length in seconds (default: 120)")
    parser.add_argument("report", nargs="?", default=None, help="optional residual report")
    parser.add_argument("--sigma-position", type=float, default=1.0, help="position scale in m (default: 1.0)")
    parser.add_argument("--sigma-velocity", type=float, default=0.1, help="velocity scale in m/s (default: 0.1)")
    parser.add_argument("--huber", type=float, default=2.5, help="Huber threshold (default: 2.5)")
    parser.add_argument("--iterations", type=int, default=8, help="maximum IRLS iterations (default: 8)")
    parser.add_argument(
        "--extend-seconds", type=float, default=0.0,
        help="Taylor-extend both ends by this many seconds (default: 0)",
    )
    return parser


def main() -> None:
    args = build_parser().parse_args()
    success = filter_orbit(
        args.input_led, args.output_led, args.degree, args.seg_seconds, args.report,
        sigma_position=args.sigma_position,
        sigma_velocity=args.sigma_velocity,
        huber=args.huber,
        iterations=args.iterations,
        extend_seconds=args.extend_seconds,
    )
    sys.exit(0 if success else 1)


if __name__ == "__main__":
    main()
