//! Signing in through the identity broker, and creating an account from an invite.

use askama::Template;
use axum::extract::{Form, Query, State};
use axum::http::{HeaderMap, HeaderValue, StatusCode, header};
use axum::response::{IntoResponse, Redirect, Response};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use url::Url;

use super::guard::{self, CsrfForm, SignedIn, set_cookie};
use super::{AppError, AppState, message, page};
use crate::accounts::{self, Accepted, SignIn};
use crate::cookies::{self, Purpose};
use crate::{handoff, now, pairing};

const STEP_S: i64 = 600;

fn secret(app: &AppState) -> &[u8] {
    app.config.handoff.secret.as_bytes()
}

#[derive(Deserialize)]
pub struct Start {
    link: Option<String>,
}

/// The code of a link they were opening is the only thing that can bring them back somewhere.
fn landing(link: Option<&str>) -> String {
    link.and_then(pairing::clean_code)
        .map_or("/".to_owned(), |code| format!("/link/{code}"))
}

pub async fn start(State(app): State<AppState>, Query(query): Query<Start>) -> Response {
    let nonce = accounts::random_token();
    let link = query.link.as_deref().and_then(pairing::clean_code);
    let mut to = Url::parse(&app.config.handoff.issuer).expect("checked at startup");
    to.set_path("/identity/start");
    to.query_pairs_mut()
        .append_pair("app", &app.config.handoff.audience)
        .append_pair(
            "return_url",
            &format!("{}/auth/callback", app.config.public_base_url),
        )
        .append_pair("nonce", &nonce);
    let state = cookies::sign(
        Purpose::SignIn,
        format!("{nonce}.{}", link.unwrap_or_default()).as_bytes(),
        now() + STEP_S,
        secret(&app),
    );
    let mut response = Redirect::to(to.as_str()).into_response();
    set_cookie(&mut response, guard::STATE, &state, STEP_S);
    response
}

#[derive(Deserialize)]
pub struct Callback {
    silver_oauth: Option<String>,
}

pub async fn callback(
    State(app): State<AppState>,
    signed_in: Result<SignedIn, AppError>,
    headers: HeaderMap,
    Query(query): Query<Callback>,
) -> Response {
    let mut response = match finish_sign_in(&app, &headers, query).await {
        Ok(response) => response,
        Err(AppError::Forged) if signed_in.is_ok() => Redirect::to("/").into_response(),
        Err(AppError::Forged) => Redirect::to("/try-again").into_response(),
        Err(e) => e.into_response(),
    };
    // This address holds a sign-in token, so every outcome moves on to a clean one.
    response.headers_mut().insert(
        header::REFERRER_POLICY,
        HeaderValue::from_static("no-referrer"),
    );
    response
}

/// `Forged` stands for every way a callback can be wrong. The log says which.
async fn finish_sign_in(
    app: &AppState,
    headers: &HeaderMap,
    query: Callback,
) -> Result<Response, AppError> {
    let refuse = |reason: &'static str| {
        tracing::warn!(reason, "sign-in refused");
        AppError::Forged
    };
    let state = guard::cookie(headers, guard::STATE)
        .and_then(|c| cookies::open(Purpose::SignIn, &c, now(), secret(app)))
        .and_then(|n| String::from_utf8(n).ok())
        .ok_or_else(|| refuse("no matching sign-in in this browser"))?;
    let (nonce, link) = state.split_once('.').unwrap_or((&state, ""));
    let token = query.silver_oauth.ok_or_else(|| refuse("no token"))?;
    let who =
        handoff::verify(&token, &app.config.handoff, nonce, now()).map_err(|e| refuse(e.0))?;

    let old = guard::cookie(headers, guard::SESSION);
    let identity = who.clone();
    let (outcome, session) = app
        .with_db(move |db| {
            db.write(|t| {
                let outcome = accounts::sign_in(t, &identity, now())?;
                let session = match &outcome {
                    SignIn::Known(account) => Some(accounts::replace_session(
                        t,
                        old.as_deref(),
                        &account.id,
                        now(),
                    )?),
                    _ => None,
                };
                Ok((outcome, session))
            })
        })
        .await?;

    let mut response = match outcome {
        SignIn::Replayed => return Err(refuse("token already used")),
        SignIn::Known(_) => Redirect::to(&landing(Some(link))).into_response(),
        SignIn::Invited => {
            let person = serde_json::to_vec(&Newcomer {
                sub: who.sub,
                email: who.email,
                link: Some(link.to_owned()),
            })
            .expect("only text");
            let value = cookies::sign(Purpose::Welcome, &person, now() + STEP_S, secret(app));
            let mut response = Redirect::to("/welcome").into_response();
            set_cookie(&mut response, guard::WELCOME, &value, STEP_S);
            response
        }
        SignIn::NotInvited => Redirect::to("/not-invited").into_response(),
    };
    set_cookie(&mut response, guard::STATE, "", 0);
    if session.is_some() {
        set_cookie(&mut response, guard::WELCOME, "", 0);
    }
    if let Some(session) = session {
        set_cookie(
            &mut response,
            guard::SESSION,
            &session,
            guard::SESSION_COOKIE_S,
        );
    }
    Ok(response)
}

pub async fn try_again() -> Response {
    message(
        StatusCode::BAD_REQUEST,
        "That sign-in didn't finish",
        "It may have taken too long, or the page was reloaded.",
        "/auth/start",
        "Try again",
    )
}

pub async fn not_invited() -> Response {
    message(
        StatusCode::FORBIDDEN,
        "You're not on the list yet",
        "This Google account hasn't been invited. Ask the person who runs this server, \
         or use another account.",
        "/auth/start",
        "Use another account",
    )
}

// --- First visit ---

/// Someone Google has vouched for, who has an invite but hasn't said yes.
#[derive(Serialize, Deserialize)]
struct Newcomer {
    sub: String,
    email: String,
    link: Option<String>,
}

struct Pending {
    who: Newcomer,
    csrf: String,
}

fn pending(app: &AppState, headers: &HeaderMap) -> Option<Pending> {
    let cookie = guard::cookie(headers, guard::WELCOME)?;
    let bytes = cookies::open(Purpose::Welcome, &cookie, now(), secret(app))?;
    // Only this browser can read the cookie, so only its own page can know the hash.
    let csrf = URL_SAFE_NO_PAD.encode(Sha256::digest(format!("welcome form {cookie}")));
    Some(Pending {
        who: serde_json::from_slice(&bytes).ok()?,
        csrf,
    })
}

#[derive(Template)]
#[template(path = "welcome.html")]
struct Welcome {
    csrf: String,
    name: String,
    /// Who can see the data. `None` for the owner, who already knows.
    run_by: Option<String>,
    error: bool,
}

async fn welcome_page(
    app: &AppState,
    pending: Pending,
    name: String,
    error: bool,
) -> Result<Response, AppError> {
    let owner_email = app.config.owner_email.clone();
    let run_by = app
        .with_db(move |db| {
            db.read(|c| {
                if accounts::is_owner_to_be(c, &pending.who.email, &owner_email)? {
                    return Ok(None);
                }
                Ok(Some(accounts::run_by(c)?))
            })
        })
        .await?;
    let status = if error {
        StatusCode::UNPROCESSABLE_ENTITY
    } else {
        StatusCode::OK
    };
    Ok(page(
        status,
        Welcome {
            csrf: pending.csrf,
            name,
            run_by,
            error,
        },
    ))
}

pub async fn welcome(
    State(app): State<AppState>,
    headers: HeaderMap,
) -> Result<Response, AppError> {
    let pending = pending(&app, &headers).ok_or(AppError::SignedOut)?;
    let name = pending.who.email.split('@').next().unwrap_or_default();
    let name = name.chars().take(40).collect();
    welcome_page(&app, pending, name, false).await
}

#[derive(Deserialize)]
pub struct Accept {
    #[serde(default)]
    csrf: String,
    #[serde(default)]
    name: String,
}

pub async fn accept(
    State(app): State<AppState>,
    headers: HeaderMap,
    Form(form): Form<Accept>,
) -> Result<Response, AppError> {
    let pending = pending(&app, &headers).ok_or(AppError::SignedOut)?;
    if form.csrf != pending.csrf {
        return Err(AppError::Forged);
    }
    let Some(name) = accounts::valid_name(&form.name) else {
        return welcome_page(&app, pending, form.name, true).await;
    };
    let config = app.config.clone();
    let landing = landing(pending.who.link.as_deref());
    let old = guard::cookie(&headers, guard::SESSION);
    let (accepted, session) = app
        .with_db(move |db| {
            db.write(|t| {
                let Newcomer { sub, email, .. } = &pending.who;
                let accepted =
                    accounts::accept_invite(t, sub, email, &name, &config.owner_email, now())?;
                let session = match &accepted {
                    Accepted::Joined(account) => Some(accounts::replace_session(
                        t,
                        old.as_deref(),
                        &account.id,
                        now(),
                    )?),
                    _ => None,
                };
                Ok((accepted, session))
            })
        })
        .await?;
    let to = match accepted {
        Accepted::Joined(_) | Accepted::AlreadyJoined => landing,
        Accepted::NoInvite => "/not-invited".to_owned(),
    };
    let mut response = Redirect::to(&to).into_response();
    set_cookie(&mut response, guard::WELCOME, "", 0);
    if let Some(session) = session {
        set_cookie(
            &mut response,
            guard::SESSION,
            &session,
            guard::SESSION_COOKIE_S,
        );
    }
    Ok(response)
}

#[derive(Deserialize)]
pub struct Nothing {}

pub async fn sign_out(
    State(app): State<AppState>,
    headers: HeaderMap,
    _: CsrfForm<Nothing>,
) -> Result<Response, AppError> {
    if let Some(secret) = guard::cookie(&headers, guard::SESSION) {
        app.with_db(move |db| db.write(|t| accounts::end_session(t, &secret)))
            .await?;
    }
    let mut response = Redirect::to("/").into_response();
    set_cookie(&mut response, guard::SESSION, "", 0);
    set_cookie(&mut response, guard::WELCOME, "", 0);
    Ok(response)
}
