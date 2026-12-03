# Backend — HHS Dashboard API

FastAPI wrapper around the existing Python HHS engine. No scoring logic lives here — it imports and reuses the repo's original modules untouched.

## Files

| File | Purpose |
|---|---|
| `main.py` | FastAPI app: CORS, route definitions, request models, role guards. Puts repo root on `sys.path` so shared modules import. |
| `security.py` | Password hashing and token minting. Pure — no database, no FastAPI. Refuses to import without `JWT_SECRET`. |
| `users.py` | The `users` and `refresh_tokens` collections. The only collections this API owns; the rest keep their existing owners. |
| `auth.py` | `/auth/*` routes plus the dependencies every other route is guarded by (`current_user`, `require_role`, `current_patient_id`). |
| `service.py` | Dashboard bundle builder. Loads patient (CSV or MongoDB), runs `calculate_hhs` + `calculate_patient_severity`, sanitizes to JSON-safe output. |
| `param_severity.py` | Per-parameter severity for the dashboard badges, taken from the engine's own `sev_*` functions. Replaced the root `severity.py`, which banded values from a spreadsheet and misread every risk threshold — see the module docstring. |
| `profiles.py` | The `patient_profiles` collection: what the app's onboarding screens collect. Never scored and never shown to clinicians. |
| `wearable.py` | The `wearable_readings` collection: steps, heart rate, resting heart rate, sleep and blood pressure the app reads from Health Connect or HealthKit, one document per reading. Never scored and never shown to clinicians. |
| `water.py` | The `water_logs` collection: water the patient logs in the app, one document per entry. Private to the patient. |
| `targets.py` | The `user_targets` collection: the patient's own daily targets (the water goal for now; calorie targets when food logging is built). |
| `timeutil.py` | Timestamp formatting, and the local-day rule the patient-logged data shares. |
| `payload_convert.py` | MongoDB encounter payload → patient dict. Returns plain dicts for clean serialization. |
| `requirements.txt` | The complete dependency set for the API: `fastapi`, `uvicorn[standard]`, `pyjwt`, `bcrypt`, `pandas`, `numpy`, `openpyxl`, `pymongo`, `python-dotenv`. |

## Shared modules reused (read-only, never modified)

- `adapter.calculate_hhs` → official HHS assessment (CSV source)
- `hhs_v1_2_ui_app.sev_*` → per-parameter clinical severities, via `param_severity`
- `database.EncounterRepository` → MongoDB payloads (payload source)
- `mapping` → field metadata (labels, units, domains)

## Run

From **repo root** (not this folder), venv active:

```bash
uvicorn backend.main:app --reload --port 8000
```

> Must run from repo root: `service.py` reads `data/cardio_hhs_2.csv` via relative path, and shared modules read `data/feature_mapping_hhs_2.xlsx`.

Swagger UI: http://localhost:8000/docs

## Authentication

Every route except `GET /api/health` requires `Authorization: Bearer <access_token>`.

Roles: **admin** (accounts only, no clinical data), **clinician** (review any patient, notes, intake), **staff** (intake on someone's behalf), **patient** (`/me/*` only, resolved from the token — never from a `patient_id` in the URL, and including recording their own visits).

The admin split runs both ways: an account administrator cannot read clinical data, and a clinician cannot grant access to it.

Patients self-register at `POST /api/v1/auth/register`. The other roles are issued by an admin, so create the first admin from the repo root — account administration cannot bootstrap itself:

```bash
python seed_users.py --email you@example.com --role admin --name "Your Name"
python seed_users.py --list
```

After that an admin manages accounts at `/admin` in the web app, or via `POST /api/v1/auth/users`. `JWT_SECRET` must be set in `.env` — see `.env.example`; the app refuses to start without it.

Access tokens are short-lived (`ACCESS_TOKEN_TTL_MIN`, default 30). Refresh tokens are opaque, stored only as a SHA-256 hash, and **rotate on every use** — redeeming one revokes it, so a replay returns 401.

## Endpoints

All routes are under `/api/v1`. `/api/health` is the only exception.

| Method | Path | Role | Description |
|---|---|---|---|
| GET | `/api/health` | — | `{"status": "ok"}`, unauthenticated |
| POST | `/api/v1/auth/login` | — | `{email, password}` → access + refresh token and the user |
| POST | `/api/v1/auth/refresh` | — | `{refresh_token}` → a new pair; the presented token is revoked |
| POST | `/api/v1/auth/logout` | — | Revoke one session |
| POST | `/api/v1/auth/logout-all` | any | Revoke every session for the caller |
| GET | `/api/v1/auth/me` | any | The signed-in account |
| DELETE | `/api/v1/auth/me` | any | `{password}` → delete your own login and sessions. Health records stay under the `patient_id`, which is never reissued. `403` on a wrong password |
| POST | `/api/v1/auth/register` | — | Open sign-up; always a patient, `patient_id` issued server-side |
| GET | `/api/v1/auth/users` | admin | List accounts |
| POST | `/api/v1/auth/users` | admin | Create an account; `409` if the email is taken |
| PATCH | `/api/v1/auth/users/{id}` | admin | Enable or disable; disabling revokes its sessions. `409` on the last admin or yourself |
| POST | `/api/v1/auth/users/{id}/password` | admin | Set a password and end that account's sessions |
| DELETE | `/api/v1/auth/users/{id}` | admin | Delete an account on request, as `DELETE /auth/me` does. `409` on yourself or the last admin |
| GET | `/api/v1/patients` | clinician, staff | `{"patient_ids": [...]}`, `source=csv\|payload` |
| GET | `/api/v1/patients/{patient_id}` | clinician | Dashboard bundle (see below), `source=csv\|payload` |
| POST | `/api/v1/validation` | clinician | Save doctor validation (in-memory, lost on restart) |
| GET | `/api/v1/patients/{id}/note` | clinician | Saved review note; `note` is `null` when none exists |
| PUT | `/api/v1/patients/{id}/note` | clinician | Save the review note `{note}`; the author is the signed-in account |
| GET | `/api/v1/patients/{id}/monitoring` | clinician | Trend history; `monitoring` is `null` with no saved encounters |
| GET | `/api/v1/intake/schema` | clinician, staff, patient | Intake form definitions |
| POST | `/api/v1/intake/score` | clinician, staff, patient | Score without saving — drives the live preview. Reads and writes nothing |
| POST | `/api/v1/intake/encounters` | clinician, staff | Score + persist for a named patient; `409` if `visit_id` exists. Blank `reviewed_by` is filled from the token |
| GET | `/api/v1/me/dashboard` | patient | Own dashboard bundle |
| GET | `/api/v1/me/monitoring` | patient | Own trend history |
| GET | `/api/v1/me/note` | patient | Own review note, read-only |
| GET | `/api/v1/me/intake/prefill` | patient | Last submission with measurement ages advanced, for a repeat visit. `null` on a first visit |
| POST | `/api/v1/me/encounters` | patient | Record own encounter; `patient_id` and `visit_id` in the body are ignored and assigned server-side |
| GET | `/api/v1/me/profile` | patient | Own onboarding profile, or `profile: null` before onboarding. `age` and `bmi` are derived on read |
| PUT | `/api/v1/me/profile` | patient | Create or replace the whole profile. `name`, if sent, renames the account |
| PATCH | `/api/v1/me/profile` | patient | Change some fields; `null` clears a skippable one. `404` before the first PUT |
| POST | `/api/v1/me/wearable/readings` | patient | Save readings of any type, from any days, up to 2000 per request (see below). Safe to resend |
| GET | `/api/v1/me/wearable/latest` | patient | Newest reading of each type, `null` if none; `steps` is the latest day's total |
| GET | `/api/v1/me/wearable/days` | patient | Daily summaries; `from`/`to`, default the last 30 days |
| GET | `/api/v1/me/wearable/readings` | patient | Individual readings of one `type`, oldest first, paged with `limit` and `after`; default the last 7 days |
| POST | `/api/v1/me/water` | patient | Log water. `201` new, `200` when this `client_id` was already saved |
| GET | `/api/v1/me/water?date=` | patient | One day's entries, total and goal |
| DELETE | `/api/v1/me/water/{client_id}` | patient | Remove an entry while its day is today or yesterday; `409` after that |
| GET | `/api/v1/me/water/days` | patient | Daily totals and the goal; `from`/`to`, default the last 30 days |
| GET | `/api/v1/me/targets` | patient | The patient's own targets, `null` until set |
| PATCH | `/api/v1/me/targets` | patient | Set targets; only the fields sent change, `null` clears |

### Dashboard bundle response

```json
{
  "patient": { "Patient_ID": "...", "age": 54, "sbp": 146, ... },
  "patient_data": {
    "sbp": { "value": 146, "severity": 1, "excel_name": "Systolic BP", "unit": "mmHg" }
  },
  "assessment": {
    "hhs": 64.5,
    "data_confidence": 93.8,
    "confidence_label": "High",
    "domain_severities": { "Lipids": 0.78, ... },
    "domain_rows": [ ... ],
    "burden": { "total": 35.54, "main": 35.54, "treatment": 0.0, "interaction": 0.0 },
    "red_flags": [ ... ]
  }
}
```

Payload source adds `visit` + `clinician_note`. Assessment comes from the payload itself (pre-computed upstream), not re-scored.

### Patient-logged data: shared rules

Wearable readings and water (and food logging later) follow the same rules:

- **Private to the patient.** Only the patient's own token reaches them, nothing
  is scored, and no clinician route reads them.
- **Times are ISO 8601 with the phone's offset**, e.g. `2026-12-03T09:05:00+05:30`.
  A time without an offset is a 422. The local date of that time decides which
  day something belongs to, so 00:10 in India counts on that Indian date even
  though it is still the day before in UTC. Times come back in the offset they
  were sent with.
- **No time limit on sending.** Yesterday's or last week's data can be sent at
  any time; only times in the future (beyond 5 minutes of clock drift) are refused.
- **Resending is always safe.** Wearable readings are matched by type and start;
  logged entries by the `client_id` the app makes for each entry.
- **Missing data is left out, never sent as 0.** The app shows "No data" for a `null`.
- **Day ranges** are `from`/`to` (`YYYY-MM-DD`, inclusive), at most 366 days,
  oldest first. Days with nothing saved are left out.
- **Every 422 has `detail` as an array** whose `loc` points at the bad field,
  e.g. `["body", "readings", 3, "steps", "count"]`. Fix or drop that item and
  resend; retrying the same payload fails again.

### Wearable readings

The backend does not care how often the app syncs or how it groups readings:
hourly, daily, on app open and a week's backlog all store the same thing.

```json
POST /api/v1/me/wearable/readings
{
  "platform": "android",
  "store": "health_connect",
  "readings": [
    { "type": "steps", "date": "2026-12-03", "count": 8420, "as_of": "2026-12-03T21:02:00+05:30" },
    { "type": "active_calories", "date": "2026-12-03", "kcal": 320.5, "as_of": "2026-12-03T21:02:00+05:30" },
    { "type": "total_calories", "date": "2026-12-03", "kcal": 1840, "as_of": "2026-12-03T21:02:00+05:30" },
    { "type": "distance", "date": "2026-12-03", "meters": 4200, "as_of": "2026-12-03T21:02:00+05:30" },
    { "type": "heart_rate", "time": "2026-12-03T09:30:00+05:30", "bpm": 88 },
    { "type": "heart_rate", "start": "2026-12-03T10:00:00+05:30", "end": "2026-12-03T11:00:00+05:30", "bpm": 75, "min_bpm": 60, "max_bpm": 120 },
    { "type": "resting_heart_rate", "time": "2026-12-03T07:00:00+05:30", "bpm": 62, "source_app": "Fitbit" },
    { "type": "blood_pressure", "time": "2026-12-03T09:05:00+05:30", "systolic": 118, "diastolic": 76 },
    { "type": "sleep", "start": "2026-12-02T23:10:00+05:30", "end": "2026-12-03T06:30:00+05:30",
      "stages": { "awake": 28, "light": 232, "deep": 85, "rem": 95 } }
  ]
}
```

Each type is the shape Health Connect keeps it in, so the app copies fields
across rather than converting anything:

| `type` | Health Connect source | Send | Range |
|---|---|---|---|
| `steps` | `aggregate(StepsRecord.COUNT_TOTAL)` for the local day (`aggregateGroupByPeriod` with `Period.ofDays(1)` for several days) | `date`, `count`, `as_of` (when you read it) | count 0–200,000 |
| `active_calories` | `aggregate(ActiveCaloriesBurnedRecord.ACTIVE_CALORIES_TOTAL)` for the day, `.inKilocalories` | `date`, `kcal`, `as_of` | 0–10,000 |
| `total_calories` | `aggregate(TotalCaloriesBurnedRecord.ENERGY_TOTAL)` for the day, `.inKilocalories` | `date`, `kcal`, `as_of` | 0–20,000 |
| `distance` | `aggregate(DistanceRecord.DISTANCE_TOTAL)` for the day, `.inMeters` | `date`, `meters`, `as_of` | 0–300,000 |
| `heart_rate` | each `HeartRateRecord.samples[i]` (`time`, `beatsPerMinute`), or `aggregate` with `BPM_AVG`/`BPM_MIN`/`BPM_MAX` over a period | a sample: `time`, `bpm`; or a summary: `start`, `end`, `bpm` (average), optional `min_bpm`, `max_bpm` | 20–250 bpm |
| `resting_heart_rate` | `RestingHeartRateRecord` (`time`, `beatsPerMinute`) | `time`, `bpm` | 20–220 bpm |
| `blood_pressure` | `BloodPressureRecord` (`time`, `systolic`/`diastolic` `.inMillimetersOfMercury`) | `time`, `systolic`, `diastolic` | 50–260 / 30–160, systolic above diastolic |
| `sleep` | `SleepSessionRecord` (`startTime`, `endTime`, `stages`) | `start`, `end`; optional `stages` (minutes `awake`, `light`, `deep`, `rem`); optional `minutes` asleep | at most `end − start` |

`time`/`start`/`end` are the record's instant with its `zoneOffset`, written as
ISO 8601 (`2026-12-03T09:05:00+05:30`). On iOS the HealthKit equivalents are
`HKStatisticsCollectionQuery` (daily steps), heart-rate and resting-heart-rate
samples, the blood pressure correlation, and sleep analysis samples.

Every reading may carry `source_app` (the record's `metadata.dataOrigin`
package or device name, up to 100 characters, or `null`). A heart-rate period
or sleep session can be at most 24 hours. Up to 2000 readings per request; send
a bigger backlog in several requests.

**Steps, calories and distance are one total per day.** Take each total from
Health Connect's aggregate, not by adding up raw records: the aggregate already
removes the overlap when a phone and a watch both count the same walk. Send it
as often as you like (today's total grows during the day; yesterday's can be
sent again the next morning when it is final). The copy with the latest `as_of`
is kept.

**Sleep stages** are the minutes in each of `SleepSessionRecord.stages`:
`awake` (`STAGE_TYPE_AWAKE`, `AWAKE_IN_BED`, `OUT_OF_BED`), `light`, `deep` and
`rem`; leave out a stage the device does not track. If `minutes` is left out it
is worked out: `light + deep + rem` when those are sent, otherwise the session
minus `awake`, otherwise the whole session.

**Sending a reading again.** Each reading has an identity: the `date` for a daily total,
the `time` for a heart-rate sample, resting heart rate or blood pressure, and
the `start` for a sleep session or heart-rate period. Sent again, it replaces
the saved one unless the saved one is newer (a later `as_of` or `end`). So the
same blood pressure reading sent twice is stored once, and an older step total
delivered late cannot replace a newer one.

**Which day.** Daily totals say their `date`. Everything else belongs to the local date
of its time or start, except sleep, which belongs to the day the session
*ended*: last night's sleep counts for today.

Response:

```json
{ "received": 6, "created": 5, "updated": 1, "unchanged": 0, "server_time": "2026-12-03T05:40:00.123456+00:00" }
```

`GET /me/wearable/latest`: each type's newest reading, or `null`. For a daily
total that is the most recent day's; check its `date` to tell today from yesterday.
It has one key per type: `steps`, `active_calories`, `total_calories`, `distance`,
`heart_rate`, `resting_heart_rate`, `blood_pressure`, `sleep`.

```json
{
  "patient_id": "HHS-U-...",
  "steps": { "type": "steps", "date": "2026-12-03", "as_of": "2026-12-03T21:02:00+05:30", "count": 8420, "source_app": null },
  "heart_rate": { "type": "heart_rate", "date": "2026-12-03", "time": "2026-12-03T21:00:00+05:30", "bpm": 72, "source_app": "Fitbit" },
  "resting_heart_rate": null,
  "blood_pressure": { "type": "blood_pressure", "date": "2026-12-03", "time": "2026-12-03T09:05:00+05:30", "systolic": 118, "diastolic": 76, "source_app": null },
  "sleep": { "type": "sleep", "date": "2026-12-03", "start": "2026-12-02T23:10:00+05:30", "end": "2026-12-03T06:30:00+05:30", "minutes": 412, "source_app": null }
}
```

`GET /me/wearable/days?from=&to=`: one entry per day with data:

```json
{
  "date": "2026-12-03",
  "steps": { "count": 8420, "as_of": "2026-12-03T21:02:00+05:30" },
  "active_calories": { "kcal": 320.5, "as_of": "2026-12-03T21:02:00+05:30" },
  "total_calories": { "kcal": 1840, "as_of": "2026-12-03T21:02:00+05:30" },
  "distance": { "meters": 4200, "as_of": "2026-12-03T21:02:00+05:30" },
  "heart_rate": { "avg_bpm": 78, "min_bpm": 58, "max_bpm": 131, "readings": 24 },
  "resting_heart_rate": { "bpm": 62, "time": "2026-12-03T07:00:00+05:30" },
  "sleep": { "minutes": 412, "sessions": 1, "stages": { "awake": 28, "light": 232, "deep": 85, "rem": 95 } },
  "blood_pressure": [ { "time": "2026-12-03T09:05:00+05:30", "systolic": 118, "diastolic": 76, "source_app": null } ]
}
```

`GET /me/wearable/readings?type=heart_rate&from=&to=&limit=500` lists the
readings themselves, oldest first. When `next_after` is not `null`, pass it as
`after` to get the next page.

### Water

The app makes a UUID (`client_id`) when the user taps and keeps it with the
entry until the server confirms. Sending the same `client_id` again returns the
saved entry (`200`) instead of adding a second one, so a retry after a lost
reply cannot count the same glass twice.

```json
POST /api/v1/me/water
{ "client_id": "5b0e9f3a-1c2d-4e5f-8a9b-0c1d2e3f4a5b", "amount_ml": 250, "logged_at": "2026-12-03T09:00:00+05:30", "method": "quick_add" }
```

| Field | Meaning |
|---|---|
| `client_id` | UUID made by the app per entry |
| `amount_ml` | Whole millilitres, 1–5000. The app may show litres; it sends millilitres |
| `logged_at` | When it was drunk; decides the day |
| `method` | `quick_add` or `manual`, optional |

- Adding is never blocked by age: a phone offline for a week can still send its entries.
- An entry can be removed (`DELETE /me/water/{client_id}`) only while its day is
  today or yesterday; older entries return `409`. To change an amount, remove the
  entry and add a new one.

`GET /me/water?date=2026-12-03` (entries newest first, as the app lists them):

```json
{
  "date": "2026-12-03",
  "goal_ml": 2500,
  "total_ml": 750,
  "entries": [
    { "client_id": "5b0e…", "amount_ml": 250, "logged_at": "2026-12-03T09:00:00+05:30", "date": "2026-12-03", "method": "quick_add" }
  ]
}
```

`GET /me/water/days?from=&to=` returns `{ "goal_ml", "days": [{ "date", "total_ml", "entries" }] }`.

### Targets

The patient's own daily goals. Each is `null` until set; `PATCH` changes only the
fields sent, and `null` clears one.

| Field | Screen | Range |
|---|---|---|
| `water_goal_ml` | Water: "Goal: 4.0L" | 250–10,000 |
| `steps_goal` | Workout: steps "/6000" | 100–100,000 |
| `active_minutes_goal` | Workout: active time "/90" | 1–1,440 |
| `active_calories_goal_kcal` | Workout: calories "/500" | 10–10,000 |

Calorie-intake and macro targets will be added here with food logging.

### Validation body

```json
{
  "patient_id": "SYN-0001",
  "agreement": "No",
  "calculated_hhs": 64.5,
  "doctor_hhs": 70.0,
  "reason": "optional"
}
```

## Error behavior

| Code | When |
|---|---|
| 404 | Patient ID not found in the selected source |
| 502 | Backend data source failed (MongoDB unreachable, CSV unreadable, scorer error) — `detail` carries the original exception message |

## Environment

- `.env` at **repo root** with `MONGODB_URI` + `DATABASE_NAME` — required only for `source=payload`. `database.py` loads it via `python-dotenv`.
- CORS allows `localhost:5173` + `localhost:5174` (Vite dev). Vite proxies `/api` so CORS is only relevant for direct browser calls.
