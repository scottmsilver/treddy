# Cloud Sync: Design

Status: approved by the owner 2026-12-22. Phase 0 shipped and phase 2 went live on 2026-12-23. Builds on the requirements doc
(`2026-12-20-cloud-sync-requirements.md`). Where they disagree, the owner decisions recorded on
2026-12-20 and repeated in section 3 take precedence.

**Revised 2026-12-22 for households** (section 3, items 18-22): people belong to a household, its
treadmills share one list of people wherever they are, and a phone is optional.

Code references are to the BLE-only app, now on `main`. Kotlin paths
are under `kotlin/app/src/main/java/com/precor/treadmill/`.

## 1. Intent

A person's profile, runs, saved workouts, program history and display/voice preferences should
be the same on every treadmill in their household, and viewable from a phone or browser away
from the treadmill. The tablet stays fully usable with no network. The audience is the owner plus
a handful of invited friends and family in other homes. The data lives on the owner's home
cluster.

## 2. Goals, non-goals, anti-goals

Goals
- Someone adds a treadmill to their household once, by scanning a QR code. After that, everyone in
  the household is on its picker, with no phone needed.
- A person ideally links their phone (Google sign-in), but can have a profile without one, with or
  without a password.
- A household's treadmills can be in different places and still share its people and their data.
- Runs made anywhere appear on every treadmill in the person's households, and on the web, with no loss
  and no duplicates.
- Profiles, workouts, history and preferences converge across tablets edited offline.
- Full history is kept on the tablet and in the cloud. The caps go away.
- Isolation between households. A household can remove a treadmill or a person. A person with a
  linked phone can export their data and close their account.
- Runs are attributed to the right profile on the tablet (precor-9_3x-2laz). This is phase 0 and
  ships on its own.

Non-goals (v1)
- Live mirroring of a workout in progress, or controlling a treadmill from the cloud.
- Editing data on the web. The web app is read-only apart from account management.
- Run deletion. The tablet can't delete runs today, so sync doesn't add it.
- Strava, Health or Garmin export. Coach-message history.
- A native phone app. iOS tablet support is not built here, but nothing here rules it out.

Anti-goals
- The cloud never becomes authoritative over the tablet, and no tablet feature waits on it.
- No sync code in the BLE engine or anywhere on the speed, incline, stop or pause path.
- No secret or device setting leaves the tablet unless it is on the allowlist.
- No public social features: leaderboards, sharing between accounts, public profiles.

## 3. Constraints and owner decisions

1. Audience: the owner plus a few invited people, each isolated, self-hosted.
2. Data lives in a service on `home-k3s`. Tablets in other homes reach it over public HTTPS.
3. Away from the treadmill: a read-only web app behind sign-in.
4. A profile belongs to one person and can be used on many tablets. Tablets are shared, and
   people sign in and out of their own profile.
5. Sign-in: the tablet shows a QR code and the person signs in with Google on their own phone
   through `silver-oauth-broker`, limited to invited people. The tablet then gets a revocable
   credential for that device and person. An optional 4-digit PIN per profile allows quick
   re-entry on that tablet. (Replaced by items 18-22.) Guest mode stays and uploads nothing unless converted.
6. Conflicts: last writer wins per field for profiles, workouts and preferences. Runs are
   append-only and deduplicated by a stable id. Deletes propagate as tombstones and win only if
   they are newer.
7. No history caps, on the tablet or in the cloud.
8. Fix run attribution first (2laz), with globally unique profile ids and a migration of
   existing local data.
9. Deletion and account closure: data is gone within N days, where N is the server's backup
   retention.
10. Display and voice preferences sync per profile.
11. The server is written in Rust and serves the web app itself.
12. Never synced: the Gemini key, board pairing, transport and bridge settings, diagnostics and
    voice audio. Sync uses an allowlist, not a denylist.
13. Belt safety never depends on the network. `LocalTreadmillStore` stays the local source of
    truth. Sync is an offline-first background queue. No server URL or model id is hard-coded.
    The precor repo is public, so hostnames, tenant ids and secrets stay out of it. No external
    CDN. iOS is secondary. No firmware changes.

Owner answers, 2026-12-21:

14. Backups exist only on sukkot (vzdump keep-last 3). There is no off-site copy, so N = 7 days.
    Tablets still hold full local history, so a lost server is recoverable from them in part.
15. The operator being able to read invitees' data is acceptable if disclosed up front. Each
    invitee sees a short note when they accept the invite. There is no client-side encryption.
16. From `/admin`, the owner can:
    - revoke a household's treadmills;
    - disable their sign-in (an account-disabled state);
    - close their account, which follows the same path as self-closure and deletes within N
      days.

    People can also close their own account.
17. Cloudflare Tunnel terminating TLS is acceptable.

Owner answers, 2026-12-22 (these replace item 5, and item 4 where they differ):

18. People belong to a **household**. All of its treadmills share its people and their data, even
    when the treadmills are in different physical places.
19. Ideally a person signs in with their phone. A person can also have a profile with no phone.
20. Any profile can have a password or not. This isn't highly sensitive data, so the password is a
    privacy gate, not strong security.
21. Nobody needs their phone with them to use a treadmill that is already in their household.
22. A person with a linked phone (their Google account) owns their identity and all their runs, and
    **brings them to a household**. The household never owns them.

## 4. Approaches considered

| Option | For | Against | Verdict |
|---|---|---|---|
| **Rust service** (axum + SQLite) | One static binary with a small memory footprint on a 5.5 GiB Celeron VM. The repo had Rust daemons (`rust/ftms`, `rust/hrm`, now archived) and cross-build tooling. Strong typing on the trust boundary. The binary needs no outbound network. | More code than a BaaS. Templating and auth glue are written by hand. | **Chosen by the owner.** |
| Python service (FastAPI + SQLite) | Closest to the retired `python/server.py` and `python/db.py`, and fast to write. | Adds a Python runtime and its dependency/CVE surface to the cluster. The owner prefers Rust for new always-on services. | Rejected. Reuse `db.py`'s per-profile schema as prior art only. |
| PocketBase (Go BaaS) | Accounts, an admin UI, SQLite and a REST/realtime API with no code. | Its auth model (password or OAuth2 providers) doesn't fit the broker-handoff JWT or QR device pairing, and per-field LWW plus tombstones would be custom hooks anyway. It would put a second admin surface on the public internet. | Rejected. |
| Off-the-shelf sync engines (CouchDB/Couchbase Sync Gateway, PowerSync, ElectricSQL) | Proven replication. | Heavy runtimes, their own auth, and Postgres or Couchbase to operate. The part we would hand-write here is small: LWW over five record kinds plus append-only runs. | Rejected. |
| CRDT library (Automerge) | Rich merging. | Far more than per-field LWW needs. Opaque documents make the web app's queries harder. | Rejected. |

**Server stack.**
- `axum` and `tokio` for HTTP.
- `rusqlite` with the `bundled` feature: SQLite is compiled in, so no system library is needed.
- `askama` for compile-time-checked HTML templates.
- `jsonwebtoken` to verify the broker's HS256 handoff.
- `sha2` and `rand` for token hashing and generation.
- `uuid` for v4/v5 ids.
- `qrcode` to compute the QR matrix.
- `tracing` for logs.
- `tower-http` for body limits and timeouts.

`rusqlite` is preferred over `sqlx` because SQLite runs in-process anyway, a single writer
connection makes change-feed ordering trivially correct (section 8.2), and there's no
offline-query-cache build step. Schema migrations are numbered SQL files applied against
`PRAGMA user_version`, with no extra crate.

## 5. Overview

```
 tablet (Android)                                   home-k3s, namespace treadmill-sync
 ┌───────────────────────────────┐                 ┌──────────────────────────────────┐
 │ UI (Compose)                  │                 │ cloudflared (2 replicas)         │
 │   │                           │   HTTPS via     │        │ ClusterIP only          │
 │ BleTreadmillApi ── BLE engine │   Cloudflare    │ treadmill-sync (Rust, 1 replica) │
 │   │        (no sync calls)    │   Tunnel        │   /v1/*  device API (Bearer)     │
 │ LocalTreadmillStore ◄─ SyncEngine ────────────► │   /*     web app (cookie)        │
 │   files/local_store/          │                 │   SQLite on /srv/treadmill-sync  │
 └───────────────────────────────┘                 └──────────────────────────────────┘
 phone browser ── QR link ──► treadmill-sync ──► silver-oauth identityBroker ──► Google
```

`SyncEngine` is the only new code that talks to the network. It reads and writes the store
through the store's public API and never calls the BLE engine.

## 6. Components and where they live

| Component | Location | Notes |
|---|---|---|
| Sync server | `rust/sync/` (crate `treadmill-sync`) | Binary, migrations, templates, embedded CSS and fonts, `Dockerfile` (static musl binary on a distroless or scratch base). The Pi deploy manifest does not include it. |
| Fake broker (test only) | `rust/sync/tests/support/` | Signs handoff JWTs with a test secret for live tests and emulator runs. It is a separate test binary, so production config can't turn it on. |
| Merge test vectors | `docs/sync/merge-vectors.json` | Canonical LWW and tombstone cases. The Rust and Kotlin tests both load this file and fail if it drifts, the same pattern as `docs/bg-lab/golden.json`. |
| Tablet store changes | `data/local/LocalTreadmillStore.kt` | Per-profile layout, sync metadata, migration (phase 0 and phase 1). |
| Tablet sync | `data/sync/` | `SyncConfig`, `SyncApi` (Retrofit), `SyncEngine`, `SyncCodec` (the allowlist), `Hlc`, `LwwMerge`, `DeviceCredentials`. |
| Tablet UI | `ui/screens/profiles/` | "Add to a household" and "Link my phone" QR screens, add a person, password entry, sync status in Settings. |
| Deployment | private `treadmill-sync-instance` repo | `render.py`, `workloads.yaml`, `images.lock.json`, `sync-secrets.sh`, `deploy.sh`, cloudflared config, manifest tests (home-development.md §6.2). |

**Tablet config.** The base URL is one named value, `BuildConfig.SYNC_BASE_URL`, read at build
time from a gitignored `kotlin/sync.properties`. If it is empty, the sync UI is hidden and the app
behaves as it does today. Debug builds allow an override in debug settings so the app can point at
a dev server. The owner builds and sideloads the APK, including for friends' tablets.

**Server config** comes from environment variables and k8s Secrets only:
- `PUBLIC_BASE_URL`
- `BROKER_URL`: the identityBroker Cloud Run origin (the broker's `IDENTITY_PUBLIC_URL`), not
  the Firebase Hosting domain. Hosting strips every cookie except `__session`, which would drop
  the broker's `__Host-silver_identity` cookie (`silver-oauth/docs/identity-only.md`, "Callback
  routing"). It is also the expected `iss` of the handoff JWT.
- `BROKER_APP_SLUG`
- `BROKER_HANDOFF_SECRET`
- `DB_PATH`
- `BACKUP_DIR`
- `BACKUP_KEEP_DAYS`
- `OWNER_EMAIL` (bootstrap only)

## 7. Data model

### 7.1 Server (SQLite, WAL)

```
accounts   (id UUID PK, google_sub UNIQUE, email, display_name, role 'owner'|'member',
            created_at, disabled_at NULL, disclosure_accepted_at)
            -- closure deletes the row, so there is no closed state
invites    (email PK lowercase, invited_by, created_at, accepted_at)
households (id UUID PK, name, created_at)
profiles   (id UUID PK, account_id UNIQUE NULL FK, managed_by NULL FK households, created_at)
            -- account_id is null for a person with no linked phone; managed_by is then the
            -- household that created them. Exactly one of the two is set.
members    (household_id FK, profile_id FK, role 'manager'|'member', added_at,
            accepted_at NULL,                            -- null until someone added by email accepts
            PRIMARY KEY (household_id, profile_id))      -- a manager must have an account
records    (profile_id, kind, id, fields_json, deleted_t, deleted_d, server_seq, updated_at,
            PRIMARY KEY (profile_id, kind, id))                -- kind: profile|workout|history|prefs
runs       (profile_id, id, body_json, ended_at, elapsed_s, distance_mi, calories,
            program_name, treadmill_id, server_seq, received_at, PRIMARY KEY (profile_id, id))
avatars    (profile_id, sha256, content_type, bytes BLOB, created_at,
            PRIMARY KEY (profile_id, sha256))   -- never shared or looked up across profiles
treadmills (id UUID PK, household_id FK, install_id UNIQUE, name, place NULL, token_hash,
            pending_token_hash, rotate_after, created_at, last_seen_at, revoked_at)
            -- one row per tablet; `place` is free text such as "Beach house"
pairings   (id UUID PK, code_hash, poll_secret_hash, install_id, device_name,
            intent 'add_treadmill'|'link_phone'|'join', profile_id NULL, household_id NULL,
            account_id NULL, created_at, expires_at, approved_at, consumed_at)
web_sessions (id_hash PK, account_id, csrf, created_at, expires_at)
used_jti   (jti PK, expires_at)
meta       (key PK, value)                                     -- next_seq, server HLC, last_backup
```

- `fields_json` maps each field name to `{"v": <value>, "t": <hlc>, "d": "<install_id>"}`.
- Records are keyed by `(profile_id, kind, id)`, so record ids only need to be unique within a
  profile. Only profile ids must be globally unique.
- The server doesn't interpret most field values. The exception is `prefs`, which is allowlisted
  server-side as well (section 8.6). Unknown fields on other kinds are stored and returned
  unchanged, so a newer tablet's fields survive the round trip (Postel).
- Runs keep the full wire body plus the columns the web app queries.

Size limits:

| Item | Limit |
|---|---|
| Field value | 64 KiB |
| Record | 256 KiB |
| Request | 1 MiB |
| Avatar | 256 KiB |

### 7.2 Tablet store after migration (JSON, atomic temp-rename as today)

```
files/local_store/
  device.json          install_id, store_version=2, active_profile_id, guest_mode,
                       active_history_id, active_walked_sec, session_owner_profile_id, hlc
  household.json       household id and name, treadmill name, credential ciphertext
  profiles/<uuid>/     profile.json  prefs.json  workouts.json  history.json  runs.json
                       avatar.jpg  sync.json (cursor, status)
  guest/               same shape, never synced, cleared when a new guest session starts
```

- Each synced record carries a sync envelope. `stamps` holds the field-to-HLC map, `deleted` is a
  stamp or null, and `rev` and `pushed_rev` are counters. A record is dirty when `rev > pushed_rev`.
  Tombstones stay in the same file as `deleted` envelopes with no body. The dirty flag sits in the
  same file as the record, so one atomic write covers both. No separate outbox file is needed.
- Derived fields are recomputed locally and never synced: `lastRun`, `lastRunText`, `usageText`,
  `saved`, `savedWorkoutId`. The store already recomputes them in `enrichHistory` and
  `enrichWorkout` (`LocalTreadmillStore.kt:914-944`).
- Removing a person from the household deletes `profiles/<uuid>/` on each of its tablets.
- **Why keep JSON.** It keeps the existing code and JVM tests and adds no dependency. At this scale
  (about 300 B per run and about 2.5 KB per history entry), five years of one person's use is a
  few MB. Rewriting the whole file stays well under 100 ms. SQLite (the `androidx.sqlite` bundled
  driver, which runs in JVM tests) is the escape hatch. Move to it if a profile passes 5,000 runs
  or 2,000 history entries, or if a measured write exceeds 100 ms. Phase 0 adds a timing test at
  those sizes.

### 7.3 Ids

| Thing | Id | Why |
|---|---|---|
| Profile | UUIDv4, created on the tablet | Must be globally unique. Today the first profile is `"1"` on every tablet (`LocalTreadmillStore.kt:48`). |
| Run | UUIDv5(ns, `board_id/run_seq/elapsed_s/distance_mm/calories_tenths/end_reason/program_crc16`) | Deterministic, so a `LastRunJson` replayed after a tablet crash, or pulled by a second tablet, gets the same id. Today's dedup compares `endedAt = Instant.now()` at fetch time (`BleTreadmillEngine.kt:700`, `LocalTreadmillStore.kt:325-332`), which differs on replay. `run_seq` alone isn't enough because it lives only in RAM and restarts at 1 when the board boots (`session_runtime.rs:248-270`). |
| History entry | UUIDv5(profile_id, `program_fingerprint`, `program.name`) | The store already dedups history by fingerprint and name. A deterministic id makes two tablets loading the same program converge on one entry instead of two. |
| Workout | UUIDv4 | Deliberate saves can be renamed. A rare duplicate from two tablets saving the same program offline is acceptable, and the user can delete one. |
| Prefs | `= profile_id` | One per profile. |
| Device (install) | UUIDv4, generated on first launch, in `device.json` | Identifies the tablet and breaks HLC ties. |

`board_id` is the board's BLE address as the GATT port sees it. Bridge transport may not expose
it. In that case use the bridge's stable identity, or the tablet's `install_id` as a last resort.
With the fallback, a cross-tablet replay could produce a duplicate, which is accepted.

### 7.4 Phase 0 local migration (v1 flat files to v2 per-profile)

The migration runs once in `LocalTreadmillStore.init`, before anything else touches the store.
It is a pure function of the v1 files and is safe to rerun.

1. Copy `local_store/` to `local_store.v1-backup/`. Delete the backup on the first successful
   start more than 30 days later.
2. Generate `install_id`.
3. Give each profile whose id isn't a UUID a new UUIDv4. Move `avatars/<old>.jpg` with it.
   Remap `activeProfileId`.
4. **Attribution.** Today runs, history and workouts are shared by every profile on the tablet.
   - Assign runs and program history to the profile that was `"1"` if it exists, otherwise to the
     active profile.
   - Copy saved workouts into every profile, with fresh ids, so nobody loses a workout they used.
5. Rewrite history ids to the deterministic form and remap `activeHistoryId`. Existing run ids
   (`r-…`) are kept. Only new runs use the deterministic form.
6. Stamp all migrated fields with `t = 0`, so any real edit beats them.
7. Write the v2 tree, then write `device.json` with `store_version = 2` last. That write is the
   commit point. A crash before it leaves v1 untouched, and the next start redoes the migration.

Tests use golden v1 fixtures: one profile, three profiles, guest active, board1 import present,
and a torn `.tmp` file. Each fixture is compared with the expected v2 tree.

### 7.5 Run attribution and durability (phase 0)

Built, with these differences from the text below:
- Switching is refused only while the board is connected and a workout is live. With the link
  down anyone can be picked, because the owner recorded at the start still gets the run.
- The board stops first and latches the run up to a second later. The owner is therefore cleared
  only once the run is stored, or after the board has been idle for 2.5 s with no run latched.
- Who is walking (`session_owner_profile_id`) and whose ended workout still owes a run
  (`run_owner_profile_id`) are separate, because the next workout can start first. The run's owner is
  kept until the board confirms the acknowledgement.
- The board counts runs from 1 at every power-up, so its own numbers can repeat. A run id is
  therefore made from the board's numbers and a random token on the tablet, replaced with each
  acknowledgement, instead of the board's id. Two tablets
  that both read one unacknowledged run therefore give it different ids, which sync must allow for.
- A guest's run that arrives after another guest has taken over is dropped, like the rest of the
  first guest's data.
- The board answers a repeated fetch with `run_seq` 0. That is ignored, not stored as a run.

- The store records `session_owner_profile_id` when a session starts. The engine already observes
  the belt-start transition, and it calls `store.noteSessionStarted()`, a local store call.
  `recordCompletedRun` attributes the run to that owner, falling back to the active profile.
  This fixes the case where the tablet disconnects mid-run and a different person is active when
  the latched run is pulled.
  - Guest sessions record `guest` as the owner.
- **The store enforces no switching mid-session.** Today only the UI blocks it
  (`LobbyScreen.kt:287`, `switchingLocked = workoutActive`); `selectProfile` doesn't check
  (`LocalTreadmillStore.kt:520`, `BleTreadmillApi.kt:250`).
  - `selectProfile`, `startGuest` and leaving a household now return `ok = false, error = "workout active"`
    while `session_owner_profile_id` is set.
  - The owner is cleared when the run is recorded, or when the board reports idle with no
    latched run.
  - Attribution depends on the owner not changing during a session, so the rule belongs in the
    layer that owns the owner. Voice and any future caller are covered too.
- **No implicit default profile.** Today, whenever the profile list is empty,
  `LocalTreadmillStore.kt:116-119` recreates profile `"1"` named "Scott" at 154 lb (the default
  is defined at `:50-58`). After phase 0:
  - An empty profile list stays empty, and the app opens on the picker with "Add profile",
    "Sign in with phone" and "Guest".
  - `DEFAULT_PROFILE_ID` and `defaultProfile()` are deleted.
  - `getUser()` and `updateUser()` fall back to guest defaults (154 lb, no vest) when no profile
    is active, and never invent an id.
  - Without this, signing out of the last profile would bring back a non-UUID `"1"` carrying the
    owner's name, including on friends' tablets.
- **Ack only after a durable write.** `pullAndAckLastRun` (`BleTreadmillEngine.kt:685-727`) sends
  `ack_run` only once the run is durably written to `runs.json`.
  - If the write fails, the board keeps the run latched and the next poll retries.
  - History cursor updates stay best-effort, as hb15 intended. Only the run append has to
    succeed before the ack.
  - Section 16 lists this change to hb15.
- **Guest conversion.** `convertGuest` gains two targets:
  - a new local profile: move `guest/` into `profiles/<new uuid>/`;
  - an existing profile ("this was me"): re-key and merge, gated by that profile's password if it
    has one.

## 8. Sync protocol

Plain HTTPS and JSON under `/v1`. Device calls send `Authorization: Bearer tsd_…` and
`X-App-Version`.

### 8.1 Endpoints (device)

| Method and path | Auth | Purpose |
|---|---|---|
| `POST /v1/pair/start` | none, rate-limited | Begin QR pairing (section 9.1) |
| `POST /v1/pair/poll` | pair id and poll secret | Collect the credential once the phone approves |
| `GET /v1/household` | tablet | The household's name and its people |
| `POST /v1/profiles` | tablet | Add a person with no phone, or bring a local profile into the household |
| `GET /v1/changes?profile=<id>&since=<seq>&limit=500` | tablet | Change feed for one person in the household |
| `POST /v1/push` | tablet | Upload dirty records and new runs, up to 200 items |
| `PUT /v1/avatars/{sha256}` | tablet | Upload an avatar blob (content-addressed) |
| `GET /v1/avatars/{sha256}` | tablet | Fetch an avatar blob |
| `POST /v1/device/rotate` | tablet | Two-phase token rotation (section 9.3) |
| `POST /v1/device/leave` | tablet | Take this treadmill out of the household |

"Tablet" auth is the treadmill's one household credential (section 9.2). Every call that names a
profile returns 404 unless that person is in the treadmill's household.

### 8.2 Change feed

- Every committed change to a `records` or `runs` row takes the next value of a global
  `server_seq` inside the same transaction.
- All writes go through one connection behind a mutex. Sequence order therefore equals commit
  order, and a reader can never pass a lower sequence that commits later.
- `GET /v1/changes` returns rows for the named profile with `server_seq > since`, in order,
  plus `next` and `more`. The tablet keeps one cursor per person in that profile's
  `sync.json`.
- A person new to a tablet pulls from `since = 0`, paginated. The profile is usable straight away, and
  data fills in as it arrives.
- A tablet receives its own writes back in the feed. That's harmless because applying them is
  idempotent, and it's how clamped stamps (section 8.4) reach the tablet.

### 8.3 Push and idempotency

- A push sends each dirty record **in full**, with every field stamp, and new runs as full
  bodies. Operations are idempotent by content, so no request id is needed:
  - Records go through the LWW merge. Replaying a push is a no-op.
  - Runs use `INSERT OR IGNORE` on `(profile_id, id)`. If the same id arrives with a different
    body, the first body is kept and a counter is logged.
- The response holds the canonical merged record for each pushed record and the ids of accepted
  runs.
- After a push, the tablet replaces its local copy with the canonical record and sets
  `pushed_rev = rev`, but only if `rev` hasn't changed since it took the snapshot. Otherwise the
  record stays dirty.
- A record rejected with a 4xx other than 401, 408 or 429 is marked `sync_error` and skipped, so
  one bad record can't block the queue. It shows in the sync status.

### 8.4 Clocks (HLC) and LWW per field

- **Stamp format.** A stamp is `(t, d)`:
  - `t` is a 64-bit hybrid logical clock value: `unix_ms << 16 | counter`;
  - `d` is the writer's `install_id`.
  - Stamps compare lexicographically on `(t, d)`.
- **Tablet clock.** Each tablet keeps an HLC in `device.json`.
  - A local write stamps `max(wall, hlc + 1)`.
  - Every stamp received from the server advances the HLC.
  - So any edit made after seeing a value is stamped after it, whatever the tablet's wall clock
    says.
- **Server clamp.** The server keeps its own HLC. A field stamp more than 2 minutes ahead of
  server time is clamped to the server's next HLC value (keeping `d`), and the clamped stamp is
  returned in the canonical record.
- **What this means for wrong clocks.**
  - A tablet with a fast clock can't make writes that win forever. It effectively gets
    arrival-order stamps.
  - A tablet with a slow clock only makes its own edits lose to genuinely later ones.
  - Causality holds either way, so we don't need to trust tablet clocks.
- **Field groups.** Fields that must change together are one LWW unit:
  - history `progress` = `{completed, last_interval, last_elapsed}`;
  - workout `name` and `program` are written with the same stamp on rename.
- **Merge.** The same function runs on the server and on the tablet when it applies pulled
  records. Both are tested against `merge-vectors.json`.
  1. **Server record is a tombstone with stamp D.** If every incoming field stamp is ≤ D, ignore
     the write and return the tombstone. Otherwise the record **revives**: its body becomes the
     incoming full record and `deleted = null`. A newer edit beats an older delete.
  2. **Incoming delete with stamp D′.** If D′ is greater than every field stamp on the server
     record, tombstone the record and drop its field values immediately. Otherwise ignore the
     delete, because a newer edit exists.
  3. **Otherwise**, for each field keep the value with the greater stamp.
- Tombstones keep only `(profile_id, kind, id, D)`, with no personal data. They live until the
  account closes.
- **Counters.** `times_used` and `last_used` are plain LWW fields. Two tablets incrementing at
  the same time can lose one count. That's accepted because it's a display stat.
- **Profile weight on the board.** A pulled weight or vest change for the active profile reaches
  the board on the next profile select or session start. Sync never calls the engine.

### 8.5 Upload queue and backoff

`SyncEngine` runs in an app-scoped coroutine on `Dispatchers.IO`. It adds no dependency:
WorkManager isn't needed because the app is in the foreground on a dedicated tablet, and dirty
state lives on disk, so a killed process loses nothing.

**Change notifications (new work in phase 1).** Today the store has no change flow, and the UI
reads through one-off suspend calls on `BleTreadmillApi`. Phase 1 adds two pieces:
- `LocalTreadmillStore.changes: SharedFlow<StoreChange>`, where `StoreChange` carries
  `(profileId, kind)`. Every mutating method emits after its write. It uses
  `tryEmit` on a buffered flow and never suspends under the store lock.
- A UI refresh path. `TreadmillViewModel` collects `changes` and re-fetches the affected lists
  (profiles, workouts, history, runs) through the existing `BleTreadmillApi` calls, so records
  pulled by sync show up without navigation. Phase 1 lands it with local writes as the only
  source, so it is testable before any network exists. Phase 4 is the first phase where
  sync-applied records drive it.

**Triggers.**
- A store change, debounced by 2 s, from `changes`.
- Network regained (`ConnectivityManager` callback).
- Every 5 minutes while the app runs.
- When a person or the treadmill joins the household.

**Each cycle.** Refresh the household's people, then for each person:
1. Upload avatar blobs.
2. Push dirty records and runs, oldest first, in batches of up to 200.
3. Pull until `more = false`.
4. Apply pulled records to the store in batches of up to 100. The store lock is never held for
   long (under 50 ms), so UI reads and the run-receipt path aren't starved.

**Failures.**
- Exponential backoff from 5 s to 15 min with jitter. `Retry-After` is honored.
- A 401 response carries a reason:
  - `revoked`: this treadmill was removed from the household (section 9.5);
  - `token_rotated`: retry with the pending token.

### 8.6 What syncs (the allowlist)

`SyncCodec` builds wire DTOs field by field from typed models. Anything not listed below is never
serialized. A snapshot test pins each DTO's field set, so adding a field is a deliberate,
reviewed change.

| Kind | Fields |
|---|---|
| profile | name, color, initials, weight_lbs, vest_lbs, avatar_sha256, passcode_hash, created_at |
| prefs | background_image, trail_thickness, smartass_mode, voice_input_enabled, wake_word_sensitivity, hands_free_workout_commands (wire names) |
| workout | name, program, source, prompt, created_at, times_used, last_used, total_duration |
| history | prompt, program, created_at, total_duration, progress |
| run | `RunRecord` fields plus treadmill_id, board_id, app_version |

**Prefs move per profile (phase 1).** The six prefs keys move out of `ServerPreferences`
(`ServerPreferences.kt:23-37`) into each profile's `prefs.json`. Device defaults remain for guest
and for new profiles. The server stores only the allowlisted prefs keys and logs any others.

**Wire names are unversioned.** Wire names are the semantic names in the table above.
DataStore key suffixes are a local storage detail and stay off the wire:

| DataStore key | Wire and `prefs.json` name |
|---|---|
| `trail_thickness_v2` | `trail_thickness` |
| `hands_free_workout_commands_v2` | `hands_free_workout_commands` |
| `background_image` | `background_image` |

The other keys keep their names. Phase 1 reads the current DataStore keys once, to seed the
active profile's `prefs.json`. If a pref's meaning ever changes incompatibly, the wire gets a new
name, such as `trail_thickness_2`, as an explicit schema change, and the server allowlist is
updated with it.

**Never synced**, and the sync package has no access to them:
- the Gemini key and model names;
- `transport_mode` and `ble_bridge_url`;
- the torture state and the mic-permission flag;
- a typed password (only its salted hash syncs), `active_history_id` and `active_walked_sec`;
- the flight recorder, torture reports and voice audio;
- HRM pairing and board identity, apart from `board_id` on runs.

A unit test asserts that nothing in `data/sync/` references `ServerPreferences`.

### 8.7 Avatars

- **Tablet.** Avatars are re-encoded to at most 512×512 JPEG at quality 85 before being stored
  locally. This also strips EXIF and GPS data and bounds today's unbounded avatar
  (`LocalTreadmillStore.kt:584`).
- **Scoped per profile.** Blobs are keyed by `(profile_id, sha256)`, and the profile must
  be in the calling treadmill's household. One household can never read, confirm the existence of,
  or delete another's blob, even with an identical image.
- **Upload.** `PUT /v1/avatars/{sha256}`:
  - the server checks the hash, the 256 KiB limit and the JPEG or PNG magic bytes;
  - it never decodes the image;
  - it serves avatars with a fixed `Content-Type` and `nosniff`.
- **Reference.** The profile's `avatar_sha256` field (LWW) points at the blob, and the tablet
  uploads the blob before pushing the profile. A daily job deletes blobs no profile references.
- **Download.** A tablet that sees a new hash downloads it and bumps `avatarVersion` so the UI
  reloads.

## 9. Authentication and authorization

### 9.1 Households, people and phones

**What someone sees**

| Situation | What they do |
|---|---|
| New treadmill | Tap "Add to a household" and scan the QR code with a phone, once. Pick or create the household, and name the treadmill |
| Using a treadmill in your household | Tap your name. Type your password if you set one. No phone |
| New person with a phone | "Add profile", then scan the QR code |
| New person without a phone | "Add profile", type a name, optionally set a password |
| Adding a phone later | Settings, "Link my phone", scan. Runs and workouts stay |
| Visiting another household's treadmill | "Add profile", scan, and approve joining that household. Or use Guest |
| No internet, or no household | The treadmill works. Profiles stay on that tablet until it joins one |

**Rules**
- A person with a linked phone exists on their own, with or without a household. Joining one brings
  their whole history, workouts and settings to its treadmills. Leaving takes them away again,
  including runs made on that household's treadmills.
- They can join by scanning the QR code at a treadmill, or a manager can add them by email and they
  accept on the web, so they can arrive without a phone.
- A person can be in more than one household. Their data follows them to all of them.
- A household has one or more managers, who must have a linked phone. Whoever creates it is the
  first. Managers can add and remove treadmills and people, reset a password, and make another
  member with a linked phone a manager.
- A person with no phone belongs to the household that created them. Its managers can see, export
  or delete that person's data on the web. Linking a phone hands control to that person.
- Only invited people can link a phone or create a household. People without a phone need no
  invite, because a household treadmill vouches for them. A household holds at most 20 people.

**When a tablet that already has profiles joins a household**, it goes through them one at a time:
"Is this the same Scott who's already in Silver?" Yes merges the two (below), no adds a new person.
It never matches people by name alone.

**When someone brings an existing identity** and the tablet or household already has a copy of them
(a local "Scott", or a no-phone profile), they're asked whether it's the same person. Yes adds those
runs to their own history.

**QR pairing** is used only to add a treadmill, link a phone, or join a household.

1. **Tablet starts.** The tablet calls `POST /v1/pair/start` with `{install_id, device_name,
   intent: add_treadmill|link_phone|join, profile_id?}`. `link_phone` and `join` need the tablet's
   household credential. The server returns:
   - `pair_id`;
   - `poll_secret`: 32 bytes, kept on the tablet;
   - `user_code`: 8 characters of Crockford base32, shown as `XXXX-XXXX`;
   - `verify_url = <PUBLIC_BASE_URL>/link/<user_code>`;
   - `qr_modules`: the QR bit matrix, so the tablet draws it on a Compose Canvas with no QR
     library;
   - `expires_in = 600` and `interval = 3`.

   Pairing start is limited to 10 per IP per hour, with a global cap of 100 pending pairings.
2. **Phone signs in.** The phone opens `verify_url`.
   - The server sets a `__Host-tsync_state` cookie (signed; holds the nonce and the pairing id)
     and redirects to `BROKER_URL/identity/start?app=<slug>&return_url=<PUBLIC_BASE_URL>/auth/callback&nonce=…`.
     `BROKER_URL` is the Cloud Run origin (section 6).
   - Google sign-in happens on the phone.
3. **Callback.** `/auth/callback` verifies the `silver_oauth` handoff exactly as
   `silver-oauth/docs/identity-only.md` specifies:
   - HS256 with the app's handoff secret;
   - exact `iss` and `aud`;
   - `exp - iat ≤ 60`;
   - `email_verified`;
   - the nonce must match the cookie, and the `jti` is consumed once in `used_jti`.

   Then the allowlist check:
   - an existing account matched by `google_sub`;
   - or a pending invite matched by email. Before the account is created, the phone shows the
     operator note: "This server is run by <owner display name>, who can technically see your
     treadmill data (runs, weight, workouts). Traffic passes through Cloudflare." After
     **Accept**, the server creates the account, binds `sub` and records
     `disclosure_accepted_at`. Declining creates nothing;
   - an account with `disabled_at` set sees a "sign-in disabled" page;
   - otherwise the phone sees a "not invited" page.

   The same check and note apply to web sign-in.
4. **Confirm.** The phone says exactly what will happen, such as "Add *Kitchen treadmill* to
   *Silver*? The tablet shows XXXX-XXXX." Approve is a POST with a CSRF token and an `Origin`
   check. This blunts the attack where someone texts you a link for their own tablet. For
   `add_treadmill`, only a manager can choose an existing household.
5. **Tablet collects.** The tablet polls `POST /v1/pair/poll`. After approval, the server returns
   the result exactly once. For `add_treadmill` that is the household and `token`: `tsd_` plus 32
   random bytes, base64url. The server stores only SHA-256(token).
6. **Merging two copies of a person.** This happens when a tablet's profile turns out to be someone
   already in the cloud:
   - re-key the local rows to the cloud profile id;
   - a workout whose `(fingerprint, name)` matches a cloud workout adopts the cloud id;
   - recompute history ids;
   - the cloud's profile fields and prefs win over the local ones;
   - local runs, workouts and history are then uploaded.

   Merging into a person who has a password asks for it. If `link_phone` finds that the phone's
   account already has a profile, the phone asks before merging, because it can't be undone.

People without a phone never see the operator note on a phone, so "Add profile" on a household
treadmill shows it instead.

The broker needs one `register-app <slug> <PUBLIC_BASE_URL>/auth/callback`. The broker
authenticates any Google account. The allowlist is enforced by this service (the `invites` table),
as the broker's consumer contract requires, so the broker itself needs no change.

### 9.2 Device credential storage

- The token is encrypted with an AES-GCM key held in Android Keystore (non-exportable). The
  ciphertext lives in `household.json`. There is one credential per tablet, not one per person.
- The token is never logged or shown, and it is never in DataStore.
- It works only on `/v1/*` device routes. Cookies are rejected there, and bearer tokens are
  rejected on web routes.

### 9.3 Rotation, expiry and revocation

- **Rotation.**
  - `/v1/changes` responses carry `rotate_after`, set 30 days after issue. Once it passes, the
    tablet calls `POST /v1/device/rotate`.
  - The server stores the new hash as `pending_token_hash` and returns the token.
  - The old token stays valid until the new one is first presented, then it is dropped. A tablet
    that crashes mid-rotation still has a working token.
- **Idle expiry.** A treadmill not seen for 365 days is revoked.
- **Revocation.** A household manager, the owner's `/admin`, or the tablet itself ("Leave
  household") sets `revoked_at`. The next call from that tablet gets 401 `revoked`.
- **Disable (owner only, reversible).** Setting `accounts.disabled_at` blocks that person's web
  sign-in and pairing and ends their web sessions. It doesn't stop a household's treadmills. To do
  that, the owner revokes them.

### 9.4 Password (optional)

- **What it is.** Any profile can have one: 4 or more characters, and digits alone are fine. With
  none set, tapping the name opens the profile. Guest has none.
- **Works on every treadmill in the household, offline too.** It is stored as PBKDF2-HMAC-SHA256
  (random salt, 100k iterations) in the profile's `passcode_hash` field, which syncs like any
  other. The tablet checks it.
- **When it is asked.** Every time the profile is opened from the picker. The profile re-locks
  whenever the app returns to the picker:
  - after 5 minutes of inactivity once a workout is paused or finished (`IDLE_RETURN_MS`,
    `ui/navigation/IdleReturn.kt:15`, wired at `AppNavigation.kt:459`);
  - on manual exit or logout.

  This needs a test: after idle return, opening the profile asks for the password.
- **Wrong tries.** After 5 there is a 30 s wait, doubling each time up to 15 minutes. Nothing is
  ever wiped or permanently locked.
- **Forgot it.** Sign in on the web with the linked phone and clear it, or a household manager
  clears it for a person with no phone.
- **Before a tablet joins a household** there is no way to recover a forgotten password, so one
  can't be set until it has.
- **What it protects.** It keeps people out of each other's profiles. It is not strong security: a
  short password can be guessed from its hash by someone who has broken into a tablet. The owner
  accepted this (section 3, item 20).

### 9.5 Removing people and treadmills

- **Done for now.** "Switch person" goes back to the picker. Nothing is deleted.
- **Remove a person from a household** (a manager, or the person themselves on the web). They
  disappear from its treadmills, which delete their local copy after uploading anything pending.
  Someone with a linked phone keeps their data and any other households. For someone with no phone,
  this deletes their data, and the page says so first.
- **Take a treadmill out of the household.**
  - From the tablet: upload what's pending (10 s limit), warn if anything isn't uploaded, then
    delete the credential and the household's profiles from the tablet.
  - From the web (401 `revoked`): the tablet deletes the household's profiles, including anything
    not uploaded. This is the kill switch for a lost tablet, and losing unsynced runs is the
    stated price.
- **Close an account.** The person's profile is deleted from every household. If they were the only
  manager, they must first make someone else a manager or delete the household.
- **Tablets with no household** work exactly as today.

### 9.6 What an attacker gets

| Attacker | Gets | Doesn't get |
|---|---|---|
| Someone at a household treadmill | The data of anyone with no password. They can also add people with no phone. | A profile with a password, unless it was left open. Managing the household, or the credential itself. |
| Root on a stolen tablet | The local data of everyone in the household, passwords or not, and the tablet's credential. | Anything new once a manager removes the treadmill. Other households. |
| Internet, no invite | Pairing spam, which is rate-limited and expires in 10 min. | Approval needs an invited Google account. Tokens are 256-bit. The app pod has no egress. |
| A household manager | Everything belonging to people with no phone in that household. Can add or remove its people and treadmills. | The web view of members who linked their own phone. Other households. |
| An invited user | Their own profile, and any household they create. Size and rate limits apply. | Other people's data. Admin pages require `role = owner`. |
| The operator (owner) | Can read everyone's data in the database and backups. Can revoke, disable or close any account from `/admin`. | Nothing hidden. This is accepted, and each invitee is shown it before their account is created (section 9.1). |
| Cloudflare | Plaintext of all traffic in transit, because the tunnel terminates TLS at Cloudflare's edge: tokens, handoff JWTs, runs, avatars, web pages. | Data at rest, which stays on home-k3s. This is accepted (section 3, item 17). |

### 9.7 Web sessions

- The callback with no pairing attached creates a web session: a random 32-byte id in a
  `__Host-tsync_session` cookie (`HttpOnly`, `Secure`, `SameSite=Lax`). The server stores its
  hash. The session lasts 30 days, sliding.
- Every POST needs a CSRF token and a same-origin `Origin`.
- Every response sends `Cache-Control: no-store` on data pages, a strict CSP with no inline
  scripts, and `Referrer-Policy: no-referrer`.

## 10. Web app

The web app is rendered on the server with askama. It needs no JavaScript, and charts are inline
SVG drawn on the server. CSS and the app's bundled fonts (from `kotlin/app/src/main/res/font/`)
are embedded in the binary. It reuses the tablet's GlassTheme palette tokens, so it looks like the
app, not a new theme. Units match the app (miles).

| Page | Content |
|---|---|
| `/` | Sign-in, then the dashboard: last 10 runs and 12 weeks of distance, time and run counts as SVG bars |
| `/runs`, `/runs/{id}` | Full run list (paginated, newest first) and run detail, including which treadmill it was on |
| `/workouts`, `/workouts/{id}` | Saved workouts with an SVG speed/incline profile of the intervals |
| `/history` | Program history with completion and resume position |
| `/household` | Its treadmills (name, place, last seen) and its people. Managers can rename and remove both, clear a password, open or export a no-phone person's runs, and delete the household. Shows one household at a time if you're in several |
| `/account` | Export everything as JSON (avatars base64), and close the account (type your email to confirm) |
| `/admin` (owner only) | Invites (add or remove an email) and status (section 12). For each household: its treadmills, with **revoke**. For each account: **disable/enable sign-in** and **close account**, which uses the same code path as self-closure, confirmed by typing the person's email. Admin pages show household, account and treadmill metadata only, never runs or workouts. |

Bootstrapping: on first start, `OWNER_EMAIL` seeds an owner invite. `treadmill-sync admin invite
<email>` is the CLI equivalent, run with `kubectl exec`.

## 11. Deployment, backup, restore, retention

**Cluster.** Follow `home-infra/docs/home-development.md` §6:
- capacity check first;
- dedicated `treadmill-sync` namespace;
- digest-pinned private GHCR image;
- hardened pod: non-root, read-only root filesystem, all capabilities dropped,
  `RuntimeDefault` seccomp, no service account token;
- one replica with Recreate rollout, because SQLite has a single writer;
- requests 32 Mi, limit 128 Mi.

**Storage.** A `Retain` hostPath PV at `/srv/treadmill-sync/` holds the DB and `backups/`.

**Ingress: Cloudflare Tunnel.**
- The existing options are internal only:
  - the Caddy wildcard on sukkot resolves only on the LAN or over Tailscale;
  - the estate ingress on home-k3s has no public DNS.
- `home-instance` already runs a `cloudflared` Deployment on home-k3s that serves a public
  hostname behind silver-oauth (`home-instance/docs/kubernetes-operations.md:9,34,55`). Copy its
  topology, but not its root user:
  - a dedicated tunnel and a two-replica `cloudflared` in this namespace;
  - routing only to the service's ClusterIP;
  - a 404 catch-all.
- **Run `cloudflared` as non-root.** The home-instance connector runs as root only because its
  credential file is projected root-owned and mode 0600 (`kubernetes-operations.md:55`).
  - Use the official image unmodified, pinned by digest, with `runAsUser`/`runAsGroup` set to
    65532 and `fsGroup: 65532`.
  - Mount the tunnel credential Secret with `defaultMode: 0440`. With `fsGroup`, the projected
    file is group-owned by 65532, so the non-root process can read it and nothing else in the
    pod can write it.
  - Read-only root filesystem, all capabilities dropped, `RuntimeDefault` seccomp, no service
    account token.
  - Use a token-based tunnel (`TUNNEL_TOKEN` from the Secret as an env var) if that is simpler;
    either way it stays non-root. The instance repo's manifest test asserts `runAsNonRoot` on
    every container, including this one.
- No NodePort is needed. Tablets on the home LAN use the same public URL.
- The hostname is chosen in the instance repo and never committed here.

**NetworkPolicy.**
- Default deny for ingress and egress in the namespace.
- App ingress only from pods labelled `app=cloudflared`, on the app port.
- **The app pod gets no egress**: JWT verification is local, and nothing else calls out.
- **`cloudflared` egress has two rules.**
  1. Explicitly allow traffic to pods labelled `app=treadmill-sync` on the app port, plus DNS to
     kube-dns.
  2. Allow the internet, excluding private CIDRs.

  The second rule alone is not enough: excluding `10.0.0.0/8` also blocks the app's ClusterIP
  and pod IPs (k3s defaults `10.43.0.0/16` and `10.42.0.0/16`), so the tunnel couldn't reach
  the app. NetworkPolicy is evaluated after the Service is translated to a pod IP, so the first
  rule selects the pod, not a CIDR.
- The manifest test asserts both rules, and a live smoke through the public hostname proves the
  path.
- The app trusts `CF-Connecting-IP` for rate limiting only on connections from the tunnel.

**Backup.**
- The service runs `VACUUM INTO /srv/treadmill-sync/backups/<date>.db` nightly at 02:50 Pacific,
  then `PRAGMA integrity_check` on the copy, and records the result and size in `meta`. It keeps
  `BACKUP_KEEP_DAYS = 3`.
- The 03:20 vzdump (keep-last 3, on `sukkot-backup`) then captures a consistent copy along with
  everything else under `/srv`. VM snapshots of a live WAL database are crash-consistent only,
  so the app snapshot is the one to restore from.

**Restore.**
- `treadmill-sync restore-check <file>` opens a snapshot read-only and runs an integrity check,
  migrations to current, and row counts per table.
- The instance repo's `deploy.sh --restore-drill` copies the newest snapshot into a scratch pod
  and runs it.
- Before the first invite goes out, one full vzdump restore drill into an isolated VM (networking
  and autostart off, per `kubernetes-operations.md:99`) must pass.

**Deletion and retention.**
- Account closure deletes every row for the person in one transaction: profile, memberships,
  records, tombstones, runs, avatars, sessions, pairings and the invite. Household treadmills stay.
- Deleting a workout or history entry drops its body immediately and keeps a bare tombstone.
- Deleted data then survives only in backups:
  - up to 3 days in app snapshots;
  - plus up to 3 more days in a vzdump that captured the last of those snapshots.
- **N = 7 days**, the number the web app states. Backups exist only on sukkot, with no off-site
  copy (owner, section 3 item 14).
- Closure applies equally whether the person or the owner triggers it.
- The 7-day promise covers the server and its backups only. A household
  tablet deletes its local copy the next time it contacts the server. A tablet
  that never reconnects keeps its copy, and the closure page says so.
- Single-site backups are a stated limit: losing sukkot and home-k3s together loses the server
  data. Signed-in tablets still hold their profiles' full history, and re-pairing them to a
  rebuilt server re-uploads it. Runs only on a lost tablet are gone.

## 12. Observability

- **Logs.** JSON logs via `tracing`. Enroll the namespace in `home-logging` (§6.6) and add redact
  patterns for `tsd_…` and `silver_oauth=` to `redact.lua`.
  - Logs never contain bodies, tokens, emails or field values.
  - They identify accounts and devices by UUID.
  - Each request line records route, status, latency, device id, item counts and the reason for
    any rejection.
- **Health.** `/healthz` reports the process is alive. `/readyz` reports the DB is writable and
  migrations are current.
- **`/admin` status.**
  - last backup time, size and integrity result;
  - DB size;
  - accounts;
  - devices with `last_seen_at` and app version;
  - 24-hour push/pull counts;
  - rejected items;
  - clamp events (tablets with skewed clocks).
- **Tablet.**
  - Settings shows, per person: last synced, items pending, last error and next retry.
  - The flight recorder logs sync cycle start and end, counts and HTTP status, with no payloads.

## 13. Testing

Two tiers, as CLAUDE.md requires.

**Server, fast unit tier** (in-process, in-memory SQLite, under 1 s):
- `merge-vectors.json` cases;
- HLC clamp;
- tombstone revival and suppression;
- run dedup;
- handoff JWT verification (bad `aud`, `iss`, `exp`, nonce, replayed `jti`, unverified email);
- allowlist and invite binding;
- token hashing and two-phase rotation;
- household scoping, with one test per route that another household's treadmill gets 404;
- size limits;
- migrations from every prior `user_version`;
- the prefs allowlist.

**Server, live tier.** The real binary on a random port with a temp DB, plus the fake broker:
- the full pairing flow with a cookie jar, including approve and poll;
- web sign-in;
- push and pull;
- two simulated tablets editing offline and converging (same field, delete versus edit, revival);
- revocation mid-sync;
- owner disable: web sign-in and pairing are blocked, and the household's treadmills keep syncing;
- a household with two treadmills: a person added on one appears on the other and opens there with
  no phone, with and without a password;
- a person in two households sees the same data in both, and neither household sees the other's
  people;
- linking a phone to a no-phone person keeps their runs and removes the managers' web view;
- removing a treadmill cuts off that tablet only;
- an invite is accepted only after the disclosure note is accepted;
- owner-triggered closure leaves no rows for the account;
- rotation with a crash between issue and first use;
- account closure;
- backup, `restore-check`, then restart on the restored DB.

**Tablet, fast tier** (JVM, `TemporaryFolder`, as `LocalTreadmillStoreTest` does today):
- phase 0 migration golden fixtures;
- attribution via session owner;
- the deterministic run id surviving replay;
- no ack when the run write fails;
- `merge-vectors.json`;
- the `SyncCodec` allowlist snapshot;
- the store write-time test at 5,000 runs;
- `SyncEngine` against OkHttp `MockWebServer`: backoff, `Retry-After`, 401 handling, quarantine
  of a bad record, a batch apply never holding the lock over 50 ms.

**Tablet, live tier.** A Gradle task gated by `-Psync.live` starts `treadmill-sync` and the fake
broker locally (`scripts/sync-dev.sh`, ports from `worktree.env`). It then runs the real
`SyncEngine` and store against it: pair, upload a run, pull it into a second store instance.

**Emulator.**
- Use `scripts/android_local.py` (exclusive AVD lock, mock-only backend), per
  `docs/local-android-testing.md`.
- Point the debug sync URL override at the host's dev server through `10.0.2.2`.
- The phone side of pairing is scripted over HTTP against the fake broker, so no camera is
  needed.
- Before any emulator run, confirm the transport can't reach a real board or bridge, and check
  the flight log for `bridge_connecting`.
- Sync never touches the belt, so emulator sync tests start no workouts.
- Real runs for end-to-end validation come from the owner walking on the real treadmill. No adb
  taps on lobby program cards.

**Cross-cutting.**
- Run `cargo audit` on the server.
- Run the CVE scan for any app dependency change (none are planned).
- New crates get the codex reputation review the owner's CLAUDE.md requires.

## 14. Phasing

Each phase can be shipped on its own and leaves the app working offline.

| Phase | Scope | Ships value |
|---|---|---|
| **0 (2laz)** | Per-profile layout and migration (7.4), UUID profile ids, removal of the implicit default profile `"1"`, session-owner attribution with a store-enforced switch lock, deterministic run and history ids, durable run before ack, caps lifted, guest bucket and conversion targets. No network. | Fixes the multi-user bug today. |
| 1 | Sync envelope (stamps, rev, tombstones), HLC, per-profile prefs moved out of DataStore (wire names in section 8.6), avatar re-encode, `merge-vectors.json` with the Kotlin merge, the store `changes` flow and ViewModel refresh (section 8.5). Still no network. | Per-person display and voice prefs. Lists refresh on change. |
| 2 | `rust/sync` skeleton: schema with households, web sign-in via the broker, invites, admin page. Instance repo, tunnel, NetworkPolicy, backups, `restore-check`, restore drill. | Owner signs in to an empty, backed-up service. |
| 3 | Create a household and add treadmills by QR, tablet credentials and removal, people with and without a phone, `push` for runs only, web runs and dashboard. | Runs viewable away from home. |
| 4 | Full two-way sync of profile, prefs, workouts and history (LWW and tombstones), avatars, merge, optional password, shared people across the household's treadmills, sync status UI, multi-tablet convergence tests. | Everyone's profile on every household treadmill. |
| 5 | Export, account closure (self and owner), owner disable/enable, invite disclosure note, several households per person, token rotation and idle expiry, workouts and history pages, Loki enrollment. Then invite friends. | Ready for people outside the house. |

## 15. Open items for the builder

- Confirm a stable `board_id` is available in both direct and bridge transport (7.3). If bridge
  mode lacks one, choose between the bridge's identity and `install_id`.
- Confirm that no stop, pause, speed or incline path takes the store lock. If one does, take it
  off that path before phase 4 adds sync traffic to the lock.
- Find where the engine observes the belt-start transition and add `noteSessionStarted()` there
  without adding any I/O to that path.
- Run the home-k3s capacity check (§6.1) before phase 2.
- Pick the public hostname and tunnel in the instance repo, and the broker app slug.
- Decide whether `SYNC_BASE_URL` is also injected for CI builds or stays local-only.
- Check that the timing test holds on the real tablet, not only on the JVM.
- Update `CLAUDE.md` (components, API, persistence) as each phase lands.

## 16. Calls I made (please check)

1. **One phone, one profile.** A profile can exist without a phone. One phone can't own several
   profiles; a child without a phone is a no-phone profile in the household.
2. **Migration attribution.** Existing shared runs and history go to the profile that was `"1"`
   (otherwise the active one). Saved workouts are copied to every profile.
3. **The tablet store stays JSON**, split per profile, with SQLite as the measured escape hatch,
   rather than rewriting the store on SQLite now.
4. **The run append must be durable before `ack_run`.** This narrows hb15's best-effort
   persistence for runs only.
5. **Deterministic UUIDv5 ids** for runs and history entries. Random UUIDv4 for profiles and
   workouts. Existing workout and run ids are kept, since records are scoped by profile.
6. **The tablet sends whole records** with per-field stamps. Deleted records keep no body. An
   edit newer than a tombstone revives the record. Tombstones are kept until account closure.
7. **HLC with a 2-minute future clamp on the server**, rather than trusting tablet wall clocks or
   using pure arrival order.
8. **`times_used` and `last_used` are LWW**, so a concurrent increment may be lost.
9. **QR rendered from a server-supplied bit matrix.** No new Android dependency. WorkManager isn't
   used. The token is stored with Keystore AES-GCM.
10. **Removing a treadmill from the web deletes its unsynced data.** Removing it at the tablet
    warns first. Wrong passwords only add waiting time.
11. **The allowlist lives in this service** (the `invites` table). The broker is unchanged apart
    from `register-app`.
12. **Cloudflare Tunnel** with a dedicated `cloudflared` in the namespace, copying
    `home-instance`. The app pod has no egress.
13. **Nightly app-level `VACUUM INTO` snapshots** (3 kept) underneath the vzdump. This gives
    N = 7 days.
14. **`SYNC_BASE_URL` is set at build time** from a gitignored file. Friends get owner-built APKs.
15. **Web app on the same binary**, server-rendered with no JavaScript, and a small owner admin
    page for invites.
16. **A person cleans up a deleted workout or history entry on their own tablets only.** The web
    app has no edit or delete of data in v1.
17. **The store enforces the mid-session profile-switch lock**, not only the UI, because run
    attribution depends on it.
18. **No implicit default profile.** An empty tablet shows the picker instead of recreating
    `"1"`/"Scott".
19. **Pref wire names carry no `_v2` suffix.** An incompatible change gets a new wire name.
20. **`cloudflared` runs non-root**, with an `fsGroup`-readable Secret (mode 0440) and an
    explicit egress allow to the app pod.
21. **The password is asked on every open from the picker**, and the existing 5-minute idle return
    re-locks the profile.
22. **One credential per tablet**, for the whole household, instead of one per person per tablet.
    It is simpler, and it is what makes phone-free use on a second treadmill possible.
23. **Household managers control no-phone people's data**, until that person links a phone.
24. **Removing a no-phone person from their household deletes them**, since no one else could reach
    the data.

## 17. Questions only the owner can answer

None open. The owner answered all four questions on 2026-12-21: backups, operator readability,
owner powers over accounts, and Cloudflare TLS termination. The answers are recorded in section 3
(items 14-17) and folded into sections 7.1, 9.1, 9.3, 9.5, 9.6, 10 and 11.
