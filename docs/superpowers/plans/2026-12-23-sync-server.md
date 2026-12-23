# Sync Server (Phase 2) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** The owner can sign in with Google at a public address, invite people, and see that the service is healthy and backed up.

**Architecture:** One Rust binary in `server/` serves plain HTML from a SQLite file. Google sign-in goes through the existing `silver-oauth` identity broker; this service decides who is invited. It runs as one pod on `home-k3s` behind its own Cloudflare Tunnel, deployed from a private instance repo.

**Tech Stack:** Rust 1.98, axum 0.8, tokio, rusqlite 0.44 (bundled SQLite), askama 0.16, jsonwebtoken 12, hmac 0.13, sha2 0.11, tower-http 0.7, tracing, uuid, url, base64, time, getrandom, serde.

**Spec:** `docs/superpowers/specs/2026-12-20-cloud-sync-design.md`, sections 6, 7.1, 9.1 (steps 2-3), 9.7, 10, 11, 12, 13. Phase 2 of section 14.

**What this phase does not do:** no tablet changes, no households, no runs. The dashboard says "No runs yet". Those are phase 3. Phase 1 (tablet groundwork) is independent and can come before or after.

## Global Constraints

- The repo is public: no hostname, tunnel id, email or secret in it. Those live in the private instance repo or Kubernetes Secrets.
- Config comes only from environment variables: `PUBLIC_BASE_URL`, `BROKER_URL`, `BROKER_APP_SLUG`, `BROKER_HANDOFF_SECRET`, `DB_PATH`, `BACKUP_DIR`, `BACKUP_KEEP_DAYS` (default 3), `OWNER_EMAIL`, `LISTEN_ADDR`. A missing or malformed value stops startup and names the variable, never its value.
- `PUBLIC_BASE_URL` must be `https`, except for loopback.
- Handoff check, all required: HS256 only; exact `iss` = `BROKER_URL`; exact `aud` = `BROKER_APP_SLUG`; not expired; `exp - iat <= 60`; `email_verified == true`; `nonce` matches the browser's cookie; `jti` used once.
- Cookies: `__Host-` prefix, `HttpOnly`, `Secure`, `SameSite=Lax`, `Path=/`. The session id is 32 random bytes and only its SHA-256 is stored. Sessions last 30 days, sliding.
- Every POST needs the CSRF token and `Origin` equal to `PUBLIC_BASE_URL`.
- Every response has a CSP with no scripts, `nosniff` and `frame-ancestors 'none'`. Pages with personal data also send `Cache-Control: no-store`.
- No JavaScript, no outside CDN. Colors come from the app's `ui/theme/Color.kt`; fonts and the background photo are the app's own files.
- Logs hold route, status, latency and account UUID. Never emails, tokens, cookies, query strings or bodies.
- The app pod has no outbound network.
- Commit, push, GHCR publish, DNS and cluster changes each need the owner's OK.

**Changes from the spec, for the owner to check**
1. **Folder `server/`, not `rust/sync/`**, and the name `treddy-sync`, not `treadmill-sync`. `rust/` was archived in the cleanup, and the repo now uses the Treddy name.
2. **`Referrer-Policy: same-origin`, not `no-referrer`.** With `no-referrer`, browsers send `Origin: null` on form posts, so the spec's own `Origin` check would reject every button. The sign-in callback itself still sends `no-referrer`.
3. **Only the tables this phase uses.** Household and run tables arrive as numbered migrations with the code that uses them.
4. **The "who can see your data" note is built now, not in phase 5.** It appears when an account is created, and this phase creates accounts.
5. **Backup at 09:50 UTC** (1:50 or 2:50 am Pacific), so it always lands before the 3:20 am machine backup without a time zone library.

## Review Focus

1. Someone signs in with the wrong Google account and sees "not invited": they can pick another account without clearing cookies (Task 3).
2. The invite email differs in case or has spaces: it still matches. Gmail dots and plus signs are not folded together (Task 3).
3. The person presses Back or reloads the callback page: they reach the home page if signed in, or a "try again" page, never an error dump (Task 3).
4. An invited person changes their Google email later: they are found by `sub` and keep their account (Task 3).
5. The backup folder is full or missing: the service keeps running, `/admin` shows the failure, and yesterday's backup is kept (Task 5).

## File Structure

```
server/
  Cargo.toml, Cargo.lock, Dockerfile, README.md
  migrations/001_accounts.sql
  src/main.rs        commands: serve (default), admin invite <email>, restore-check <file>
  src/config.rs      environment to Config
  src/db.rs          open, pragmas, migrations, writer mutex
  src/handoff.rs     verify the broker's JWT (pure)
  src/cookies.rs     signed short-lived cookies (pure)
  src/accounts.rs    invites, accounts, sessions, used_jti
  src/backup.rs      snapshot, prune, check, schedule
  src/web/{mod,auth,pages,admin,guard}.rs   router, sign-in, pages, admin, CSRF/headers/rate limit
  templates/*.html, assets/app.css
  examples/fake_broker.rs     test-only broker; the image never builds it
  tests/live.rs               real binary, random port, temp DB, fake broker
scripts/server-dev.sh         runs the server and fake broker locally
```

The private repo `treddy-sync-instance` holds `kubernetes/{render.py, workloads.yaml, images.lock.json, sync-secrets.sh, sync-secrets.py, deploy.sh, publish.py, test_manifests.py, README.md}`, modelled on `api-router-instance/kubernetes`.

---

## Part A: the server, on this computer only

### Task 1: Config, database and a health check

**Files:** Create `server/Cargo.toml`, `src/{main,config,db}.rs`, `src/web/mod.rs`, `migrations/001_accounts.sql`, `tests/live.rs`. Modify `Makefile`, `CLAUDE.md` (path table, test list).

**Interfaces produced:**
- `Config::from_env(get: impl Fn(&str) -> Option<String>) -> Result<Config, ConfigError>`
- `Db::open(path: &Path) -> Result<Db>`; `Db::write<T>(&self, f: impl FnOnce(&Transaction) -> Result<T>) -> Result<T>`; `Db::read<T>(&self, f: impl FnOnce(&Connection) -> Result<T>) -> Result<T>`
- `web::router(state: AppState) -> axum::Router`, where `AppState { config: Arc<Config>, db: Arc<Db>, clock: fn() -> i64 }`; times are unix seconds.

**Schema 001**
```sql
CREATE TABLE accounts (id TEXT PRIMARY KEY, google_sub TEXT NOT NULL UNIQUE, email TEXT NOT NULL,
  display_name TEXT NOT NULL, role TEXT NOT NULL CHECK (role IN ('owner','member')),
  created_at INTEGER NOT NULL, disclosure_accepted_at INTEGER) STRICT;
CREATE UNIQUE INDEX one_owner ON accounts(role) WHERE role = 'owner';
CREATE TABLE invites (email TEXT PRIMARY KEY, invited_by TEXT REFERENCES accounts(id) ON DELETE SET NULL,
  created_at INTEGER NOT NULL, accepted_at INTEGER) STRICT;
CREATE TABLE web_sessions (id_hash BLOB PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id)
  ON DELETE CASCADE, csrf TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL) STRICT;
CREATE TABLE used_jti (jti TEXT PRIMARY KEY, expires_at INTEGER NOT NULL) STRICT;
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT;
```

- [ ] **Step 1:** Have codex rate the new crates for reputation, maintenance, license and attack surface. Drop or replace any it flags. Read the docs.rs pages for jsonwebtoken 12 (it needs a crypto backend feature: use `rust_crypto`) and rusqlite 0.44 before writing code.
- [ ] **Step 2:** Write failing tests:
  - `missing_variable_is_named_without_its_value`, `http_base_url_is_refused_except_loopback`, `short_handoff_secret_is_refused` (under 32 characters)
  - `migrations_run_once_and_set_user_version`, `a_newer_database_is_refused`, `foreign_keys_are_on`
  - live: `healthz_and_readyz_answer_200`, `readyz_is_503_when_the_database_is_gone`
- [ ] **Step 3:** Run `cargo test` in `server/`. Expected: the new tests fail.
- [ ] **Step 4:** Implement. Pragmas: `journal_mode=WAL`, `synchronous=FULL` (tablets will delete their only board copy once a run is accepted), `foreign_keys=ON`, `busy_timeout=5000`, `temp_store=MEMORY`. Database calls run in `spawn_blocking`. SIGTERM stops accepting and finishes open requests within 10 s.
- [ ] **Step 5:** Add `make server-test` (`cargo fmt --check`, `cargo clippy --all-targets -- -D warnings`, `cargo test`) and run it. Expected: pass. Run `cargo audit`. Expected: no vulnerabilities.
- [ ] **Step 6:** Commit.

### Task 2: Check the broker's sign-in token

**Files:** Create `src/handoff.rs`, `src/cookies.rs`.

**Interfaces produced:**
- `handoff::verify(token: &str, cfg: &HandoffConfig, nonce: &str, now: i64) -> Result<Identity, HandoffError>`; `Identity { sub: String, email: String, jti: String, exp: i64 }`, with `email` trimmed and lowercased
- `cookies::sign(purpose: Purpose, payload: &[u8], expires_at: i64, secret: &[u8]) -> String`; `cookies::open(purpose: Purpose, value: &str, now: i64, secret: &[u8]) -> Option<Vec<u8>>`; `Purpose::{SignIn, Welcome}`

- [ ] **Step 1:** Write a failing table test, `rejects_every_bad_handoff`, one row each: wrong secret, `alg: none`, HS512, wrong `iss`, `iss` with a trailing slash, wrong `aud`, expired by 1 s, `iat` 10 s in the future, 61 s lifetime, `email_verified` false, missing and as the string `"true"`, wrong nonce, empty `sub`, missing `jti`, over 4 KiB. Add `accepts_a_good_handoff_with_unknown_extra_claims`.
- [ ] **Step 2:** Write failing cookie tests: `round_trips`, `a_changed_byte_is_refused`, `expired_is_refused`, `a_sign_in_cookie_cannot_be_used_as_a_welcome_cookie`.
- [ ] **Step 3:** Run them. Expected: fail.
- [ ] **Step 4:** Implement. Clock leeway is 5 s for `iat` and 0 for `exp`. The cookie key is HMAC-SHA256(`BROKER_HANDOFF_SECRET`, `"treddy-sync cookie v1"`), so no second secret is needed. Compare with `verify_slice`.
- [ ] **Step 5:** Run `make server-test`. Expected: pass. Commit.

### Task 3: Signing in

**Files:** Create `src/accounts.rs`, `src/web/{auth,guard}.rs`, `templates/{base,signed_out,welcome,not_invited,try_again}.html`, `examples/fake_broker.rs`, `scripts/server-dev.sh`.

**Interfaces produced:**
- `accounts::find_by_sub`, `pending_invite(email)`, `accept_invite(identity, display_name, now) -> Account`, `create_session(account_id, now) -> SessionSecret`, `session(secret, now) -> Option<(Account, Csrf)>`, `end_session`, `use_jti(jti, exp) -> bool`
- Extractor `SignedIn(Account, Csrf)`: redirects to `/` when there is no session. Extractor `CsrfForm<T>`: 403 unless `Origin` and token match.

**Routes**

| Route | Does |
|---|---|
| `GET /` | Signed out: sign-in page. Signed in: dashboard |
| `GET /auth/start` | Sets the `__Host-tsync_state` cookie (nonce, 10 min), redirects to `BROKER_URL/identity/start` |
| `GET /auth/callback` | Verifies, uses up the `jti`, then: known `sub` gets a session; an invited email goes to `/welcome`; anyone else sees "not invited" |
| `GET, POST /welcome` | Name field and the note, held by a signed 10-minute cookie. Accept creates the account and session |
| `POST /auth/sign-out` | Ends the session |

Sign-in is a link, not a form, because CSP `form-action 'self'` blocks a form that redirects to the broker.

The note, from the spec: "This server is run by {owner display name}, who can technically see your treadmill data (runs, weight, workouts). Traffic passes through Cloudflare." The owner sees only the name field. The JWT carries no name, so the field starts as the part of the email before the `@`.

**Rules:** on start, if there is no owner account, `OWNER_EMAIL` gets an invite. Accepting that invite gives the role `owner`; every other account is `member`. `/welcome` checks again that the invite still exists before it creates anything.

- [ ] **Step 1:** Write the fake broker. `GET /identity/start` answers as `FAKE_EMAIL`, or as `?as=` in dev, and redirects with a signed token.
- [ ] **Step 2:** Write failing live tests with a cookie jar:
  - `owner_signs_in_names_themselves_and_reaches_the_dashboard`
  - `an_invited_person_sees_the_note_and_nothing_is_saved_until_accept`
  - `an_uninvited_person_is_refused_and_can_try_another_account`
  - `invite_matching_ignores_case_and_spaces_but_not_gmail_dots`
  - `a_changed_email_keeps_the_same_account`
  - `a_replayed_callback_makes_no_second_session`
  - `a_callback_in_another_browser_is_refused`
  - `an_invite_removed_during_welcome_creates_nothing`
  - `only_the_owner_email_becomes_owner`
  - `posts_without_origin_or_csrf_are_refused`, `sessions_expire_after_30_idle_days`, `sign_out_ends_the_session_on_the_server`
  - `logs_never_contain_the_token_or_email`
- [ ] **Step 3:** Run them. Expected: fail.
- [ ] **Step 4:** Implement. Rate limit `/auth/*` and `/welcome` to 30 a minute per `CF-Connecting-IP`, in a map capped at 10,000 entries; without that header, use the peer address. Request bodies are capped at 16 KiB and requests time out after 15 s.
- [ ] **Step 5:** Run `make server-test`. Expected: pass. Commit.

### Task 4: The pages and invites

**Files:** Create `src/web/{pages,admin}.rs`, `templates/{dashboard,admin,account}.html`, `assets/app.css`.

**Interfaces consumed:** `SignedIn`, `CsrfForm`. **Produced:** extractor `Owner(Account, Csrf)`: 404 for anyone who isn't the owner.

- `/` shows "Hi {name}" and "No runs yet. They'll show up here once a treadmill is connected."
- `/account` shows name (editable, 1-40 characters), email and sign out.
- `/admin` shows waiting invites with add and remove, accounts, and status: version, database size, last backup time, size and result.
- `admin invite <email>` on the command line does the same as the form.
- Look: the app's `bg_lake.jpg` (resized to 1600 px, under 200 KB) behind dark panels in the app's colors, Quicksand for headings and text. It must work on a phone at 360 px wide, with 44 px targets and WCAG AA contrast.

- [ ] **Step 1:** Write failing tests: `members_get_404_on_every_admin_route`, `owner_adds_and_removes_an_invite`, `a_bad_or_duplicate_email_is_explained_on_the_page`, `names_are_escaped` (`<script>` in a display name), `every_page_has_the_security_headers`, `css_colors_match_the_app` (parses `Color.kt`).
- [ ] **Step 2:** Run them. Expected: fail. Implement. Run `make server-test`. Expected: pass.
- [ ] **Step 3:** Start `scripts/server-dev.sh`, walk through sign-in, welcome, dashboard, account and admin in a real browser at 390 and 1280 px, and take screenshots. A real browser is required here: it is what proves the `Origin` and cookie rules work.
- [ ] **Step 4:** Commit. **Show the owner the screenshots before Part B.**

### Task 5: Backups and restore check

**Files:** Create `src/backup.rs`. Modify `main.rs`, `admin.rs`.

**Interfaces produced:** `backup::run(db: &Path, dir: &Path, keep: usize, now) -> Result<BackupInfo>`; `backup::check(file: &Path) -> Result<Vec<(String, u64)>>` (row count per table).

- [ ] **Step 1:** Write failing tests:
  - `a_backup_taken_during_writes_opens_and_has_every_committed_row`
  - `keeps_the_newest_three_and_ignores_other_files`
  - `a_failed_backup_keeps_yesterdays_and_shows_on_admin`
  - `a_leftover_partial_file_does_not_block_the_next_backup`
  - `restore_check_refuses_a_damaged_file_and_never_writes_to_it`
  - live: `restarting_on_a_restored_backup_keeps_accounts_and_sessions`
- [ ] **Step 2:** Run them. Expected: fail.
- [ ] **Step 3:** Implement. `VACUUM INTO` `<date>.db.partial` on its own connection, `integrity_check`, fsync, rename to `<date>.db`, fsync the folder, then prune. Run daily at 09:50 UTC, and at startup if the last good backup is over 24 h old. `restore-check` copies the file to a temp folder before migrating the copy.
- [ ] **Step 4:** Run `make server-test`. Expected: pass. Commit.

### Task 6: Image and review

**Files:** Create `server/Dockerfile`, `server/Dockerfile.dockerignore`, `server/README.md`.

- [ ] **Step 1:** Write the Dockerfile. Build on `rust:1.98-alpine`, pinned by digest, with `cargo build --release --locked --bin treddy-sync`. The final image is `scratch` with the one binary, user 65532. The build context is the repo root, and the ignore file allows only `server/`, the two fonts and the photo.
- [ ] **Step 2:** Run the image with `--read-only --cap-drop ALL --network none --memory 128m` and check `/readyz` from inside its network namespace, then sign in against the fake broker on a private Docker network. Expected: works, and memory stays under 32 MiB idle.
- [ ] **Step 3:** Check the image holds no secrets, no fake broker and no source: `docker save | tar -t` shows one layer with one file.
- [ ] **Step 4:** Run codex over the whole diff, naming these concerns: handoff verification, nonce and `jti` handling, the welcome cookie, invite-to-account binding, owner role assignment, CSRF and `Origin`, log contents. Fix what it finds.
- [ ] **Step 5:** Run `make server-test` and `cargo audit` again. Commit. **Ask the owner to approve the merge and Part B.**

---

## Part B: going live

Every step that changes something outside this computer waits for the owner's OK, given once for the list.

### Task 7: The private instance repo

**Files:** Create the private repo `treddy-sync-instance`, as laid out above.

- [ ] **Step 1:** Write failing manifest tests: every image pinned by digest; `runAsNonRoot`, read-only root, all capabilities dropped, no service account token on every container, including `cloudflared`; app limits 32 Mi request and 128 Mi limit; one app replica with `Recreate`; default-deny both ways; app ingress only from `app=cloudflared`; app egress empty; `cloudflared` egress to the app pod, to kube-dns, and to the internet without private ranges; no Secret values in the rendered file.
- [ ] **Step 2:** Implement `render.py` and the scripts, copying the patterns in `api-router-instance/kubernetes`. Storage is a `Retain` hostPath volume at `/srv/treddy-sync/`, owned by 65532. `cloudflared` is the official image, two replicas, with its credential Secret mounted 0440 and `fsGroup: 65532`, routing the one hostname to the service and everything else to 404.
- [ ] **Step 3:** Run `deploy.sh --offline-only`. Expected: tests pass, no drift. Commit to the private repo.

### Task 8: Deploy

- [ ] **Step 1:** Repeat the capacity check. On 2026-12-23 the node had 2.5 GiB of memory available, 33% CPU in use and 27 GB of disk free. Stop if under 1 GiB of memory is available.
- [ ] **Step 2:** Publish the image to private GHCR. Create the tunnel and DNS name with `cf`. Register the app with the broker using `npm run register-app -- <slug> <PUBLIC_BASE_URL>/auth/callback`, sending its output straight to the mode-0600 secrets file and never to the terminal.
- [ ] **Step 3:** Run `deploy.sh`: server-side dry run, apply, wait for rollout.
- [ ] **Step 4:** Check from outside the house's network: `/readyz` is 200 over HTTPS; `/admin` signed out goes to sign-in; a forged callback is refused. From a throwaway pod in another namespace the app can't be reached. From inside the app's network, outbound connections fail.
- [ ] **Step 5:** Check the other namespaces are still healthy.
- [ ] **Step 6:** The owner signs in on a phone. This is the first real Google sign-in.

### Task 9: Prove the backup

- [ ] **Step 1:** Trigger a backup, then run `deploy.sh --restore-drill`: a scratch pod runs `restore-check` on the newest file. Expected: integrity ok, one account.
- [ ] **Step 2:** Delete the app pod. Expected: it returns within a minute and the owner is still signed in.
- [ ] **Step 3:** The next morning, check that the 09:50 UTC backup ran and shows on `/admin`.
- [ ] **Step 4:** Add the service to `home-infra/docs/home-development.md`, and update `CLAUDE.md` and the spec's status.

**Later, before anyone outside the house is invited:** a full machine restore drill, account disable and closure, data export and log collection. The spec puts these in phase 5.
