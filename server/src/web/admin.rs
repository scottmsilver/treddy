//! Owner-only `/admin` UI: invite management, account listing, DB size, and
//! backup status.

use askama::Template;
use axum::extract::State;
use axum::http::StatusCode;
use axum::response::{IntoResponse, Redirect, Response};
use serde::Deserialize;
use time::OffsetDateTime;
use time::macros::format_description;

use super::guard::{CsrfForm, SignedIn};
use super::{AppError, AppState, VERSION, page};
use crate::accounts::{self, Account};
use crate::backup::Status;
use crate::now;

#[derive(Template)]
#[template(path = "admin.html")]
struct Admin {
    csrf: String,
    owner: bool,
    waiting: Vec<String>,
    accounts: Vec<Account>,
    typed: String,
    error: &'static str,
    version: &'static str,
    db_size: String,
    backup: Status,
}

fn date(unix: &i64) -> String {
    OffsetDateTime::from_unix_timestamp(*unix)
        .ok()
        .and_then(|t| {
            let format = format_description!("[year]-[month]-[day] [hour]:[minute] UTC");
            t.format(format).ok()
        })
        .unwrap_or_default()
}

fn size(bytes: &u64) -> String {
    match *bytes {
        0..1_000_000 => format!("{} KB", bytes.div_ceil(1000)),
        bytes => format!("{:.1} MB", bytes as f64 / 1e6),
    }
}

async fn render(
    app: &AppState,
    csrf: String,
    typed: String,
    error: &'static str,
) -> Result<Response, AppError> {
    let (waiting, accounts, backup, db_bytes) = app
        .with_db(|db| {
            db.read(|c| {
                // Not the file's size: recent writes sit in the log beside it.
                let pages: i64 = c.pragma_query_value(None, "page_count", |r| r.get(0))?;
                let page_size: i64 = c.pragma_query_value(None, "page_size", |r| r.get(0))?;
                Ok((
                    accounts::waiting_invites(c)?,
                    accounts::accounts(c)?,
                    Status::load(c)?,
                    (pages * page_size) as u64,
                ))
            })
        })
        .await?;
    let status = if error.is_empty() {
        StatusCode::OK
    } else {
        StatusCode::UNPROCESSABLE_ENTITY
    };
    Ok(page(
        status,
        Admin {
            csrf,
            owner: true,
            waiting,
            accounts,
            typed,
            error,
            version: VERSION,
            backup,
            db_size: size(&db_bytes),
        },
    ))
}

pub async fn show(
    State(app): State<AppState>,
    SignedIn { csrf, .. }: SignedIn,
) -> Result<Response, AppError> {
    render(&app, csrf, String::new(), "").await
}

#[derive(Deserialize)]
pub struct Email {
    email: String,
}

pub async fn invite(
    State(app): State<AppState>,
    CsrfForm { signed_in, form }: CsrfForm<Email>,
) -> Result<Response, AppError> {
    let SignedIn { account, csrf } = signed_in;
    let Some(email) = accounts::normalize_email(&form.email) else {
        let error = "That doesn't look like an email address.";
        return render(&app, csrf, form.email, error).await;
    };
    let added = app
        .with_db(move |db| db.write(|t| accounts::add_invite(t, &email, Some(&account.id), now())))
        .await?;
    if !added {
        let error = "That address is already invited.";
        return render(&app, csrf, form.email, error).await;
    }
    Ok(Redirect::to("/admin").into_response())
}

pub async fn uninvite(
    State(app): State<AppState>,
    CsrfForm { form, .. }: CsrfForm<Email>,
) -> Result<Response, AppError> {
    app.with_db(move |db| db.write(|t| accounts::remove_invite(t, &form.email)))
        .await?;
    Ok(Redirect::to("/admin").into_response())
}
