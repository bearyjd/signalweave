"""Ready-made zone shapes for the dashboard's zone editor (camera-setup-4).

A closed list: a preset is a fixed name and a fixed polygon (x, y in 0..1 of the image), a starting point the operator
places and then adjusts to the real scene. They are design judgement, not a measurement of any camera. The names follow
the zone rule (`privacy.ZONE`), so a preset name is never free text; zones an operator draws themselves keep the
existing rule. The edge checks every zone again on its own, exactly as for a hand-drawn one.
"""
from __future__ import annotations

# name -> corners [[x, y], ...]; a plain lower-front driveway strip, a door-side porch, and so on.
ZONE_PRESETS: dict[str, list[list[float]]] = {
    "Driveway": [[0.15, 0.55], [0.85, 0.55], [0.95, 0.95], [0.05, 0.95]],
    "Porch": [[0.55, 0.30], [0.95, 0.30], [0.95, 0.80], [0.55, 0.80]],
    "Yard": [[0.05, 0.40], [0.50, 0.40], [0.50, 0.95], [0.05, 0.95]],
    "Street edge": [[0.05, 0.05], [0.95, 0.05], [0.95, 0.30], [0.05, 0.30]],
    "Gate": [[0.40, 0.35], [0.60, 0.35], [0.60, 0.75], [0.40, 0.75]],
}
