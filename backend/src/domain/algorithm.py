"""Join local z-normalized window shapes to examples from other strokes."""
from collections import defaultdict
from dataclasses import dataclass

import numpy as np
from scipy.spatial.distance import cdist

from src.domain.numeric import number


REFERENCE_LIMIT = 480
SEED = 71143


@dataclass(frozen=True)
class Window:
    source_idx: int
    first: int
    last: int
    cycle: str


def extract(rows, width):
    cycles = defaultdict(list)
    for index, row in enumerate(rows):
        cycles[row["cycle_code"]].append((index, row))
    windows, readings = [], []
    for cycle, samples in sorted(cycles.items()):
        samples.sort(key=lambda data: data[1]["sample_index"])
        rig_count = len({row["rig"] for _, row in samples})
        frames = [row["sample_index"] for _, row in samples]
        if rig_count != 1 or any(right != left + 1 for left, right in zip(frames, frames[1:])):
            raise ValueError("Each stroke must belong to one rig and have gap-free, unique sample indices.")
        if len(frames) < width:
            raise ValueError("Every stroke must supply at least one complete comparison window.")
        reader = [row["angle_deg"] for _, row in samples]
        for i in range(len(frames) - width + 1):
            windows.append(Window(samples[i][0], frames[i], frames[i + width - 1], cycle))
            readings.append(reader[i:i + width])
    raw = np.asarray(readings, dtype=float)
    standard_deviation = raw.std(axis=1, keepdims=True)
    shapes = np.divide(
        raw - raw.mean(axis=1, keepdims=True), standard_deviation,
        out=np.zeros_like(raw), where=standard_deviation > 1e-8,
    )
    return windows, shapes, len(cycles)


def evaluate(rows, params):
    width = params.window_samples
    windows, shapes, cycle_count = extract(rows, width)
    if cycle_count < 4 or np.count_nonzero(np.ptp(shapes, axis=1) > 1e-8) < 4:
        raise ValueError("Capture at least four independent strokes with changing angles.")
    cycles = np.asarray([window.cycle for window in windows])
    ordered = sorted(set(cycles))
    permuted = np.random.default_rng(SEED).permutation(ordered)
    holdout = np.isin(cycles, permuted[::5])
    eligible = np.flatnonzero(~holdout)
    refs = eligible[np.linspace(0, len(eligible) - 1, min(len(eligible), REFERENCE_LIMIT), dtype=int)]
    if len(set(cycles[refs])) < 2 or not np.any(holdout):
        raise ValueError("Insufficient reference strokes and independent holdout windows.")
    candidates = cdist(shapes, shapes[refs]) / np.sqrt(width)
    candidates[cycles[:, None] == cycles[refs][None, :]] = np.inf
    initial_distances = candidates.min(axis=1)
    cutoff = max(0.15, float(np.quantile(initial_distances[~holdout], 0.90) * 1.40))
    trusted = initial_distances[refs] <= cutoff
    if len(set(cycles[refs[trusted]])) < 2:
        raise ValueError("Too few routine reference strokes remain after the preliminary comparison.")
    candidates[:, ~trusted] = np.inf
    best_col = candidates.argmin(axis=1)
    nearest = refs[best_col]
    distances = candidates.min(axis=1)
    matched = {window.source_idx: i for i, window in enumerate(windows)}
    records = []
    for index, row in enumerate(rows):
        match = matched.get(index)
        window = windows[match] if match is not None else None
        reference = windows[nearest[match]] if match is not None else None
        records.append({
            "id": row["id"], "cycle_code": row["cycle_code"], "rig": row["rig"],
            "start_sample": row["sample_index"], "end_sample": window.last if window else None,
            "reference_cycle": reference.cycle if reference else None,
            "reference_start_sample": reference.first if reference else None,
            "profile_distance": number(distances[match]) if match is not None else None,
            "review": bool(match is not None and distances[match] > cutoff),
        })
    return {
        "metrics": {
            "holdout_supported_windows": number(np.mean(distances[holdout] <= cutoff)),
            "holdout_p90_profile_distance": number(np.quantile(distances[holdout], 0.9)),
            "profile_windows": len(windows),
        },
        "diagnostics": {
            "seed": SEED, "cycles": cycle_count, "fitting_reference_windows": len(refs),
            "trusted_reference_windows": int(trusted.sum()), "holdout_windows": int(holdout.sum()), "window_samples": width,
            "review_cutoff": number(cutoff), "distance": "z_normalized_euclidean_per_sqrt_window",
        },
        "records": records,
    }
