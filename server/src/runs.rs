//! Runs: checking and storing what tablets send, and who may read it.

use rusqlite::{Connection, OptionalExtension, Row, Transaction, params};
use serde::Deserialize;
use time::format_description::well_known::Rfc3339;
use time::macros::format_description;
use time::{Date, Duration, OffsetDateTime, UtcOffset};
use uuid::Uuid;

use crate::db::{Error, Result};

const MAX_RUN_BYTES: usize = 8 * 1024;
const DAY_S: f64 = 86_400.0;
const MAX_PROGRAM_CHARS: usize = 100;
/// Mostly tests of the belt, so lists fold them away.
const SHORT_S: f64 = 60.0;
pub const WEEKS: usize = 12;

// --- Storing ---

/// A run as the tablet sends it. Anything may be missing.
#[derive(Deserialize)]
pub struct Sent {
    id: Option<String>,
    pub started_at: Option<String>,
    ended_at: Option<String>,
    utc_offset_min: Option<i32>,
    elapsed: Option<f64>,
    distance: Option<f64>,
    pub vert_feet: Option<f64>,
    calories: Option<f64>,
    program_name: Option<String>,
    pub program_completed: Option<bool>,
}

pub struct NewRun {
    id: String,
    body_json: String,
    ended_at: i64,
    utc_offset_min: i32,
    local_day: String,
    elapsed_s: f64,
    distance_mi: f64,
    calories: f64,
    program_name: Option<String>,
}

/// The id as sent, even from a run we can't use.
pub fn sent_id(json: &str) -> Option<String> {
    #[derive(Deserialize)]
    struct Id {
        id: Option<String>,
    }
    serde_json::from_str::<Id>(json).ok()?.id
}

fn offset(minutes: Option<i32>) -> Option<UtcOffset> {
    UtcOffset::from_whole_seconds(minutes.unwrap_or(0).checked_mul(60)?).ok()
}

fn day_text(day: Date) -> String {
    let format = format_description!("[year]-[month]-[day]");
    day.format(format).expect("a date")
}

/// The error says why this run will never do.
pub fn check(json: &str, now: i64) -> std::result::Result<NewRun, &'static str> {
    if json.len() > MAX_RUN_BYTES {
        return Err("too_big");
    }
    let sent: Sent = serde_json::from_str(json).map_err(|_| "unreadable")?;
    let id = sent
        .id
        .and_then(|id| Uuid::try_parse(&id).ok())
        .ok_or("id")?;
    let number = |value: Option<f64>, max: f64, name| {
        let value = value.unwrap_or(0.0);
        // Not a number is in no range, so it fails too.
        (0.0..=max).contains(&value).then_some(value).ok_or(name)
    };
    let elapsed_s = number(sent.elapsed, DAY_S, "elapsed")?;
    let distance_mi = number(sent.distance, 200.0, "distance")?;
    number(sent.vert_feet, 200_000.0, "vert_feet")?;
    let calories = number(sent.calories, 100_000.0, "calories")?;
    let ended_at = match sent.ended_at.filter(|at| !at.is_empty()) {
        Some(at) => OffsetDateTime::parse(&at, &Rfc3339)
            .map_err(|_| "ended_at")?
            .unix_timestamp(),
        None => now,
    };
    let local = OffsetDateTime::from_unix_timestamp(ended_at).map_err(|_| "ended_at")?;
    let local = local
        .checked_to_offset(offset(sent.utc_offset_min).ok_or("utc_offset_min")?)
        .ok_or("ended_at")?;
    Ok(NewRun {
        id: id.to_string(),
        body_json: json.to_owned(),
        ended_at,
        utc_offset_min: sent.utc_offset_min.unwrap_or(0),
        local_day: day_text(local.date()),
        elapsed_s,
        distance_mi,
        calories,
        program_name: sent
            .program_name
            .map(|name| name.trim().chars().take(MAX_PROGRAM_CHARS).collect())
            .filter(|name: &String| !name.is_empty()),
    })
}

/// A run already here stays as it is, but counts for the treadmill that has it now: one that was
/// removed and added again would otherwise be told for ever that its runs are missing.
pub fn save(
    t: &Transaction,
    profile_id: &str,
    treadmill_id: &str,
    run: &NewRun,
    now: i64,
) -> Result<()> {
    t.execute(
        "INSERT INTO runs (profile_id, id, treadmill_id, body_json, ended_at, utc_offset_min,
                           local_day, elapsed_s, distance_mi, calories, program_name, received_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12)
         ON CONFLICT DO UPDATE SET treadmill_id = excluded.treadmill_id",
        params![
            profile_id,
            run.id,
            treadmill_id,
            run.body_json,
            run.ended_at,
            run.utc_offset_min,
            run.local_day,
            run.elapsed_s,
            run.distance_mi,
            run.calories,
            run.program_name,
            now
        ],
    )?;
    Ok(())
}

// --- Who may look ---

/// Someone whose runs the person asking may see. Only this module makes one, and every query below
/// needs one.
pub struct Profile {
    id: String,
    pub name: String,
    /// The person asking.
    pub me: bool,
}

impl Profile {
    pub fn id(&self) -> &str {
        &self.id
    }
}

/// Yourself first, then those without a phone in a household you run.
pub fn all_viewable(c: &Connection, account_id: &str) -> Result<Vec<Profile>> {
    let mut q = c.prepare(
        "SELECT p.id, coalesce(p.name, a.display_name), p.account_id IS NOT NULL
         FROM profiles p LEFT JOIN accounts a ON a.id = p.account_id
         WHERE p.account_id = ?1 OR p.managed_by IN (
           SELECT m.household_id FROM members m JOIN profiles me ON me.id = m.profile_id
           WHERE me.account_id = ?1 AND m.role = 'manager')
         ORDER BY p.account_id IS NULL, p.created_at, p.id",
    )?;
    let people = q.query_map([account_id], |r| {
        Ok(Profile {
            id: r.get(0)?,
            name: r.get(1)?,
            me: r.get(2)?,
        })
    })?;
    Ok(people.collect::<rusqlite::Result<_>>()?)
}

/// The only way to someone's runs. Without a `person`, it's yourself.
pub fn viewable(c: &Connection, account_id: &str, person: Option<&str>) -> Result<Option<Profile>> {
    let mut people = all_viewable(c, account_id)?.into_iter();
    Ok(match person {
        None => people.find(|p| p.me),
        Some(id) => people.find(|p| p.id == id),
    })
}

// --- Reading ---

pub struct Run {
    pub id: String,
    pub ended_at: i64,
    pub day: Date,
    pub elapsed_s: f64,
    pub distance_mi: f64,
    pub calories: f64,
    pub program: Option<String>,
}

const RUN: &str =
    "r.id, r.ended_at, r.local_day, r.elapsed_s, r.distance_mi, r.calories, r.program_name";

fn run(r: &Row) -> rusqlite::Result<Run> {
    Ok(Run {
        id: r.get(0)?,
        ended_at: r.get(1)?,
        day: day(&r.get::<_, String>(2)?),
        elapsed_s: r.get(3)?,
        distance_mi: r.get(4)?,
        calories: r.get(5)?,
        program: r.get(6)?,
    })
}

fn day(text: &str) -> Date {
    let format = format_description!("[year]-[month]-[day]");
    Date::parse(text, format).unwrap_or(Date::MIN)
}

/// Where a page of runs starts: just after the last one of the page before.
pub struct Cursor(i64, String);

impl Cursor {
    pub fn after(run: &Run) -> String {
        format!("{}_{}", run.ended_at, run.id)
    }

    pub fn read(text: &str) -> Option<Cursor> {
        let (ended_at, id) = text.split_once('_')?;
        Some(Cursor(ended_at.parse().ok()?, id.to_owned()))
    }
}

/// Newest first.
pub fn list(
    c: &Connection,
    who: &Profile,
    before: Option<&Cursor>,
    with_short: bool,
    limit: usize,
) -> Result<Vec<Run>> {
    let mut q = c.prepare(&format!(
        "SELECT {RUN} FROM runs r
         WHERE r.profile_id = ?1 AND (?2 IS NULL OR (r.ended_at, r.id) < (?2, ?3))
         AND (?4 OR r.elapsed_s >= ?5)
         ORDER BY r.ended_at DESC, r.id DESC LIMIT ?6"
    ))?;
    let runs = q.query_map(
        params![
            who.id,
            before.map(|b| b.0),
            before.map(|b| &b.1),
            with_short,
            SHORT_S,
            limit as i64
        ],
        run,
    )?;
    Ok(runs.collect::<rusqlite::Result<_>>()?)
}

/// How many there are, and how many of those are short.
pub fn count(c: &Connection, who: &Profile) -> Result<(i64, i64)> {
    Ok(c.query_row(
        "SELECT count(*), count(*) FILTER (WHERE elapsed_s < ?2) FROM runs WHERE profile_id = ?1",
        params![who.id, SHORT_S],
        |r| Ok((r.get(0)?, r.get(1)?)),
    )?)
}

pub struct Details {
    pub run: Run,
    pub treadmill: Option<String>,
    pub sent: Sent,
    pub offset: UtcOffset,
}

pub fn details(c: &Connection, who: &Profile, id: &str) -> Result<Option<Details>> {
    let found = c
        .query_row(
            &format!(
                "SELECT {RUN}, t.name, r.body_json FROM runs r
                 LEFT JOIN treadmills t ON t.id = r.treadmill_id
                 WHERE r.profile_id = ?1 AND r.id = ?2"
            ),
            [&who.id, id],
            |r| Ok((run(r)?, r.get(7)?, r.get::<_, String>(8)?)),
        )
        .optional()?;
    let Some((run, treadmill, body)) = found else {
        return Ok(None);
    };
    let sent: Sent =
        serde_json::from_str(&body).map_err(|e| Error::Other(format!("saved run: {e}")))?;
    Ok(Some(Details {
        run,
        treadmill,
        offset: offset(sent.utc_offset_min).unwrap_or(UtcOffset::UTC),
        sent,
    }))
}

#[derive(Clone, Copy, Default)]
pub struct Total {
    pub runs: i64,
    pub miles: f64,
    pub seconds: f64,
}

impl Total {
    fn add(&mut self, other: Total) {
        self.runs += other.runs;
        self.miles += other.miles;
        self.seconds += other.seconds;
    }
}

pub struct Weeks {
    pub total: Total,
    /// Each week's Monday, oldest first. The last one is this week.
    pub weeks: Vec<(Date, Total)>,
}

pub fn weeks(c: &Connection, who: &Profile, now: OffsetDateTime) -> Result<Weeks> {
    // Today is the walker's today, which their newest run tells us best.
    let minutes: Option<i32> = c
        .query_row(
            "SELECT utc_offset_min FROM runs WHERE profile_id = ?1
             ORDER BY ended_at DESC, id DESC LIMIT 1",
            [&who.id],
            |r| r.get(0),
        )
        .optional()?;
    let today = now
        .to_offset(offset(minutes).unwrap_or(UtcOffset::UTC))
        .date();
    let monday = today - Duration::days(today.weekday().number_days_from_monday().into());
    let first = monday - Duration::weeks(WEEKS as i64 - 1);
    let mut answer = Weeks {
        total: Total::default(),
        weeks: (0..WEEKS as i64)
            .map(|n| (first + Duration::weeks(n), Total::default()))
            .collect(),
    };
    let mut q = c.prepare(
        "SELECT local_day, count(*), sum(distance_mi), sum(elapsed_s) FROM runs
         WHERE profile_id = ?1 AND local_day >= ?2 GROUP BY local_day",
    )?;
    let days = q.query_map([&who.id, &day_text(first)], |r| {
        let total = Total {
            runs: r.get(1)?,
            miles: r.get(2)?,
            seconds: r.get(3)?,
        };
        Ok((day(&r.get::<_, String>(0)?), total))
    })?;
    for found in days {
        let (day, total) = found?;
        // A tablet whose clock is ahead can send a day that hasn't come yet.
        let week = usize::try_from((day - first).whole_weeks()).unwrap_or(WEEKS);
        if let Some((_, sum)) = answer.weeks.get_mut(week) {
            sum.add(total);
            answer.total.add(total);
        }
    }
    Ok(answer)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::db::Db;
    use time::macros::datetime;

    #[test]
    fn a_day_falls_in_the_walkers_week() {
        let dir = tempfile::tempdir().unwrap();
        let db = Db::open(&dir.path().join("t.db")).unwrap();
        db.write(|t| {
            t.execute_batch(
                "INSERT INTO accounts VALUES ('a', 'g', 'a@b.c', 'A', 'owner', 0, NULL);
                 INSERT INTO profiles VALUES ('p', 'a', NULL, NULL, 0);",
            )?;
            t.execute(
                "INSERT INTO treadmills VALUES ('t', ?1, 'T', x'00', 0, NULL, NULL)",
                [household(t)],
            )?;
            let mut n = 0;
            let mut add = |ended_at: &str, offset: i32| {
                n += 1;
                let json = format!(
                    r#"{{"id":"00000000-0000-4000-8000-00000000000{n}","ended_at":"{ended_at}",
                        "utc_offset_min":{offset},"elapsed":30,"distance":1}}"#
                );
                save(t, "p", "t", &check(&json, 0).unwrap(), 0).unwrap();
            };
            // Sunday the 20th at 23:30 for the walker, already Monday in UTC.
            add("2026-12-21T07:30:00Z", -480);
            add("2026-09-28T08:00:00Z", -480); // the first Monday shown, just after midnight
            add("2026-09-28T07:59:00Z", -480); // the Sunday before
            let me = viewable(t, "a", None)?.unwrap();

            let sunday = weeks(t, &me, datetime!(2026-12-21 07:45 UTC))?;
            assert_eq!(sunday.weeks[11].0, day("2026-12-14"));
            assert_eq!(sunday.weeks[11].1.runs, 1);
            let monday = weeks(t, &me, datetime!(2026-12-21 08:00 UTC))?;
            assert_eq!(monday.weeks[11].0, day("2026-12-21"));
            let runs: Vec<_> = monday.weeks.iter().map(|(_, total)| total.runs).collect();
            assert_eq!(runs, [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 1, 0]);
            let earlier = weeks(t, &me, datetime!(2026-12-20 12:00 UTC))?;
            assert_eq!(earlier.weeks[0].0, day("2026-09-28"));
            assert_eq!((earlier.weeks[0].1.runs, earlier.total.runs), (1, 2));
            Ok(())
        })
        .unwrap();
    }

    fn household(t: &Transaction) -> String {
        crate::households::create(t, "H", "p", 0).unwrap().id
    }

    #[test]
    fn a_date_past_the_end_of_time_is_refused_not_fatal() {
        let json = r#"{"id":"0c7e3f7a-52a4-5b0e-8f5d-1f6f7d1b2c3d",
                       "ended_at":"9999-12-31T23:59:59Z","utc_offset_min":60}"#;
        assert_eq!(check(json, 0).err(), Some("ended_at"));
        assert!(check(&json.replace("9999", "0000").replace("60}", "-1080}"), 0).is_ok());
    }
}
