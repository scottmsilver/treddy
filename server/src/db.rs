//! SQLite persistence layer: WAL mode, schema migrations, and separate
//! single-writer / reader connections so commit order matches sync order.

use std::path::{Path, PathBuf};
use std::sync::{Mutex, MutexGuard};

use rusqlite::{Connection, OptionalExtension, Transaction, TransactionBehavior};

pub type Result<T> = std::result::Result<T, Error>;

#[derive(Debug)]
pub enum Error {
    Sqlite(rusqlite::Error),
    Io(std::io::Error),
    Other(String),
}

impl std::fmt::Display for Error {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Error::Sqlite(e) => write!(f, "database: {e}"),
            Error::Io(e) => write!(f, "file: {e}"),
            Error::Other(e) => f.write_str(e),
        }
    }
}

impl From<rusqlite::Error> for Error {
    fn from(e: rusqlite::Error) -> Self {
        Error::Sqlite(e)
    }
}

impl From<std::io::Error> for Error {
    fn from(e: std::io::Error) -> Self {
        Error::Io(e)
    }
}

const MIGRATIONS: &[&str] = &[
    include_str!("../migrations/001_accounts.sql"),
    include_str!("../migrations/002_households.sql"),
];

pub fn table_names(c: &Connection) -> Result<Vec<String>> {
    let mut names = c.prepare(
        "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
         ORDER BY name",
    )?;
    Ok(names
        .query_map([], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?)
}

/// The tables every up-to-date database has.
pub fn expected_tables() -> Result<Vec<String>> {
    let mut c = Connection::open_in_memory()?;
    migrate(&mut c)?;
    table_names(&c)
}

/// One connection writes and one reads. A single writer keeps change order equal to commit order,
/// which the sync feed will rely on.
pub struct Db {
    path: PathBuf,
    writer: Mutex<Connection>,
    reader: Mutex<Connection>,
}

impl Db {
    pub fn open(path: &Path) -> Result<Db> {
        let mut writer = connect(path)?;
        // A tablet forgets its only other copy of a run once we accept it, so every commit is synced.
        writer.pragma_update(None, "journal_mode", "WAL")?;
        migrate(&mut writer)?;
        let reader = connect(path)?;
        reader.pragma_update(None, "query_only", true)?;
        Ok(Db {
            path: path.to_owned(),
            writer: Mutex::new(writer),
            reader: Mutex::new(reader),
        })
    }

    pub fn path(&self) -> &Path {
        &self.path
    }

    pub fn write<T>(&self, f: impl FnOnce(&Transaction) -> Result<T>) -> Result<T> {
        let mut writer = lock(&self.writer);
        let transaction = writer.transaction_with_behavior(TransactionBehavior::Immediate)?;
        let value = f(&transaction)?;
        transaction.commit()?;
        Ok(value)
    }

    pub fn read<T>(&self, f: impl FnOnce(&Connection) -> Result<T>) -> Result<T> {
        f(&lock(&self.reader))
    }

    /// Fails unless the file is still there and a write could start.
    pub fn check_ready(&self) -> Result<()> {
        std::fs::metadata(&self.path)?;
        self.write(|t| Ok(t.query_row("SELECT count(*) FROM meta", [], |_| Ok(()))?))
    }
}

pub fn get_meta(c: &Connection, key: &str) -> Result<Option<String>> {
    Ok(
        c.query_row("SELECT value FROM meta WHERE key = ?1", [key], |r| r.get(0))
            .optional()?,
    )
}

pub fn set_meta(c: &Connection, key: &str, value: &str) -> Result<()> {
    c.execute(
        "INSERT INTO meta (key, value) VALUES (?1, ?2)
         ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        [key, value],
    )?;
    Ok(())
}

fn lock(connection: &Mutex<Connection>) -> MutexGuard<'_, Connection> {
    // A panic mid-transaction already rolled it back, so the connection is still good.
    connection.lock().unwrap_or_else(|e| e.into_inner())
}

fn connect(path: &Path) -> Result<Connection> {
    let c = Connection::open(path)?;
    c.busy_timeout(std::time::Duration::from_secs(5))?;
    c.pragma_update(None, "synchronous", "FULL")?;
    c.pragma_update(None, "foreign_keys", true)?;
    c.pragma_update(None, "temp_store", "MEMORY")?;
    Ok(c)
}

fn migrate(c: &mut Connection) -> Result<()> {
    let t = c.transaction_with_behavior(TransactionBehavior::Immediate)?;
    let version: i64 = t.pragma_query_value(None, "user_version", |r| r.get(0))?;
    let done = usize::try_from(version)
        .ok()
        .filter(|done| *done <= MIGRATIONS.len())
        .ok_or_else(|| {
            Error::Other(format!(
                "database version {version} is newer than this build"
            ))
        })?;
    for sql in &MIGRATIONS[done..] {
        t.execute_batch(sql)?;
    }
    t.pragma_update(None, "user_version", MIGRATIONS.len() as i64)?;
    Ok(t.commit()?)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn open(dir: &tempfile::TempDir) -> Db {
        Db::open(&dir.path().join("t.db")).unwrap()
    }

    fn version(db: &Db) -> i64 {
        db.read(|c| Ok(c.pragma_query_value(None, "user_version", |r| r.get(0))?))
            .unwrap()
    }

    #[test]
    fn migrations_run_once_and_set_user_version() {
        let dir = tempfile::tempdir().unwrap();
        let db = open(&dir);
        assert_eq!(version(&db), MIGRATIONS.len() as i64);
        db.write(|t| set_meta(t, "k", "v")).unwrap();
        drop(db);
        let db = open(&dir);
        assert_eq!(version(&db), MIGRATIONS.len() as i64);
        assert_eq!(db.read(|c| get_meta(c, "k")).unwrap().as_deref(), Some("v"));
    }

    #[test]
    fn accounts_from_before_households_get_a_profile_and_stay_signed_in() {
        let dir = tempfile::tempdir().unwrap();
        let old = Connection::open(dir.path().join("t.db")).unwrap();
        old.execute_batch(MIGRATIONS[0]).unwrap();
        old.execute_batch(
            "INSERT INTO accounts VALUES ('a', 'g', 'a@b.c', 'A', 'owner', 7, NULL),
                                         ('b', 'h', 'b@b.c', 'B', 'member', 8, 8);
             INSERT INTO web_sessions VALUES (x'00', 'a', 'c', 0, 9);
             PRAGMA user_version = 1;",
        )
        .unwrap();
        drop(old);
        let db = open(&dir);
        db.read(|c| {
            let id = crate::households::profile_of(c, "a")?;
            assert_eq!(uuid::Uuid::parse_str(&id).unwrap().get_version_num(), 4);
            assert_ne!(id, crate::households::profile_of(c, "b")?);
            let sessions: i64 =
                c.query_row("SELECT count(*) FROM web_sessions", [], |r| r.get(0))?;
            assert_eq!(sessions, 1);
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn a_newer_database_is_refused() {
        let dir = tempfile::tempdir().unwrap();
        open(&dir)
            .write(|t| Ok(t.pragma_update(None, "user_version", 999)?))
            .unwrap();
        assert!(Db::open(&dir.path().join("t.db")).is_err());
    }

    #[test]
    fn foreign_keys_are_on() {
        let dir = tempfile::tempdir().unwrap();
        let orphan = open(&dir).write(|t| {
            t.execute(
                "INSERT INTO web_sessions VALUES (x'00', 'nobody', 'c', 0, 0)",
                [],
            )?;
            Ok(())
        });
        assert!(orphan.is_err());
    }

    #[test]
    fn a_failed_write_changes_nothing() {
        let dir = tempfile::tempdir().unwrap();
        let db = open(&dir);
        let failed: Result<()> = db.write(|t| {
            set_meta(t, "k", "v")?;
            Err(Error::Other("no".into()))
        });
        assert!(failed.is_err());
        assert_eq!(db.read(|c| get_meta(c, "k")).unwrap(), None);
    }
}
