"""Dual-channel (主路/备路) calibration and main-path frame recovery.

A rig records one stroke with two channels at the same fixed beat.  Frames that
both channels captured on the same rig give paired readings; an affine fit maps
the backup (备路) angle onto the main (主路) angle scale.  Main frames lost in
transit are then replaced by calibrated backup predictions so the unchanged
matrix-profile scorer can rank the whole batch.

The module is pure Python/numpy so the adjudication rules can be unit tested
without PostgreSQL or HTTP.
"""
from collections import defaultdict

import numpy as np

MIN_SHARED_FRAMES = 3
ANGLE_MIN = 0.0
ANGLE_MAX = 90.0

MAIN_CHANNEL_ALIASES = {
    "main", "primary", "host", "master", "a", "1", "0",
    "main_route", "main-channel", "main_channel", "channel_main",
    "主路", "主", "主机", "一路", "主线",
}
BACKUP_CHANNEL_ALIASES = {
    "backup", "secondary", "second", "aux", "auxiliary", "slave",
    "b", "2", "1b", "backup_route", "backup-route", "backup_channel",
    "channel_backup", "备路", "备", "副路", "副", "二路", "备线",
}
CHANNEL_KEYS = ("channel", "route", "lane", "path", "feed", "camera", "video_channel")


def normalize_channel(value) -> str:
    """Return ``'main'`` or ``'backup'`` for the many spellings used by captures."""
    if value is None:
        return "main"
    text = str(value).strip().lower()
    if text in MAIN_CHANNEL_ALIASES:
        return "main"
    if text in BACKUP_CHANNEL_ALIASES:
        return "backup"
    if "backup" in text or "secondary" in text or "备" in text or "副" in text:
        return "backup"
    return "main"


def channel_of(row: dict) -> str:
    for key in CHANNEL_KEYS:
        if key in row and row[key] is not None:
            return normalize_channel(row[key])
    return "main"


def _round_angle(value: float) -> float:
    return round(float(np.clip(value, ANGLE_MIN, ANGLE_MAX)), 4)


def fit_affine(pairs) -> dict:
    """Least-squares ``main ≈ slope * backup + intercept`` with diagnostics."""
    backup = np.asarray([p[0] for p in pairs], dtype=float)
    main = np.asarray([p[1] for p in pairs], dtype=float)
    if len(pairs) < MIN_SHARED_FRAMES or np.ptp(backup) <= 1e-8:
        raise ValueError("同台架两路共同拍到的帧不足，无法校准备路角度。")
    slope, intercept = np.polyfit(backup, main, 1)
    if not (np.isfinite(slope) and np.isfinite(intercept)):
        raise ValueError("备路角度校准得到非有限参数。")
    predicted = slope * backup + intercept
    residual = main - predicted
    rmse = float(np.sqrt(np.mean(residual ** 2)))
    ss_res = float(np.sum(residual ** 2))
    ss_tot = float(np.sum((main - main.mean()) ** 2))
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 1e-12 else 0.0
    return {
        "method": "affine_least_squares",
        "slope": round(float(slope), 6),
        "intercept": round(float(intercept), 6),
        "shared_frames": int(len(pairs)),
        "rmse_deg": round(rmse, 6),
        "r2": round(float(r2), 6),
    }


def _predict(calibration: dict, backup_angle: float) -> float:
    return calibration["slope"] * float(backup_angle) + calibration["intercept"]


def repair_batch(rows: list[dict]) -> dict:
    """Build the canonical gap-free main series from channel-tagged observations.

    Existing main frames are kept verbatim (their ids stay addressable by the
    scorer); missing main frames are synthesized from calibrated backup reads.
    Raises ``ValueError`` for duplicate frames, conflicting channels or an
    unusable calibration.
    """
    main_by_frame: dict[tuple[str, int], dict] = {}
    backup_by_frame: dict[tuple[str, int], dict] = {}
    main_rig_by_cycle: dict[str, str] = {}
    backup_rig_by_cycle: dict[str, str] = {}

    for row in rows:
        cycle = row["cycle_code"]
        frame = int(row["sample_index"])
        channel = channel_of(row)
        key = (cycle, frame)
        if channel == "main":
            if key in main_by_frame:
                raise ValueError(f"主路在行程 {cycle} 帧 {frame} 存在重复记录。")
            main_by_frame[key] = row
            main_rig_by_cycle.setdefault(cycle, str(row["rig"]))
        else:
            if key in backup_by_frame:
                raise ValueError(f"备路在行程 {cycle} 帧 {frame} 存在重复记录。")
            backup_by_frame[key] = row
            backup_rig_by_cycle.setdefault(cycle, str(row["rig"]))

    if not main_by_frame:
        raise ValueError("批次中没有主路观测，无法按主路补缺。")

    # Pair frames captured by both routes of the same stroke/beat.
    pairs_by_rig: dict[str, list[tuple[float, float]]] = defaultdict(list)
    all_pairs: list[tuple[float, float]] = []
    shared_keys = sorted(set(main_by_frame) & set(backup_by_frame))
    for key in shared_keys:
        main_row = main_by_frame[key]
        backup_row = backup_by_frame[key]
        pair = (float(backup_row["angle_deg"]), float(main_row["angle_deg"]))
        rig = str(main_row["rig"])
        pairs_by_rig[rig].append(pair)
        all_pairs.append(pair)

    if len(all_pairs) < MIN_SHARED_FRAMES:
        raise ValueError(
            f"同台架两路都拍到的帧只有 {len(all_pairs)} 帧，至少需要 {MIN_SHARED_FRAMES} 帧才能校准。"
        )

    calibrations: list[dict] = []
    rig_params: dict[str, dict] = {}
    for rig, pairs in sorted(pairs_by_rig.items()):
        if len(pairs) >= MIN_SHARED_FRAMES and np.ptp([p[0] for p in pairs]) > 1e-8:
            cal = fit_affine(pairs)
            cal["rig"] = rig
            cal["scope"] = "rig"
            calibrations.append(cal)
            rig_params[rig] = cal

    global_cal = fit_affine(all_pairs)
    global_cal["rig"] = None
    global_cal["scope"] = "global"
    calibrations.append(global_cal)

    cycles = sorted({cycle for cycle, _ in main_by_frame} | {cycle for cycle, _ in backup_by_frame})
    canonical: list[dict] = []
    filled: list[dict] = []
    used_ids = {str(row["id"]) for row in rows}
    fill_seq = 0

    for cycle in cycles:
        frames = sorted({frame for c, frame in main_by_frame if c == cycle}
                        | {frame for c, frame in backup_by_frame if c == cycle})
        rig = main_rig_by_cycle.get(cycle) or backup_rig_by_cycle.get(cycle)
        if rig is None:
            raise ValueError(f"行程 {cycle} 缺少台架标识。")
        for frame in frames:
            main_row = main_by_frame.get((cycle, frame))
            if main_row is not None:
                canonical.append({
                    "id": str(main_row["id"]),
                    "cycle_code": cycle,
                    "rig": str(main_row["rig"]),
                    "sample_index": frame,
                    "angle_deg": float(main_row["angle_deg"]),
                })
                continue
            backup_row = backup_by_frame.get((cycle, frame))
            if backup_row is None:  # pragma: no cover - union guarantees presence
                continue
            cal = rig_params.get(rig, global_cal)
            calibrated = _predict(cal, float(backup_row["angle_deg"]))
            angle = _round_angle(calibrated)
            fill_seq += 1
            row_id = f"cfill-{cycle}-{frame:03d}"
            if row_id in used_ids:
                row_id = f"cfill-{cycle}-{frame:03d}-{fill_seq}"
            used_ids.add(row_id)
            canonical.append({
                "id": row_id,
                "cycle_code": cycle,
                "rig": rig,
                "sample_index": frame,
                "angle_deg": angle,
            })
            filled.append({
                "row_id": row_id,
                "cycle_code": cycle,
                "rig": rig,
                "sample_index": frame,
                "backup_id": str(backup_row["id"]),
                "backup_angle_deg": round(float(backup_row["angle_deg"]), 4),
                "calibrated_angle_deg": angle,
                "raw_prediction_deg": round(float(calibrated), 6),
                "calibration_scope": cal["scope"],
                "calibration_rig": cal.get("rig"),
            })

    canonical.sort(key=lambda row: (row["cycle_code"], row["sample_index"], row["id"]))
    return {
        "rows": canonical,
        "calibrations": calibrations,
        "filled_frames": filled,
        "stats": {
            "cycles": len(cycles),
            "main_frames": len(main_by_frame),
            "backup_frames": len(backup_by_frame),
            "shared_frames": len(shared_keys),
            "filled_frames": len(filled),
            "rigs": sorted({row["rig"] for row in canonical}),
        },
    }


def merge_main_measurements(canonical_rows: list[dict], measurements: list[dict]) -> list[dict]:
    """Replace calibrated fills (or older reads) with restored main-path actuals.

    The resulting canonical batch keeps exactly one row per ``(cycle, sample)``
    beat; supplied main actuals win at their beat.
    """
    by_key: dict[tuple[str, int], dict] = {}
    for row in canonical_rows:
        by_key[(row["cycle_code"], int(row["sample_index"]))] = dict(row)

    seen_measurement_keys = set()
    for row in measurements:
        key = (row["cycle_code"], int(row["sample_index"]))
        if key in seen_measurement_keys:
            raise ValueError(f"主路实测在行程 {row['cycle_code']} 帧 {row['sample_index']} 重复上报。")
        seen_measurement_keys.add(key)
        existing = by_key.get(key)
        if existing is not None and str(existing["id"]) == str(row["id"]):
            # Same identity re-reported: keep the canonical shape/value from actuals.
            pass
        by_key[key] = {
            "id": str(row["id"]),
            "cycle_code": row["cycle_code"],
            "rig": str(row["rig"]) if "rig" in row and row["rig"] is not None
                    else (existing or {}).get("rig"),
            "sample_index": int(row["sample_index"]),
            "angle_deg": float(row["angle_deg"]),
        }

    merged = list(by_key.values())
    ids = [row["id"] for row in merged]
    if len(set(ids)) != len(ids):
        raise ValueError("补回主路实测后批次内观测 ID 不唯一。")
    merged.sort(key=lambda row: (row["cycle_code"], row["sample_index"], row["id"]))
    return merged


def classify_segment(order: dict, latest_records: list[dict] | None) -> dict:
    """Compare a claimed segment with the newest recomputed anomaly windows.

    Returns ``stable`` / ``shifted`` / ``disappeared`` / ``pending`` together
    with the matching or nearest new anomaly window.
    """
    if latest_records is None:
        return {"state": "pending", "match": None, "candidate": None}
    cycle = order["cycle_code"]
    left, right = int(order["start_sample"]), int(order["end_sample"])
    anomalies = [r for r in latest_records if r.get("review") and r.get("cycle_code") == cycle
                 and r.get("start_sample") is not None and r.get("end_sample") is not None]
    exact = next(
        (r for r in anomalies
         if int(r["start_sample"]) == left and int(r["end_sample"]) == right),
        None,
    )
    if exact is not None:
        return {"state": "stable", "match": _segment_ref(exact), "candidate": _segment_ref(exact)}

    def overlap(r):
        return not (int(r["end_sample"]) < left or int(r["start_sample"]) > right)

    overlapping = [r for r in anomalies if overlap(r)]
    if overlapping:
        candidate = min(overlapping, key=lambda r: (
            abs(int(r["start_sample"]) - left) + abs(int(r["end_sample"]) - right),
            r["id"],
        ))
        return {"state": "shifted", "match": None, "candidate": _segment_ref(candidate)}
    if anomalies:
        candidate = min(anomalies, key=lambda r: (abs(int(r["start_sample"]) - left), r["id"]))
        return {"state": "shifted", "match": None, "candidate": _segment_ref(candidate)}
    return {"state": "disappeared", "match": None, "candidate": None}


def _segment_ref(record: dict) -> dict:
    return {
        "id": record["id"],
        "cycle_code": record["cycle_code"],
        "rig": record["rig"],
        "start_sample": record["start_sample"],
        "end_sample": record["end_sample"],
        "profile_distance": record.get("profile_distance"),
    }
