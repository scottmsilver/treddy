//! The dashboard, the list of runs, and one run.

use askama::Template;
use axum::extract::{Path, Query, State};
use axum::http::StatusCode;
use axum::response::Response;
use serde::Deserialize;
use time::format_description::BorrowedFormatItem;
use time::format_description::well_known::Rfc3339;
use time::macros::format_description;
use time::{Date, OffsetDateTime, UtcOffset};

use super::guard::SignedIn;
use super::{AppError, AppState, page};
use crate::runs::{self, Cursor, Profile, Run, Total, WEEKS};

const ON_DASHBOARD: usize = 10;
const ON_A_PAGE: usize = 25;

#[derive(Deserialize)]
pub struct Asked {
    person: Option<String>,
    before: Option<String>,
    short: Option<String>,
}

// --- Words and numbers ---

fn miles(miles: &f64) -> String {
    format!("{miles:.2} mi")
}

fn duration(seconds: &f64) -> String {
    let s = seconds.round() as i64;
    match (s / 3600, s / 60 % 60) {
        (0, 0) => format!("{s} s"),
        (0, m) => format!("{m} min"),
        (h, m) => format!("{h} h {m} min"),
    }
}

fn weekday(day: Date) -> String {
    text(
        format_description!("[weekday repr:short], [month repr:short] [day padding:none]"),
        day,
    )
}

fn text(format: &[BorrowedFormatItem<'_>], day: Date) -> String {
    day.format(format).unwrap_or_default()
}

fn clock(unix: i64, offset: UtcOffset) -> String {
    let format = format_description!("[hour repr:12 padding:none]:[minute] [period case:lower]");
    OffsetDateTime::from_unix_timestamp(unix)
        .ok()
        .and_then(|t| t.checked_to_offset(offset)?.format(format).ok())
        .unwrap_or_default()
}

/// Links on a page about someone else keep them in the address.
fn address(path: &str, who: &Profile, more: &[(&str, &str)]) -> String {
    let mut query = url::form_urlencoded::Serializer::new(String::new());
    if !who.me {
        query.append_pair("person", who.id());
    }
    let query = query.extend_pairs(more).finish();
    if query.is_empty() {
        path.to_owned()
    } else {
        format!("{path}?{query}")
    }
}

struct Line {
    href: String,
    day: String,
    what: String,
    miles: String,
    time: String,
}

fn line(run: &Run, who: &Profile) -> Line {
    Line {
        href: address(&format!("/runs/{}", run.id), who, &[]),
        day: weekday(run.day),
        what: run.program.clone().unwrap_or_else(|| "Run".to_owned()),
        miles: miles(&run.distance_mi),
        time: duration(&run.elapsed_s),
    }
}

/// The link that unfolds the short runs.
struct Short {
    href: String,
    count: i64,
}

fn short(count: i64, who: &Profile) -> Option<Short> {
    (count > 0).then(|| Short {
        href: address("/runs", who, &[("short", "1")]),
        count,
    })
}

// --- Dashboard ---

struct Person {
    href: String,
    name: String,
    current: bool,
}

struct Week {
    label: String,
    miles: String,
    /// Of the longest week.
    percent: f64,
}

#[derive(Template)]
#[template(path = "dashboard.html")]
struct Dashboard {
    owner: bool,
    name: String,
    me: bool,
    people: Vec<Person>,
    any: bool,
    total: Total,
    weeks: Vec<Week>,
    lines: Vec<Line>,
    all: String,
    short: Option<Short>,
}

pub async fn dashboard(
    app: &AppState,
    SignedIn { account, .. }: SignedIn,
    asked: Asked,
) -> Result<Response, AppError> {
    let id = account.id.clone();
    let found = app
        .with_db(move |db| {
            db.read(|c| {
                let Some(who) = runs::viewable(c, &id, asked.person.as_deref())? else {
                    return Ok(None);
                };
                Ok(Some((
                    runs::all_viewable(c, &id)?,
                    runs::weeks(c, &who, OffsetDateTime::now_utc())?,
                    runs::list(c, &who, None, false, ON_DASHBOARD)?,
                    runs::count(c, &who)?,
                    who,
                )))
            })
        })
        .await?;
    let (people, weeks, runs, (all, shorts), who) = found.ok_or(AppError::NotFound)?;
    let longest = weeks.weeks.iter().fold(0.0, |m: f64, w| m.max(w.1.miles));
    let format = format_description!("[month repr:short] [day padding:none]");
    let week = |(i, (monday, total)): (usize, &(Date, Total))| Week {
        label: if i == WEEKS - 1 {
            "This week".to_owned()
        } else {
            text(format, *monday)
        },
        miles: miles(&total.miles),
        percent: 100.0 * total.miles / longest.max(f64::MIN_POSITIVE),
    };
    Ok(page(
        StatusCode::OK,
        Dashboard {
            owner: account.owner,
            people: if people.len() > 1 {
                let person = |p: &Profile| Person {
                    href: address("/", p, &[]),
                    name: p.name.clone(),
                    current: p.id() == who.id(),
                };
                people.iter().map(person).collect()
            } else {
                vec![]
            },
            any: all > 0,
            total: weeks.total,
            weeks: weeks.weeks.iter().enumerate().map(week).collect(),
            lines: runs.iter().map(|r| line(r, &who)).collect(),
            all: address("/runs", &who, &[]),
            short: short(shorts, &who),
            me: who.me,
            name: who.name,
        },
    ))
}

// --- All runs ---

#[derive(Template)]
#[template(path = "runs.html")]
struct Runs {
    owner: bool,
    name: String,
    me: bool,
    lines: Vec<Line>,
    newest: String,
    hide_short: String,
    older: Option<String>,
    first_page: bool,
    with_short: bool,
    short: Option<Short>,
}

pub async fn list(
    State(app): State<AppState>,
    SignedIn { account, .. }: SignedIn,
    Query(asked): Query<Asked>,
) -> Result<Response, AppError> {
    let before = asked.before.as_deref().and_then(Cursor::read);
    let first_page = before.is_none();
    let with_short = asked.short.is_some_and(|s| s == "1");
    let found = app
        .with_db(move |db| {
            db.read(|c| {
                let Some(who) = runs::viewable(c, &account.id, asked.person.as_deref())? else {
                    return Ok(None);
                };
                let runs = runs::list(c, &who, before.as_ref(), with_short, ON_A_PAGE + 1)?;
                Ok(Some((runs, runs::count(c, &who)?.1, who)))
            })
        })
        .await?;
    let (mut runs, shorts, who) = found.ok_or(AppError::NotFound)?;
    let more = runs.len() > ON_A_PAGE;
    runs.truncate(ON_A_PAGE);
    let cursor = runs.last().filter(|_| more).map(Cursor::after);
    let older = cursor.map(|before| {
        let mut query = vec![("before", before.as_str())];
        if with_short {
            query.push(("short", "1"));
        }
        address("/runs", &who, &query)
    });
    Ok(page(
        StatusCode::OK,
        Runs {
            owner: account.owner,
            lines: runs.iter().map(|r| line(r, &who)).collect(),
            newest: address(
                "/runs",
                &who,
                if with_short { &[("short", "1")] } else { &[] },
            ),
            hide_short: address("/runs", &who, &[]),
            older,
            first_page,
            with_short,
            short: short(shorts, &who),
            me: who.me,
            name: who.name,
        },
    ))
}

// --- One run ---

#[derive(Template)]
#[template(path = "run.html")]
struct OneRun {
    owner: bool,
    name: String,
    me: bool,
    day: String,
    facts: Vec<(&'static str, String)>,
    back: String,
}

pub async fn show(
    State(app): State<AppState>,
    SignedIn { account, .. }: SignedIn,
    Path(id): Path<String>,
    Query(asked): Query<Asked>,
) -> Result<Response, AppError> {
    let found = app
        .with_db(move |db| {
            db.read(|c| {
                let Some(who) = runs::viewable(c, &account.id, asked.person.as_deref())? else {
                    return Ok(None);
                };
                Ok(runs::details(c, &who, &id)?.map(|details| (details, who)))
            })
        })
        .await?;
    let (details, who) = found.ok_or(AppError::NotFound)?;
    let run = &details.run;
    let started = details.sent.started_at.as_deref();
    let started = started.and_then(|at| OffsetDateTime::parse(at, &Rfc3339).ok());
    let mut facts = vec![
        ("Distance", miles(&run.distance_mi)),
        ("Time", duration(&run.elapsed_s)),
    ];
    if run.elapsed_s >= 1.0 {
        let mph = run.distance_mi / run.elapsed_s * 3600.0;
        facts.push(("Average speed", format!("{mph:.1} mph")));
    }
    facts.push((
        "Climb",
        format!("{:.0} ft", details.sent.vert_feet.unwrap_or(0.0)),
    ));
    facts.push(("Calories", format!("{:.0}", run.calories)));
    if let Some(program) = &run.program {
        let finished = details.sent.program_completed == Some(true);
        let end = if finished { " (finished)" } else { "" };
        facts.push(("Workout", format!("{program}{end}")));
    }
    if let Some(started) = started {
        facts.push(("Started", clock(started.unix_timestamp(), details.offset)));
    }
    facts.push(("Ended", clock(run.ended_at, details.offset)));
    if let Some(treadmill) = details.treadmill {
        facts.push(("Treadmill", treadmill));
    }
    let format =
        format_description!("[weekday repr:short], [month repr:short] [day padding:none], [year]");
    Ok(page(
        StatusCode::OK,
        OneRun {
            owner: account.owner,
            day: text(format, run.day),
            facts,
            back: address("/runs", &who, &[]),
            me: who.me,
            name: who.name,
        },
    ))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn times_read_well() {
        for (seconds, want) in [
            (0.0, "0 s"),
            (59.6, "1 min"),
            (1500.0, "25 min"),
            (3600.0, "1 h 0 min"),
            (3725.0, "1 h 2 min"),
        ] {
            assert_eq!(duration(&seconds), want);
        }
    }
}
