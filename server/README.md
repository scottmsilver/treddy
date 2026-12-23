# Sync server

A small website that shows everyone's runs, and the service the tablets send them to. It does Google
sign-in, invites, households, an owner's admin page and nightly backups. One Rust binary, one SQLite file.

Design: [cloud sync](../docs/superpowers/specs/2026-12-20-cloud-sync-design.md), phases 2 and 3.
Plans: [sync server](../docs/superpowers/plans/2026-12-23-sync-server.md),
[households](../docs/superpowers/plans/2026-12-23-households.md).

## Try it

```bash
scripts/server-dev.sh      # from the repo root; then open http://localhost:8791
scripts/server-dev.sh --with-runs   # the same, with a household and 59 invented runs
make server-test           # formatting, lints, unit tests, live tests of the real binary
```

The try-out script uses a fake Google sign-in (`examples/fake_broker.rs`) and a database it deletes
when it stops. The fake is an example, so no release build includes it.

## How runs get here

1. The tablet asks for a pairing and shows its QR code.
2. A signed-in phone opens the code's page, says who each person on the tablet is, and approves.
   The tablet's secret is now that treadmill's key.
3. The tablet sends its people and their new runs to `/v1/*`. Every message has an example in
   [`docs/sync/device-api.json`](../docs/sync/device-api.json), which the tests here and in the app both use.

Someone with a phone sees only their own runs. Whoever runs the household also sees the runs of its
people without a phone. `runs::viewable` decides this, and every page about runs goes through it.

`server/tests/decode_qr.py` checks a served QR code with OpenCV's reader.

## Commands

| Command | Does |
|---|---|
| `treddy-sync` | Runs the site |
| `treddy-sync admin invite <email>` | Invites someone, the same as the admin page |
| `treddy-sync admin sign-out <email>` | Ends all of one person's sessions, for a lost phone or laptop |
| `treddy-sync backup` | Backs up now |
| `treddy-sync restore-check <file>` | Proves a backup can be restored, without changing it |

## Settings

All from environment variables. A missing or bad one stops startup and is named.

| Variable | What |
|---|---|
| `PUBLIC_BASE_URL` | The site's address, such as `https://sync.example`, with no slash at the end |
| `BROKER_URL` | The identity broker's address. Its tokens must name it exactly |
| `BROKER_APP_SLUG` | This app's name at the broker |
| `BROKER_HANDOFF_SECRET` | Shared with the broker, 32 characters or more |
| `DB_PATH`, `BACKUP_DIR` | Where the data and its copies go |
| `BACKUP_KEEP_DAYS` | Copies to keep, 3 if unset |
| `OWNER_EMAIL` | Invited automatically until the owner has signed in once |
| `LISTEN_ADDR` | Such as `0.0.0.0:8080` |

## Things to know

- **It must sit behind the tunnel.** It believes the `CF-Connecting-IP` header when it limits sign-in
  tries, so nothing else may be able to reach its port.
- **The first person to accept with `OWNER_EMAIL` becomes the owner**, so sign in right after deploying.
  If the address was ever mistyped, remove the wrong one from "Waiting to join".
- **Backups run at 09:50 UTC**, before the nightly machine backup, and at startup if one was missed.
  A failure shows on the admin page and is retried every hour.
- **Logs never hold emails, tokens, pairing codes, keys, names, runs or addresses asked for**, only
  the route's pattern and the id of the account or treadmill.
