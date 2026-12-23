//! Who and what is in the household, and taking them out again.

use askama::Template;
use axum::extract::{Query, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Redirect, Response};
use serde::Deserialize;

use super::guard::{CsrfForm, SignedIn};
use super::{AppError, AppState, page};
use crate::households::{self, Household, Person, Treadmill};
use crate::{now, runs};

const PEOPLE: &str = "/household/people/remove";
const TREADMILLS: &str = "/household/treadmills/remove";

struct PersonLine {
    person: Person,
    me: bool,
    can_remove: bool,
}

#[derive(Template)]
#[template(path = "household.html")]
struct HouseholdPage {
    owner: bool,
    household: Option<Household>,
    treadmills: Vec<Treadmill>,
    people: Vec<PersonLine>,
}

fn heard_from(at: &Option<i64>) -> String {
    match at.map(|at| (now() - at) / 86_400) {
        None => "Not heard from yet".to_owned(),
        Some(..=0) => "Heard from in the last day".to_owned(),
        Some(1) => "Last heard from a day ago".to_owned(),
        Some(days) => format!("Last heard from {days} days ago"),
    }
}

/// A manager takes anyone else out. Everyone else may only leave.
fn can_remove(household: &Household, me: &str, person: &str) -> bool {
    household.manager != (me == person)
}

pub async fn show(
    State(app): State<AppState>,
    SignedIn { account, .. }: SignedIn,
) -> Result<Response, AppError> {
    let (household, treadmills, people) = app
        .with_db(move |db| {
            db.read(|c| {
                let me = households::profile_of(c, &account.id)?;
                let Some(household) = households::household_of(c, &me)? else {
                    return Ok((None, vec![], vec![]));
                };
                let line = |person: Person| PersonLine {
                    me: person.id == me,
                    can_remove: can_remove(&household, &me, &person.id),
                    person,
                };
                let people = households::people(c, &household.id)?;
                let people = people.into_iter().map(line).collect();
                let treadmills = households::treadmills(c, &household.id)?;
                Ok((Some(household), treadmills, people))
            })
        })
        .await?;
    Ok(page(
        StatusCode::OK,
        HouseholdPage {
            owner: account.owner,
            household,
            treadmills,
            people,
        },
    ))
}

/// Asks before anything is taken out, and says what is lost.
#[derive(Template)]
#[template(path = "confirm.html")]
struct Confirm {
    csrf: String,
    owner: bool,
    title: String,
    text: String,
    action: &'static str,
    field: &'static str,
    value: String,
    button: &'static str,
}

#[derive(Deserialize)]
pub struct WhichPerson {
    person: String,
}

pub async fn confirm_person(
    State(app): State<AppState>,
    SignedIn { account, csrf }: SignedIn,
    Query(WhichPerson { person }): Query<WhichPerson>,
) -> Result<Response, AppError> {
    let id = account.id.clone();
    let found = app
        .with_db(move |db| {
            db.read(|c| {
                let me = households::profile_of(c, &id)?;
                let Some(household) = households::household_of(c, &me)? else {
                    return Ok(None);
                };
                let mut people = households::people(c, &household.id)?.into_iter();
                let person = people.find(|p| p.id == person && can_remove(&household, &me, &p.id));
                let Some(person) = person else {
                    return Ok(None);
                };
                let runs = match runs::viewable(c, &id, Some(&person.id))? {
                    Some(who) => runs::count(c, &who)?.0,
                    None => 0,
                };
                Ok(Some((household.name, person.id == me, person, runs)))
            })
        })
        .await?;
    let (household, me, person, runs) = found.ok_or(AppError::NotFound)?;
    let name = person.name;
    let (title, text, button) = if me {
        (
            format!("Leave {household}?"),
            "You keep your runs. New ones from this household's treadmills won't come here any more."
                .to_owned(),
            "Leave",
        )
    } else if person.phone {
        (
            format!("Take {name} out of {household}?"),
            format!(
                "{name} keeps their runs. New ones from this household's treadmills won't reach \
                 them any more."
            ),
            "Take out",
        )
    } else {
        let s = if runs == 1 { "" } else { "s" };
        (
            format!("Take {name} out of {household}?"),
            format!(
                "{name} has {runs} run{s} online. Taking them out deletes all of that here, and it \
                 can't be undone. Nothing is deleted from the tablet, but it stops sending {name}'s runs."
            ),
            "Take out and delete runs",
        )
    };
    Ok(page(
        StatusCode::OK,
        Confirm {
            csrf,
            owner: account.owner,
            title,
            text,
            action: PEOPLE,
            field: "person",
            value: person.id,
            button,
        },
    ))
}

pub async fn remove_person(
    State(app): State<AppState>,
    CsrfForm { signed_in, form }: CsrfForm<WhichPerson>,
) -> Result<Response, AppError> {
    let removed = app
        .with_db(move |db| {
            db.write(|t| {
                let me = households::profile_of(t, &signed_in.account.id)?;
                match households::household_of(t, &me)? {
                    Some(household) if can_remove(&household, &me, &form.person) => {
                        households::remove_person(t, &household.id, &form.person)
                    }
                    _ => Ok(false),
                }
            })
        })
        .await?;
    back(removed)
}

fn back(removed: bool) -> Result<Response, AppError> {
    if removed {
        Ok(Redirect::to("/household").into_response())
    } else {
        Err(AppError::NotFound)
    }
}

#[derive(Deserialize)]
pub struct WhichTreadmill {
    treadmill: String,
}

pub async fn confirm_treadmill(
    State(app): State<AppState>,
    SignedIn { account, csrf }: SignedIn,
    Query(asked): Query<WhichTreadmill>,
) -> Result<Response, AppError> {
    let id = account.id.clone();
    let found = app
        .with_db(move |db| {
            db.read(|c| {
                let me = households::profile_of(c, &id)?;
                let Some(household) = households::household_of(c, &me)?.filter(|h| h.manager)
                else {
                    return Ok(None);
                };
                let mut treadmills = households::treadmills(c, &household.id)?.into_iter();
                let treadmill = treadmills.find(|t| t.id == asked.treadmill);
                Ok(treadmill.map(|treadmill| (household.name, treadmill)))
            })
        })
        .await?;
    let (household, treadmill) = found.ok_or(AppError::NotFound)?;
    let name = treadmill.name;
    Ok(page(
        StatusCode::OK,
        Confirm {
            csrf,
            owner: account.owner,
            title: format!("Take {name} out of {household}?"),
            text: "It stops sending runs. Runs already here stay, and nothing is deleted from its \
                   tablet. You can add it again by scanning a new code."
                .to_owned(),
            action: TREADMILLS,
            field: "treadmill",
            value: treadmill.id,
            button: "Take out",
        },
    ))
}

pub async fn remove_treadmill(
    State(app): State<AppState>,
    CsrfForm { signed_in, form }: CsrfForm<WhichTreadmill>,
) -> Result<Response, AppError> {
    let removed = app
        .with_db(move |db| {
            db.write(|t| {
                let me = households::profile_of(t, &signed_in.account.id)?;
                match households::household_of(t, &me)? {
                    Some(household) if household.manager => {
                        households::remove_treadmill(t, &household.id, &form.treadmill, now())
                    }
                    _ => Ok(false),
                }
            })
        })
        .await?;
    back(removed)
}
