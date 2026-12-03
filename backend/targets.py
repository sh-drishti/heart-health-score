"""
The patient's own daily targets, one document per patient in `user_targets`.

The water goal and the activity goals on the Workout screen. Calorie-intake
and macro targets join them when food logging is built.

The patient sets their own goal. Open question for the team: heart failure
patients are often told to drink at most 1.5–2 L a day, so a goal (and any
reminder to reach it) may need a clinician-set ceiling. Until that is decided
the range below only rules out typing mistakes.
"""

from datetime import datetime, timezone
from typing import Any, Dict, Optional

from pydantic import BaseModel, Field

from backend.timeutil import iso_utc

COLLECTION = "user_targets"
FIELDS = ("water_goal_ml", "steps_goal", "active_minutes_goal", "active_calories_goal_kcal")


class TargetsPatch(BaseModel):
    """Send only what changes. null clears a target. Every goal is per day."""

    water_goal_ml: Optional[int] = Field(default=None, ge=250, le=10000, description="Whole millilitres.")
    steps_goal: Optional[int] = Field(default=None, ge=100, le=100_000)
    active_minutes_goal: Optional[int] = Field(default=None, ge=1, le=1440)
    active_calories_goal_kcal: Optional[int] = Field(
        default=None, ge=10, le=10_000, description="Kilocalories burned by activity."
    )


def _collection():
    from database import db

    return db[COLLECTION]


def ensure_indexes() -> None:
    _collection().create_index("patient_id", unique=True)


def get(patient_id: str) -> Dict[str, Any]:
    """Every target, null where none is set."""

    doc = _collection().find_one({"patient_id": patient_id}) or {}
    out: Dict[str, Any] = {name: doc.get(name) for name in FIELDS}
    out["updated_at"] = iso_utc(doc["updated_at"]) if doc.get("updated_at") else None
    return out


def update(patient_id: str, patch: TargetsPatch) -> Dict[str, Any]:
    changes = patch.model_dump(exclude_unset=True)
    if changes:
        _collection().update_one(
            {"patient_id": patient_id},
            {"$set": {**changes, "updated_at": datetime.now(timezone.utc)}},
            upsert=True,
        )
    return get(patient_id)
