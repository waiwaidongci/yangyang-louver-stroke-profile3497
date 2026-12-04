"""Prioritize distinct off-pattern clips and add representative known-good runs."""
from collections import Counter, defaultdict


def plan(records, capacity):
    anomalous = sorted(
        (row for row in records if row["review"]),
        key=lambda row: (-row["profile_distance"], row["cycle_code"], row["start_sample"], row["id"]),
    )
    nonoverlapping = []
    occupied = defaultdict(list)
    for row in anomalous:
        cycle = row["cycle_code"]
        left, right = row["start_sample"], row["end_sample"]
        if not any(st <= right and left <= end for st, end in occupied[cycle]):
            nonoverlapping.append(row)
            occupied[cycle].append((left, right))
    # Assign one normal comparison clip from each remaining cycle for verification.
    controls = {}
    for row in sorted(
        (row for row in records if row["profile_distance"] is not None and not row["review"]),
        key=lambda row: (row["profile_distance"], row["id"]),
    ):
        if row["cycle_code"] not in occupied:
            controls.setdefault(row["cycle_code"], row)

    waiting = list(nonoverlapping)
    counts = Counter()
    chosen = []
    while waiting and len(chosen) < capacity:
        index = min(range(len(waiting)), key=lambda i: counts[waiting[i]["rig"]])
        row = waiting.pop(index)
        counts[row["rig"]] += 1
        chosen.append((row, "replay_off_pattern_clip"))
    for row in list(controls.values())[:max(0, capacity - len(chosen))]:
        chosen.append((row, "replay_reference_clip"))
    items = [{
        "id": row["id"], "cycle_code": row["cycle_code"], "rig": row["rig"],
        "start_sample": row["start_sample"], "end_sample": row["end_sample"],
        "reference_cycle": row["reference_cycle"], "reference_start_sample": row["reference_start_sample"],
        "profile_distance": row["profile_distance"], "task": task,
    } for row, task in chosen]
    return {
        "items": items, "capacity_unit": "louver_replay_windows",
        "suppressed_overlapping_windows": len(anomalous) - len(nonoverlapping),
        "waiting_anomaly_windows": len(waiting), "rigs_served": len({item["rig"] for item in items}),
        "selected_reference_clips": sum(task == "replay_reference_clip" for _, task in chosen),
    }
