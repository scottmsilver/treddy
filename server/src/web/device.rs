//! What the tablets call. The messages are in `docs/sync/device-api.json`.

use std::collections::HashSet;
use std::sync::Arc;

use axum::body::Bytes;
use axum::extract::{FromRequest, FromRequestParts, Path, Request, State};
use axum::http::request::Parts;
use axum::http::{HeaderMap, StatusCode, header};
use axum::middleware::{Next, from_fn_with_state};
use axum::response::{IntoResponse, Response};
use axum::routing::{delete, get, post, put};
use axum::{Json, Router};
use rusqlite::{OptionalExtension, params};
use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};
use serde_json::json;
use serde_json::value::RawValue;

use super::guard::{Limiter, Logged};
use super::{AppError, AppState};
use crate::accounts::{self, hash};
use crate::db::Result as DbResult;
use crate::households::{self, MAX_PEOPLE, OnTablet};
use crate::pairing::{self, Ask, TabletPerson};
use crate::{db, now, runs};

const POLL_EVERY_S: i64 = 3;
/// How long to wait when too many pairings are open everywhere.
const BUSY_S: i64 = 60;
const MAX_RUNS: usize = 100;
const MAX_LOCAL_ID_BYTES: usize = 100;
/// More profiles than any tablet has, but few enough to choose from on one page.
const MAX_TABLET_PEOPLE: usize = 100;

pub fn router() -> Router<AppState> {
    let start = Router::new()
        .route("/pairings", post(start_pairing))
        .layer(from_fn_with_state(Limiter::new(10, 3600), rate_limit));
    // A waiting tablet asks 20 times a minute, and a home may have a few.
    let rest = Router::new()
        .route("/pairings/{id}", get(pairing_state))
        .route("/people", put(put_people))
        .route("/runs", post(post_runs))
        .route("/treadmill", delete(leave))
        .layer(from_fn_with_state(Limiter::new(120, 60), rate_limit));
    start.merge(rest).fallback(|| async { ApiError::Unknown })
}

// --- Errors, keys and bodies ---

pub enum ApiError {
    /// The key is unknown or was taken back.
    Removed,
    Unknown,
    PersonRemoved,
    AlreadyLinked,
    Invalid,
    TooBig,
    /// Seconds to wait.
    SlowDown(i64),
    Ours,
}

impl From<AppError> for ApiError {
    fn from(e: AppError) -> Self {
        if let AppError::Database(e) = e {
            tracing::error!(error = %e, "request failed");
        }
        ApiError::Ours
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        let (status, word) = match self {
            ApiError::Removed => (StatusCode::UNAUTHORIZED, "removed"),
            ApiError::PersonRemoved => (StatusCode::FORBIDDEN, "person_removed"),
            ApiError::Unknown => (StatusCode::NOT_FOUND, "unknown"),
            ApiError::AlreadyLinked => (StatusCode::CONFLICT, "already_linked"),
            ApiError::Invalid => (StatusCode::UNPROCESSABLE_ENTITY, "invalid"),
            ApiError::TooBig => (StatusCode::PAYLOAD_TOO_LARGE, "too_big"),
            ApiError::SlowDown(_) => (StatusCode::TOO_MANY_REQUESTS, "slow_down"),
            ApiError::Ours => (StatusCode::INTERNAL_SERVER_ERROR, "server"),
        };
        let mut response = (status, Json(json!({"error": word}))).into_response();
        if let ApiError::SlowDown(seconds) = self {
            response
                .headers_mut()
                .insert(header::RETRY_AFTER, seconds.into());
        }
        response
    }
}

/// What reads the bodies also serves the pages, so it answers in plain text.
pub async fn in_json(response: Response) -> Response {
    if response.status() == StatusCode::PAYLOAD_TOO_LARGE {
        ApiError::TooBig.into_response()
    } else {
        response
    }
}

async fn rate_limit(
    State(limiter): State<Arc<Limiter>>,
    request: Request,
    next: Next,
) -> Result<Response, ApiError> {
    limiter.check(&request).map_err(ApiError::SlowDown)?;
    Ok(next.run(request).await)
}

fn key(headers: &HeaderMap) -> Result<String, ApiError> {
    headers
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok()?.strip_prefix("Bearer "))
        .map(str::to_owned)
        .ok_or(ApiError::Removed)
}

/// The treadmill whose key came with the request.
pub struct Treadmill {
    id: String,
    household_id: String,
}

impl FromRequestParts<AppState> for Treadmill {
    type Rejection = ApiError;

    async fn from_request_parts(parts: &mut Parts, app: &AppState) -> Result<Self, ApiError> {
        let key = key(&parts.headers)?;
        let treadmill = app
            .with_db(move |db| find_treadmill(db, &key))
            .await?
            .ok_or(ApiError::Removed)?;
        if let Some(logged) = parts.extensions.get::<Logged>() {
            let _ = logged.treadmill.set(treadmill.id.clone());
        }
        Ok(treadmill)
    }
}

fn find_treadmill(db: &db::Db, key: &str) -> DbResult<Option<Treadmill>> {
    let found = db.read(|c| {
        Ok(c.query_row(
            "SELECT id, household_id, coalesce(last_seen_at, 0) FROM treadmills WHERE key_hash = ?1",
            [hash(key)],
            |r| {
                let treadmill = Treadmill {
                    id: r.get(0)?,
                    household_id: r.get(1)?,
                };
                Ok((treadmill, r.get::<_, i64>(2)?))
            },
        )
        .optional()?)
    })?;
    let Some((treadmill, seen)) = found else {
        return Ok(None);
    };
    if seen <= now() - 60 {
        db.write(|t| {
            t.execute(
                "UPDATE treadmills SET last_seen_at = ?2 WHERE id = ?1",
                params![treadmill.id, now()],
            )?;
            Ok(())
        })?;
    }
    Ok(Some(treadmill))
}

struct Sent<T>(T);

impl<T: DeserializeOwned> FromRequest<AppState> for Sent<T> {
    type Rejection = ApiError;

    async fn from_request(request: Request, app: &AppState) -> Result<Self, ApiError> {
        let bytes = Bytes::from_request(request, app)
            .await
            .map_err(|_| ApiError::Invalid)?;
        let sent = serde_json::from_slice(&bytes).map_err(|_| ApiError::Invalid)?;
        Ok(Sent(sent))
    }
}

// --- Pairing ---

#[derive(Deserialize)]
struct SentPerson {
    local_id: Option<String>,
    name: Option<String>,
}

fn local_id(sent: Option<String>) -> Result<String, ApiError> {
    sent.filter(|id| (1..=MAX_LOCAL_ID_BYTES).contains(&id.len()))
        .ok_or(ApiError::Invalid)
}

fn tablet_people(sent: Option<Vec<SentPerson>>) -> Result<Vec<TabletPerson>, ApiError> {
    let sent = sent.unwrap_or_default();
    let mut ids = HashSet::new();
    let people = sent
        .into_iter()
        .map(|p| {
            Ok(TabletPerson {
                local_id: local_id(p.local_id)?,
                name: accounts::shortened_name(&p.name.unwrap_or_default()),
            })
        })
        .collect::<Result<Vec<_>, ApiError>>()?;
    let ok = people.len() <= MAX_TABLET_PEOPLE && people.iter().all(|p| ids.insert(&p.local_id));
    if ok {
        Ok(people)
    } else {
        Err(ApiError::Invalid)
    }
}

#[derive(Deserialize)]
struct SentPairing {
    kind: Option<String>,
    name: Option<String>,
    people: Option<Vec<SentPerson>>,
    local_id: Option<String>,
}

#[derive(Serialize)]
struct Pairing {
    id: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    key: Option<String>,
    code: String,
    url: String,
    qr: Vec<String>,
    expires_in: i64,
    poll_every: i64,
}

async fn start_pairing(
    State(app): State<AppState>,
    treadmill: Result<Treadmill, ApiError>,
    headers: HeaderMap,
    Sent(sent): Sent<SentPairing>,
) -> Result<Response, ApiError> {
    let (key, new_key, ask) = match sent.kind.as_deref() {
        Some("treadmill") => {
            let name = accounts::valid_name(&sent.name.unwrap_or_default());
            let ask = Ask::Treadmill {
                name: name.ok_or(ApiError::Invalid)?,
                people: tablet_people(sent.people)?,
            };
            let key = format!("tsd_{}", accounts::random_token());
            (key.clone(), Some(key), ask)
        }
        Some("phone") => {
            let treadmill_id = treadmill?.id;
            let local_id = local_id(sent.local_id)?;
            let (id, local) = (treadmill_id.clone(), local_id.clone());
            let who = app
                .with_db(move |db| db.read(|c| households::on_tablet(c, &id, &local)))
                .await?;
            match who {
                OnTablet::Unknown => return Err(ApiError::Unknown),
                OnTablet::Person { phone: true, .. } => return Err(ApiError::AlreadyLinked),
                // Someone who left comes back this way.
                OnTablet::Person { .. } | OnTablet::Removed => {}
            }
            let ask = Ask::Phone {
                treadmill_id,
                local_id,
            };
            (self::key(&headers)?, None, ask)
        }
        _ => return Err(ApiError::Invalid),
    };
    let started = app
        .with_db(move |db| db.write(|t| pairing::start(t, &key, &ask, now())))
        .await?
        .ok_or(ApiError::SlowDown(BUSY_S))?;
    let url = format!("{}/link/{}", app.config.public_base_url, started.code);
    let answer = Pairing {
        id: started.id,
        key: new_key,
        code: pairing::with_dash(&started.code),
        qr: qr(&url)?,
        url,
        expires_in: pairing::LIFE_S,
        poll_every: POLL_EVERY_S,
    };
    Ok((StatusCode::CREATED, Json(answer)).into_response())
}

/// One string per row, `1` for a dark square. The tablet adds the white border.
fn qr(url: &str) -> Result<Vec<String>, ApiError> {
    let code = qrcode::QrCode::new(url).map_err(|e| {
        tracing::error!(error = %e, "no QR code");
        ApiError::Ours
    })?;
    let squares = code.to_colors();
    let row = |row: &[qrcode::Color]| row.iter().map(|c| c.select('1', '0')).collect();
    Ok(squares.chunks(code.width()).map(row).collect())
}

async fn pairing_state(
    State(app): State<AppState>,
    Path(id): Path<String>,
    headers: HeaderMap,
) -> Result<Response, ApiError> {
    let key = key(&headers)?;
    let state = app
        .with_db(move |db| db.read(|c| pairing::state(c, &id, &key, now())))
        .await?
        .ok_or(ApiError::Unknown)?;
    Ok(Json(json!({"state": state})).into_response())
}

// --- A treadmill in a household ---

#[derive(Deserialize)]
struct SentPeople {
    people: Option<Vec<SentPerson>>,
}

#[derive(Serialize)]
struct PersonState {
    local_id: String,
    state: &'static str,
    runs: i64,
}

async fn put_people(
    State(app): State<AppState>,
    treadmill: Treadmill,
    Sent(sent): Sent<SentPeople>,
) -> Result<Response, ApiError> {
    let sent = tablet_people(sent.people)?;
    let (household, name, people) = app
        .with_db(move |db| {
            db.write(|t| {
                let (household, name): (String, String) = t.query_row(
                    "SELECT h.name, t.name FROM treadmills t
                     JOIN households h ON h.id = t.household_id WHERE t.id = ?1",
                    [&treadmill.id],
                    |r| Ok((r.get(0)?, r.get(1)?)),
                )?;
                let people = sent
                    .into_iter()
                    .map(|person| person_state(t, &treadmill, person))
                    .collect::<DbResult<Vec<_>>>()?;
                Ok((household, name, people))
            })
        })
        .await?;
    let answer = json!({"household": household, "treadmill": name, "people": people});
    Ok(Json(answer).into_response())
}

/// Adds them if they're new here.
fn person_state(
    t: &rusqlite::Transaction,
    treadmill: &Treadmill,
    person: TabletPerson,
) -> DbResult<PersonState> {
    let TabletPerson { local_id, name } = person;
    households::rename_from_tablet(t, &treadmill.id, &local_id, &name)?;
    let (state, id) = match households::on_tablet(t, &treadmill.id, &local_id)? {
        OnTablet::Person { id, phone: true } => ("linked", id),
        OnTablet::Person { id, .. } => ("member", id),
        OnTablet::Removed => ("removed", String::new()),
        OnTablet::Unknown => {
            if households::people(t, &treadmill.household_id)?.len() >= MAX_PEOPLE {
                ("full", String::new())
            } else {
                let id = households::add_person(t, &treadmill.household_id, &name, now())?;
                households::put_on_tablet(t, &treadmill.id, &local_id, Some(&id), &name)?;
                ("member", id)
            }
        }
    };
    let runs = t.query_row(
        "SELECT count(*) FROM runs WHERE treadmill_id = ?1 AND profile_id = ?2",
        [&treadmill.id, &id],
        |r| r.get(0),
    )?;
    Ok(PersonState {
        local_id,
        state,
        runs,
    })
}

#[derive(Deserialize)]
struct SentRuns {
    local_id: Option<String>,
    /// Kept as text, so one we can't read doesn't stop the others.
    runs: Option<Vec<Box<RawValue>>>,
}

#[derive(Serialize)]
struct Refused {
    id: String,
    reason: &'static str,
}

async fn post_runs(
    State(app): State<AppState>,
    treadmill: Treadmill,
    Sent(sent): Sent<SentRuns>,
) -> Result<Response, ApiError> {
    let local_id = local_id(sent.local_id)?;
    let sent = sent.runs.unwrap_or_default();
    if sent.len() > MAX_RUNS {
        return Err(ApiError::Invalid);
    }
    let (saved, refused) = app
        .with_db(move |db| {
            db.write(|t| {
                let person = match households::on_tablet(t, &treadmill.id, &local_id)? {
                    OnTablet::Person { id, .. } => id,
                    OnTablet::Unknown => return Ok(Err(ApiError::Unknown)),
                    OnTablet::Removed => return Ok(Err(ApiError::PersonRemoved)),
                };
                let (mut saved, mut refused) = (vec![], vec![]);
                for json in sent.iter().map(|run| run.get()) {
                    let id = runs::sent_id(json).unwrap_or_default();
                    match runs::check(json, now()) {
                        Ok(run) => {
                            runs::save(t, &person, &treadmill.id, &run, now())?;
                            saved.push(id);
                        }
                        Err(reason) => refused.push(Refused { id, reason }),
                    }
                }
                Ok(Ok((saved, refused)))
            })
        })
        .await??;
    Ok(Json(json!({"saved": saved, "refused": refused})).into_response())
}

async fn leave(State(app): State<AppState>, treadmill: Treadmill) -> Result<Response, ApiError> {
    app.with_db(move |db| {
        db.write(|t| households::remove_treadmill(t, &treadmill.household_id, &treadmill.id, now()))
    })
    .await?;
    Ok(StatusCode::NO_CONTENT.into_response())
}
