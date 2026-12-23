//! Stand-in for the identity broker, for tests and for trying the site locally.
//! It signs in anyone as anyone, so it is an example: no release build includes it.

use std::collections::HashMap;

use axum::extract::{Query, State};
use axum::response::{Html, Redirect};
use axum::{Router, routing::get};
use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use hmac::{Hmac, KeyInit, Mac};
use serde_json::json;

pub struct Mint<'a> {
    pub secret: &'a str,
    pub issuer: &'a str,
    pub app: &'a str,
}

impl Mint<'_> {
    pub fn token(&self, sub: &str, email: &str, nonce: &str) -> String {
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_secs();
        let claims = json!({
            "iss": self.issuer, "aud": self.app, "sub": sub, "email": email,
            "email_verified": true, "nonce": nonce, "iat": now, "exp": now + 60,
            "jti": uuid::Uuid::new_v4().to_string(),
        });
        let body = format!(
            "{}.{}",
            URL_SAFE_NO_PAD.encode(r#"{"alg":"HS256","typ":"JWT"}"#),
            URL_SAFE_NO_PAD.encode(claims.to_string())
        );
        let mut mac = Hmac::<sha2::Sha256>::new_from_slice(self.secret.as_bytes()).unwrap();
        mac.update(body.as_bytes());
        format!(
            "{body}.{}",
            URL_SAFE_NO_PAD.encode(mac.finalize().into_bytes())
        )
    }
}

type Params = Query<HashMap<String, String>>;

async fn choose(Query(q): Params) -> Html<String> {
    let people = std::env::var("FAKE_EMAILS").unwrap();
    let query = url::form_urlencoded::Serializer::new(String::new())
        .extend_pairs(&q)
        .finish();
    let links: String = people
        .split(',')
        .map(|p| format!("<p><a href='/finish?{query}&as={p}'>{p}</a></p>"))
        .collect();
    Html(format!("<h1>Fake sign-in</h1>{links}"))
}

async fn finish(State(issuer): State<String>, Query(q): Params) -> Redirect {
    let secret = std::env::var("BROKER_HANDOFF_SECRET").unwrap();
    let mint = Mint {
        secret: &secret,
        issuer: &issuer,
        app: &q["app"],
    };
    let token = mint.token(&format!("fake-{}", q["as"]), &q["as"], &q["nonce"]);
    Redirect::to(&format!("{}?silver_oauth={token}", q["return_url"]))
}

#[tokio::main]
#[allow(dead_code)]
async fn main() {
    let issuer = std::env::var("BROKER_URL").unwrap();
    let app = Router::new()
        .route("/identity/start", get(choose))
        .route("/finish", get(finish))
        .with_state(issuer.clone());
    let addr = issuer.strip_prefix("http://").unwrap();
    let listener = tokio::net::TcpListener::bind(addr).await.unwrap();
    axum::serve(listener, app).await.unwrap();
}
