//! A daily copy of the database, and the check that a copy can be used.

use std::fs::File;
use std::os::unix::fs::DirBuilderExt;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use rusqlite::{Connection, OpenFlags};
use serde::{Deserialize, Serialize};
use time::macros::format_description;
use time::{Date, OffsetDateTime};

use crate::db::{self, Db, Error, Result};
use crate::now;

const DAY_S: i64 = 86_400;
/// 01:50 or 02:50 Pacific, always before the 03:20 machine backup that carries these files.
const DUE_S: i64 = (9 * 60 + 50) * 60;
const RETRY_S: i64 = 3_600;
const POLL: Duration = Duration::from_secs(60);
const LOCK: &str = ".lock";
const META: &str = "last_backup";

#[derive(Clone, Default, Serialize, Deserialize)]
#[serde(default)]
pub struct Status {
    /// The last one that worked.
    pub good_at: Option<i64>,
    pub good_bytes: u64,
    /// The last attempt, and what went wrong if it failed.
    pub tried_at: Option<i64>,
    pub error: Option<String>,
}

impl Status {
    pub fn load(c: &Connection) -> Result<Status> {
        Ok(db::get_meta(c, META)?
            .and_then(|json| serde_json::from_str(&json).ok())
            .unwrap_or_default())
    }

    /// Due when nothing good exists since the last scheduled time, which covers the daily run, a
    /// missed one and a brand new server alike. After a failure it is due every hour.
    fn is_due(&self, now: i64) -> bool {
        if self.error.is_some() {
            return self.tried_at.is_none_or(|at| now - at >= RETRY_S);
        }
        let slot = now - (now - DUE_S).rem_euclid(DAY_S);
        self.good_at.is_none_or(|at| at < slot)
    }
}

/// Runs for as long as the server does. A failure is recorded for the admin page and retried.
pub async fn keep_backing_up(db: Arc<Db>, dir: PathBuf, keep: usize) {
    loop {
        let (db, dir) = (db.clone(), dir.clone());
        let attempt = tokio::task::spawn_blocking(move || {
            if db.read(Status::load)?.is_due(now()) {
                run_and_record(&db, &dir, keep, now())?;
            }
            Ok::<_, Error>(())
        });
        if let Ok(Err(e)) = attempt.await {
            tracing::error!(error = %e, "backup failed");
        }
        tokio::time::sleep(POLL).await;
    }
}

pub fn run_and_record(db: &Db, dir: &Path, keep: usize, now: i64) -> Result<u64> {
    let outcome = run(db.path(), dir, keep, now);
    db.write(|t| {
        let mut status = Status::load(t)?;
        status.tried_at = Some(now);
        match &outcome {
            Ok(bytes) => {
                status.good_at = Some(now);
                status.good_bytes = *bytes;
                status.error = None;
            }
            Err(e) => status.error = Some(e.to_string()),
        }
        let json = serde_json::to_string(&status).map_err(|e| Error::Other(e.to_string()))?;
        db::set_meta(t, META, &json)
    })?;
    if let Ok(bytes) = outcome {
        tracing::info!(bytes, "backed up");
    }
    outcome
}

/// Writes `<date>.db` and returns its size. Older copies go only once the new one is safe.
pub fn run(db: &Path, dir: &Path, keep: usize, now: i64) -> Result<u64> {
    let name = OffsetDateTime::from_unix_timestamp(now)
        .ok()
        .and_then(|t| t.format(format_description!("[year]-[month]-[day]")).ok())
        .ok_or_else(|| Error::Other("impossible date".into()))?;
    // Its own connection, so the site keeps working meanwhile. It must never create the database.
    let source = Connection::open_with_flags(db, OpenFlags::SQLITE_OPEN_READ_WRITE)?;
    source.busy_timeout(Duration::from_secs(5))?;

    std::fs::create_dir_all(dir)?;
    // One backup at a time, even from another process. The lock goes when the file closes.
    let lock = File::create(dir.join(LOCK))?;
    lock.lock()?;
    for entry in std::fs::read_dir(dir)? {
        let path = entry?.path();
        if path.extension().is_some_and(|e| e == "partial") {
            std::fs::remove_file(path)?; // Left by a crash.
        }
    }

    let partial = Unfinished(dir.join(format!("{name}.db.partial")));
    let target = partial
        .0
        .to_str()
        .ok_or_else(|| Error::Other("the backup path isn't text".into()))?;
    source.execute("VACUUM INTO ?1", [target])?;
    verify(&Connection::open_with_flags(
        &partial.0,
        OpenFlags::SQLITE_OPEN_READ_ONLY,
    )?)?;

    let file = File::open(&partial.0)?;
    file.sync_all()?;
    let bytes = file.metadata()?.len();
    std::fs::rename(&partial.0, dir.join(format!("{name}.db")))?;
    File::open(dir)?.sync_all()?;
    prune(dir, keep)?;
    Ok(bytes)
}

/// Removes the file unless it was renamed into place, so a failure can't eat the disk.
struct Unfinished(PathBuf);

impl Drop for Unfinished {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

fn prune(dir: &Path, keep: usize) -> Result<()> {
    let mut ours = Vec::new();
    for entry in std::fs::read_dir(dir)? {
        let path = entry?.path();
        let date = path
            .file_name()
            .and_then(|n| n.to_str()?.strip_suffix(".db"))
            .and_then(|n| Date::parse(n, format_description!("[year]-[month]-[day]")).ok());
        if let Some(date) = date {
            ours.push((date, path));
        }
    }
    ours.sort();
    let extra = ours.len().saturating_sub(keep);
    for (_, path) in ours.drain(..extra) {
        std::fs::remove_file(path)?;
    }
    Ok(())
}

fn verify(c: &Connection) -> Result<()> {
    let verdict: String = c.query_row("PRAGMA integrity_check(1)", [], |r| r.get(0))?;
    if verdict != "ok" {
        return Err(Error::Other(format!("damaged: {verdict}")));
    }
    // An empty file counts as a healthy, empty database, so look for our schema too.
    let version: i64 = c.pragma_query_value(None, "user_version", |r| r.get(0))?;
    if version < 1 {
        return Err(Error::Other("not a treddy-sync database".into()));
    }
    Ok(())
}

/// Proves a copy can be restored, without touching it: rows per table after migrating a scratch copy.
pub fn check(file: &Path) -> Result<Vec<(String, u64)>> {
    let scratch = Scratch::new()?;
    let copy = scratch.0.join("check.db");
    std::fs::copy(file, &copy)?;
    verify(&Connection::open(&copy)?)?;
    Db::open(&copy)?.read(|c| {
        let names = db::table_names(c)?;
        if let Some(missing) = db::expected_tables()?.iter().find(|t| !names.contains(t)) {
            return Err(Error::Other(format!("it has no {missing} table")));
        }
        if c.prepare("PRAGMA foreign_key_check")?.exists([])? {
            return Err(Error::Other("some rows point at missing ones".into()));
        }
        names
            .into_iter()
            .map(|name| {
                let count = format!("SELECT count(*) FROM \"{name}\"");
                let rows: i64 = c.query_row(&count, [], |r| r.get(0))?;
                Ok((name, rows as u64))
            })
            .collect()
    })
}

/// A private temporary folder, removed when done. The copy in it holds everyone's data.
struct Scratch(PathBuf);

impl Scratch {
    fn new() -> Result<Scratch> {
        let dir = std::env::temp_dir().join(format!("treddy-{}", uuid::Uuid::new_v4()));
        std::fs::DirBuilder::new().mode(0o700).create(&dir)?;
        Ok(Scratch(dir))
    }
}

impl Drop for Scratch {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const NOON: i64 = 1_800_000_000 - 1_800_000_000 % DAY_S + 12 * 3_600;

    struct Setup {
        dir: tempfile::TempDir,
        db: Db,
    }

    fn setup() -> Setup {
        let dir = tempfile::tempdir().unwrap();
        let db = Db::open(&dir.path().join("t.db")).unwrap();
        db.write(|t| db::set_meta(t, "k", "v")).unwrap();
        Setup { dir, db }
    }

    impl Setup {
        fn backups(&self) -> PathBuf {
            self.dir.path().join("backups")
        }
        fn run(&self, now: i64) -> Result<u64> {
            run(self.db.path(), &self.backups(), 3, now)
        }
        fn names(&self) -> Vec<String> {
            let mut names: Vec<_> = std::fs::read_dir(self.backups())
                .unwrap()
                .map(|f| f.unwrap().file_name().into_string().unwrap())
                .filter(|name| name != LOCK)
                .collect();
            names.sort();
            names
        }
    }

    #[test]
    fn a_backup_taken_during_writes_opens_and_has_every_committed_row() {
        let s = setup();
        std::thread::scope(|scope| {
            let (started, wait) = std::sync::mpsc::channel();
            let db = &s.db;
            let writer = scope.spawn(move || {
                for i in 0..200 {
                    db.write(|t| db::set_meta(t, &format!("row{i:03}"), "x"))
                        .unwrap();
                    if i == 20 {
                        started.send(()).unwrap();
                    }
                }
            });
            wait.recv().unwrap();
            s.run(NOON).unwrap();
            writer.join().unwrap();
        });
        let name = &s.names()[0];
        let c = Connection::open(s.backups().join(name)).unwrap();
        let (rows, last): (i64, String) = c
            .query_row(
                "SELECT count(*), max(key) FROM meta WHERE key LIKE 'row%'",
                [],
                |r| Ok((r.get(0)?, r.get(1)?)),
            )
            .unwrap();
        assert!(rows >= 21);
        assert_eq!(last, format!("row{:03}", rows - 1), "no gaps");
    }

    #[test]
    fn keeps_the_newest_three_and_ignores_other_files() {
        let s = setup();
        std::fs::create_dir(s.backups()).unwrap();
        std::fs::write(s.backups().join("notes.db"), "mine").unwrap();
        for day in 0..5 {
            s.run(NOON + day * DAY_S).unwrap();
        }
        s.run(NOON + 4 * DAY_S).unwrap(); // Twice in a day replaces.
        let names = s.names();
        assert_eq!(names.len(), 4, "{names:?}");
        assert_eq!(names[3], "notes.db");
        assert!(names[0] < names[1] && names[1] < names[2]);
        assert_eq!(names[2], "2027-01-19.db");
    }

    #[test]
    fn a_failed_backup_keeps_yesterdays() {
        let s = setup();
        s.run(NOON).unwrap();
        let before = s.names();
        let gone = s.dir.path().join("missing.db");
        assert!(run(&gone, &s.backups(), 1, NOON + DAY_S).is_err());
        assert!(!gone.exists(), "a missing database must not be created");
        assert_eq!(s.names(), before);
    }

    #[test]
    fn a_leftover_partial_file_does_not_block_the_next_backup() {
        let s = setup();
        s.run(NOON).unwrap();
        let name = s.names()[0].clone();
        std::fs::write(s.backups().join(format!("{name}.partial")), "junk").unwrap();
        s.run(NOON).unwrap();
        assert_eq!(s.names(), [name]);
    }

    #[test]
    fn restore_check_refuses_a_damaged_file_and_never_writes_to_it() {
        let s = setup();
        s.run(NOON).unwrap();
        let file = s.backups().join(&s.names()[0]);
        let good = std::fs::read(&file).unwrap();
        let rows = check(&file).unwrap();
        assert!(rows.contains(&("meta".into(), 1)), "{rows:?}");
        assert_eq!(std::fs::read(&file).unwrap(), good);
        assert_eq!(s.names().len(), 1, "nothing left beside it");

        let mut damaged = good.clone();
        let middle = damaged.len() / 2;
        damaged[4096..middle].fill(0xAA);
        for bad in [
            damaged,
            good[..good.len() / 2].to_vec(),
            vec![],
            b"hello".to_vec(),
        ] {
            std::fs::write(&file, &bad).unwrap();
            assert!(check(&file).is_err());
            assert_eq!(std::fs::read(&file).unwrap(), bad);
        }
        assert!(check(&s.dir.path().join("nope.db")).is_err());
    }

    #[test]
    fn restore_check_refuses_another_programs_database() {
        let s = setup();
        let file = s.dir.path().join("other.db");
        let c = Connection::open(&file).unwrap();
        c.execute_batch("CREATE TABLE recipes (x); PRAGMA user_version = 1;")
            .unwrap();
        drop(c);
        assert!(check(&file).is_err());
    }

    #[test]
    fn backups_at_the_same_time_take_turns() {
        let s = setup();
        std::thread::scope(|scope| {
            let runs: Vec<_> = (0..8).map(|_| scope.spawn(|| s.run(NOON))).collect();
            for run in runs {
                run.join().unwrap().unwrap();
            }
        });
        let names = s.names();
        assert_eq!(names.len(), 1, "{names:?}");
        assert!(check(&s.backups().join(&names[0])).is_ok());
    }

    #[test]
    fn a_failure_leaves_no_partial_file_and_old_ones_are_cleared() {
        let s = setup();
        std::fs::create_dir(s.backups()).unwrap();
        std::fs::write(s.backups().join("2026-01-01.db.partial"), "abandoned").unwrap();
        let other = s.dir.path().join("other.db");
        Connection::open(&other)
            .unwrap()
            .execute_batch("CREATE TABLE recipes (x)")
            .unwrap();
        assert!(run(&other, &s.backups(), 3, NOON).is_err());
        assert!(s.names().is_empty(), "{:?}", s.names());
    }

    #[test]
    fn due_once_a_day_after_a_miss_and_hourly_after_a_failure() {
        let slot = NOON - NOON % DAY_S + DUE_S;
        let status = |good_at, tried_at: Option<i64>| Status {
            good_at,
            tried_at,
            error: (good_at != tried_at).then(|| "full".to_owned()),
            ..Status::default()
        };
        assert!(status(None, None).is_due(NOON));
        let good = status(Some(slot + 60), Some(slot + 60));
        assert!(!good.is_due(slot + 120));
        assert!(!good.is_due(slot + DAY_S - 1));
        assert!(good.is_due(slot + DAY_S));
        // A good one just before the slot must not delay it past the machine backup.
        assert!(status(Some(slot - 60), Some(slot - 60)).is_due(slot));
        // A failure after today's good one is still retried, as the admin page promises.
        let manual = status(Some(slot + 60), Some(slot + 7_200));
        assert!(manual.is_due(slot + 7_200 + RETRY_S));
        let failed = status(Some(slot - DAY_S), Some(slot));
        assert!(!failed.is_due(slot + RETRY_S - 1));
        assert!(failed.is_due(slot + RETRY_S));
    }
}
