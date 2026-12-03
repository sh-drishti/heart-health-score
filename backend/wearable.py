"""
Health readings the mobile app reads from Health Connect (Android) or HealthKit
(iOS): steps, heart rate, resting heart rate, sleep and blood pressure.

The backend never talks to Health Connect or HealthKit. The app reads them on
the phone and sends what it read. This data is the patient's own: it is not
scored, and no clinician route reads it.

One document per reading in `wearable_readings`, a collection this API owns.
The backend does not care how often the app syncs or how it groups what it
sends. Every reading carries its own time, so syncing hourly, daily, on app
open, or a week's backlog at once all store the same thing. How often to sync
is the app's decision and can change without a backend change.

Reading types, each the shape Health Connect itself keeps:

  steps, active_calories, total_calories, distance
                      one total per day: `date`, the amount, and `as_of`, the
                      time the app read it. The phone works the total out with
                      Health Connect's own aggregate (which also stops a phone
                      and a watch counting the same walk twice), so the backend
                      never adds anything up.
  heart_rate          one sample (`time`), or a summary of a period
                      (`start`, `end`) with its average and optional min/max
  resting_heart_rate  `time` and bpm
  blood_pressure      `time`, systolic and diastolic
  sleep               a session (`start`, `end`), optionally with the minutes
                      actually asleep and the minutes in each sleep stage

Sending a reading again:

  Each reading has an identity: the day for a daily total, the time for a point
  reading, the start for a sleep session or heart-rate period. Sent again, it
  replaces the saved one unless the saved one is newer (a later `as_of` or
  `end`). So a blood pressure reading sent twice is stored once, today's
  totals move forward as they grow, and an older copy delivered late cannot
  move them back.

Which day a reading belongs to:

  Daily totals say their `date`. Everything else belongs to the local date of its
  time or start, in the offset the phone sent with it, except sleep, which
  belongs to the day the session *ended*: last night's sleep counts for today.

Follows backend/notes.py in importing the connection lazily, so an unreachable
MONGODB_URI surfaces as a failing request rather than an import-time crash.
"""

from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Any, Dict, List, Literal, Optional, Union

from pydantic import (
    AwareDatetime,
    BaseModel,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)
from pymongo import UpdateOne

from backend.timeutil import iso_local, local_day, not_in_future, offset_minutes

COLLECTION = "wearable_readings"

# Per request, not per day: a big backlog is simply sent in several requests.
MAX_READINGS_PER_SYNC = 2000
# A period longer than a day cannot be filed under one day.
MAX_PERIOD = timedelta(hours=24)

# One total per local day, read with Health Connect's aggregate.
DAILY_TOTALS = ("steps", "active_calories", "total_calories", "distance")
TYPES = DAILY_TOTALS + ("heart_rate", "resting_heart_rate", "blood_pressure", "sleep")

# The daily-total models have a field called `date`, which would shadow the
# type in their own annotations.
CalendarDate = date

SourceApp = Optional[Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)]]

_SOURCE_APP = 'The app or device that wrote it, e.g. "Fitbit". Null when the platform does not say.'
_TIME = "ISO 8601 with the phone's UTC offset, e.g. 2026-12-03T09:05:00+05:30."


# --- Request ----------------------------------------------------------------
#
# Units are fixed by the contract (steps, bpm, minutes, mmHg), so they are not
# sent. The ranges only catch corrupt data; they are not clinical limits.


class _Point(BaseModel):
    time: AwareDatetime = Field(description=_TIME)
    source_app: SourceApp = Field(default=None, description=_SOURCE_APP)

    @field_validator("time")
    @classmethod
    def _time_not_in_future(cls, value: datetime) -> datetime:
        return not_in_future(value, "time")

    def bounds(self) -> tuple:
        return self.time, self.time


class _Period(BaseModel):
    start: AwareDatetime = Field(description=_TIME)
    end: AwareDatetime = Field(description=_TIME)
    source_app: SourceApp = Field(default=None, description=_SOURCE_APP)

    @field_validator("end")
    @classmethod
    def _end_not_in_future(cls, value: datetime) -> datetime:
        return not_in_future(value, "end")

    @model_validator(mode="after")
    def _ordered(self):
        if self.end < self.start:
            raise ValueError("end must not be before start")
        if self.end - self.start > MAX_PERIOD:
            raise ValueError("a period can be at most 24 hours; split longer ones")
        return self

    def bounds(self) -> tuple:
        return self.start, self.end


class _DailyTotal(BaseModel):
    """
    A day's total, as Health Connect's aggregate (or HealthKit's statistics
    query) gives it for that local day. Send it as often as you like; the copy
    with the latest `as_of` is kept.
    """

    date: CalendarDate = Field(description="The phone's local date, YYYY-MM-DD.")
    as_of: AwareDatetime = Field(
        description="When the app read this total. Decides which copy is newer. " + _TIME
    )
    source_app: SourceApp = Field(default=None, description=_SOURCE_APP)

    @field_validator("as_of")
    @classmethod
    def _as_of_not_in_future(cls, value: datetime) -> datetime:
        return not_in_future(value, "as_of")

    @model_validator(mode="after")
    def _read_after_day_began(self):
        if self.as_of.date() < self.date:
            raise ValueError("as_of is before the day began; a day's total is read on or after that day")
        return self

    def bounds(self) -> tuple:
        # The identity is the date alone, so a user who travels mid-day still
        # has one total for it: midnight UTC of the date is a fixed stand-in,
        # whatever offset the phone has.
        return datetime(self.date.year, self.date.month, self.date.day, tzinfo=timezone.utc), self.as_of


class StepsReading(_DailyTotal):
    type: Literal["steps"]
    count: int = Field(ge=0, le=200_000, description="Total steps that day; so far, for today.")


class ActiveCaloriesReading(_DailyTotal):
    """Health Connect's ActiveCaloriesBurnedRecord total: energy burned by activity only."""

    type: Literal["active_calories"]
    kcal: float = Field(ge=0, le=10_000, description="Kilocalories burned by activity that day.")


class TotalCaloriesReading(_DailyTotal):
    """Health Connect's TotalCaloriesBurnedRecord total: resting energy plus activity."""

    type: Literal["total_calories"]
    kcal: float = Field(ge=0, le=20_000, description="Kilocalories burned in total that day.")


class DistanceReading(_DailyTotal):
    """Health Connect's DistanceRecord total."""

    type: Literal["distance"]
    meters: float = Field(ge=0, le=300_000, description="Metres covered that day.")


class HeartRateReading(BaseModel):
    """
    Either one sample (`time` and `bpm`) or a summary of a period (`start`,
    `end`, `bpm` as the average, and optionally `min_bpm` and `max_bpm`).
    """

    type: Literal["heart_rate"]
    time: Optional[AwareDatetime] = Field(default=None, description="For a single sample. " + _TIME)
    start: Optional[AwareDatetime] = Field(default=None, description="For a period summary. " + _TIME)
    end: Optional[AwareDatetime] = Field(default=None, description="For a period summary. " + _TIME)
    bpm: int = Field(ge=20, le=250, description="The sample, or the period's average.")
    min_bpm: Optional[int] = Field(default=None, ge=20, le=250)
    max_bpm: Optional[int] = Field(default=None, ge=20, le=250)
    source_app: SourceApp = Field(default=None, description=_SOURCE_APP)

    @model_validator(mode="after")
    def _one_shape(self) -> "HeartRateReading":
        if self.time is not None:
            if self.start is not None or self.end is not None:
                raise ValueError("send either time, or start and end, not both")
            if self.min_bpm is not None or self.max_bpm is not None:
                raise ValueError("min_bpm and max_bpm are only for a period summary")
            not_in_future(self.time, "time")
            return self

        if self.start is None or self.end is None:
            raise ValueError("send time for a sample, or both start and end for a period")
        not_in_future(self.end, "end")
        if self.end < self.start:
            raise ValueError("end must not be before start")
        if self.end - self.start > MAX_PERIOD:
            raise ValueError("a period can be at most 24 hours; split longer ones")
        low = self.min_bpm if self.min_bpm is not None else self.bpm
        high = self.max_bpm if self.max_bpm is not None else self.bpm
        if not low <= self.bpm <= high:
            raise ValueError("min_bpm <= bpm <= max_bpm must hold")
        return self

    def bounds(self) -> tuple:
        if self.time is not None:
            return self.time, self.time
        return self.start, self.end


class RestingHeartRateReading(_Point):
    type: Literal["resting_heart_rate"]
    bpm: int = Field(
        ge=20,
        le=220,
        description="If the platform has no resting record, the app may derive one from samples.",
    )


class BloodPressureReading(_Point):
    type: Literal["blood_pressure"]
    systolic: int = Field(ge=50, le=260, description="mmHg.")
    diastolic: int = Field(ge=30, le=160, description="mmHg.")

    @model_validator(mode="after")
    def _systolic_above_diastolic(self) -> "BloodPressureReading":
        if self.systolic <= self.diastolic:
            raise ValueError("systolic must be higher than diastolic")
        return self


StageMinutes = Annotated[int, Field(ge=0, le=1440)]


class SleepStages(BaseModel):
    """
    Minutes in each stage of Health Connect's SleepSessionRecord.stages. A
    stage the device does not track can be left out (it counts as 0).
    """

    awake: StageMinutes = Field(default=0, description="STAGE_TYPE_AWAKE, AWAKE_IN_BED and OUT_OF_BED.")
    light: StageMinutes = 0
    deep: StageMinutes = 0
    rem: StageMinutes = 0


class SleepReading(_Period):
    type: Literal["sleep"]
    minutes: Optional[int] = Field(
        default=None,
        ge=0,
        le=1440,
        description=(
            "Minutes actually asleep. Left out, it is worked out: light + deep + "
            "rem if those are sent, otherwise the session minus `stages.awake`, "
            "otherwise the whole session."
        ),
    )
    stages: Optional[SleepStages] = Field(
        default=None, description="Optional: minutes in each sleep stage, if the device records them."
    )

    @model_validator(mode="after")
    def _fits_session(self) -> "SleepReading":
        length = round((self.end - self.start).total_seconds() / 60)
        stages = self.stages
        if stages is not None and stages.awake + stages.light + stages.deep + stages.rem > length + 1:
            raise ValueError("the stages add up to more than the session")

        if self.minutes is None:
            if stages is not None and stages.light + stages.deep + stages.rem > 0:
                self.minutes = stages.light + stages.deep + stages.rem
            elif stages is not None:
                self.minutes = max(0, length - stages.awake)
            else:
                self.minutes = length
        elif self.minutes > length + 1:
            raise ValueError("minutes asleep cannot be longer than the session")
        return self


Reading = Annotated[
    Union[
        StepsReading,
        ActiveCaloriesReading,
        TotalCaloriesReading,
        DistanceReading,
        HeartRateReading,
        RestingHeartRateReading,
        BloodPressureReading,
        SleepReading,
    ],
    Field(discriminator="type"),
]


class WearableSyncIn(BaseModel):
    """
    Any readings, of any types, from any days, in any order. A value out of
    range fails the whole request with a 422 whose `loc` points at the reading
    and field; the app should drop that reading and resend, not retry the same
    payload.
    """

    platform: Literal["android", "ios"]
    store: Literal["health_connect", "healthkit"]
    readings: List[Reading] = Field(max_length=MAX_READINGS_PER_SYNC)

    @model_validator(mode="after")
    def _consistent(self) -> "WearableSyncIn":
        expected = {"android": "health_connect", "ios": "healthkit"}[self.platform]
        if self.store != expected:
            raise ValueError(f"store must be {expected} on {self.platform}")
        return self


# --- Storage ----------------------------------------------------------------

_VALUE_FIELDS = (
    "count", "kcal", "meters", "bpm", "min_bpm", "max_bpm", "systolic", "diastolic", "minutes", "stages",
)


def _collection():
    from database import db

    return db[COLLECTION]


def ensure_indexes() -> None:
    collection = _collection()
    # Identity of a reading; also serves "newest of a type" and the raw list.
    collection.create_index([("patient_id", 1), ("type", 1), ("start", 1)], unique=True)
    # The per-day summary.
    collection.create_index([("patient_id", 1), ("day", 1)])


def _stored(patient_id: str, reading: Any, platform: str, store: str) -> Dict[str, Any]:
    start, end = reading.bounds()
    if reading.type in DAILY_TOTALS:
        day, offset = reading.date.isoformat(), offset_minutes(reading.as_of)
    else:
        day = local_day(end if reading.type == "sleep" else start)
        offset = offset_minutes(start)
    doc: Dict[str, Any] = {
        "patient_id": patient_id,
        "type": reading.type,
        "start": start,
        "end": end,
        # Kept so times can be shown back in the phone's own local time.
        "utc_offset_minutes": offset,
        "day": day,
        "source_app": reading.source_app,
        "platform": platform,
        "store": store,
    }
    # No updated_at: with one, an identical resend would rewrite the document
    # and be reported as "updated". Without it the database sees no change.
    for name in _VALUE_FIELDS:
        value = getattr(reading, name, None)
        if isinstance(value, BaseModel):
            value = value.model_dump()
        if value is not None:
            doc[name] = value
    return doc


_IDENTITY = ("patient_id", "type", "start")


def _upsert(doc: Dict[str, Any], now: datetime) -> UpdateOne:
    """
    Replace the saved reading unless it runs later than this one. Done as a
    pipeline update so the comparison happens inside the database: two syncs
    racing for the same reading cannot leave the older one behind.

    Field by field with $set rather than one $replaceWith, because MongoDB
    reports every $replaceWith as a modification even when nothing changed,
    and an identical resend should count as `unchanged`.
    """

    newer = {"$lte": [{"$ifNull": ["$end", None]}, doc["end"]]}

    def pick(new_value: Any, field: str) -> Dict[str, Any]:
        return {"$cond": [newer, new_value, f"${field}"]}

    fields: Dict[str, Any] = {
        name: pick({"$literal": value}, name)
        for name, value in doc.items()
        if name not in _IDENTITY
    }
    # A value the new copy does not have (min_bpm, when a summary is replaced
    # by a single sample) is removed rather than left behind.
    for name in _VALUE_FIELDS:
        if name not in doc:
            fields[name] = pick("$$REMOVE", name)
    fields["created_at"] = {"$ifNull": ["$created_at", now]}

    return UpdateOne(
        {name: doc[name] for name in _IDENTITY},
        [{"$set": fields}],
        upsert=True,
    )


def save_readings(patient_id: str, sync: WearableSyncIn) -> Dict[str, Any]:
    now = datetime.now(timezone.utc)
    result = {"received": len(sync.readings), "created": 0, "updated": 0, "unchanged": 0}
    if not sync.readings:
        return {**result, "server_time": now.isoformat()}

    operations = [
        _upsert(_stored(patient_id, reading, sync.platform, sync.store), now)
        for reading in sync.readings
    ]
    written = _collection().bulk_write(operations, ordered=False)

    # The same reading twice in one request counts once in the database.
    result["created"] = written.upserted_count
    result["updated"] = written.modified_count
    result["unchanged"] = len(operations) - written.upserted_count - written.modified_count
    return {**result, "server_time": now.isoformat()}


# --- Reads ------------------------------------------------------------------


def _public(doc: Dict[str, Any]) -> Dict[str, Any]:
    """One saved reading, in the shape it was sent, with times in its own offset."""

    offset = doc.get("utc_offset_minutes", 0)
    out: Dict[str, Any] = {"type": doc["type"], "date": doc["day"]}
    point = doc["start"] == doc["end"] and doc["type"] in ("heart_rate", "resting_heart_rate", "blood_pressure")
    if doc["type"] in DAILY_TOTALS:
        out["as_of"] = iso_local(doc["end"], offset)
    elif point:
        out["time"] = iso_local(doc["start"], offset)
    else:
        out["start"] = iso_local(doc["start"], offset)
        out["end"] = iso_local(doc["end"], offset)
    for name in _VALUE_FIELDS:
        if name in doc:
            out[name] = doc[name]
    out["source_app"] = doc.get("source_app")
    return out


def latest(patient_id: str) -> Dict[str, Any]:
    """
    The newest reading of each type, or null if there has never been one. For
    a daily total that is the most recent day's, with its `date`, so the app
    can tell today's steps from yesterday's.
    """

    collection = _collection()
    out: Dict[str, Any] = {}
    for kind in TYPES:
        doc = collection.find_one({"patient_id": patient_id, "type": kind}, sort=[("start", -1)])
        out[kind] = _public(doc) if doc else None
    return out


def daily(patient_id: str, start: date, end: date) -> List[Dict[str, Any]]:
    """
    One summary per local day that has anything, oldest first:

      steps, active_calories, total_calories, distance
                          the day's total
      heart_rate          average, lowest and highest of the day's readings
      resting_heart_rate  the day's latest
      sleep               minutes asleep in sessions that ended that day, and
                          the stage minutes of those that have stages
      blood_pressure      every reading, in time order
    """

    collection = _collection()
    days = {"$gte": start.isoformat(), "$lte": end.isoformat()}

    grouped = collection.aggregate([
        {"$match": {"patient_id": patient_id, "day": days, "type": {"$ne": "blood_pressure"}}},
        {"$sort": {"start": 1}},
        {
            "$group": {
                "_id": {"day": "$day", "type": "$type"},
                "readings": {"$sum": 1},
                "count": {"$sum": "$count"},
                "kcal": {"$sum": "$kcal"},
                "meters": {"$sum": "$meters"},
                "minutes": {"$sum": "$minutes"},
                # Sessions with stages, so "no stages recorded" is not shown as 0 deep sleep.
                "staged": {"$sum": {"$cond": [{"$eq": [{"$type": "$stages"}, "object"]}, 1, 0]}},
                "awake": {"$sum": "$stages.awake"},
                "light": {"$sum": "$stages.light"},
                "deep": {"$sum": "$stages.deep"},
                "rem": {"$sum": "$stages.rem"},
                "avg_bpm": {"$avg": "$bpm"},
                "min_bpm": {"$min": {"$ifNull": ["$min_bpm", "$bpm"]}},
                "max_bpm": {"$max": {"$ifNull": ["$max_bpm", "$bpm"]}},
                "last": {"$last": {"bpm": "$bpm", "start": "$start", "end": "$end", "offset": "$utc_offset_minutes"}},
            }
        },
    ])

    out: Dict[str, Dict[str, Any]] = {}

    def day_entry(day: str) -> Dict[str, Any]:
        return out.setdefault(day, {
            "date": day,
            "steps": None,
            "active_calories": None,
            "total_calories": None,
            "distance": None,
            "heart_rate": None,
            "resting_heart_rate": None,
            "sleep": None,
            "blood_pressure": [],
        })

    for row in grouped:
        entry = day_entry(row["_id"]["day"])
        kind = row["_id"]["type"]
        if kind in DAILY_TOTALS:
            # One total per day, so the "sum" is just that total.
            amount = {"steps": "count", "distance": "meters"}.get(kind, "kcal")
            entry[kind] = {
                amount: row[amount],
                "as_of": iso_local(row["last"]["end"], row["last"].get("offset", 0)),
            }
        elif kind == "heart_rate":
            entry["heart_rate"] = {
                "avg_bpm": round(row["avg_bpm"]),
                "min_bpm": row["min_bpm"],
                "max_bpm": row["max_bpm"],
                "readings": row["readings"],
            }
        elif kind == "resting_heart_rate":
            last = row["last"]
            entry["resting_heart_rate"] = {
                "bpm": last["bpm"],
                "time": iso_local(last["start"], last.get("offset", 0)),
            }
        elif kind == "sleep":
            entry["sleep"] = {
                "minutes": row["minutes"],
                "sessions": row["readings"],
                "stages": (
                    {name: row[name] for name in ("awake", "light", "deep", "rem")}
                    if row["staged"] else None
                ),
            }

    for doc in collection.find(
        {"patient_id": patient_id, "type": "blood_pressure", "day": days},
        sort=[("start", 1)],
    ):
        reading = _public(doc)
        reading.pop("type")
        reading.pop("date")
        day_entry(doc["day"])["blood_pressure"].append(reading)

    return [out[day] for day in sorted(out)]


def readings(
    patient_id: str,
    kind: str,
    start: date,
    end: date,
    limit: int,
    after: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Saved readings of one type, oldest first, a page at a time. `next_after`
    is the value to pass as `after` for the next page, or null on the last one.
    """

    query: Dict[str, Any] = {
        "patient_id": patient_id,
        "type": kind,
        "day": {"$gte": start.isoformat(), "$lte": end.isoformat()},
    }
    if after is not None:
        query["start"] = {"$gt": after}

    docs = list(_collection().find(query, sort=[("start", 1)], limit=limit + 1))
    more = len(docs) > limit
    docs = docs[:limit]
    next_after = None
    if more:
        # UTC with a Z: an offset like +05:30 would need URL-encoding, since a
        # bare + in a query string arrives as a space.
        next_after = iso_local(docs[-1]["start"], 0).replace("+00:00", "Z")
    return {"readings": [_public(doc) for doc in docs], "next_after": next_after}
