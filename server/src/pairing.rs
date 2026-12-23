//! Adding a treadmill, or linking a phone, by scanning a code on the tablet.

use std::collections::{HashMap, HashSet};

use rusqlite::{Connection, OptionalExtension, Transaction, params};
use serde::{Deserialize, Serialize};
use uuid::Uuid;

use crate::accounts::{hash, valid_name};
use crate::db::{Error, Result};
use crate::households::{self, Household, MAX_PEOPLE, OnTablet, Person};

pub const LIFE_S: i64 = 600;
const MAX_WAITING: i64 = 100;
/// How long a tablet can still learn that its code ran out.
const KEEP_EXPIRED_S: i64 = 86_400;
/// And one that lost its connection, that it was added.
const KEEP_DONE_S: i64 = 30 * 86_400;
/// Crockford's base 32: no I, L, O or U to misread.
const ALPHABET: &[u8; 32] = b"0123456789ABCDEFGHJKMNPQRSTVWXYZ";
const CODE_CHARS: usize = 8;

/// As scanned or typed, with or without the dash. `None` if it can't be one of ours.
pub fn clean_code(raw: &str) -> Option<String> {
    let code = raw.replace('-', "").to_ascii_uppercase();
    let ok = code.len() == CODE_CHARS && code.bytes().all(|b| ALPHABET.contains(&b));
    ok.then_some(code)
}

/// The way the tablet shows it: `ABCD-EFGH`.
pub fn with_dash(code: &str) -> String {
    let (left, right) = code.split_at(CODE_CHARS / 2);
    format!("{left}-{right}")
}

fn new_code() -> String {
    let mut bytes = [0u8; CODE_CHARS];
    getrandom::fill(&mut bytes).expect("the system has no randomness");
    let letters = bytes.iter().map(|b| ALPHABET[usize::from(b % 32)]);
    letters.map(char::from).collect()
}

// --- The tablet's side ---

#[derive(Debug, Serialize, Deserialize)]
pub struct TabletPerson {
    pub local_id: String,
    pub name: String,
}

pub enum Ask {
    Treadmill {
        name: String,
        people: Vec<TabletPerson>,
    },
    Phone {
        treadmill_id: String,
        local_id: String,
    },
}

pub struct Started {
    pub id: String,
    pub code: String,
}

/// `None` while too many others are waiting.
pub fn start(t: &Transaction, key: &str, ask: &Ask, now: i64) -> Result<Option<Started>> {
    t.execute(
        "DELETE FROM pairings WHERE expires_at <= iif(done_at IS NULL, ?1, ?2)",
        [now - KEEP_EXPIRED_S, now - KEEP_DONE_S],
    )?;
    let waiting: i64 = t.query_row(
        "SELECT count(*) FROM pairings WHERE done_at IS NULL AND expires_at > ?1",
        [now],
        |r| r.get(0),
    )?;
    if waiting >= MAX_WAITING {
        return Ok(None);
    }
    let started = Started {
        id: Uuid::new_v4().to_string(),
        code: new_code(),
    };
    let (kind, name, people, treadmill_id, local_id) = match ask {
        Ask::Treadmill { name, people } => {
            let people = serde_json::to_string(people).expect("only text");
            ("treadmill", Some(name), Some(people), None, None)
        }
        Ask::Phone {
            treadmill_id,
            local_id,
        } => ("phone", None, None, Some(treadmill_id), Some(local_id)),
    };
    t.execute(
        "INSERT INTO pairings (id, kind, code_hash, key_hash, name, people_json, treadmill_id,
                               local_id, created_at, expires_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10)",
        params![
            started.id,
            kind,
            hash(&started.code),
            hash(key),
            name,
            people,
            treadmill_id,
            local_id,
            now,
            now + LIFE_S
        ],
    )?;
    Ok(Some(started))
}

/// `None` unless this key started it.
pub fn state(c: &Connection, id: &str, key: &str, now: i64) -> Result<Option<&'static str>> {
    Ok(c.query_row(
        "SELECT done_at IS NOT NULL, expires_at > ?3 FROM pairings WHERE id = ?1 AND key_hash = ?2",
        params![id, hash(key), now],
        |r| {
            Ok(match (r.get(0)?, r.get(1)?) {
                (true, _) => "done",
                (_, true) => "waiting",
                _ => "expired",
            })
        },
    )
    .optional()?)
}

// --- The phone's side ---

pub struct NewTreadmill {
    pairing_id: String,
    key_hash: Vec<u8>,
    pub name: String,
    pub people: Vec<TabletPerson>,
    /// The one it would join. Without one, a new household is made.
    pub household: Option<Household>,
    /// The others already there, any of whom could be the same as someone on the tablet.
    pub known: Vec<Person>,
    /// Who goes by which name, for a first guess: a [`ME`] or an id from `known`, and a name.
    pub names: Vec<(String, String)>,
    /// How many are in the household, with or without a phone.
    members: usize,
}

pub struct PhoneLink {
    treadmill_id: String,
    local_id: String,
    household_id: String,
    /// `None` for someone who left or was taken out. Then there is nobody to merge.
    profile_id: Option<String>,
    pub treadmill: String,
    pub name: String,
    pub runs: i64,
}

/// What a code means for the person who scanned it.
pub enum Scan {
    /// Unknown, expired, or used by somebody else. We never say which.
    Gone,
    Done {
        phone: bool,
        treadmill: String,
        household: String,
    },
    NotManager {
        household: String,
    },
    AlreadyLinked,
    OtherHousehold,
    Full,
    Treadmill(NewTreadmill),
    Phone(PhoneLink),
}

struct OurTreadmill {
    id: String,
    name: String,
    household: String,
    household_id: String,
}

/// Both the page and the approval go through here, so nothing the page showed is taken on trust.
pub fn scan(c: &Connection, code: &str, me: &str, now: i64) -> Result<Scan> {
    type Row = (
        String,
        bool,
        Vec<u8>,
        bool,
        Option<String>,
        Option<String>,
        Option<String>,
    );
    let found: Option<Row> = c
        .query_row(
            "SELECT id, kind = 'treadmill', key_hash, done_at IS NOT NULL, name, people_json, local_id
             FROM pairings WHERE code_hash = ?1 AND (done_at IS NOT NULL OR expires_at > ?2)",
            params![hash(code), now],
            |r| {
                Ok((
                    r.get(0)?,
                    r.get(1)?,
                    r.get(2)?,
                    r.get(3)?,
                    r.get(4)?,
                    r.get(5)?,
                    r.get(6)?,
                ))
            },
        )
        .optional()?;
    let Some((pairing_id, is_treadmill, key_hash, done, name, people, local_id)) = found else {
        return Ok(Scan::Gone);
    };
    let mine = households::household_of(c, me)?;
    if is_treadmill && !done {
        if let Some(household) = mine.as_ref().filter(|h| !h.manager) {
            return Ok(Scan::NotManager {
                household: household.name.clone(),
            });
        }
        let people = serde_json::from_str(&people.unwrap_or_default())
            .map_err(|e| Error::Other(format!("saved pairing: {e}")))?;
        let mut known = match &mine {
            Some(household) => households::people(c, &household.id)?,
            None => vec![],
        };
        let members = known.len();
        let mut names: Vec<_> = known
            .iter()
            .map(|p| (p.id.clone(), p.name.clone()))
            .collect();
        if let Some(household) = &mine {
            names.extend(households::names_on_tablets(c, &household.id)?);
        }
        for (id, _) in names.iter_mut().filter(|(id, _)| id == me) {
            *id = ME.to_owned();
        }
        known.retain(|p| p.id != me);
        return Ok(Scan::Treadmill(NewTreadmill {
            pairing_id,
            key_hash,
            name: name.unwrap_or_default(),
            people,
            household: mine,
            known,
            names,
            members,
        }));
    }

    // Everything else is about a treadmill we already have, unless it was removed since.
    let treadmill = c
        .query_row(
            "SELECT t.id, t.name, h.name, h.id FROM treadmills t
             JOIN households h ON h.id = t.household_id WHERE t.key_hash = ?1",
            [key_hash],
            |r| {
                Ok(OurTreadmill {
                    id: r.get(0)?,
                    name: r.get(1)?,
                    household: r.get(2)?,
                    household_id: r.get(3)?,
                })
            },
        )
        .optional()?;
    let Some(treadmill) = treadmill else {
        return Ok(Scan::Gone);
    };
    let here = mine
        .as_ref()
        .is_some_and(|h| h.id == treadmill.household_id);
    let finished = Scan::Done {
        phone: !is_treadmill,
        treadmill: treadmill.name.clone(),
        household: treadmill.household.clone(),
    };
    if done {
        return Ok(if here { finished } else { Scan::Gone });
    }
    let local_id = local_id.unwrap_or_default();
    let profile_id = match households::on_tablet(c, &treadmill.id, &local_id)? {
        OnTablet::Unknown => return Ok(Scan::Gone),
        OnTablet::Person { id, .. } if id == me => return Ok(finished),
        OnTablet::Person { phone: true, .. } => return Ok(Scan::AlreadyLinked),
        OnTablet::Person { id, .. } => Some(id),
        OnTablet::Removed => None,
    };
    if mine.is_some() && !here {
        return Ok(Scan::OtherHousehold);
    }
    let (name, runs) = match &profile_id {
        Some(id) => c.query_row(
            "SELECT name, (SELECT count(*) FROM runs WHERE profile_id = p.id) FROM profiles p
             WHERE id = ?1",
            [id],
            |r| Ok((r.get(0)?, r.get(1)?)),
        )?,
        // Nobody makes room for them here.
        None if !here && households::people(c, &treadmill.household_id)?.len() >= MAX_PEOPLE => {
            return Ok(Scan::Full);
        }
        None => (households::name_on_tablet(c, &treadmill.id, &local_id)?, 0),
    };
    Ok(Scan::Phone(PhoneLink {
        treadmill_id: treadmill.id,
        local_id,
        household_id: treadmill.household_id,
        profile_id,
        treadmill: treadmill.name,
        name,
        runs,
    }))
}

pub const ME: &str = "me";
pub const NEW: &str = "new";
pub const SKIP: &str = "skip";

/// The form's field for the tablet's person number `i`.
pub fn field(i: usize) -> String {
    format!("person{i}")
}

/// The answers on the form, checked. The error is for the person who filled it in.
struct Answers<'a> {
    /// Set when there is a household to make.
    household_name: Option<String>,
    /// In the order of the tablet's people.
    people: Vec<&'a str>,
}

fn check<'a>(
    ask: &NewTreadmill,
    form: &'a HashMap<String, String>,
) -> std::result::Result<Answers<'a>, &'static str> {
    let household_name = match ask.household {
        Some(_) => None,
        None => {
            let name = form.get("household").and_then(|name| valid_name(name));
            Some(name.ok_or("Give your household a name of 1 to 40 characters.")?)
        }
    };
    let mut people = vec![];
    let mut taken = HashSet::new();
    let mut new = 0;
    for i in 0..ask.people.len() {
        let choice = form.get(&field(i)).map_or("", String::as_str);
        match choice {
            SKIP => {}
            NEW => new += 1,
            id if id == ME || ask.known.iter().any(|p| p.id == id) => {
                if !taken.insert(id) {
                    return Err("Two people on the tablet can't be the same person.");
                }
            }
            _ => return Err("Choose who each person is."),
        }
        people.push(choice);
    }
    // Whoever makes a household is its first member.
    if ask.members.max(1) + new > MAX_PEOPLE {
        return Err("A household holds up to 20 people. Leave some out.");
    }
    Ok(Answers {
        household_name,
        people,
    })
}

/// The inner error is for the person who filled in the form. Nothing has changed then.
pub fn add_treadmill(
    t: &Transaction,
    ask: &NewTreadmill,
    form: &HashMap<String, String>,
    me: &str,
    now: i64,
) -> Result<std::result::Result<(), &'static str>> {
    let answers = match check(ask, form) {
        Ok(answers) => answers,
        Err(problem) => return Ok(Err(problem)),
    };
    let household_id = match (&ask.household, answers.household_name) {
        (Some(household), _) => household.id.clone(),
        (None, name) => households::create(t, &name.unwrap_or_default(), me, now)?.id,
    };
    let treadmill_id = Uuid::new_v4().to_string();
    t.execute(
        "INSERT INTO treadmills (id, household_id, name, key_hash, created_at)
         VALUES (?1, ?2, ?3, ?4, ?5)",
        params![treadmill_id, household_id, ask.name, ask.key_hash, now],
    )?;
    for (person, choice) in ask.people.iter().zip(answers.people) {
        let added;
        let profile = match choice {
            SKIP => None,
            ME => Some(me),
            NEW => {
                added = households::add_person(t, &household_id, &person.name, now)?;
                Some(added.as_str())
            }
            id => Some(id),
        };
        households::put_on_tablet(t, &treadmill_id, &person.local_id, profile, &person.name)?;
    }
    t.execute(
        "UPDATE pairings SET done_at = ?2, name = NULL, people_json = NULL WHERE id = ?1",
        params![ask.pairing_id, now],
    )?;
    Ok(Ok(()))
}

/// The tablet's person was the one holding the phone all along.
pub fn link_phone(t: &Transaction, ask: &PhoneLink, me: &str, now: i64) -> Result<()> {
    // This code, and any other one waiting for the same person, on whichever treadmill.
    t.execute(
        "UPDATE pairings SET done_at = ?2 WHERE done_at IS NULL AND expires_at > ?2
         AND (treadmill_id, local_id) IN (
           SELECT treadmill_id, local_id FROM treadmill_people
           WHERE profile_id = ?1 OR (treadmill_id = ?3 AND local_id = ?4))",
        params![ask.profile_id, now, ask.treadmill_id, ask.local_id],
    )?;
    match &ask.profile_id {
        Some(from) => households::merge_into(t, from, me)?,
        None => {
            t.execute(
                "UPDATE treadmill_people SET profile_id = ?3
                 WHERE treadmill_id = ?1 AND local_id = ?2",
                params![ask.treadmill_id, ask.local_id, me],
            )?;
        }
    }
    households::join(t, &ask.household_id, me, now)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn codes_are_read_in_any_case_with_or_without_the_dash() {
        let code = new_code();
        assert_eq!(clean_code(&code), Some(code.clone()));
        assert_eq!(clean_code(&with_dash(&code).to_lowercase()), Some(code));
        for bad in [
            "",
            "ABCD-EFG",
            "ABCD-EFGHJ",
            "ABCD-EFGU",
            "ABCD EFGH",
            "ÀBCDEFG",
        ] {
            assert_eq!(clean_code(bad), None, "{bad}");
        }
    }
}
