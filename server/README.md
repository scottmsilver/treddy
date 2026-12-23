# Sync server

A small website and, later, the sync service for the tablets. So far it does Google sign-in,
invites, an owner's admin page and nightly backups. One Rust binary, one SQLite file.

Design: [cloud sync](../docs/superpowers/specs/2026-12-20-cloud-sync-design.md), phase 2.
Plan: [sync server](../docs/superpowers/plans/2026-12-23-sync-server.md).

## Try it

```bash
scripts/server-dev.sh      # from the repo root; then open http://localhost:8791
make server-test           # formatting, lints, unit tests, live tests of the real binary
```

The try-out script uses a fake Google sign-in (`examples/fake_broker.rs`) and a database it deletes
when it stops. The fake is an example, so no release build includes it.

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
- **Logs never hold emails, tokens or addresses asked for**, only the route's pattern and the account's id.
