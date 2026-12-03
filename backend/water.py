"""
Water the patient logs in the app, one document per entry in `water_logs`, a
collection this API owns. Private to the patient: not scored, and no clinician
route reads it.

Three rules carried over from the hydration spec:

  - Amounts are whole millilitres. The app may show litres, but adding up
    floats gives totals like 2.4999999 L.
  - The app makes an id (`client_id`, a UUID) for every entry when the user
    taps, and sends it with the entry. If a request reaches the server but its
    reply is lost (no signal), the app sends it again with the same id and
    gets the saved entry back, instead of a second 500 ml.
  - An entry can be removed only while its day is today or yesterday. Adding
    is never blocked by age, because a phone that was offline for days must
    still be able to send what was logged.

An entry's day is the local date of `logged_at` in the offset the phone sent,
the same rule as the wearable readings.

Follows backend/notes.py in importing the connection lazily, so an unreachable
MONGODB_URI surfaces as a failing request rather than an import-time crash.
"""

from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional, Tuple
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, field_validator
from pymongo.errors import DuplicateKeyError

from backend import targets
from backend.timeutil import iso_local, local_day, not_in_future, offset_minutes

COLLECTION = "water_logs"


class WaterLogIn(BaseModel):
    client_id: UUID = Field(
        description=(
            "Made by the app when the user taps, and kept for retries. Sending "
            "the same id again returns the saved entry instead of adding another."
        )
    )
    amount_ml: int = Field(ge=1, le=5000, description="Whole millilitres.")
    logged_at: AwareDatetime = Field(
        description="When the user drank it, ISO 8601 with the phone's UTC offset."
    )
    method: Optional[Literal["quick_add", "manual"]] = Field(
        default=None, description="Which control was used. Optional."
    )

    @field_validator("logged_at")
    @classmethod
    def _logged_not_in_future(cls, value: datetime) -> datetime:
        return not_in_future(value, "logged_at")


class EditWindowClosed(Exception):
    """The entry's day is before yesterday, so it can no longer be removed."""


def _collection():
    from database import db

    return db[COLLECTION]


def ensure_indexes() -> None:
    collection = _collection()
    collection.create_index([("patient_id", 1), ("client_id", 1)], unique=True)
    collection.create_index([("patient_id", 1), ("day", 1)])


def _public(doc: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "client_id": doc["client_id"],
        "amount_ml": doc["amount_ml"],
        "logged_at": iso_local(doc["logged_at"], doc.get("utc_offset_minutes", 0)),
        "date": doc["day"],
        "method": doc.get("method"),
    }


def add(patient_id: str, entry: WaterLogIn) -> Tuple[Dict[str, Any], bool]:
    """Save an entry. Returns it and whether it was new (False on a retry)."""

    doc = {
        "patient_id": patient_id,
        "client_id": str(entry.client_id),
        "amount_ml": entry.amount_ml,
        "logged_at": entry.logged_at,
        "utc_offset_minutes": offset_minutes(entry.logged_at),
        "day": local_day(entry.logged_at),
        "method": entry.method,
        "created_at": datetime.now(timezone.utc),
    }
    collection = _collection()
    try:
        collection.insert_one(doc)
        return _public(doc), True
    except DuplicateKeyError:
        saved = collection.find_one({"patient_id": patient_id, "client_id": doc["client_id"]})
        return _public(saved), False


def remove(patient_id: str, client_id: UUID) -> bool:
    """
    Delete an entry. False if there is no such entry. Raises EditWindowClosed
    when its day is before yesterday, judged in the offset it was logged with.
    """

    collection = _collection()
    query = {"patient_id": patient_id, "client_id": str(client_id)}
    doc = collection.find_one(query)
    if doc is None:
        return False

    offset = timezone(timedelta(minutes=doc.get("utc_offset_minutes", 0)))
    today = datetime.now(offset).date()
    if date.fromisoformat(doc["day"]) < today - timedelta(days=1):
        raise EditWindowClosed()

    collection.delete_one(query)
    return True


def day(patient_id: str, which: date) -> Dict[str, Any]:
    """One day's entries, newest first as the app lists them, their total, and the goal."""

    entries = [
        _public(doc)
        for doc in _collection().find(
            {"patient_id": patient_id, "day": which.isoformat()},
            sort=[("logged_at", -1)],
        )
    ]
    return {
        "date": which.isoformat(),
        "goal_ml": targets.get(patient_id).get("water_goal_ml"),
        "total_ml": sum(entry["amount_ml"] for entry in entries),
        "entries": entries,
    }


def daily(patient_id: str, start: date, end: date) -> List[Dict[str, Any]]:
    """Daily totals, oldest first. Days with no entries are left out."""

    rows = _collection().aggregate([
        {"$match": {"patient_id": patient_id, "day": {"$gte": start.isoformat(), "$lte": end.isoformat()}}},
        {"$group": {"_id": "$day", "total_ml": {"$sum": "$amount_ml"}, "entries": {"$sum": 1}}},
        {"$sort": {"_id": 1}},
    ])
    return [
        {"date": row["_id"], "total_ml": row["total_ml"], "entries": row["entries"]}
        for row in rows
    ]
