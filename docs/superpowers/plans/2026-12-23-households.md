# Households and Runs Online (Phase 3) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Scan a QR code once to add a treadmill to a household; from then on everyone's runs appear on the website by themselves.

**Architecture:** The tablet asks the server for a pairing and shows its QR code. A signed-in phone approves it, which turns the tablet's secret into that treadmill's key. A background `SyncEngine` on the tablet then sends its people and their new runs. The server decides which online person each tablet profile belongs to, so linking a phone or merging two copies of a person never changes anything on the tablet.

**Tech Stack:** Server: the phase 2 stack plus the `qrcode` crate without its image features. Tablet: Kotlin, OkHttp and Android Keystore, all already there.

**Spec:** `docs/superpowers/specs/2026-12-20-cloud-sync-design.md`, sections 5, 6, 7.1, 8.1-8.3, 8.5, 9.1, 9.2, 9.5, 9.6, 10, 13. Phase 3 of section 14.

**What this phase does not do:** runs go up, nothing comes down. A second treadmill in the household doesn't show the first one's people yet; that, with settings, workouts, history, photos and passwords, is phase 4. Later still (phase 5): several households per person, inviting someone to a household by email, a second manager, export, closing an account, key rotation.

## Global Constraints

- The repo is public: no hostname, email or secret in it. The tablet's server address comes from the git-ignored `kotlin/sync.properties` (`syncBaseUrl=`) into `BuildConfig.SYNC_BASE_URL`. When it is empty, no household UI shows and no request is made.
- Belt safety never depends on the network. `ble/` never calls `data/sync/`. No upload starts while `sessionLive` is true.
- Allowlist: only the fields in the contract below leave the tablet. Never the Gemini key, board or bridge settings, prompts, photos, weight or voice data. A guest's runs are not sent unless the guest is saved as a person.
- Postel: both sides ignore unknown fields and treat null as missing.
- The treadmill's key is `tsd_` plus 32 random bytes in base64url. The server stores only its SHA-256. The tablet stores it encrypted with a non-exportable Keystore AES-GCM key. It is never logged or shown.
- Keys work only on `/v1/*`. Cookies are ignored there. Web forms keep the CSRF and `Origin` checks.
- Limits: 10 pairings started per address per hour, 100 waiting at once, 10 minutes each; 20 people per household; 100 runs per upload; 8 KiB per run; 256 KiB per `/v1` request. Other bodies stay at 16 KiB.
- Logs name the route, status and the account or treadmill id. Never a pairing code, key, name or run.
- No JavaScript. Charts are SVG drawn by the server. Colors come from the app's `Color.kt`.
- Commit, push, publish, deploy and install each need the owner's OK.

**Changes from the spec, for the owner to check**
1. **Removing a treadmill online deletes nothing from the tablet.** The spec wipes the household's people from it. In this phase the tablet holds the only copy of workouts, settings and history, so it just stops sending. The wipe arrives with phase 4, when there is a copy to come back to.
2. **One scan sorts out everybody.** The phone lists the people already on the tablet and asks who each one is. The spec asked on the tablet, one at a time.
3. **The server keeps the link between a tablet's profile and the online person** (`treadmill_people`). The spec re-keyed the tablet's files. This way linking a phone, or finding that two are the same person, is one server change.
4. **The tablet's waiting secret becomes its key** when approved, instead of a second secret handed out once. If the reply is lost, the tablet just asks again.
5. **One household per person for now.** The tables allow more.
6. **Runs under a minute are folded away online**, with a link to show them. 42 of the 59 real runs are under a minute, mostly tests.

## Review Focus

1. The phone isn't signed in, or it's their first visit: after Google, and the welcome page, they land back on the approve page, not the dashboard (Task 2).
2. The tablet loses its connection right after the phone approves: it still ends up connected, and nobody is added twice (Tasks 2, 5).
3. Old runs have short ids that two tablets could share: both runs are kept (Task 5).
4. Someone scans "link my phone" from another person's profile: the phone says whose runs, and how many, before anything moves (Task 3).
5. A run late in the evening shows on the day the walker had, not the next day in UTC (Tasks 4, 5).

## The contract between tablet and server

`docs/sync/device-api.json` holds one example of every message below. Rust and Kotlin tests both load it, so neither side can drift. All calls but the first use `Authorization: Bearer <key>`.

| Call | Send | Get |
|---|---|---|
| `POST /v1/pairings` (no key) | `{"kind":"treadmill","name","people":[{"local_id","name"}]}` | 201 `{"id","key","code":"ABCD-EFGH","url","qr":["1011…",…],"expires_in":600,"poll_every":3}` |
| `POST /v1/pairings` (treadmill's key) | `{"kind":"phone","local_id"}` | The same, without `key` |
| `GET /v1/pairings/{id}` (its key) | | `{"state":"waiting"\|"done"\|"expired"}` |
| `PUT /v1/people` | `{"people":[{"local_id","name"}]}`, everyone on the tablet except the guest | `{"household","treadmill","people":[{"local_id","state":"member"\|"linked"\|"removed"\|"full","runs":<this treadmill's runs held for them>}]}` |
| `POST /v1/runs` | `{"local_id","runs":[Run]}` | `{"saved":[ids],"refused":[{"id","reason"}]}`; a run already there counts as saved |
| `DELETE /v1/treadmill` | | 204 |

`Run` = `{"id": <uuid>, "started_at", "ended_at", "utc_offset_min", "elapsed", "distance", "vert_feet", "calories", "end_reason", "program_name", "program_completed", "is_manual"}`. Seconds, miles, UTC times.

Errors are `{"error": "<word>"}`: 401 `removed` (key unknown or taken back), 403 `person_removed`, 404 `unknown`, 409 `already_linked`, 413 `too_big`, 422 `invalid`, 429 `slow_down` with `Retry-After`. The tablet treats a 401 without the word `removed` as a passing fault.

## File Structure

```
docs/sync/device-api.json         contract examples, used by both test suites
server/migrations/002_households.sql
server/src/households.rs          households, people, treadmills, merging
server/src/pairing.rs             start, look up, approve, expire
server/src/runs.rs                store and read runs, day and week totals
server/src/web/device.rs          /v1 routes, key check, JSON errors
server/src/web/link.rs            /link/{code} pages
server/src/web/household.rs       /household
server/src/web/runs.rs            dashboard and runs pages
server/templates/{link,household,dashboard,runs,run}.html
kotlin/.../data/sync/SyncMessages.kt     the contract's types and RunRecord -> Run
kotlin/.../data/sync/SyncApi.kt          OkHttp calls
kotlin/.../data/sync/SyncState.kt        files/sync/sync.json and the encrypted key
kotlin/.../data/sync/SyncEngine.kt       when and what to send
kotlin/.../ui/screens/household/         QR dialog, Settings section
```

---

## Part A: the server

### Task 1: The contract, and the tables behind it

**Files:** Create `docs/sync/device-api.json`, `migrations/002_households.sql`, `src/households.rs`. Modify `src/accounts.rs`, `tests/live.rs`.

**Produces:**
```sql
households (id PK, name, created_at)
profiles   (id PK, account_id UNIQUE NULL -> accounts ON DELETE CASCADE,
            managed_by NULL -> households ON DELETE CASCADE, name NULL, created_at,
            CHECK ((account_id IS NULL) <> (managed_by IS NULL)))   -- name NULL: use the account's
members    (household_id, profile_id, role 'manager'|'member', added_at, PK (household_id, profile_id))
treadmills (id PK, household_id -> households ON DELETE CASCADE, name, key_hash BLOB UNIQUE,
            created_at, last_seen_at, removed_at NULL)
treadmill_people (treadmill_id, local_id, profile_id NULL -> profiles ON DELETE SET NULL,
            PK (treadmill_id, local_id))                            -- NULL: not sent any more
pairings   (id PK, kind, code_hash UNIQUE, key_hash, name, people_json, treadmill_id NULL,
            local_id NULL, created_at, expires_at, done_at NULL)
runs       (profile_id -> profiles ON DELETE CASCADE, id, treadmill_id NULL ON DELETE SET NULL,
            body_json, ended_at, local_day, elapsed_s, distance_mi, calories, program_name,
            received_at, PK (profile_id, id))
```
- `households::profile_of(t, account_id) -> Result<String>`, `household_of(c, profile_id) -> Result<Option<Household>>`, `create(t, name, manager_profile, now)`, `merge_into(t, from: &str, to: &str)`, `remove_person(t, household, profile)`, `remove_treadmill(t, household, treadmill)`.

- [x] Write failing tests:
  - `every_account_gets_a_profile`: existing accounts from the migration, new ones from `accept_invite`.
  - `merging_moves_runs_and_every_tablets_link`: `from` has 2 runs, one id also in `to`; afterwards `to` holds the union, `treadmill_people` points at `to`, `from` is gone.
  - `merging_never_touches_a_person_with_a_phone`: `from` with an `account_id` is an error and changes nothing.
  - `removing_a_person_without_a_phone_deletes_their_runs`, and `removing_a_linked_person_keeps_theirs`: in both, that household's `treadmill_people` rows become NULL.
  - `the_last_manager_cannot_be_removed`.
  - The migration runs on a copy of a version 1 database with an account and a session, and both still work.
- [x] Implement. All of `merge_into` and `remove_person` is one transaction.
- [x] `make server-test`. Commit.

### Task 2: Add a treadmill by QR code

**Files:** Create `src/pairing.rs`, `src/web/device.rs`, `src/web/link.rs`, `templates/link.html`. Modify `src/web/{mod,guard,auth}.rs`, `Cargo.toml`, `tests/live.rs`.

**Consumes:** Task 1. **Produces:** `POST /v1/pairings` (treadmill), `GET /v1/pairings/{id}`, `GET|POST /link/{code}`; `device::Treadmill { id, household_id }`, an extractor that checks the key, answers 401 `removed`, and sets `last_seen_at` at most once a minute.

The page: "Add **Kitchen treadmill** to your household? The tablet shows **ABCD-EFGH**." A name box for the household only if they have none ("Silver" from the account's name is not guessed; it starts empty and is required). Then a line per tablet person with a drop-down: **Me**, **Same as Joy** (each person here without a phone), **New person, no phone**, **Don't put online**. Default "New person, no phone". (Changed after the final review: everyone here is offered, also those with a phone, and someone with the same name is chosen to begin with. Otherwise adding a treadmill again would double everyone and show a linked person's runs to the manager.) Below it, the "who can see your data" sentence from the welcome page. One button: **Add treadmill**.

- [x] `/v1` has its own router with key auth and JSON errors. `same_origin_posts` skips it, and `whole_body` allows it 256 KiB. Pairing starts, key polling and sign-in each get their own rate counter, so a tablet polling at home can't lock out the phone on the same address.
- [x] Signing in from a link: `/link/{code}` when signed out goes to `/auth/start?link=<code>`. The code, checked as 8 Crockford characters, rides inside the signed state cookie and then the signed welcome cookie, and the end of sign-in goes to `/link/<code>`. No other return address is possible.
- [x] Write failing live tests:
  - `a_new_household_and_treadmill_from_one_scan`: poll says `waiting`, approve, poll says `done`, `PUT /v1/people` with the same key gives the household and everyone's state.
  - `scanning_while_signed_out_comes_back_to_the_link` and `a_first_visit_comes_back_after_welcome`.
  - `an_unapproved_key_opens_nothing`: 401 on `/v1/people` and `/v1/runs`.
  - `approving_twice_adds_one_treadmill`; `polling_after_done_still_says_done`.
  - `an_expired_or_unknown_code_says_so` in plain words, without saying which.
  - `two_people_cannot_both_be_me`: 422, nothing saved.
  - `a_member_who_is_not_a_manager_cannot_add_a_treadmill`.
  - `a_tablet_polling_does_not_use_up_the_sign_in_limit`; `the_eleventh_pairing_in_an_hour_is_slowed_down`.
  - `logs_never_contain_a_code_key_or_name`, extending the existing log test.
  - `a_person_the_phone_did_not_know_about_is_added_on_the_next_send`; the 21st person gets the state `full`.
- [x] Codex rates `qrcode` for reputation, upkeep, license and attack surface. Run `cargo audit`.
- [x] Decode a served matrix with OpenCV's QR reader in a test script and compare it to `url`. Commit.

### Task 3: Link my phone

**Files:** Modify `src/pairing.rs`, `src/web/{device,link}.rs`, `templates/link.html`, `tests/live.rs`.

**Produces:** the `phone` kind. Page: "Are you **Joy**? The 12 runs made as Joy on **Kitchen treadmill** will become yours, and only you will see them online. This can't be undone." Button: **Yes, that's me**.

Approving merges the person into the account's own profile (`merge_into`), and makes that account a member of the household if it isn't in one.

- [x] Failing live tests: `linking_keeps_runs_and_hides_them_from_the_manager`; `a_person_already_linked_cannot_be_linked_again` (409); `someone_in_another_household_is_told_that_is_not_possible_yet`; `another_treadmills_person_cannot_be_named` (404); `linking_twice_with_the_same_phone_is_harmless`.
- [x] Implement. `make server-test`. Commit.

### Task 4: Runs arrive and can be seen

**Files:** Create `src/runs.rs`, `src/web/{runs,household}.rs`, templates. Modify `web/device.rs`, `web/mod.rs`, `assets/app.css`, `README.md`, `scripts/server-dev.sh`.

**Produces:** `PUT /v1/people`, `POST /v1/runs`, `DELETE /v1/treadmill`; pages `/`, `/runs?before=<cursor>&short=1`, `/runs/{id}`, `/household`, each taking `?person=<id>`; `POST /household/treadmills/remove`, `POST /household/people/remove`. `runs::viewable(c, account, person) -> Result<Option<Profile>>` is the only way to a person's runs: yourself, or someone without a phone in a household you manage. Otherwise 404.

- Dashboard: name switcher when there is someone else you may see, 12 weeks of distance as bars with a text label each, totals for the last 12 weeks, the last 10 runs. Days come from `local_day` (`ended_at` plus the offset).
- Totals and bars count every run. Lists leave out those under 60 seconds and end with "Show 42 short runs".
- A missing `ended_at` uses the arrival time. A run with a negative, non-finite or absurd number (over 24 h or 200 miles) is refused with a reason, and the rest of the batch is kept.
- Every removal is confirmed on a page that says what is lost.

- [x] Failing tests: `sending_the_same_runs_twice_changes_nothing`; `one_bad_run_does_not_block_the_rest`; `a_removed_person_gets_403`; `a_removed_treadmill_gets_401_removed`; `unknown_fields_are_ignored`; `an_evening_run_lands_on_the_walkers_day` (23:30 at -480 minutes); `short_runs_are_folded_but_counted`; one test per route that another household's account and key see nothing; `every_contract_example_is_accepted`.
- [x] Add 59 invented runs to the try-out script. Look at every page at 390 px and 1100 px wide, light and dark, and with a keyboard only. Commit.

---

## Part B: the tablet

Depends only on the contract file from Task 1, so it can be built at the same time as Tasks 2 to 4.

### Task 5: Send runs in the background

**Files:** Create `data/sync/{SyncMessages,SyncApi,SyncState,SyncEngine}.kt` and tests. Modify `LocalTreadmillStore.kt`, `di/AppModule.kt`, `app/build.gradle.kts`, `.gitignore`. Create `kotlin/sync.properties.example`.

**Produces:**
- `LocalTreadmillStore.peopleAndRuns(): List<PersonRuns>` (`id`, `name`, `runs`): a copy of what is already in memory, no guest, no disk read under the lock.
- `SyncState`: `files/sync/sync.json` (`household`, `treadmill`, `pairing`, `sent: Map<localId, Set<runId>>`, `refused`) plus the encrypted key behind `interface KeyBox { fun seal(b: ByteArray): ByteArray; fun open(b: ByteArray): ByteArray? }`.
- `SyncEngine.status: StateFlow<SyncStatus>`: `Off`, `NotAdded`, `Pairing(code, url, qr, expiresAt)`, `UpToDate(household, at)`, `Waiting(household, runs, reason)`, `Removed`. `addTreadmill(name)`, `linkPhone(localId)`, `cancelPairing()`, `leave()`.
- `wireRun(run, zone, installId)`: keeps a UUID id; any other id becomes `uuid5(installId, localId + "/" + id)`. The offset is the tablet's zone on the run's own date.

A cycle: `PUT /v1/people`, then unsent runs oldest first, 100 at a time. It starts 2 s after `revision` moves, when the network returns, when a workout ends, and every 5 minutes. Failures wait 5 s, doubling to 15 minutes with jitter, or `Retry-After`. If the server reports fewer runs for a person than were sent, as after a restore, the tablet sends that person's runs again, at most once per app start.

- [x] Failing JVM tests against `MockWebServer`: `a_new_run_is_sent_once`; `a_lost_reply_sends_again_and_settles`; `nothing_is_sent_while_a_workout_is_running`; `the_guest_is_never_sent` and is sent once saved as a person; `old_short_ids_from_two_tablets_stay_different`; `only_contract_fields_leave` (exact key set from a run with every field filled); `a_plain_401_from_a_proxy_changes_nothing`; `removed_stops_sending_and_deletes_nothing`; `a_restored_server_gets_its_runs_back`; `a_killed_pairing_resumes`; `an_empty_address_makes_no_request`; `an_unreadable_key_means_add_again_not_a_crash`; `every_contract_example_is_accepted`.
- [x] A check that `ble/` has no import from `data/sync/`, in the style of `OverlayLegibilityGuardTest`.
- [x] Implement, `make app-test`. Commit.

### Task 6: Household screens on the tablet

**Files:** Create `ui/screens/household/{HouseholdSection,PairingDialog}.kt`, `androidTest/.../HouseholdTest.kt`. Modify `SettingsSheet.kt`, `ProfilePickerScreen.kt`.

- Settings, "Household":
  - not added: "See everyone's runs online" and **Add to a household**, which asks for the treadmill's name first;
  - added: "**Silver** · All runs are online", or "3 runs waiting · no internet", with **Link my phone** for the current person and **Leave household**;
  - removed: "This treadmill was taken out of the household. Everything is still on this tablet." and **Add again**.
- The dialog: QR code on white with a quiet border, code in large type, the address as text for anyone who can't scan, time left, Cancel. When done: "Added to **Silver**".
- Adding a person on a household treadmill shows the "who can see your data" line under the name.
- Pairing can't be opened while a workout is on, and the dialog closes if one starts. Stop stays in reach.

- [x] Failing tests on the uiTest build against `scripts/server-dev.sh` through `adb reverse`: add by scripted approval, see "All runs are online"; link; leave; removal from the website shows the removed text; the dialog closes when the simulated belt starts.
- [x] Decode a tablet screenshot of the QR code with OpenCV. Compare the screens with the app's own look. Commit.

---

## Part C: together, then live

### Task 7: Review and prove it end to end

- [x] Real server, fake Google and the uiTest app together: two people walk on the simulated treadmill, runs appear on the right pages. Then stop the server mid-upload, drop a reply on the way back, change the time zone, restore an older backup: no run lost or doubled.
- [x] Codex reviews the pairing, key, merge and `viewable` code. A fresh reviewer reads the whole branch with the Review Focus list. Fix what they find, test first.
- [x] Update the spec with the changes above, `CLAUDE.md`, `server/README.md` and the README screenshots.

### Task 8: Go live (each step needs the owner's OK)

- [x] Back up the live database and the tablet's data. Deploy the server. The owner's account must still sign in.
- [x] Install the app on the real tablet, with the tablet's data compared before and after.
- [x] The owner approves the pairing on their phone. The link can be sent to them, so they needn't be at the treadmill. They pick "Me" for Scott and "New person, no phone" for Joy.
- [x] Check all 59 runs are online with the right totals, take a short walk at 1.5 mph or less, see it appear, then stop the belt and confirm it.
- [x] `./deploy.sh --restore-drill`.

**Done 2026-12-23.** All 61 runs matched by time, length and distance (59 when this was written, plus two short tests). A 22-second walk at 1.1 mph was online 2 seconds after it ended.
