//! HTTP layer: Axum [`router`], shared [`AppState`], error rendering, and
//! middleware wiring across [`auth`], [`pages`], [`admin`], and [`guard`].

mod admin;
mod auth;
mod device;
mod guard;
mod household;
mod link;
mod pages;
mod runs;

use std::sync::Arc;
use std::time::Duration;

use askama::Template;
use axum::Router;
use axum::extract::State;
use axum::http::{StatusCode, header};
use axum::middleware::{from_fn, from_fn_with_state, map_response};
use axum::response::{Html, IntoResponse, Redirect, Response};
use axum::routing::{get, post};
use tower_http::timeout::TimeoutLayer;

use crate::config::Config;
use crate::db::{self, Db};
use guard::Limiter;

pub const VERSION: &str = match option_env!("GIT_COMMIT") {
    Some(commit) => commit,
    None => "dev",
};
const MAX_FORM_BYTES: usize = 16 * 1024;
const MAX_UPLOAD_BYTES: usize = 256 * 1024;
const REQUEST_TIMEOUT: Duration = Duration::from_secs(15);

#[derive(Clone)]
pub struct AppState {
    config: Arc<Config>,
    db: Arc<Db>,
}

impl AppState {
    pub fn new(config: Config, db: Arc<Db>) -> AppState {
        AppState {
            config: Arc::new(config),
            db,
        }
    }

    /// SQLite blocks, so it runs off the async threads.
    async fn with_db<T: Send + 'static>(
        &self,
        f: impl FnOnce(&Db) -> db::Result<T> + Send + 'static,
    ) -> Result<T, AppError> {
        let db = self.db.clone();
        match tokio::task::spawn_blocking(move || f(&db)).await {
            Ok(result) => result.map_err(AppError::Database),
            Err(_) => Err(AppError::Database(db::Error::Other("query died".into()))),
        }
    }
}

pub fn router(state: AppState) -> Router {
    let sign_in = Router::new()
        .route("/auth/start", get(auth::start))
        .route("/auth/callback", get(auth::callback))
        .route("/welcome", get(auth::welcome).post(auth::accept))
        .layer(from_fn_with_state(Limiter::new(30, 60), guard::rate_limit));
    let admin = Router::new()
        .route("/admin", get(admin::show))
        .route("/admin/invites", post(admin::invite))
        .route("/admin/invites/remove", post(admin::uninvite))
        .layer(from_fn_with_state(state.clone(), guard::owner_only));
    let pages = Router::new()
        .route("/", get(pages::home))
        .route("/runs", get(runs::list))
        .route("/runs/{id}", get(runs::show))
        .route("/household", get(household::show))
        .route(
            "/household/people/remove",
            get(household::confirm_person).post(household::remove_person),
        )
        .route(
            "/household/treadmills/remove",
            get(household::confirm_treadmill).post(household::remove_treadmill),
        )
        .route(
            "/household/close",
            get(household::confirm_close).post(household::close),
        )
        .route("/account", get(pages::account).post(pages::rename))
        .route("/auth/sign-out", post(auth::sign_out))
        .route("/link/{code}", get(link::show).post(link::approve))
        .route("/not-invited", get(auth::not_invited))
        .route("/try-again", get(auth::try_again))
        .route("/healthz", get(|| async { "ok" }))
        .route("/readyz", get(readyz))
        .route("/assets/{name}", get(asset))
        .merge(sign_in)
        .merge(admin)
        .fallback(|| async { AppError::NotFound })
        .layer(from_fn_with_state(state.clone(), guard::same_origin_posts))
        .layer(from_fn_with_state(MAX_FORM_BYTES, guard::whole_body));
    // Tablets have a key instead of a cookie, so another site has nothing to misuse there.
    let device = device::router()
        .layer(from_fn_with_state(MAX_UPLOAD_BYTES, guard::whole_body))
        .layer(map_response(device::in_json));
    Router::new()
        .merge(pages)
        .nest("/v1", device)
        .layer(TimeoutLayer::with_status_code(
            StatusCode::SERVICE_UNAVAILABLE,
            REQUEST_TIMEOUT,
        ))
        .layer(from_fn_with_state(state.clone(), guard::https_only))
        .layer(from_fn(guard::headers))
        .layer(from_fn(guard::log))
        .with_state(state)
}

async fn readyz(State(app): State<AppState>) -> Response {
    match app.with_db(|db| db.check_ready()).await {
        Ok(()) => "ready".into_response(),
        Err(_) => (StatusCode::SERVICE_UNAVAILABLE, "not ready").into_response(),
    }
}

async fn asset(axum::extract::Path(name): axum::extract::Path<String>) -> Response {
    macro_rules! font {
        ($weight:literal) => {
            include_bytes!(concat!(
                "../../../kotlin/app/src/main/res/font/quicksand_",
                $weight,
                ".ttf"
            ))
        };
    }
    let (kind, bytes): (_, &'static [u8]) = match name.as_str() {
        "app.css" => (
            "text/css; charset=utf-8",
            include_bytes!("../../assets/app.css"),
        ),
        "icon.svg" => ("image/svg+xml", include_bytes!("../../assets/icon.svg")),
        "lake.jpg" => ("image/jpeg", include_bytes!("../../assets/lake.jpg")),
        "quicksand-medium.ttf" => ("font/ttf", font!("medium")),
        "quicksand-bold.ttf" => ("font/ttf", font!("bold")),
        _ => return AppError::NotFound.into_response(),
    };
    (
        [
            (header::CONTENT_TYPE, kind),
            (header::CACHE_CONTROL, "public, max-age=3600"),
        ],
        bytes,
    )
        .into_response()
}

// --- Pages and errors ---

fn page(status: StatusCode, template: impl Template) -> Response {
    match template.render() {
        Ok(html) => (status, Html(html)).into_response(),
        Err(e) => {
            tracing::error!(error = %e, "template failed");
            StatusCode::INTERNAL_SERVER_ERROR.into_response()
        }
    }
}

#[derive(Template)]
#[template(path = "message.html")]
struct Message<'a> {
    title: &'a str,
    text: &'a str,
    link: &'a str,
    link_text: &'a str,
}

fn message(status: StatusCode, title: &str, text: &str, link: &str, link_text: &str) -> Response {
    page(
        status,
        Message {
            title,
            text,
            link,
            link_text,
        },
    )
}

pub enum AppError {
    Database(db::Error),
    /// Also what a member sees where only the owner may go.
    NotFound,
    /// A form that didn't come from our own page in this session.
    Forged,
    SignedOut,
}

impl From<db::Error> for AppError {
    fn from(e: db::Error) -> Self {
        AppError::Database(e)
    }
}

impl IntoResponse for AppError {
    fn into_response(self) -> Response {
        match self {
            AppError::Database(e) => {
                tracing::error!(error = %e, "request failed");
                message(
                    StatusCode::INTERNAL_SERVER_ERROR,
                    "Something went wrong",
                    "That didn't work, and it's not your fault. Try again in a minute.",
                    "/",
                    "Go to the start page",
                )
            }
            AppError::NotFound => message(
                StatusCode::NOT_FOUND,
                "Nothing here",
                "This page doesn't exist.",
                "/",
                "Go to the start page",
            ),
            AppError::Forged => message(
                StatusCode::FORBIDDEN,
                "That form was out of date",
                "Nothing was changed. Go back, reload the page and try again.",
                "/",
                "Go to the start page",
            ),
            AppError::SignedOut => Redirect::to("/").into_response(),
        }
    }
}
