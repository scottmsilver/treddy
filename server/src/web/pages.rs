use askama::Template;
use axum::extract::State;
use axum::http::StatusCode;
use axum::response::{IntoResponse, Redirect, Response};
use serde::Deserialize;

use super::guard::{CsrfForm, SignedIn};
use super::{AppError, AppState, page};
use crate::accounts;

#[derive(Template)]
#[template(path = "signed_out.html")]
struct SignedOutPage;

#[derive(Template)]
#[template(path = "dashboard.html")]
struct Dashboard {
    name: String,
    owner: bool,
}

pub async fn home(signed_in: Result<SignedIn, AppError>) -> Result<Response, AppError> {
    match signed_in {
        Ok(SignedIn { account, .. }) => Ok(page(
            StatusCode::OK,
            Dashboard {
                name: account.display_name,
                owner: account.owner,
            },
        )),
        Err(AppError::SignedOut) => Ok(page(StatusCode::OK, SignedOutPage)),
        Err(e) => Err(e),
    }
}

#[derive(Template)]
#[template(path = "account.html")]
struct AccountPage {
    csrf: String,
    owner: bool,
    email: String,
    name: String,
    error: bool,
}

pub async fn account(SignedIn { account, csrf }: SignedIn) -> Response {
    page(
        StatusCode::OK,
        AccountPage {
            csrf,
            owner: account.owner,
            email: account.email,
            name: account.display_name,
            error: false,
        },
    )
}

#[derive(Deserialize)]
pub struct Rename {
    name: String,
}

pub async fn rename(
    State(app): State<AppState>,
    CsrfForm { signed_in, form }: CsrfForm<Rename>,
) -> Result<Response, AppError> {
    let SignedIn { account, csrf } = signed_in;
    let Some(name) = accounts::valid_name(&form.name) else {
        return Ok(page(
            StatusCode::UNPROCESSABLE_ENTITY,
            AccountPage {
                csrf,
                owner: account.owner,
                email: account.email,
                name: form.name,
                error: true,
            },
        ));
    };
    app.with_db(move |db| db.write(|t| accounts::rename(t, &account.id, &name)))
        .await?;
    Ok(Redirect::to("/account").into_response())
}
