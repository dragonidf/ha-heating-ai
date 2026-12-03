"""Spawn-safe numerical worker. No HA state, callbacks or command authority."""
from __future__ import annotations

from pathlib import Path
import time
import traceback


def calculate(kind, job_id, inputs, options):
    # The release builder verifies these pure algorithms against V1 source.
    from .native_engine.heating_stability import background_plan_worker, recommend_power

    started = time.monotonic()
    try:
        algorithm = {"plan": background_plan_worker, "power_advice": recommend_power}[kind]
        result = algorithm(*inputs, **options)
        return dict(kind=kind, id=job_id, result=result,
                    seconds=time.monotonic()-started)
    except Exception as exc:
        frames = [f'{Path(f.filename).name}:{f.lineno}:{f.name}'
                  for f in traceback.extract_tb(exc.__traceback__, limit=-8)]
        return dict(kind=kind, id=job_id, error=str(exc),
                    error_type=type(exc).__name__, error_frames=frames,
                    seconds=time.monotonic()-started)
