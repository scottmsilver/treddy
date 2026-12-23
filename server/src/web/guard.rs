//! The checks every request passes through.

use std::collections::HashMap;
use std::future::poll_fn;
use std::net::{IpAddr, SocketAddr};
use std::pin::Pin;
use std::sync::{Arc, Mutex, OnceLock};
use std::time::Instant;

use axum::body::HttpBody;
use axum::extract::{
    ConnectInfo, Form, FromRequest, FromRequestParts, MatchedPath, Request, State,
};
use axum::http::request::Parts;
use axum::http::{HeaderMap, HeaderName, HeaderValue, Method, StatusCode, header};
use axum::middleware::Next;
use axum::response::{IntoResponse, Redirect, Response};
use serde::Deserialize;
use serde::de::DeserializeOwned;

use super::{AppError, AppState, message};
use crate::accounts::{self, Account};
use crate::now;

const CSP: &str = "default-src 'none'; style-src 'self'; img-src 'self'; font-src 'self'; \
                   form-action 'self'; base-uri 'none'; frame-ancestors 'none'";
const RATE_ENTRIES: usize = 10_000;

// --- Cookies ---

pub const SESSION: &str = "__Host-tsync_session";
pub const STATE: &str = "__Host-tsync_state";
pub const WELCOME: &str = "__Host-tsync_welcome";
/// The server decides when a session ends. The cookie just has to outlive it.
pub const SESSION_COOKIE_S: i64 = 400 * 86_400;

pub fn cookie(headers: &HeaderMap, name: &str) -> Option<String> {
    headers
        .get_all(header::COOKIE)
        .iter()
        .filter_map(|v| v.to_str().ok())
        .flat_map(|v| v.split(';'))
        .filter_map(|pair| pair.trim().split_once('='))
        .find(|(n, _)| *n == name)
        .map(|(_, v)| v.to_owned())
}

/// An age of 0 removes it.
pub fn set_cookie(response: &mut Response, name: &str, value: &str, max_age: i64) {
    let cookie =
        format!("{name}={value}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age={max_age}");
    let value = HeaderValue::from_str(&cookie).expect("cookie values are base64url");
    response.headers_mut().append(header::SET_COOKIE, value);
}

// --- Sessions ---

/// Filled in once we know who is asking, so the request's log line can name them by id.
#[derive(Clone, Default)]
pub struct Logged {
    account: Arc<OnceLock<String>>,
    pub treadmill: Arc<OnceLock<String>>,
}

pub struct SignedIn {
    pub account: Account,
    pub csrf: String,
}

impl FromRequestParts<AppState> for SignedIn {
    type Rejection = AppError;

    async fn from_request_parts(parts: &mut Parts, app: &AppState) -> Result<Self, AppError> {
        let secret = cookie(&parts.headers, SESSION).ok_or(AppError::SignedOut)?;
        let session = app
            .with_db(move |db| {
                let session = db.read(|c| accounts::session(c, &secret, now()))?;
                if session.as_ref().is_some_and(|s| s.needs_extending(now())) {
                    db.write(|t| accounts::extend_session(t, &secret, now()))?;
                }
                Ok(session)
            })
            .await?
            .ok_or(AppError::SignedOut)?;
        if let Some(logged) = parts.extensions.get::<Logged>() {
            let _ = logged.account.set(session.account.id.clone());
        }
        Ok(SignedIn {
            account: session.account,
            csrf: session.csrf,
        })
    }
}

#[derive(Deserialize)]
struct WithCsrf<T> {
    #[serde(default)]
    csrf: String,
    #[serde(flatten)]
    form: T,
}

/// A form posted by a signed-in person from one of their own pages.
pub struct CsrfForm<T> {
    pub signed_in: SignedIn,
    pub form: T,
}

impl<T: DeserializeOwned> FromRequest<AppState> for CsrfForm<T> {
    type Rejection = Response;

    async fn from_request(request: Request, app: &AppState) -> Result<Self, Response> {
        let (mut parts, body) = request.into_parts();
        let signed_in = SignedIn::from_request_parts(&mut parts, app)
            .await
            .map_err(IntoResponse::into_response)?;
        let Form(posted) = Form::<WithCsrf<T>>::from_request(Request::from_parts(parts, body), app)
            .await
            .map_err(IntoResponse::into_response)?;
        if posted.csrf != signed_in.csrf {
            return Err(AppError::Forged.into_response());
        }
        Ok(CsrfForm {
            signed_in,
            form: posted.form,
        })
    }
}

/// Guards the whole admin router, so a new admin route can't forget the check.
pub async fn owner_only(
    State(app): State<AppState>,
    request: Request,
    next: Next,
) -> Result<Response, AppError> {
    let (mut parts, body) = request.into_parts();
    let signed_in = SignedIn::from_request_parts(&mut parts, &app).await?;
    if !signed_in.account.owner {
        return Err(AppError::NotFound);
    }
    Ok(next.run(Request::from_parts(parts, body)).await)
}

// --- For every request ---

/// Reads every body to its end before anything can answer, though it keeps no more than `max` of it.
/// Answering early makes the server drop the connection: the sender may miss the answer, and the
/// tunnel may already be sending someone else's request on it. The request timeout ends a slow one.
pub async fn whole_body(State(max): State<usize>, request: Request, next: Next) -> Response {
    let (parts, mut body) = request.into_parts();
    let mut kept = Vec::new();
    let mut fits = true;
    while let Some(frame) = poll_fn(|cx| Pin::new(&mut body).poll_frame(cx)).await {
        let Ok(frame) = frame else {
            return (StatusCode::BAD_REQUEST, "cut short").into_response();
        };
        if let Some(data) = frame.data_ref() {
            fits &= kept.len() + data.len() <= max;
            if fits {
                kept.extend_from_slice(data);
            }
        }
    }
    if fits {
        next.run(Request::from_parts(parts, kept.into())).await
    } else {
        (StatusCode::PAYLOAD_TOO_LARGE, "too large").into_response()
    }
}

/// Refuses any change that another site asked this browser to make.
pub async fn same_origin_posts(
    State(app): State<AppState>,
    request: Request,
    next: Next,
) -> Response {
    let reads = matches!(*request.method(), Method::GET | Method::HEAD);
    let origin = request.headers().get(header::ORIGIN);
    if reads || origin.is_some_and(|o| o.as_bytes() == app.config.public_base_url.as_bytes()) {
        next.run(request).await
    } else {
        AppError::Forged.into_response()
    }
}

/// The tunnel serves plain http too, where our cookies don't work. It says which one was used.
pub async fn https_only(State(app): State<AppState>, request: Request, next: Next) -> Response {
    let proto = request.headers().get("x-forwarded-proto");
    if proto.is_none_or(|p| p != "http") {
        return next.run(request).await;
    }
    let asked = request.uri().path_and_query().map_or("/", |p| p.as_str());
    Redirect::permanent(&format!("{}{asked}", app.config.public_base_url)).into_response()
}

pub async fn headers(request: Request, next: Next) -> Response {
    let mut response = next.run(request).await;
    let headers = response.headers_mut();
    let always = [
        (header::CONTENT_SECURITY_POLICY, CSP),
        (header::X_CONTENT_TYPE_OPTIONS, "nosniff"),
        (header::STRICT_TRANSPORT_SECURITY, "max-age=31536000"),
    ];
    for (name, value) in always {
        headers.insert(name, HeaderValue::from_static(value));
    }
    // Not `no-referrer`: with that, browsers post forms with `Origin: null`.
    let unless_set = [
        (header::REFERRER_POLICY, "same-origin"),
        (header::CACHE_CONTROL, "no-store"),
    ];
    for (name, value) in unless_set {
        headers
            .entry(name)
            .or_insert(HeaderValue::from_static(value));
    }
    response
}

/// Logs the route's pattern, never the address asked for: that can hold a token or an email.
pub async fn log(mut request: Request, next: Next) -> Response {
    let started = Instant::now();
    let method = request.method().clone();
    let route = request
        .extensions()
        .get::<MatchedPath>()
        .map_or("(none)".to_owned(), |p| p.as_str().to_owned());
    let logged = Logged::default();
    request.extensions_mut().insert(logged.clone());
    let response = next.run(request).await;
    tracing::info!(
        %method,
        route,
        status = response.status().as_u16(),
        ms = started.elapsed().as_millis() as u64,
        account = logged.account.get(),
        treadmill = logged.treadmill.get(),
    );
    response
}

// --- Rate limit ---

/// Requests per address in the current window. Each kind of request has its own, so a tablet that
/// asks a lot can't lock out the phone next to it.
pub struct Limiter {
    max: u32,
    window_s: i64,
    seen: Mutex<HashMap<IpAddr, (i64, u32)>>,
}

impl Limiter {
    pub fn new(max: u32, window_s: i64) -> Arc<Limiter> {
        Arc::new(Limiter {
            max,
            window_s,
            seen: Mutex::default(),
        })
    }

    /// Fails with the seconds to wait.
    pub fn check(&self, request: &Request) -> Result<(), i64> {
        self.allow(client_address(request), now())
    }

    fn allow(&self, address: IpAddr, now: i64) -> Result<(), i64> {
        let mut seen = self.seen.lock().unwrap_or_else(|e| e.into_inner());
        if seen.len() >= RATE_ENTRIES && !seen.contains_key(&address) {
            seen.retain(|_, (start, _)| now - *start < self.window_s);
            if seen.len() >= RATE_ENTRIES {
                // Starting over beats locking out everyone who isn't the flood.
                seen.clear();
            }
        }
        let (start, count) = seen.entry(address).or_insert((now, 0));
        if now - *start >= self.window_s {
            (*start, *count) = (now, 0);
        }
        *count += 1;
        if *count <= self.max {
            Ok(())
        } else {
            Err(*start + self.window_s - now)
        }
    }
}

/// The network policy lets only the tunnel connect, so its address header can be believed.
fn client_address(request: &Request) -> IpAddr {
    let given = request
        .headers()
        .get(HeaderName::from_static("cf-connecting-ip"))
        .and_then(|v| v.to_str().ok()?.parse().ok());
    let peer = || {
        request
            .extensions()
            .get::<ConnectInfo<SocketAddr>>()
            .map_or(IpAddr::from([0, 0, 0, 0]), |c| c.0.ip())
    };
    match given.unwrap_or_else(peer) {
        // One home gets a whole /64, so count it as one.
        IpAddr::V6(ip) => IpAddr::from((u128::from(ip) & !u128::from(u64::MAX)).to_be_bytes()),
        v4 => v4,
    }
}

pub async fn rate_limit(
    State(limiter): State<Arc<Limiter>>,
    request: Request,
    next: Next,
) -> Response {
    if limiter.check(&request).is_ok() {
        next.run(request).await
    } else {
        message(
            StatusCode::TOO_MANY_REQUESTS,
            "Too many tries",
            "Wait a minute, then try again.",
            "/",
            "Go to the start page",
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_limit_resets_and_the_table_stays_bounded() {
        let limiter = Limiter::new(30, 60);
        let one = IpAddr::from([1, 1, 1, 1]);
        assert_eq!(
            (0..40).filter(|_| limiter.allow(one, 0).is_ok()).count(),
            30
        );
        assert_eq!(limiter.allow(one, 59), Err(1));
        assert_eq!(limiter.allow(one, 60), Ok(()));
        for i in 0..25_000u32 {
            let _ = limiter.allow(IpAddr::from(i.to_be_bytes()), 100);
        }
        assert!(limiter.seen.lock().unwrap().len() <= RATE_ENTRIES);
    }
}
