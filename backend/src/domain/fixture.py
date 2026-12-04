"""Generate sampled openings with occasional midstroke shape changes."""
import numpy as np


OPENING = np.array((2.2, 3.2, 6.0, 11.5, 20.2, 31.4, 43.2, 53.3, 61.3, 66.0, 68.7, 70.0))
ENDPOINT_VARIANTS = {
    4: (24.5, 25.5, 30.0, 41.5, 53.0, 61.0),
    9: (25.0, 27.0, 21.8, 44.0, 58.0, 64.0),
    13: (30.0, 30.8, 32.0, 47.5, 59.4, 64.8),
}


def sample_rows():
    rng = np.random.default_rng(46493)
    rows = []
    for cycle in range(15):
        angle = OPENING * rng.uniform(0.93, 1.07) + rng.uniform(-0.8, 0.8)
        if cycle in ENDPOINT_VARIANTS:
            angle[3:9] = ENDPOINT_VARIANTS[cycle]
        angle += rng.normal(0, 0.13, len(OPENING))
        rows.extend({
            "id": f"by-stroke-{cycle + 1:02d}-{frame:02d}",
            "cycle_code": f"BY-{cycle + 1:02d}", "rig": f"RIG-{cycle % 3 + 1}",
            "sample_index": frame, "angle_deg": float(round(value, 4)),
        } for frame, value in enumerate(angle))
    return rows
