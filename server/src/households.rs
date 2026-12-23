//! Households, the people in them and their treadmills.

use rusqlite::{Connection, OptionalExtension, Transaction, params};
use uuid::Uuid;

use crate::db::{Error, Result};

pub const MAX_PEOPLE: usize = 20;

#[derive(Clone, Debug, PartialEq)]
pub struct Household {
    pub id: String,
    pub name: String,
    /// The person asked about runs it.
    pub manager: bool,
}

pub struct Person {
    pub id: String,
    pub name: String,
    pub phone: bool,
}

/// The person an account is. Every account has one.
pub fn profile_of(c: &Connection, account_id: &str) -> Result<String> {
    Ok(c.query_row(
        "SELECT id FROM profiles WHERE account_id = ?1",
        [account_id],
        |r| r.get(0),
    )?)
}

pub fn add_profile_for_account(t: &Transaction, account_id: &str, now: i64) -> Result<()> {
    t.execute(
        "INSERT INTO profiles (id, account_id, created_at) VALUES (?1, ?2, ?3)",
        params![Uuid::new_v4().to_string(), account_id, now],
    )?;
    Ok(())
}

/// The one household a person is in, for now. The tables allow more.
pub fn household_of(c: &Connection, profile_id: &str) -> Result<Option<Household>> {
    Ok(c.query_row(
        "SELECT h.id, h.name, m.role = 'manager' FROM members m
         JOIN households h ON h.id = m.household_id WHERE m.profile_id = ?1",
        [profile_id],
        |r| {
            Ok(Household {
                id: r.get(0)?,
                name: r.get(1)?,
                manager: r.get(2)?,
            })
        },
    )
    .optional()?)
}

pub fn people(c: &Connection, household_id: &str) -> Result<Vec<Person>> {
    let mut q = c.prepare(
        "SELECT p.id, coalesce(p.name, a.display_name), p.account_id IS NOT NULL
         FROM members m JOIN profiles p ON p.id = m.profile_id
         LEFT JOIN accounts a ON a.id = p.account_id
         WHERE m.household_id = ?1 ORDER BY m.added_at, p.created_at, p.id",
    )?;
    let people = q.query_map([household_id], |r| {
        Ok(Person {
            id: r.get(0)?,
            name: r.get(1)?,
            phone: r.get(2)?,
        })
    })?;
    Ok(people.collect::<rusqlite::Result<_>>()?)
}

pub struct Treadmill {
    pub id: String,
    pub name: String,
    pub last_seen_at: Option<i64>,
}

pub fn treadmills(c: &Connection, household_id: &str) -> Result<Vec<Treadmill>> {
    let mut q = c.prepare(
        "SELECT id, name, last_seen_at FROM treadmills
         WHERE household_id = ?1 AND removed_at IS NULL ORDER BY created_at, id",
    )?;
    let treadmills = q.query_map([household_id], |r| {
        Ok(Treadmill {
            id: r.get(0)?,
            name: r.get(1)?,
            last_seen_at: r.get(2)?,
        })
    })?;
    Ok(treadmills.collect::<rusqlite::Result<_>>()?)
}

pub enum OnTablet {
    /// This tablet hasn't told us about them yet.
    Unknown,
    Removed,
    Person {
        id: String,
        phone: bool,
    },
}

/// Who a tablet's profile is.
pub fn on_tablet(c: &Connection, treadmill_id: &str, local_id: &str) -> Result<OnTablet> {
    let found = c
        .query_row(
            "SELECT p.id, p.account_id IS NOT NULL FROM treadmill_people tp
             LEFT JOIN profiles p ON p.id = tp.profile_id
             WHERE tp.treadmill_id = ?1 AND tp.local_id = ?2",
            [treadmill_id, local_id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )
        .optional()?;
    Ok(match found {
        None => OnTablet::Unknown,
        Some((None, _)) => OnTablet::Removed,
        Some((Some(id), phone)) => OnTablet::Person { id, phone },
    })
}

/// What the household's tablets have called its people: often not what their account says.
pub fn names_on_tablets(c: &Connection, household_id: &str) -> Result<Vec<(String, String)>> {
    let mut q = c.prepare(
        "SELECT DISTINCT tp.profile_id, tp.name FROM treadmill_people tp
         JOIN treadmills t ON t.id = tp.treadmill_id
         WHERE t.household_id = ?1 AND tp.profile_id IS NOT NULL",
    )?;
    let names = q.query_map([household_id], |r| Ok((r.get(0)?, r.get(1)?)))?;
    Ok(names.collect::<rusqlite::Result<_>>()?)
}

/// What this tablet calls them.
pub fn name_on_tablet(c: &Connection, treadmill_id: &str, local_id: &str) -> Result<String> {
    Ok(c.query_row(
        "SELECT name FROM treadmill_people WHERE treadmill_id = ?1 AND local_id = ?2",
        [treadmill_id, local_id],
        |r| r.get(0),
    )?)
}

/// `None` means: don't send this one's runs.
pub fn put_on_tablet(
    t: &Transaction,
    treadmill_id: &str,
    local_id: &str,
    profile_id: Option<&str>,
    name: &str,
) -> Result<()> {
    t.execute(
        "INSERT INTO treadmill_people (treadmill_id, local_id, profile_id, name)
         VALUES (?1, ?2, ?3, ?4)",
        params![treadmill_id, local_id, profile_id, name],
    )?;
    Ok(())
}

/// Follows a new name on the tablet, for someone without a phone. Only a change counts, so two
/// tablets that call them different things don't take turns.
pub fn rename_from_tablet(
    t: &Transaction,
    treadmill_id: &str,
    local_id: &str,
    name: &str,
) -> Result<()> {
    let changed = t.execute(
        "UPDATE treadmill_people SET name = ?3
         WHERE treadmill_id = ?1 AND local_id = ?2 AND name <> ?3",
        [treadmill_id, local_id, name],
    )?;
    if changed == 1 {
        t.execute(
            "UPDATE profiles SET name = ?3 WHERE account_id IS NULL AND id =
               (SELECT profile_id FROM treadmill_people WHERE treadmill_id = ?1 AND local_id = ?2)",
            [treadmill_id, local_id, name],
        )?;
    }
    Ok(())
}

pub fn create(t: &Transaction, name: &str, manager: &str, now: i64) -> Result<Household> {
    if household_of(t, manager)?.is_some() {
        return Err(Error::Other("already in a household".into()));
    }
    let household = Household {
        id: Uuid::new_v4().to_string(),
        name: name.to_owned(),
        manager: true,
    };
    t.execute(
        "INSERT INTO households (id, name, created_at) VALUES (?1, ?2, ?3)",
        params![household.id, name, now],
    )?;
    t.execute(
        "INSERT INTO members (household_id, profile_id, role, added_at)
         VALUES (?1, ?2, 'manager', ?3)",
        params![household.id, manager, now],
    )?;
    Ok(household)
}

/// Harmless if they're already in it.
pub fn join(t: &Transaction, household_id: &str, profile_id: &str, now: i64) -> Result<()> {
    t.execute(
        "INSERT INTO members (household_id, profile_id, role, added_at)
         VALUES (?1, ?2, 'member', ?3) ON CONFLICT DO NOTHING",
        params![household_id, profile_id, now],
    )?;
    Ok(())
}

/// Someone without a phone. Returns their id.
pub fn add_person(t: &Transaction, household_id: &str, name: &str, now: i64) -> Result<String> {
    let id = Uuid::new_v4().to_string();
    t.execute(
        "INSERT INTO profiles (id, managed_by, name, created_at) VALUES (?1, ?2, ?3, ?4)",
        params![id, household_id, name, now],
    )?;
    join(t, household_id, &id, now)?;
    Ok(id)
}

/// `from`, who has no phone, turns out to be `to`. Everything of theirs moves over.
pub fn merge_into(t: &Transaction, from: &str, to: &str) -> Result<()> {
    let has_phone = t
        .query_row(
            "SELECT account_id IS NOT NULL FROM profiles WHERE id = ?1",
            [from],
            |r| r.get::<_, bool>(0),
        )
        .optional()?;
    if from == to || has_phone != Some(false) {
        return Err(Error::Other(
            "only someone without a phone can be merged".into(),
        ));
    }
    // A run both already have stays behind and goes with `from`.
    t.execute(
        "UPDATE OR IGNORE runs SET profile_id = ?2 WHERE profile_id = ?1",
        [from, to],
    )?;
    t.execute(
        "UPDATE treadmill_people SET profile_id = ?2 WHERE profile_id = ?1",
        [from, to],
    )?;
    t.execute("DELETE FROM profiles WHERE id = ?1", [from])?;
    Ok(())
}

/// Without a phone, their runs are deleted too: nobody else could reach them. False if they aren't
/// in this household or are the only one running it.
pub fn remove_person(t: &Transaction, household_id: &str, profile_id: &str) -> Result<bool> {
    let member = t
        .query_row(
            "SELECT p.managed_by IS NOT NULL,
                    m.role = 'manager' AND NOT EXISTS (
                      SELECT 1 FROM members o WHERE o.household_id = m.household_id
                      AND o.role = 'manager' AND o.profile_id <> m.profile_id)
             FROM members m JOIN profiles p ON p.id = m.profile_id
             WHERE m.household_id = ?1 AND m.profile_id = ?2",
            [household_id, profile_id],
            |r| Ok((r.get::<_, bool>(0)?, r.get::<_, bool>(1)?)),
        )
        .optional()?;
    match member {
        None | Some((_, true)) => return Ok(false),
        Some((true, _)) => {
            t.execute("DELETE FROM profiles WHERE id = ?1", [profile_id])?;
        }
        Some((false, _)) => {
            t.execute(
                "UPDATE treadmill_people SET profile_id = NULL WHERE profile_id = ?2
                 AND treadmill_id IN (SELECT id FROM treadmills WHERE household_id = ?1)",
                [household_id, profile_id],
            )?;
            t.execute(
                "DELETE FROM members WHERE household_id = ?1 AND profile_id = ?2",
                [household_id, profile_id],
            )?;
        }
    }
    Ok(true)
}

/// For a household made by mistake: gone, with everyone in it who has no phone and their runs. Only
/// for the person who runs it, once no treadmill sends anything there. False otherwise.
pub fn close(t: &Transaction, household: &Household) -> Result<bool> {
    if !household.manager || !treadmills(t, &household.id)?.is_empty() {
        return Ok(false);
    }
    t.execute("DELETE FROM households WHERE id = ?1", [&household.id])?;
    Ok(true)
}

/// Its key stops working. Its runs stay, and still say where they were made.
pub fn remove_treadmill(
    t: &Transaction,
    household_id: &str,
    treadmill_id: &str,
    now: i64,
) -> Result<bool> {
    let removed = t.execute(
        "UPDATE treadmills SET key_hash = NULL, removed_at = ?3
         WHERE household_id = ?1 AND id = ?2 AND removed_at IS NULL",
        params![household_id, treadmill_id, now],
    )?;
    Ok(removed == 1)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::accounts::{self, Accepted};
    use crate::db::Db;

    fn db() -> (tempfile::TempDir, Db) {
        let dir = tempfile::tempdir().unwrap();
        let db = Db::open(&dir.path().join("t.db")).unwrap();
        (dir, db)
    }

    /// Joins with an account and returns their profile.
    fn join(t: &Transaction, who: &str) -> String {
        let email = format!("{who}@b.c");
        accounts::add_invite(t, &email, None, 0).unwrap();
        match accounts::accept_invite(t, who, &email, who, "sam@b.c", 0) {
            Ok(Accepted::Joined(a)) => profile_of(t, &a.id).unwrap(),
            _ => panic!("couldn't join"),
        }
    }

    fn treadmill(t: &Transaction, household: &Household, id: &str, people: &[(&str, &str)]) {
        t.execute(
            "INSERT INTO treadmills (id, household_id, name, key_hash, created_at)
             VALUES (?1, ?2, 'T', CAST(?1 AS BLOB), 0)",
            [id, &household.id],
        )
        .unwrap();
        for (local, profile) in people {
            t.execute(
                "INSERT INTO treadmill_people VALUES (?1, ?2, ?3, '')",
                [id, local, profile],
            )
            .unwrap();
        }
    }

    fn run(t: &Transaction, profile: &str, id: &str) {
        t.execute(
            "INSERT INTO runs VALUES (?1, ?2, NULL, '{}', 0, 0, '2026-01-01', 1, 1, 1, NULL, 0)",
            [profile, id],
        )
        .unwrap();
    }

    fn runs(t: &Transaction, profile: &str) -> Vec<String> {
        let mut q = t
            .prepare("SELECT id FROM runs WHERE profile_id = ?1 ORDER BY id")
            .unwrap();
        q.query_map([profile], |r| r.get(0))
            .unwrap()
            .map(|id| id.unwrap())
            .collect()
    }

    fn person_on(t: &Transaction, treadmill: &str, local: &str) -> Option<String> {
        t.query_row(
            "SELECT profile_id FROM treadmill_people WHERE treadmill_id = ?1 AND local_id = ?2",
            [treadmill, local],
            |r| r.get(0),
        )
        .unwrap()
    }

    #[test]
    fn merging_moves_runs_and_every_tablets_link() {
        let (_dir, db) = db();
        db.write(|t| {
            let sam = join(t, "sam");
            let home = create(t, "Home", &sam, 0)?;
            let old = add_person(t, &home.id, "Sam", 0)?;
            treadmill(t, &home, "t1", &[("a", &old)]);
            treadmill(t, &home, "t2", &[("b", &old)]);
            run(t, &old, "1");
            run(t, &old, "2");
            run(t, &sam, "2");
            run(t, &sam, "3");
            merge_into(t, &old, &sam)?;
            assert_eq!(runs(t, &sam), ["1", "2", "3"]);
            assert!(runs(t, &old).is_empty());
            assert_eq!(person_on(t, "t1", "a"), Some(sam.clone()));
            assert_eq!(person_on(t, "t2", "b"), Some(sam));
            assert!(household_of(t, &old)?.is_none());
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn merging_never_touches_a_person_with_a_phone() {
        let (_dir, db) = db();
        db.write(|t| {
            let (sam, alex) = (join(t, "sam"), join(t, "alex"));
            run(t, &sam, "1");
            assert!(merge_into(t, &sam, &alex).is_err());
            assert!(merge_into(t, &sam, &sam).is_err());
            assert!(merge_into(t, "nobody", &sam).is_err());
            assert_eq!(runs(t, &sam), ["1"]);
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn removing_a_person_without_a_phone_deletes_their_runs() {
        let (_dir, db) = db();
        db.write(|t| {
            let sam = join(t, "sam");
            let home = create(t, "Home", &sam, 0)?;
            let kid = add_person(t, &home.id, "Kid", 0)?;
            treadmill(t, &home, "t1", &[("a", &kid)]);
            run(t, &kid, "1");
            assert!(remove_person(t, &home.id, &kid)?);
            assert!(runs(t, &kid).is_empty());
            assert_eq!(person_on(t, "t1", "a"), None);
            assert!(!remove_person(t, &home.id, &kid)?);
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn removing_a_linked_person_keeps_theirs() {
        let (_dir, db) = db();
        db.write(|t| {
            let (sam, alex) = (join(t, "sam"), join(t, "alex"));
            let home = create(t, "Home", &sam, 0)?;
            t.execute(
                "INSERT INTO members VALUES (?1, ?2, 'member', 0)",
                [&home.id, &alex],
            )?;
            treadmill(t, &home, "t1", &[("a", &alex)]);
            run(t, &alex, "1");
            assert!(remove_person(t, &home.id, &alex)?);
            assert_eq!(runs(t, &alex), ["1"]);
            assert_eq!(person_on(t, "t1", "a"), None);
            assert!(household_of(t, &alex)?.is_none());
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn the_last_manager_cannot_be_removed() {
        let (_dir, db) = db();
        db.write(|t| {
            let sam = join(t, "sam");
            let home = create(t, "Home", &sam, 0)?;
            add_person(t, &home.id, "Kid", 0)?;
            assert!(!remove_person(t, &home.id, &sam)?);
            assert!(household_of(t, &sam)?.unwrap().manager);
            assert!(create(t, "Second", &sam, 0).is_err());
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn a_removed_treadmill_loses_its_key_and_keeps_its_runs() {
        let (_dir, db) = db();
        db.write(|t| {
            let sam = join(t, "sam");
            let home = create(t, "Home", &sam, 0)?;
            treadmill(t, &home, "t1", &[]);
            run(t, &sam, "1");
            t.execute("UPDATE runs SET treadmill_id = 't1'", [])?;
            assert!(!remove_treadmill(t, "elsewhere", "t1", 5)?);
            assert!(remove_treadmill(t, &home.id, "t1", 5)?);
            assert!(!remove_treadmill(t, &home.id, "t1", 6)?);
            let keys: i64 = t.query_row(
                "SELECT count(*) FROM treadmills WHERE key_hash IS NOT NULL",
                [],
                |r| r.get(0),
            )?;
            assert_eq!((keys, runs(t, &sam).len()), (0, 1));
            Ok(())
        })
        .unwrap();
    }
}
