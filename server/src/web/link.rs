//! The page a scanned code opens on the phone.

use std::collections::HashMap;

use askama::Template;
use axum::extract::{Path, State};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Redirect, Response};

use super::guard::{CsrfForm, SignedIn};
use super::{AppError, AppState, message, page};
use crate::pairing::{self, ME, NEW, SKIP, Scan};
use crate::{accounts, households, now};

struct Choice {
    value: String,
    label: String,
    selected: bool,
}

struct TabletPerson {
    field: String,
    name: String,
    choices: Vec<Choice>,
}

#[derive(Template)]
#[template(path = "link.html")]
struct AddTreadmill {
    csrf: String,
    owner: bool,
    code: String,
    treadmill: String,
    /// `None` when a new one is made.
    household: Option<String>,
    typed: String,
    people: Vec<TabletPerson>,
    run_by: String,
    error: &'static str,
}

#[derive(Template)]
#[template(path = "link_phone.html")]
struct LinkPhone {
    csrf: String,
    owner: bool,
    code: String,
    email: String,
    treadmill: String,
    name: String,
    runs: i64,
}

fn render(
    code: &str,
    SignedIn { account, csrf }: SignedIn,
    scan: Scan,
    run_by: String,
    form: &HashMap<String, String>,
    error: &'static str,
) -> Response {
    let say =
        |status, title: &str, text: &str| message(status, title, text, "/", "Go to your runs");
    let ask = match scan {
        Scan::Gone => {
            return say(
                StatusCode::NOT_FOUND,
                "This code doesn't work",
                "Codes last ten minutes and work once. Get a new code on the tablet and scan that one.",
            );
        }
        Scan::Done {
            phone: true,
            treadmill,
            ..
        } => {
            return say(
                StatusCode::OK,
                "Your phone is linked",
                &format!("Your runs on {treadmill} show up here from now on."),
            );
        }
        Scan::Done {
            treadmill,
            household,
            ..
        } => {
            return say(
                StatusCode::OK,
                "All done",
                &format!("{treadmill} is in {household}. The tablet does the rest by itself."),
            );
        }
        Scan::NotManager { household } => {
            return say(
                StatusCode::FORBIDDEN,
                "Ask the person who runs your household",
                &format!(
                    "Only they can add a treadmill to {household}. They can scan the same code."
                ),
            );
        }
        Scan::AlreadyLinked => {
            return say(
                StatusCode::CONFLICT,
                "Someone else's phone is already linked",
                "This person on the tablet already has a phone. Nothing was changed.",
            );
        }
        Scan::OtherHousehold => {
            return say(
                StatusCode::CONFLICT,
                "You're already in another household",
                "Being in two households isn't possible yet. Nothing was changed.",
            );
        }
        Scan::Full => {
            return say(
                StatusCode::CONFLICT,
                "This household is full",
                "It already has 20 people. Nothing was changed.",
            );
        }
        Scan::Phone(ask) => {
            return page(
                StatusCode::OK,
                LinkPhone {
                    csrf,
                    owner: account.owner,
                    code: pairing::with_dash(code),
                    email: account.email,
                    treadmill: ask.treadmill,
                    name: ask.name,
                    runs: ask.runs,
                },
            );
        }
        Scan::Treadmill(ask) => ask,
    };

    // Whoever goes by the same name is probably the same person, but nobody can be two of them.
    let mut names = ask.names.clone();
    names.push((ME.to_owned(), account.display_name.clone()));
    let person = |(i, person): (usize, &pairing::TabletPerson)| {
        let field = pairing::field(i);
        let same = |(_, name): &&(String, String)| {
            name.trim().to_lowercase() == person.name.to_lowercase()
        };
        let guess = names.iter().find(same).map(|(id, _)| id.clone());
        names.retain(|(id, _)| Some(id) != guess.as_ref());
        let guess = guess.as_deref().unwrap_or(NEW);
        let chosen = form.get(&field).map_or(guess, String::as_str);
        let choice = |value: &str, label: String| Choice {
            value: value.to_owned(),
            label,
            selected: value == chosen,
        };
        let mut choices = vec![choice(ME, "Me".into())];
        let known = ask.known.iter();
        choices.extend(known.map(|p| choice(&p.id, format!("Same as {}", p.name))));
        choices.push(choice(NEW, "New person, no phone".into()));
        choices.push(choice(SKIP, "Don't put online".into()));
        TabletPerson {
            field,
            name: person.name.clone(),
            choices,
        }
    };
    let status = if error.is_empty() {
        StatusCode::OK
    } else {
        StatusCode::UNPROCESSABLE_ENTITY
    };
    page(
        status,
        AddTreadmill {
            csrf,
            owner: account.owner,
            code: pairing::with_dash(code),
            people: ask.people.iter().enumerate().map(person).collect(),
            treadmill: ask.name,
            household: ask.household.map(|h| h.name),
            typed: form.get("household").cloned().unwrap_or_default(),
            run_by,
            error,
        },
    )
}

pub async fn show(
    State(app): State<AppState>,
    Path(typed): Path<String>,
    signed_in: Result<SignedIn, AppError>,
) -> Result<Response, AppError> {
    let code = pairing::clean_code(&typed);
    let signed_in = match (signed_in, &code) {
        (Err(AppError::SignedOut), Some(code)) => {
            return Ok(Redirect::to(&format!("/auth/start?link={code}")).into_response());
        }
        (signed_in, _) => signed_in?,
    };
    // No code can be empty, so one that isn't shaped like ours finds nothing.
    let code = code.unwrap_or_default();
    let (account_id, wanted) = (signed_in.account.id.clone(), code.clone());
    let (scan, run_by) = app
        .with_db(move |db| {
            db.read(|c| {
                let me = households::profile_of(c, &account_id)?;
                let scan = pairing::scan(c, &wanted, &me, now())?;
                Ok((scan, accounts::run_by(c)?))
            })
        })
        .await?;
    Ok(render(&code, signed_in, scan, run_by, &HashMap::new(), ""))
}

pub async fn approve(
    State(app): State<AppState>,
    Path(typed): Path<String>,
    CsrfForm { signed_in, form }: CsrfForm<HashMap<String, String>>,
) -> Result<Response, AppError> {
    let code = pairing::clean_code(&typed).unwrap_or_default();
    let (account_id, wanted) = (signed_in.account.id.clone(), code.clone());
    let (scan, run_by, form, error) = app
        .with_db(move |db| {
            db.write(|t| {
                let me = households::profile_of(t, &account_id)?;
                let mut scan = pairing::scan(t, &wanted, &me, now())?;
                let mut error = "";
                let done = match &scan {
                    Scan::Treadmill(ask) => {
                        let added = pairing::add_treadmill(t, ask, &form, &me, now())?;
                        error = added.err().unwrap_or_default();
                        added.is_ok()
                    }
                    Scan::Phone(ask) => {
                        pairing::link_phone(t, ask, &me, now())?;
                        true
                    }
                    _ => false,
                };
                if done {
                    scan = pairing::scan(t, &wanted, &me, now())?;
                }
                Ok((scan, accounts::run_by(t)?, form, error))
            })
        })
        .await?;
    // The page says what became of it, however often this is sent.
    if matches!(scan, Scan::Done { .. }) {
        return Ok(Redirect::to(&format!("/link/{code}")).into_response());
    }
    Ok(render(&code, signed_in, scan, run_by, &form, error))
}
