# Treadmill cloud sync: requirements

Dec 20, 2026 · @Scott Silver

A profile, its runs, saved workouts and history should be the same on every treadmill tablet the person uses and viewable away from the treadmill, while the tablet keeps working fully with no network. This draft states requirements only; no architecture, vendor or protocol is chosen. Items marked (proposed) were inferred, not found in the code.

## Open questions

The first three decide most of the design; the rest refine it.

1. **Who is the audience?** (a) The owner’s household only: simple auth, a shared backend on owned infrastructure. (b) A handful of friends or family in other homes: per-account isolation, still self-hosted. (c) A public product: real multi-tenant accounts, abuse handling, privacy law, support cost. Decided: (b).
2. **Where does the data live?** (a) A service on the home cluster: owned data, but a treadmill away from home needs public ingress, and a home outage stops sync. (b) The Cloudflare edge: reachable anywhere, near-zero cost, vendor lock-in. (c) A managed backend vendor. Whether a non-home treadmill can reach it is the deciding factor. Decided: (a).
3. **How are workouts seen away from the treadmill?** (a) A read-only web page behind sign-in (cheapest). (b) A phone app (the iOS app exists; large effort). (c) Export only, to Strava, Health or Garmin (small, but not sharing). This decides whether the server needs a read API and a UI at all. Decided: (a), a web app.
4. **Who owns a profile?** (a) A person, usable on many tablets. (b) A household, shared by all its tablets. (c) Both. Drives the data model and access rules. Decided: (a). A tablet is shared, and people sign in and out of their own profile on it. Updated 2026-12-22: people belong to a household whose treadmills, wherever they are, share its people. A phone is ideal but optional, and so is a password. See the design, section 3, items 18-22. A person with a linked phone owns their identity and runs, and brings them to a household.
5. **Which sign-in method?** Every session is either signed in or a guest; the question is how sign-in works. Options: Google Sign-In, a pairing code or QR from a phone, or a device token the owner issues. Each has different effort and different exposure on a shared treadmill.
6. **Conflict rule for profiles and workouts edited on two tablets:** last writer wins per field (simple), per-record versions with a prompt, or no concurrent edits. Runs are append-only either way. Decided: last writer wins per field.
7. **History caps:** keep the local 200-run and 50-history caps with full history only in the cloud, or lift them? Decided: lift them; the tablet keeps full history too.
8. **Are runs attributed to a profile today?** No profile id was found on `RunRecord`. If it is missing, fixing it is a prerequisite. Decided: fix it first. Confirmed in the code: runs, program history and saved workouts share one file per tablet, so every profile sees the same ones today.
9. **Deletion and account closure:** remove data immediately, or within N days of backup rotation? Decided: within N days, where N is the server’s backup retention.
10. **Display and voice preferences:** sync them per profile, or data only? Low impact; default is data only. Decided: sync them per profile.

The board’s own record store (`net/store.rs`) is not a question: it is deleted with the rest of the Wi-Fi code in the drop-Wi-Fi plan, so the tablet is the only store.

## Scenarios

1. **One person, two treadmills** (home and a second house or gym): sign in on tablet B, pick my profile, and my saved workouts and history are there. A run on B appears on A.
2. **Household sharing:** two people each have a profile usable on every household tablet. No cross-household sharing in v1 (proposed).
3. **Guest:** runs without an account; nothing leaves the device unless they convert to a profile, as `convertGuest` does today.
4. **Away from the treadmill:** see runs and progress from a phone or browser in a web app.
5. **Offline, even mid-run:** run, save and resume work normally; changes upload later, in order, with nothing lost.
6. **New or replaced tablet:** sign in and restore profiles, avatars, workouts, runs and history. Device-specific state (Gemini key, board pairing, transport) is entered again, never restored.
7. **Same profile edited offline on two tablets:** they converge without losing a run.

## What syncs

User data syncs; device state, diagnostics and secrets never leave the tablet. The rule is an allowlist, not a denylist.

| Item | Sync | Why |
| --- | --- | --- |
| Profile fields (name, colour, initials, weight, vest) | Yes | The core of sharing profiles |
| Avatar | Yes, size-limited | Part of the profile’s identity |
| Runs | Yes, append-only | The main value; immutable once finished |
| Program history | Yes | Needed to resume and to see workouts |
| Saved workouts | Yes | Core sharing value |
| Display and voice preferences | Yes, per profile | Convenience; low risk |
| Resume cursor (`activeHistoryId`, `activeWalkedSec`) | No | Tied to the program loaded on one board |
| Active profile, guest mode | No | Per-device UI state |
| Transport mode, bridge URL, torture state, mic-permission flag | No | Per device |
| Gemini model names | No | Per-device config; defaults live in code |
| Board identity, HRM pairing | No | Hardware-specific |
| Flight recorder, torture reports, voice audio | No | Diagnostics and privacy |
| Gemini API key | Never | A secret; the repo is public |
| Coach messages | Not stored today | Don’t add them as a side effect |

## Requirements

### Functional

1. F1. A user can create or sign in to an account from the tablet.
2. F2. Each profile is owned by an account, which can make it available on more tablets (proposed).
3. F3. Runs, history, saved workouts and profile fields made on one tablet appear on the user’s other tablets with no manual export.
4. F4. Runs are append-only and deduplicated by a stable id, so a run uploaded twice, or replayed from the board’s latched `LastRunJson`, is stored once.
5. F5. Deleting a profile or workout propagates as a tombstone and never comes back from a stale tablet.
6. F6. Guest data is never uploaded unless converted.
7. F7. A signed-in user can view runs and workouts away from the treadmill in a web app.
8. F8. A user can export all their data in an open format (JSON, optionally GPX, FIT or TCX) and delete their cloud data and account (proposed).
9. F9. A new tablet can be restored from the cloud to a working state.
10. F10. The UI shows sync state: last synced, pending, failing (proposed).
11. F11. Every run carries its profile id (missing today; fixed before sync) (proposed).
12. F12. Every run records which tablet and board produced it (proposed).

### Non-functional

- **Offline-first:** the tablet is the working copy. The cloud never blocks start, stop, speed, incline or save. Sync is a background queue with retry and backoff.
- **Conflicts:** runs never conflict. Profile and workout edits use last writer wins per field. A delete wins over an edit only if newer.
- **Latency:** eventual; seconds to minutes online. No live-run mirroring.
- **Privacy:** weight, HR, calories and run times are health data. Collect the minimum, encrypt in transit and at rest, no analytics or third-party sharing by default, never raw voice audio.
- **Security:** authenticated, with per-profile authorization; secrets excluded by an allowlist; per-device credentials that can be revoked; no endpoints, keys or tenant ids in the public repo.
- **Cost:** near zero for a handful of users on infrastructure the owner already runs (proposed). Data volume is tiny.
- **Durability:** server data is backed up; a tablet wipe loses nothing already synced; restore is tested.
- **Compatibility:** older app versions tolerate newer records (Postel’s law); the schema is versioned.

## Constraints and non-goals

### Constraints

- Belt safety never depends on the network. No sync code in the BLE control path; a slow or failing sync cannot affect motion.
- Sync lives below the UI, next to `LocalTreadmillStore`, which stays the single local source of truth.
- No hard-coded server URL or model id: one named constant or config value per service. No external CDN.
- Public repo: no secrets, tenant ids or private hostnames committed.
- The local caps (50 history, 200 runs) are lifted: the tablet and the cloud both keep full history.
- Ids must be globally unique before data merges across tablets. Today every tablet’s first profile is `"1"` (`LocalTreadmillStore.kt:48`).
- The board latches one run; the tablet acknowledges it only after it is durably stored locally.
- The iOS app is secondary: don’t block on it, don’t preclude it.

### Non-goals

- No live-workout mirroring and no remote control of a treadmill from the cloud.
- No syncing of the Gemini key, board pairing or any secret.
- The cloud never becomes authoritative over the tablet; nothing degrades offline.
- No social features, leaderboards or public profiles in v1.
- No firmware changes in v1 (proposed).
- No coach-message history as part of sync.

## What exists today

The tablet stores everything in flat JSON files under `files/local_store/`, rewritten whole with an atomic rename; well under 1 MB per profile, excluding avatars. Paths are in the BLE-only app branch (`feat/ble-only-app`).

| Item | Where | Size and growth |
| --- | --- | --- |
| Profiles | `profiles.json` (`LocalTreadmillStore.kt:26,43,81-85`) | Tiny; also holds the per-device active profile and guest flag |
| Avatars | `avatars/<id>.jpg` (`LocalTreadmillStore.kt:560-589`) | One JPEG per profile; size not limited in code |
| Runs | `history.json` runs, cap 200 (`:47,67-79`) | About 250 B each; oldest dropped silently |
| Program history | `history.json` history, cap 50 (`:46`) | Full program plus a resume position |
| Saved workouts | `workouts.json` (`:24,62-65`) | 1-3 KB each, no cap |
| Settings | DataStore (`ServerPreferences.kt:23-37`) | Tiny; mixes per-device and per-person preferences |
| Gemini API key | DataStore (`ServerPreferences.kt:32,152`) | Secret; never synced |

The board keeps one latched run (`LastRunJson`, cleared when the tablet acknowledges it), the HRM pairing and the current user metrics. It has no run history.

Existing infrastructure (from `home-infra/docs/home-development.md`): public HTTPS through Caddy on `sukkot`, always-on services on `home-k3s` with nightly backups, Cloudflare (Workers, Access, Tunnels, DNS) through the `cf` CLI, and the `silver-oauth-broker` Google sign-in, which is allowlisted to one account today. No sync or accounts service exists, and git history has no earlier design.

**Surprises:**

- No profile id was found on `RunRecord`, and runs, program history and saved workouts share one file per tablet, so every profile on a tablet sees the same ones.
- Every tablet’s default profile id is `"1"`, so ids collide across tablets.
- The tablet doesn’t persist coach messages; only the old Pi database did.
- The local caps drop old runs silently today.
