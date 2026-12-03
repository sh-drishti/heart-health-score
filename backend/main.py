"""
FastAPI wrapper around the existing HHS Python engine.

Run from repo root:
    uvicorn backend.main:app --reload --port 8000

Every route lives under /api/v1 and requires a bearer token; /api/health is the
one exception, so a load balancer can probe the service without credentials.
Clinician and staff routes address a patient by id in the path. Patient clients
use /api/v1/me/*, which resolves the record from the token instead — a patient
must not be able to read another patient by editing a URL.
"""

import os
import sys
from pathlib import Path

# Repo root on sys.path so existing modules (adapter, severity, ...) import.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field, ValidationError

from backend import (
    auth,
    intake,
    intake_schema,
    monitoring,
    notes,
    profiles,
    self_service,
    service,
    targets,
    users,
    validations,
    water,
    wearable,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    """
    Create the indexes of the collections this API owns on boot.

    Tolerates an unreachable database so the service still starts and reports
    the problem per-request, matching how the Mongo-backed modules import lazily.
    """

    try:
        users.ensure_indexes()
        profiles.ensure_indexes()
        wearable.ensure_indexes()
        water.ensure_indexes()
        targets.ensure_indexes()
    except Exception as exc:  # pragma: no cover - depends on the environment
        print(f"[startup] could not create indexes: {exc}", file=sys.stderr)
    yield


API_DESCRIPTION = """
Cardiovascular risk scoring on the HHS-v1.2 engine, for the clinical web
dashboard and the mobile app.

### Authenticating in this page

1. `POST /api/v1/auth/login` with an account's email and password.
2. Copy `access_token` from the response.
3. Click **Authorize** (top right) and paste it. Every request below then
   carries it, and "Try it out" works for real.

Accounts are not self-serve — a clinician creates them with
`POST /api/v1/auth/users`, and the first one comes from `seed_users.py`.

### Roles

Each endpoint's summary ends with the roles that may call it.

| Role | Can do |
|---|---|
| `admin` | Issue accounts, reset passwords, disable access. **No** patient data |
| `clinician` | Review any patient, write notes and validations, run intake |
| `staff` | Intake on someone's behalf, plus listing patient ids to check for duplicates |
| `patient` | Own record only, through `/me/*` — including recording their own visits |

The admin split runs both ways: an account administrator cannot read clinical
data, and a clinician cannot grant anyone access. Patients self-register at
`POST /auth/register`, so admins only issue the roles that are handed out.

A `patient` token on `/patients/{id}` returns **403** by design: patient clients
resolve their record from the token, never from the URL, so no patient can reach
another patient's data by editing a path.

### Tokens

Access tokens are short-lived (30 min by default). When one expires the API
returns **401**; exchange the refresh token at `POST /api/v1/auth/refresh` for a
new pair. Refresh tokens **rotate** — redeeming one revokes it, so a replay is a
401 and logout genuinely ends the session.
"""

TAGS_METADATA = [
    {"name": "auth", "description": "Sign in, refresh, sign out, and account management."},
    {"name": "patients", "description": "Patient lookup and the full dashboard bundle."},
    {"name": "notes", "description": "Clinical review notes, one current note per patient."},
    {"name": "monitoring", "description": "Longitudinal trends across a patient's encounters."},
    {"name": "intake", "description": "Encounter entry: form schema, live scoring, and saving."},
    {
        "name": "patient self-service",
        "description": (
            "The same data as the clinician routes, from the same service "
            "functions, but scoped to the caller's own record by their token."
        ),
    },
    {
        "name": "wearable",
        "description": (
            "Steps, heart rate, resting heart rate, sleep and blood pressure "
            "that the app reads from Health Connect or HealthKit. The patient's "
            "own: not scored, and not visible on any clinician route."
        ),
    },
    {
        "name": "water",
        "description": (
            "Water the patient logs in the app, and their own daily targets. "
            "Private to the patient, like the wearable data."
        ),
    },
    {"name": "system", "description": "Unauthenticated service probes."},
]

app = FastAPI(
    title="HHS Dashboard API",
    version="1.2.0",
    description=API_DESCRIPTION,
    openapi_tags=TAGS_METADATA,
    lifespan=lifespan,
    # nginx only proxies /api/, so the default root-level docs paths fall
    # through to the SPA. Serving them under /api keeps one proxy rule.
    docs_url="/api/docs",
    redoc_url="/api/redoc",
    openapi_url="/api/openapi.json",
)

# Comma-separated in CORS_ORIGINS so a deployed frontend origin does not need a
# code change. Native clients send no Origin header, so this only affects the
# browser app.
DEFAULT_ORIGINS = (
    "http://localhost:5173,http://127.0.0.1:5173,"
    "http://localhost:5174,http://127.0.0.1:5174"
)
ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.getenv("CORS_ORIGINS", DEFAULT_ORIGINS).split(",")
    if origin.strip()
]

app.add_middleware(
    CORSMiddleware,
    allow_origins=ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


Source = Query(default="csv", pattern="^(csv|payload)$")

# Role shorthands.
#
# A patient is a clinician scoped to one record: same 48-field form, same engine,
# same dashboard — just their own data only. Staff exist to help someone through
# the form, so they share the intake path. Hence AnyUser on the form schema and
# on scoring, both of which read nothing and save nothing.
Clinician = Depends(auth.require_role("clinician"))
ClinicalUser = Depends(auth.require_role("clinician", "staff"))
AnyUser = Depends(auth.require_role("clinician", "staff", "patient"))

# The role a route needs is enforced by a dependency, which OpenAPI cannot see —
# it only records that *some* security applies. Without this the docs would say
# every route is "secured" and leave a reader guessing which token works, so the
# roles go in the summary (visible on the collapsed list) and the 401/403 shapes
# are declared explicitly.
UNAUTHORIZED = {"description": "Missing, malformed, or expired access token."}


def guarded(*roles: str) -> Dict[str, Any]:
    """Route kwargs documenting who may call it. Pair with the matching Depends."""

    return {
        "responses": {
            401: UNAUTHORIZED,
            403: {
                "description": (
                    "Authenticated, but this account's role may not call this "
                    f"endpoint. Requires: {', '.join(roles)}."
                )
            },
        }
    }


def roles_note(*roles: str) -> str:
    return f" [{', '.join(roles)}]"


class ValidationIn(BaseModel):
    """`patient_id` comes from the path and `author` from the token."""

    agreement: str
    calculated_hhs: float
    doctor_hhs: float
    reason: str = ""


class NoteIn(BaseModel):
    """`author` is not accepted from the client — it comes from the token."""

    note: str


class VisitIn(BaseModel):
    patient_id: str
    visit_id: str
    visit_date: str
    age: int = Field(ge=1, le=120)
    biological_sex: str
    region_profile: str = ""
    clinical_setting: str = ""
    reviewed_by: str = ""


class PatientProfileIn(BaseModel):
    # The contact shapes are shared with /me/profile (backend/profiles.py), so
    # both paths store the same document on the patient record.
    name: str = ""
    contact: profiles.ContactIn = Field(default_factory=profiles.ContactIn)
    notification_preferences: profiles.NotificationPreferencesIn = Field(
        default_factory=profiles.NotificationPreferencesIn
    )
    emergency_contact: profiles.EmergencyContactIn = Field(
        default_factory=profiles.EmergencyContactIn
    )


class SubmissionIn(BaseModel):
    """One intake form submission. `fields` is {key: {status, value, months_old}}."""

    visit: VisitIn
    patient_profile: PatientProfileIn = Field(default_factory=PatientProfileIn)
    fields: Dict[str, Dict[str, Any]] = {}
    clinician_note: str = ""
    lpa_unit: str = "mg/dL"
    allow_duplicate_visit: bool = False

    def to_submission(self) -> Dict[str, Any]:
        data = self.model_dump()
        data.pop("allow_duplicate_visit", None)
        return data


@app.get("/api/health", tags=["system"], summary="Liveness probe")
def health():
    """The one route that needs no token, so a load balancer can probe it."""
    return {"status": "ok"}


api = APIRouter(prefix="/api/v1")
api.include_router(auth.router)


# --- Patients (clinician / staff) -------------------------------------------


@api.get(
    "/patients",
    tags=["patients"],
    summary="List patient ids" + roles_note("clinician", "staff"),
    **guarded("clinician", "staff"),
)
def list_patients(source: str = Source, _: Dict[str, Any] = ClinicalUser):
    """
    Ids only. Staff are included so intake can check whether a patient already
    exists before creating a duplicate; opening a record stays clinician-only.
    """
    try:
        ids = service.get_patient_ids(source)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"patient_ids": ids}


@api.get(
    "/patients/{patient_id}",
    tags=["patients"],
    summary="Full dashboard bundle for a patient" + roles_note("clinician"),
    **guarded("clinician"),
)
def patient_dashboard(patient_id: str, source: str = Source, _: Dict[str, Any] = Clinician):
    """`{patient, patient_data, assessment}`, plus `visit` and `clinician_note` for the payload source."""
    try:
        bundle = service.get_dashboard(patient_id, source)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    if bundle is None:
        raise HTTPException(status_code=404, detail="Patient not found")

    return bundle


@api.get(
    "/patients/{patient_id}/validation",
    tags=["patients"],
    summary="Read a doctor's agreement with the score" + roles_note("clinician"),
    **guarded("clinician"),
)
def read_validation(patient_id: str, _: Dict[str, Any] = Clinician):
    """Current validation for a patient. `validation` is null when none exists."""
    try:
        saved = validations.get_validation(patient_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    return {"patient_id": patient_id, "validation": saved}


@api.put(
    "/patients/{patient_id}/validation",
    tags=["patients"],
    summary="Record a doctor's agreement with the score" + roles_note("clinician"),
    **guarded("clinician"),
)
def write_validation(
    patient_id: str, body: ValidationIn, user: Dict[str, Any] = Clinician
):
    """
    Upsert: one current validation per patient.

    The author is the signed-in account and is not accepted from the request.
    """
    try:
        saved = validations.save_validation(
            patient_id,
            agreement=body.agreement,
            calculated_hhs=body.calculated_hhs,
            doctor_hhs=body.doctor_hhs,
            reason=body.reason,
            author=auth.actor_name(user),
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    return {"patient_id": patient_id, "validation": saved}


# --- Clinical review notes --------------------------------------------------


@api.get(
    "/patients/{patient_id}/note",
    tags=["notes"],
    summary="Read a patient's review note" + roles_note("clinician"),
    **guarded("clinician"),
)
def read_note(patient_id: str, _: Dict[str, Any] = Clinician):
    """Saved review note for a patient. `note` is null when none exists."""
    try:
        saved = notes.get_note(patient_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    return {"patient_id": patient_id, "note": saved}


@api.put(
    "/patients/{patient_id}/note",
    tags=["notes"],
    summary="Save a patient's review note" + roles_note("clinician"),
    **guarded("clinician"),
)
def write_note(patient_id: str, body: NoteIn, user: Dict[str, Any] = Clinician):
    """
    Upsert: one current note per patient.

    The author is the signed-in account and is not accepted from the request —
    sending one has no effect.
    """
    try:
        saved = notes.save_note(patient_id, body.note, auth.actor_name(user))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    return {"status": "ok", "note": saved}


# --- Monitoring / trends ----------------------------------------------------


@api.get(
    "/patients/{patient_id}/monitoring",
    tags=["monitoring"],
    summary="Trend history for a patient" + roles_note("clinician"),
    **guarded("clinician"),
)
def read_monitoring(patient_id: str, _: Dict[str, Any] = Clinician):
    """
    Trend history across a patient's encounters.

    `monitoring` is null for patients with no saved encounters, which includes
    every CSV-sourced patient.
    """

    try:
        data = monitoring.get_monitoring(patient_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    return {"patient_id": patient_id, "monitoring": data}


# --- Intake (data entry) ----------------------------------------------------


@api.get(
    "/intake/schema",
    tags=["intake"],
    summary="Intake form field definitions" + roles_note("clinician", "staff", "patient"),
    **guarded("clinician", "staff", "patient"),
)
def intake_form_schema(_: Dict[str, Any] = AnyUser):
    """
    48 fields with bounds, defaults, units and labels, derived from the engine's
    own metadata — so a client never hardcodes the form.
    """
    return intake_schema.schema()


@api.post(
    "/intake/score",
    tags=["intake"],
    summary="Score a submission without saving" + roles_note("clinician", "staff", "patient"),
    **guarded("clinician", "staff", "patient"),
)
def intake_score(submission: SubmissionIn, _: Dict[str, Any] = AnyUser):
    """
    Drives the live preview, so it is called on every edit.

    Open to patients because it reads nothing and saves nothing: the response is
    derived purely from the numbers in the request, so there is no stored record
    to leak whatever `patient_id` the body happens to carry.
    """
    try:
        return intake.score(submission.to_submission())
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@api.post(
    "/intake/encounters",
    tags=["intake"],
    summary="Score and save an encounter" + roles_note("clinician", "staff"),
    responses={
        401: UNAUTHORIZED,
        403: {"description": "Requires: clinician, staff."},
        409: {
            "description": (
                "This visit_id already exists for the patient. The body carries "
                "the existing encounter; resubmit with allow_duplicate_visit "
                "to save anyway."
            )
        },
    },
)
def intake_save(submission: SubmissionIn, user: Dict[str, Any] = ClinicalUser):
    """
    Persists to MongoDB.

    A blank `visit.reviewed_by` is filled in from the signed-in account.
    """

    payload = submission.to_submission()
    # The signed-in account is the authoritative reviewer; the form field is
    # only a fallback for a name the account does not carry.
    if not payload["visit"].get("reviewed_by"):
        payload["visit"]["reviewed_by"] = auth.actor_name(user)

    try:
        result = intake.save(
            payload,
            allow_duplicate_visit=submission.allow_duplicate_visit,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    if result["status"] == "duplicate_visit":
        raise HTTPException(
            status_code=409,
            detail={
                "message": (
                    f"Visit {submission.visit.visit_id} already exists for patient "
                    f"{submission.visit.patient_id}. Resubmit with allow_duplicate_visit "
                    "to save it anyway."
                ),
                "existing": result["existing"],
            },
        )

    return result


# --- Patient self-service ---------------------------------------------------
#
# Same data as the clinician routes above, from the same service functions, but
# the patient_id comes from the token rather than the path.


@api.get(
    "/me/dashboard",
    tags=["patient self-service"],
    summary="The caller's own dashboard bundle" + roles_note("patient"),
    **guarded("patient"),
)
def my_dashboard(patient_id: str = Depends(auth.current_patient_id)):
    """Same shape as `/patients/{id}`, resolved from the token."""
    try:
        bundle = service.get_dashboard(patient_id, "payload")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    if bundle is None:
        raise HTTPException(
            status_code=404,
            detail="No assessment on file for your record yet",
        )

    return bundle


@api.get(
    "/me/monitoring",
    tags=["patient self-service"],
    summary="The caller's own trend history" + roles_note("patient"),
    **guarded("patient"),
)
def my_monitoring(patient_id: str = Depends(auth.current_patient_id)):
    """Same shape as `/patients/{id}/monitoring`, resolved from the token."""
    try:
        data = monitoring.get_monitoring(patient_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    return {"patient_id": patient_id, "monitoring": data}


@api.get(
    "/me/intake/prefill",
    tags=["patient self-service"],
    summary="Last submission, ready to re-edit" + roles_note("patient"),
    **guarded("patient"),
)
def my_prefill(patient_id: str = Depends(auth.current_patient_id)):
    """
    Starting point for a repeat visit, or `prefill: null` on a first visit.

    `fields` is shaped exactly like the POST body. Every `months_old` is advanced
    by the months since that visit, so a reused lab value keeps its real age and
    `data_confidence` decays honestly instead of resetting to fresh.
    """

    try:
        data = self_service.prefill(patient_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    return {"patient_id": patient_id, "prefill": data}


@api.post(
    "/me/encounters",
    tags=["patient self-service"],
    summary="Record your own encounter" + roles_note("patient"),
    **guarded("patient"),
)
def save_my_encounter(
    submission: SubmissionIn,
    user: Dict[str, Any] = Depends(auth.require_role("patient")),
):
    """
    Score and save an encounter for the signed-in patient.

    `visit.patient_id` and `visit.visit_id` in the request are ignored: the id
    comes from the token and the visit id is generated, so a patient can neither
    write to someone else's record nor overwrite one of their own past visits.
    Repeat submissions append, which is what gives the trend charts a second
    point — there is no in-place update.
    """

    patient_id = user.get("patient_id")
    if not patient_id:
        raise HTTPException(
            status_code=403,
            detail="This account is not linked to a patient record",
        )

    try:
        return self_service.save_own_encounter(
            patient_id,
            submission.to_submission(),
            user,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@api.get(
    "/me/note",
    tags=["patient self-service"],
    summary="The caller's own review note" + roles_note("patient"),
    **guarded("patient"),
)
def my_note(patient_id: str = Depends(auth.current_patient_id)):
    """Read-only: a review note is written by a clinician, never by the patient."""
    try:
        saved = notes.get_note(patient_id)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    return {"patient_id": patient_id, "note": saved}


# --- Patient profile (onboarding) -------------------------------------------
#
# What the app's onboarding screens collect. Not an assessment: nothing here is
# scored, and nothing here is visible on the clinician routes.


def _profile_name(user: Dict[str, Any], requested: Any) -> str:
    """Rename the account if a name was sent, and return the name to report."""

    if isinstance(requested, str) and requested.strip():
        return users.set_name(user["_id"], requested)
    return user.get("name", "")


@api.get(
    "/me/profile",
    tags=["patient self-service"],
    summary="The caller's own profile" + roles_note("patient"),
    **guarded("patient"),
)
def my_profile(user: Dict[str, Any] = Depends(auth.require_role("patient"))):
    """
    `profile` is null until onboarding has been completed, which is how the app
    knows to show it. `age` and `bmi` are derived on every read.
    """

    patient_id = auth.current_patient_id(user)
    try:
        saved = profiles.get_profile(patient_id, user.get("name", ""))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    return {"patient_id": patient_id, "profile": saved}


@api.put(
    "/me/profile",
    tags=["patient self-service"],
    summary="Create or replace your profile" + roles_note("patient"),
    **guarded("patient"),
)
def write_my_profile(
    body: profiles.ProfileIn,
    user: Dict[str, Any] = Depends(auth.require_role("patient")),
):
    """
    The whole profile, as the onboarding screens submit it. A field left out is
    stored as null, so send everything the app has.

    `name`, if sent, renames the account rather than being stored here.

    The contact sections (`contact`, `emergency_contact`,
    `notification_preferences`) are the exception: a section left out keeps its
    saved value, and within a section only the keys you send change. Send a
    section as null to clear it. Notifications are off until turned on.
    """

    patient_id = auth.current_patient_id(user)
    try:
        name = _profile_name(user, body.name)
        saved = profiles.save_profile(patient_id, body, name)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    return {"patient_id": patient_id, "profile": saved}


@api.patch(
    "/me/profile",
    tags=["patient self-service"],
    summary="Update part of your profile" + roles_note("patient"),
    responses={
        401: UNAUTHORIZED,
        403: {"description": "Requires: patient."},
        404: {"description": "No profile yet. Create one with PUT first."},
        422: {"description": "The profile, with this patch applied, is invalid."},
    },
)
def patch_my_profile(
    body: profiles.ProfilePatch,
    user: Dict[str, Any] = Depends(auth.require_role("patient")),
):
    """
    Send only what changed. A field sent as `null` is cleared, which is how a
    skipped answer is removed; the four required fields cannot be cleared.

    The contact sections change key by key: `{"contact": {"phone": "…"}}`
    updates the phone and keeps the saved email.
    """

    patient_id = auth.current_patient_id(user)
    try:
        merged = profiles.merge_patch(patient_id, body)
    except profiles.ProfileMissing:
        raise HTTPException(
            status_code=404,
            detail="No profile yet. Create one with PUT /me/profile first.",
        )
    except ValidationError as exc:
        # Raised by our own validation of the merged result rather than by
        # FastAPI's parsing of the body, so it has to be re-raised as a request
        # error to come back as the usual 422 instead of a 500.
        raise RequestValidationError(exc.errors(include_url=False, include_context=False))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    try:
        name = _profile_name(user, merged.name)
        saved = profiles.save_profile(patient_id, merged, name)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))

    return {"patient_id": patient_id, "profile": saved}


# --- Patient-logged data: wearable readings, water, targets ----------------
#
# The patient's own, from the app. Not scored, and no clinician route reads it.
# Shared conventions, so food logging can follow the same shape later:
#
#   - Times are ISO 8601 with the phone's UTC offset. The local date of that
#     time decides which day something belongs to, and times come back in the
#     same offset.
#   - Sending something again is always safe: wearable readings are matched by
#     their type and start, logged entries by the app's `client_id`.
#   - Day ranges are `from` and `to` (YYYY-MM-DD, inclusive), at most 366 days,
#     oldest first, and days with nothing saved are left out.
#   - Every 422 has `detail` as an array.

LOG_422 = {
    "description": (
        "A value is out of range or malformed. `detail` is always an array, and "
        "each entry's `loc` says where. Fix or drop that item and resend; "
        "retrying the same payload fails again."
    )
}
RANGE_422 = {"description": "`from` is after `to`, or the range is longer than 366 days."}
MAX_RANGE_DAYS = 366


def _patient_responses(*extra: Any) -> Dict[Any, Any]:
    responses = dict(guarded("patient")["responses"])
    for code, body in extra:
        responses[code] = body
    return responses


def _day_range(start: Optional[date], end: Optional[date], default_days: int = 30) -> tuple:
    """
    Resolve `from`/`to`. `to` defaults to tomorrow in UTC, which includes today
    in every time zone; `from` defaults to `default_days` before it. Problems are
    raised as request errors so `detail` is an array, like every other 422 here.
    """

    end = end or datetime.now(timezone.utc).date() + timedelta(days=1)
    start = start or end - timedelta(days=default_days)
    problem = None
    if start > end:
        problem = "`from` must not be after `to`"
    elif (end - start).days + 1 > MAX_RANGE_DAYS:
        problem = f"The range can be at most {MAX_RANGE_DAYS} days"
    if problem:
        raise RequestValidationError([
            {"type": "value_error", "loc": ["query", "from"], "msg": problem, "input": start.isoformat()}
        ])
    return start, end


FromQuery = Query(default=None, alias="from", description="First day, YYYY-MM-DD.")
ToQuery = Query(
    default=None,
    alias="to",
    description="Last day, inclusive. Defaults to tomorrow in UTC, which includes today everywhere.",
)


@api.post(
    "/me/wearable/readings",
    tags=["wearable"],
    summary="Save readings from Health Connect / HealthKit" + roles_note("patient"),
    responses=_patient_responses((422, LOG_422)),
)
def save_my_wearable_readings(
    body: wearable.WearableSyncIn,
    patient_id: str = Depends(auth.current_patient_id),
):
    """
    Any mix of `steps`, `active_calories`, `total_calories`, `distance`,
    `heart_rate`, `resting_heart_rate`, `blood_pressure` and `sleep` readings,
    from any days, up to 2000 per request, each in the
    shape Health Connect keeps it. Send them as often as you like. A reading
    sent again replaces the saved one unless the saved one is newer, so a day's
    step total only moves forward and a resent reading is never duplicated.
    """

    try:
        return wearable.save_readings(patient_id, body)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@api.get(
    "/me/wearable/latest",
    tags=["wearable"],
    summary="Newest reading of each type" + roles_note("patient"),
    **guarded("patient"),
)
def my_latest_wearable(patient_id: str = Depends(auth.current_patient_id)):
    """
    Each type is its newest reading, or null if there has never been one: show
    "No data", never 0. `steps` is the most recent day's total; its `date`
    tells today's steps from yesterday's.
    """

    try:
        return {"patient_id": patient_id, **wearable.latest(patient_id)}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@api.get(
    "/me/wearable/days",
    tags=["wearable"],
    summary="Daily summaries" + roles_note("patient"),
    responses=_patient_responses((422, RANGE_422)),
)
def my_wearable_days(
    start: Optional[date] = FromQuery,
    end: Optional[date] = ToQuery,
    patient_id: str = Depends(auth.current_patient_id),
):
    """
    Per local day: steps, active and total calories, distance, heart rate
    average/lowest/highest, the latest resting heart rate, sleep (minutes and
    stages, for sessions that ended that day), and every blood pressure reading.
    Defaults to the last 30 days.
    """

    start, end = _day_range(start, end)
    try:
        days = wearable.daily(patient_id, start, end)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"patient_id": patient_id, "from": start.isoformat(), "to": end.isoformat(), "days": days}


@api.get(
    "/me/wearable/readings",
    tags=["wearable"],
    summary="Saved readings of one type" + roles_note("patient"),
    responses=_patient_responses((422, RANGE_422)),
)
def my_wearable_readings(
    kind: str = Query(alias="type", pattern="^(" + "|".join(wearable.TYPES) + ")$"),
    start: Optional[date] = FromQuery,
    end: Optional[date] = ToQuery,
    limit: int = Query(default=500, ge=1, le=2000),
    after: Optional[datetime] = Query(
        default=None,
        description="For the next page: the previous response's `next_after`.",
    ),
    patient_id: str = Depends(auth.current_patient_id),
):
    """
    The individual readings, oldest first, for charts such as heart rate
    through a day. Defaults to the last 7 days. `next_after` is null on the
    last page.
    """

    start, end = _day_range(start, end, default_days=7)
    try:
        page = wearable.readings(patient_id, kind, start, end, limit, after)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {"patient_id": patient_id, "type": kind, "from": start.isoformat(), "to": end.isoformat(), **page}


@api.post(
    "/me/water",
    tags=["water"],
    status_code=201,
    summary="Log water" + roles_note("patient"),
    responses=_patient_responses(
        (200, {"description": "This `client_id` was already saved; the saved entry is returned unchanged."}),
        (422, LOG_422),
    ),
)
def log_my_water(
    body: water.WaterLogIn,
    response: Response,
    patient_id: str = Depends(auth.current_patient_id),
):
    """
    `201` with the new entry, or `200` with the saved one when this
    `client_id` was sent before (a retry). Either way the app can mark the
    entry as synced.
    """

    try:
        entry, created = water.add(patient_id, body)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    if not created:
        response.status_code = 200
    return entry


@api.get(
    "/me/water",
    tags=["water"],
    summary="One day's water" + roles_note("patient"),
    **guarded("patient"),
)
def my_water_day(
    day: date = Query(alias="date", description="The phone's local date, YYYY-MM-DD."),
    patient_id: str = Depends(auth.current_patient_id),
):
    """The day's entries, newest first, their total, and the goal (null if none is set)."""

    try:
        return water.day(patient_id, day)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@api.delete(
    "/me/water/{client_id}",
    tags=["water"],
    status_code=204,
    summary="Remove a water entry" + roles_note("patient"),
    responses=_patient_responses(
        (404, {"description": "No entry with this `client_id`."}),
        (409, {"description": "The entry's day is before yesterday; older entries are kept."}),
    ),
)
def remove_my_water(client_id: UUID, patient_id: str = Depends(auth.current_patient_id)):
    """Only while the entry's day is today or yesterday. To change an amount, remove and add."""

    try:
        found = water.remove(patient_id, client_id)
    except water.EditWindowClosed:
        raise HTTPException(
            status_code=409,
            detail="Entries can be removed only on the day they are for or the day after",
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    if not found:
        raise HTTPException(status_code=404, detail="No water entry with this client_id")
    return Response(status_code=204)


@api.get(
    "/me/water/days",
    tags=["water"],
    summary="Daily water totals" + roles_note("patient"),
    responses=_patient_responses((422, RANGE_422)),
)
def my_water_days(
    start: Optional[date] = FromQuery,
    end: Optional[date] = ToQuery,
    patient_id: str = Depends(auth.current_patient_id),
):
    """Totals per day for the trend chart, with the current goal. Defaults to the last 30 days."""

    start, end = _day_range(start, end)
    try:
        days = water.daily(patient_id, start, end)
        goal = targets.get(patient_id).get("water_goal_ml")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    return {
        "patient_id": patient_id,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "goal_ml": goal,
        "days": days,
    }


@api.get(
    "/me/targets",
    tags=["water"],
    summary="Your daily targets" + roles_note("patient"),
    **guarded("patient"),
)
def my_targets(patient_id: str = Depends(auth.current_patient_id)):
    """Each target is null until set: the water goal and the daily activity goals."""

    try:
        return {"patient_id": patient_id, **targets.get(patient_id)}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


@api.patch(
    "/me/targets",
    tags=["water"],
    summary="Set your daily targets" + roles_note("patient"),
    responses=_patient_responses((422, LOG_422)),
)
def set_my_targets(
    body: targets.TargetsPatch,
    patient_id: str = Depends(auth.current_patient_id),
):
    """Send only what changes; null clears a target."""

    try:
        return {"patient_id": patient_id, **targets.update(patient_id, body)}
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc))


app.include_router(api)

# Additional-parameter collection programme — temporary, self-contained, and
# mounted outside /api/v1 because it has its own lifecycle. Delete this block
# and the collection/ package to remove the programme entirely.
from collection.routes import router as collection_router  # noqa: E402

app.include_router(collection_router)

# ECG interpretation — standalone, reads and writes no patient record. Its own
# package so the model artefact and its dependencies stay out of the clinical
# code path; the model is lazy-loaded, so importing this costs nothing until an
# ECG is actually interpreted.
from ecg.routes import router as ecg_router  # noqa: E402

app.include_router(ecg_router)
