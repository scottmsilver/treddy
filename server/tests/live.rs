//! Runs the real binary on a random port and talks to it the way browsers do.

use std::collections::HashMap;
use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex, mpsc};
use std::time::Duration;

use serde_json::{Value, json};

#[path = "../examples/fake_broker.rs"]
mod fake_broker;
use fake_broker::Mint;

const SITE: &str = "https://sync.example";
const BROKER: &str = "https://broker.example";
const SECRET: &str = "0123456789abcdef0123456789abcdef";
const OWNER: &str = "scott@example.com";

struct Server {
    child: Child,
    base: String,
    dir: Arc<tempfile::TempDir>,
    log: Arc<Mutex<String>>,
}

impl Server {
    fn start() -> Server {
        Server::start_in(Arc::new(tempfile::tempdir().unwrap()))
    }

    fn command(dir: &tempfile::TempDir) -> Command {
        let mut c = Command::new(env!("CARGO_BIN_EXE_treddy-sync"));
        c.env_clear()
            .env("PUBLIC_BASE_URL", SITE)
            .env("BROKER_URL", BROKER)
            .env("BROKER_APP_SLUG", "treddy-sync")
            .env("BROKER_HANDOFF_SECRET", SECRET)
            .env("DB_PATH", dir.path().join("t.db"))
            .env("BACKUP_DIR", dir.path().join("backups"))
            .env("OWNER_EMAIL", OWNER)
            .env("LISTEN_ADDR", "127.0.0.1:0");
        c
    }

    fn start_in(dir: Arc<tempfile::TempDir>) -> Server {
        let mut child = Server::command(&dir)
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        let log = Arc::new(Mutex::new(String::new()));
        let (tx, rx) = mpsc::channel();
        let (sink, out) = (log.clone(), child.stdout.take().unwrap());
        std::thread::spawn(move || {
            for line in BufReader::new(out).lines().map_while(Result::ok) {
                let json: serde_json::Value = serde_json::from_str(&line).unwrap_or_default();
                if let Some(addr) = json["fields"]["listening"].as_str() {
                    let _ = tx.send(addr.to_owned());
                }
                let mut log = sink.lock().unwrap();
                log.push_str(&line);
                log.push('\n');
            }
        });
        let (sink, err) = (log.clone(), child.stderr.take().unwrap());
        std::thread::spawn(move || {
            for line in BufReader::new(err).lines().map_while(Result::ok) {
                sink.lock().unwrap().push_str(&line);
            }
        });
        let addr = rx
            .recv_timeout(Duration::from_secs(10))
            .expect("the server never said it was listening");
        Server {
            child,
            base: format!("http://{addr}"),
            dir,
            log,
        }
    }

    fn browser(&self) -> Browser {
        Browser {
            base: self.base.clone(),
            jar: HashMap::new(),
            agent: ureq::Agent::config_builder()
                .http_status_as_error(false)
                .max_redirects(0)
                .max_redirects_will_error(false)
                .build()
                .into(),
        }
    }

    fn db(&self) -> rusqlite::Connection {
        rusqlite::Connection::open(self.dir.path().join("t.db")).unwrap()
    }

    fn count(&self, table: &str) -> i64 {
        self.db()
            .query_row(&format!("SELECT count(*) FROM {table}"), [], |r| r.get(0))
            .unwrap()
    }

    fn invite(&self, email: &str) {
        let status = Server::command(&self.dir)
            .args(["admin", "invite", email])
            .stdout(Stdio::null())
            .status()
            .unwrap();
        assert!(status.success());
    }

    fn owner(&self) -> Browser {
        let mut b = self.browser();
        assert_eq!(b.sign_in("g-scott", OWNER).location, "/welcome");
        assert_eq!(b.accept("Scott").location, "/");
        b
    }

    fn member(&self) -> Browser {
        self.invite("joy@example.com");
        let mut b = self.browser();
        b.sign_in("g-joy", "joy@example.com");
        assert_eq!(b.accept("Joy").location, "/");
        b
    }
}

impl Drop for Server {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

struct Browser {
    base: String,
    jar: HashMap<String, String>,
    agent: ureq::Agent,
}

struct Page {
    status: u16,
    location: String,
    headers: ureq::http::HeaderMap,
    body: String,
}

impl Page {
    fn csrf(&self) -> String {
        let (_, rest) = self
            .body
            .split_once("name=\"csrf\" value=\"")
            .unwrap_or_else(|| panic!("no form on this page: {}", self.body));
        rest.split('"').next().unwrap().to_owned()
    }
}

impl Browser {
    fn cookies(&self) -> String {
        let pairs: Vec<_> = self.jar.iter().map(|(k, v)| format!("{k}={v}")).collect();
        pairs.join("; ")
    }

    fn finish(&mut self, mut r: ureq::http::Response<ureq::Body>) -> Page {
        for cookie in r.headers().get_all("set-cookie") {
            let cookie = cookie.to_str().unwrap();
            assert!(cookie.starts_with("__Host-"), "{cookie}");
            for flag in ["; Path=/", "; Secure", "; HttpOnly", "; SameSite=Lax"] {
                assert!(cookie.contains(flag), "{cookie} lacks {flag}");
            }
            let (name, value) = cookie.split(';').next().unwrap().split_once('=').unwrap();
            if cookie.contains("Max-Age=0") {
                self.jar.remove(name);
            } else {
                self.jar.insert(name.into(), value.into());
            }
        }
        Page {
            status: r.status().as_u16(),
            location: r
                .headers()
                .get("location")
                .map(|l| l.to_str().unwrap().to_owned())
                .unwrap_or_default(),
            headers: r.headers().clone(),
            body: r.body_mut().read_to_string().unwrap(),
        }
    }

    fn get(&mut self, path: &str) -> Page {
        let r = self
            .agent
            .get(format!("{}{path}", self.base))
            .header("cookie", self.cookies())
            .call()
            .unwrap();
        self.finish(r)
    }

    fn post_from(&mut self, origin: Option<&str>, path: &str, form: &[(&str, &str)]) -> Page {
        let body = url::form_urlencoded::Serializer::new(String::new())
            .extend_pairs(form)
            .finish();
        let mut r = self
            .agent
            .post(format!("{}{path}", self.base))
            .header("cookie", self.cookies())
            .header("content-type", "application/x-www-form-urlencoded");
        if let Some(origin) = origin {
            r = r.header("origin", origin);
        }
        let r = r.send(&body).unwrap();
        self.finish(r)
    }

    fn post(&mut self, path: &str, form: &[(&str, &str)]) -> Page {
        self.post_from(Some(SITE), path, form)
    }

    /// Everything up to the callback URL the broker would send the browser to.
    fn callback_url(&mut self, sub: &str, email: &str) -> String {
        self.callback_url_from("/auth/start", sub, email)
    }

    fn callback_url_from(&mut self, start: &str, sub: &str, email: &str) -> String {
        let start = self.get(start);
        assert_eq!(start.status, 303);
        let url = url::Url::parse(&start.location).unwrap();
        assert!(start.location.starts_with(BROKER));
        assert_eq!(url.path(), "/identity/start");
        let q: HashMap<_, _> = url.query_pairs().into_owned().collect();
        assert_eq!(q.len(), 3);
        assert_eq!(q["app"], "treddy-sync");
        assert_eq!(q["return_url"], format!("{SITE}/auth/callback"));
        let mint = Mint {
            secret: SECRET,
            issuer: BROKER,
            app: "treddy-sync",
        };
        let token = mint.token(sub, email, &q["nonce"]);
        format!("/auth/callback?silver_oauth={token}")
    }

    fn sign_in(&mut self, sub: &str, email: &str) -> Page {
        let callback = self.callback_url(sub, email);
        self.get(&callback)
    }

    fn accept(&mut self, name: &str) -> Page {
        let csrf = self.get("/welcome").csrf();
        self.post("/welcome", &[("csrf", &csrf), ("name", name)])
    }
}

// --- Health ---

#[test]
fn healthz_and_readyz_answer_200() {
    let s = Server::start();
    assert_eq!(s.browser().get("/healthz").status, 200);
    assert_eq!(s.browser().get("/readyz").status, 200);
}

#[test]
fn readyz_is_503_when_the_database_is_gone() {
    let s = Server::start();
    std::fs::remove_file(s.dir.path().join("t.db")).unwrap();
    assert_eq!(s.browser().get("/readyz").status, 503);
    assert_eq!(s.browser().get("/healthz").status, 200);
}

#[test]
fn a_bad_setting_stops_startup_and_is_named() {
    let dir = tempfile::tempdir().unwrap();
    let out = Server::command(&dir)
        .env("BROKER_HANDOFF_SECRET", "hunter2")
        .output()
        .unwrap();
    assert!(!out.status.success());
    let said = String::from_utf8([out.stdout, out.stderr].concat()).unwrap();
    assert!(said.contains("BROKER_HANDOFF_SECRET") && !said.contains("hunter2"));
}

#[test]
fn a_stop_signal_ends_it_cleanly_after_the_open_request() {
    use std::io::{Read, Write};
    let mut s = Server::start();
    let mut c = std::net::TcpStream::connect(s.base.strip_prefix("http://").unwrap()).unwrap();
    c.write_all(b"POST /account HTTP/1.1\r\nhost: x\r\ncontent-length: 6\r\n\r\n")
        .unwrap();
    std::thread::sleep(Duration::from_millis(100));
    let pid = s.child.id().to_string();
    assert!(Command::new("kill").arg(&pid).status().unwrap().success());
    std::thread::sleep(Duration::from_millis(100));
    c.write_all(b"name=x").unwrap();
    let mut answer = String::new();
    c.read_to_string(&mut answer).unwrap();
    assert!(answer.starts_with("HTTP/1.1 403"), "{answer}");
    assert!(s.child.wait().unwrap().success());
}

// --- Signing in ---

#[test]
fn owner_signs_in_names_themselves_and_reaches_the_dashboard() {
    let s = Server::start();
    let mut b = s.browser();
    assert!(b.get("/").body.contains("Sign in with Google"));
    assert_eq!(b.sign_in("g-scott", OWNER).location, "/welcome");
    let welcome = b.get("/welcome");
    assert!(welcome.body.contains("value=\"scott\""));
    assert!(!welcome.body.contains("technically see"));
    assert_eq!(b.accept("Scott").location, "/");
    let home = b.get("/");
    assert!(home.body.contains("Hi Scott") && home.body.contains("No runs yet"));
    assert_eq!(b.get("/admin").status, 200);
}

#[test]
fn an_invited_person_sees_the_note_and_nothing_is_saved_until_accept() {
    let s = Server::start();
    s.owner();
    s.invite("joy@example.com");
    let mut b = s.browser();
    assert_eq!(b.sign_in("g-joy", "joy@example.com").location, "/welcome");
    let note = b.get("/welcome").body;
    assert!(note.contains("This server is run by Scott, who can technically see your treadmill data (runs, weight, workouts). Traffic passes through Cloudflare."));
    assert_eq!(s.count("accounts"), 1);
    assert!(b.get("/").body.contains("Sign in with Google"));
    assert_eq!(b.accept("Joy").location, "/");
    let accepted: Option<i64> = s
        .db()
        .query_row(
            "SELECT disclosure_accepted_at FROM accounts WHERE email = 'joy@example.com'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert!(accepted.is_some());
}

#[test]
fn an_uninvited_person_is_refused_and_can_try_another_account() {
    let s = Server::start();
    let mut b = s.browser();
    assert_eq!(
        b.sign_in("g-x", "stranger@example.com").location,
        "/not-invited"
    );
    let refused = b.get("/not-invited");
    assert_eq!(refused.status, 403);
    assert!(refused.body.contains("href=\"/auth/start\""));
    assert_eq!(s.count("accounts"), 0);
    assert_ne!(b.get("/welcome").status, 200);
    assert_eq!(b.sign_in("g-scott", OWNER).location, "/welcome");
}

#[test]
fn invite_matching_ignores_case_and_spaces_but_not_gmail_dots() {
    let s = Server::start();
    s.invite("  Joy.S@Gmail.com ");
    let mut b = s.browser();
    assert_eq!(b.sign_in("g-1", "joys@gmail.com").location, "/not-invited");
    assert_eq!(
        b.sign_in("g-1", "joy.s+x@gmail.com").location,
        "/not-invited"
    );
    assert_eq!(b.sign_in("g-1", "JOY.S@gmail.com").location, "/welcome");
}

#[test]
fn a_changed_email_keeps_the_same_account() {
    let s = Server::start();
    s.owner();
    let id = |s: &Server| -> (String, String) {
        s.db()
            .query_row("SELECT id, display_name FROM accounts", [], |r| {
                Ok((r.get(0)?, r.get(1)?))
            })
            .unwrap()
    };
    let before = id(&s);
    let mut b = s.browser();
    assert_eq!(b.sign_in("g-scott", "new@example.com").location, "/");
    assert_eq!(id(&s), before);
    assert!(b.get("/account").body.contains("new@example.com"));
    assert_eq!(s.count("accounts"), 1);
}

#[test]
fn someone_elses_google_account_cannot_reuse_an_accepted_invite() {
    let s = Server::start();
    s.owner();
    assert_eq!(
        s.browser().sign_in("g-other", OWNER).location,
        "/not-invited"
    );
}

#[test]
fn a_replayed_callback_makes_no_second_session() {
    let s = Server::start();
    s.owner();
    let mut b = s.browser();
    let callback = b.callback_url("g-scott", OWNER);
    let before = b.jar.clone();
    assert_eq!(b.get(&callback).location, "/");
    let sessions = s.count("web_sessions");
    // Reloading while signed in just goes home.
    assert_eq!(b.get(&callback).location, "/");
    // The same request again with the cookies from before it was used.
    b.jar = before;
    assert_eq!(b.get(&callback).location, "/try-again");
    let replay = b.get("/try-again");
    assert_eq!(replay.status, 400);
    assert!(replay.body.contains("Try again"));
    assert_eq!(s.count("web_sessions"), sessions);
}

#[test]
fn a_callback_in_another_browser_is_refused() {
    let s = Server::start();
    s.owner();
    let callback = s.browser().callback_url("g-scott", OWNER);
    let mut other = s.browser();
    assert_eq!(other.get(&callback).location, "/try-again");
    other.get("/auth/start");
    assert_eq!(other.get(&callback).location, "/try-again");
    assert!(other.get("/").body.contains("Sign in with Google"));
}

#[test]
fn an_invite_removed_during_welcome_creates_nothing() {
    let s = Server::start();
    s.owner();
    s.invite("joy@example.com");
    let mut b = s.browser();
    b.sign_in("g-joy", "joy@example.com");
    let csrf = b.get("/welcome").csrf();
    s.db()
        .execute("DELETE FROM invites WHERE email = 'joy@example.com'", [])
        .unwrap();
    let late = b.post("/welcome", &[("csrf", &csrf), ("name", "Joy")]);
    assert_eq!(late.location, "/not-invited");
    assert_eq!(s.count("accounts"), 1);
}

#[test]
fn a_used_welcome_form_never_signs_anyone_in_again() {
    let s = Server::start();
    let mut b = s.browser();
    b.sign_in("g-scott", OWNER);
    let csrf = b.get("/welcome").csrf();
    let before = b.jar.clone();
    let form = [("csrf", csrf.as_str()), ("name", "Scott")];
    assert_eq!(b.post("/welcome", &form).location, "/");
    assert_eq!(s.count("web_sessions"), 1);
    b.jar = before;
    assert_eq!(b.post("/welcome", &form).location, "/");
    assert!(b.get("/").body.contains("Sign in with Google"));
    assert_eq!((s.count("accounts"), s.count("web_sessions")), (1, 1));
}

#[test]
fn joining_in_a_signed_in_browser_ends_the_old_session() {
    let s = Server::start();
    let mut b = s.owner();
    let old = b.jar.clone();
    s.invite("joy@example.com");
    b.sign_in("g-joy", "joy@example.com");
    b.accept("Joy");
    assert!(b.get("/").body.contains("Hi Joy"));
    b.jar = old;
    assert!(b.get("/").body.contains("Sign in with Google"));
}

#[test]
fn the_sign_out_command_ends_every_session_of_one_person() {
    let s = Server::start();
    let mut first = s.owner();
    let mut second = s.browser();
    second.sign_in("g-scott", OWNER);
    let mut joy = s.member();
    let run = |email: &str| {
        let mut c = Server::command(&s.dir);
        c.args(["admin", "sign-out", email]).output().unwrap()
    };
    assert!(!run("nobody@example.com").status.success());
    assert!(run(" Scott@Example.com").status.success());
    for b in [&mut first, &mut second] {
        assert!(b.get("/").body.contains("Sign in with Google"));
    }
    assert!(joy.get("/").body.contains("Hi Joy"));
}

#[test]
fn only_the_owner_email_becomes_owner() {
    let s = Server::start();
    // Joy is invited and arrives first.
    let mut joy = s.member();
    assert_eq!(joy.get("/admin").status, 404);
    assert_eq!(s.owner().get("/admin").status, 200);
}

#[test]
fn posts_without_origin_or_csrf_are_refused() {
    let s = Server::start();
    let mut b = s.owner();
    let csrf = b.get("/account").csrf();
    let good = [("csrf", csrf.as_str()), ("name", "Changed")];
    for origin in [None, Some("null"), Some("https://evil.example")] {
        assert_eq!(b.post_from(origin, "/account", &good).status, 403);
    }
    for form in [
        vec![("name", "Changed")],
        vec![("csrf", ""), ("name", "Changed")],
        vec![("csrf", "wrong"), ("name", "Changed")],
    ] {
        let status = b.post("/account", &form).status;
        assert!(status == 403 || status == 422, "{status}");
    }
    let mut joy = s.member();
    let theirs = joy.get("/account").csrf();
    assert_eq!(
        b.post("/account", &[("csrf", &theirs), ("name", "Changed")])
            .status,
        403
    );
    assert!(b.get("/").body.contains("Hi Scott"));
    assert_eq!(b.post("/account", &good).status, 303);
    assert!(b.get("/").body.contains("Hi Changed"));
}

#[test]
fn sign_out_ends_the_session_on_the_server() {
    let s = Server::start();
    let mut b = s.owner();
    let before = b.jar.clone();
    let csrf = b.get("/account").csrf();
    assert_eq!(b.post("/auth/sign-out", &[("csrf", &csrf)]).location, "/");
    b.jar = before;
    assert!(b.get("/").body.contains("Sign in with Google"));
    assert_eq!(b.get("/account").location, "/");
}

#[test]
fn sign_in_pages_are_rate_limited() {
    let s = Server::start();
    let mut b = s.browser();
    let statuses: Vec<u16> = (0..31).map(|_| b.get("/auth/start").status).collect();
    assert_eq!(statuses[29], 303);
    assert_eq!(statuses[30], 429);
    assert_eq!(b.get("/healthz").status, 200);
}

#[test]
fn logs_never_contain_a_code_key_or_name() {
    let s = Server::start();
    let mut b = s.owner();
    b.get("/account");
    let pairing = start(&s, "Secret treadmill", &["Hidden"]);
    let (key, code) = (pairing.text("key"), pairing.text("code"));
    approve(
        &mut b,
        &link(&pairing),
        &[("household", "Quiet"), ("person0", "new")],
    );
    state(&s, key, &pairing);
    send_people(&s, key, &["Hidden"]);
    call(&s, "192.0.2.1", Some(key), "PUT /v1/people", "{\"Hidden");
    let mut b = s.browser();
    b.sign_in("g-x", "stranger@example.com");
    b.get("/auth/callback?silver_oauth=made.up.token");
    b.get("/no-such-page?email=stranger@example.com");
    std::thread::sleep(Duration::from_millis(200));
    let log = s.log.lock().unwrap();
    assert!(log.contains("/auth/callback"));
    assert!(log.contains("no matching sign-in in this browser"));
    let id: String = s
        .db()
        .query_row("SELECT id FROM accounts", [], |r| r.get(0))
        .unwrap();
    assert!(log.contains(&id), "requests name the account by id");
    let treadmill: String = s
        .db()
        .query_row("SELECT id FROM treadmills", [], |r| r.get(0))
        .unwrap();
    assert!(log.contains(&treadmill), "and the treadmill by id");
    assert!(log.contains("/v1/people") && log.contains("/link/{code}"));
    for private in [
        key,
        code,
        &code.replace('-', ""),
        "tsd_",
        "Secret",
        "Hidden",
        "Quiet",
        "silver_oauth",
        "made.up",
        "example.com",
        "g-scott",
        "__Host",
        "no-such-page",
    ] {
        let leaks: Vec<_> = log.lines().filter(|l| l.contains(private)).collect();
        assert!(leaks.is_empty(), "{private}: {leaks:?}");
    }
}

// --- Backups ---

fn wait_for(what: &str, mut ready: impl FnMut() -> bool) {
    for _ in 0..100 {
        if ready() {
            return;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    panic!("never happened: {what}");
}

fn backups(s: &Server) -> Vec<PathBuf> {
    let Ok(files) = std::fs::read_dir(s.dir.path().join("backups")) else {
        return vec![];
    };
    files
        .map(|f| f.unwrap().path())
        .filter(|p| p.extension().is_some_and(|e| e == "db"))
        .collect()
}

#[test]
fn the_backup_command_never_invents_a_database() {
    let dir = tempfile::tempdir().unwrap();
    let run = Server::command(&dir).args(["backup"]).output().unwrap();
    assert!(!run.status.success());
    assert!(!dir.path().join("t.db").exists());
    assert!(!dir.path().join("backups").exists());
}

#[test]
fn a_new_server_backs_up_straight_away_and_admin_says_so() {
    let s = Server::start();
    wait_for("a backup", || backups(&s).len() == 1);
    let mut b = s.owner();
    wait_for("the admin page", || {
        b.get("/admin").body.contains("Last backup")
    });
    assert!(b.get("/admin").body.contains("UTC"));
}

#[test]
fn a_failed_backup_shows_on_admin_and_the_site_stays_up() {
    let dir = tempfile::tempdir().unwrap();
    std::fs::write(dir.path().join("backups"), "a file, not a folder").unwrap();
    let s = Server::start_in(Arc::new(dir));
    let mut b = s.owner();
    wait_for("the failure", || {
        b.get("/admin").body.contains("Backup failed")
    });
    assert_eq!(b.get("/readyz").status, 200);
}

#[test]
fn restarting_on_a_restored_backup_keeps_accounts_and_sessions() {
    let s = Server::start();
    let mut b = s.owner();
    wait_for("the first backup", || backups(&s).len() == 1);
    // The startup backup may predate the owner, so take one now the way the drill does.
    let run = Server::command(&s.dir).args(["backup"]).status().unwrap();
    assert!(run.success());
    let copy = backups(&s).remove(0);
    let checked = Server::command(&s.dir)
        .args(["restore-check", copy.to_str().unwrap()])
        .output()
        .unwrap();
    assert!(checked.status.success());
    let said = String::from_utf8(checked.stdout).unwrap();
    assert!(
        said.contains("accounts 1") && said.contains("web_sessions 1"),
        "{said}"
    );

    let restored = tempfile::tempdir().unwrap();
    std::fs::copy(copy, restored.path().join("t.db")).unwrap();
    let s2 = Server::start_in(Arc::new(restored));
    b.base = s2.base.clone();
    assert!(b.get("/").body.contains("Hi Scott"));
}

// --- Pages ---

#[test]
fn members_get_404_on_every_admin_route() {
    let s = Server::start();
    s.owner();
    let mut joy = s.member();
    let csrf = joy.get("/account").csrf();
    assert_eq!(joy.get("/admin").status, 404);
    for path in ["/admin/invites", "/admin/invites/remove"] {
        let form = [("csrf", csrf.as_str()), ("email", "pal@example.com")];
        assert_eq!(joy.post(path, &form).status, 404, "{path}");
        assert_eq!(s.browser().post(path, &form).location, "/", "{path}");
    }
    assert_eq!(s.browser().get("/admin").location, "/");
}

#[test]
fn owner_adds_and_removes_an_invite() {
    let s = Server::start();
    let mut b = s.owner();
    let csrf = b.get("/admin").csrf();
    let form = [("csrf", csrf.as_str()), ("email", " Pal@Example.com ")];
    assert_eq!(b.post("/admin/invites", &form).status, 303);
    assert!(b.get("/admin").body.contains("pal@example.com"));
    let form = [("csrf", csrf.as_str()), ("email", "pal@example.com")];
    assert_eq!(b.post("/admin/invites/remove", &form).status, 303);
    assert!(!b.get("/admin").body.contains("pal@example.com"));
    assert_eq!(
        s.browser().sign_in("g-p", "pal@example.com").location,
        "/not-invited"
    );
}

#[test]
fn a_bad_or_duplicate_email_is_explained_on_the_page() {
    let s = Server::start();
    let mut b = s.owner();
    let csrf = b.get("/admin").csrf();
    let bad = b.post("/admin/invites", &[("csrf", &csrf), ("email", "nope")]);
    assert_eq!(bad.status, 422);
    assert!(bad.body.contains("look like an email") && bad.body.contains("value=\"nope\""));
    let twice = b.post("/admin/invites", &[("csrf", &csrf), ("email", OWNER)]);
    assert_eq!(twice.status, 422);
    assert!(twice.body.contains("already"));
}

#[test]
fn names_are_checked_and_escaped() {
    let s = Server::start();
    let mut b = s.browser();
    b.sign_in("g-scott", OWNER);
    for bad in ["", "   ", &"x".repeat(41), "a\u{7}b"] {
        assert_eq!(b.accept(bad).status, 422, "{bad:?}");
    }
    assert_eq!(b.accept("<script>alert(1)</script>").location, "/");
    for path in ["/", "/account", "/admin"] {
        let body = b.get(path).body;
        assert!(!body.contains("<script>"), "{path}");
        assert!(body.contains("&#60;script&#62;"), "{path}: {body}");
    }
}

#[test]
fn plain_http_visitors_are_sent_to_the_real_address() {
    let s = Server::start();
    let ask = |proto: &str| {
        let r = s
            .browser()
            .agent
            .get(format!("{}/healthz?a=b", s.base))
            .header("x-forwarded-proto", proto)
            .call()
            .unwrap();
        let to = r
            .headers()
            .get("location")
            .map(|v| v.to_str().unwrap().to_owned());
        (r.status().as_u16(), to)
    };
    let real = format!("{SITE}/healthz?a=b");
    assert_eq!(ask("http"), (308, Some(real)));
    assert_eq!(ask("https"), (200, None));
}

#[test]
fn every_page_has_the_security_headers() {
    let s = Server::start();
    let mut b = s.owner();
    for path in [
        "/",
        "/account",
        "/admin",
        "/nope",
        "/healthz",
        "/assets/app.css",
        "/auth/start",
    ] {
        let page = b.get(path);
        let header = |name: &str| {
            page.headers
                .get(name)
                .map(|v| v.to_str().unwrap().to_owned())
                .unwrap_or_default()
        };
        let csp = header("content-security-policy");
        assert!(csp.contains("default-src 'none'"), "{path}");
        assert!(csp.contains("frame-ancestors 'none'"), "{path}");
        assert!(!csp.contains("script-src") && !csp.contains("unsafe"));
        assert_eq!(header("x-content-type-options"), "nosniff", "{path}");
        assert_eq!(header("referrer-policy"), "same-origin", "{path}");
        assert!(header("strict-transport-security").contains("max-age=31536000"));
        let cached = path.starts_with("/assets");
        assert_eq!(header("cache-control") == "no-store", !cached, "{path}");
    }
    let callback = b.callback_url("g-scott", OWNER);
    assert_eq!(b.get(&callback).headers["referrer-policy"], "no-referrer");
}

/// The tunnel shares connections between people, so refusing one must not cut off the next.
#[test]
fn a_refused_post_does_not_break_the_next_request_on_its_connection() {
    use std::io::{Read, Write};
    let s = Server::start();
    let mut c = std::net::TcpStream::connect(s.base.strip_prefix("http://").unwrap()).unwrap();
    c.set_read_timeout(Some(Duration::from_secs(5))).unwrap();
    c.write_all(b"POST /account HTTP/1.1\r\nhost: x\r\ncontent-length: 6\r\n\r\n")
        .unwrap();
    // The body lags behind its headers, as it does on a real network.
    std::thread::sleep(Duration::from_millis(100));
    let _ = c.write_all(b"name=x");
    let _ = c.write_all(b"GET /healthz HTTP/1.1\r\nhost: x\r\nconnection: close\r\n\r\n");
    let mut answers = String::new();
    let _ = c.read_to_string(&mut answers);
    assert!(answers.starts_with("HTTP/1.1 403"), "{answers}");
    assert!(answers.contains("HTTP/1.1 200"), "{answers}");
}

#[test]
fn an_oversized_post_is_refused() {
    let s = Server::start();
    let big = "x".repeat(20_000);
    let mut b = s.owner();
    for _ in 0..50 {
        let page = b.post("/account", &[("csrf", "x"), ("name", &big)]);
        assert_eq!(page.status, 413);
        assert_eq!(b.get("/healthz").status, 200);
    }
}

#[test]
fn every_asset_a_page_uses_is_served() {
    let s = Server::start();
    let mut b = s.browser();
    let page = b.get("/").body + &b.get("/assets/app.css").body;
    let mut found = 0;
    for piece in page.split("/assets/").skip(1) {
        let name: String = piece
            .chars()
            .take_while(|c| c.is_ascii_alphanumeric() || ".-_".contains(*c))
            .collect();
        let url = format!("{}/assets/{name}", s.base);
        assert_eq!(b.agent.get(url).call().unwrap().status(), 200, "{name}");
        found += 1;
    }
    assert!(found >= 4);
}

#[test]
fn css_colors_match_the_app() {
    let root = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    let kt = root.join("../kotlin/app/src/main/java/com/precor/treadmill/ui/theme/Color.kt");
    let kt = std::fs::read_to_string(kt).unwrap();
    let css = std::fs::read_to_string(root.join("assets/app.css")).unwrap();
    let mut checked = 0;
    for line in css.lines().filter_map(|l| l.trim().strip_prefix("--app-")) {
        let (name, value) = line.split_once(": #").unwrap();
        let value = value.trim_end_matches(';').to_uppercase();
        let (rgb, alpha) = value.split_at(6);
        let alpha = if alpha.is_empty() { "FF" } else { alpha };
        let want = format!("= Color(0x{alpha}{rgb})");
        let found = kt.lines().any(|l| {
            let l = l.trim();
            l.to_lowercase().starts_with(&format!("val {name} ")) && l.contains(&want)
        });
        assert!(found, "--app-{name} is not the app's color");
        checked += 1;
    }
    assert!(checked >= 6);
}

// --- Treadmills ---

struct Answer {
    status: u16,
    headers: ureq::http::HeaderMap,
    json: Value,
}

impl Answer {
    fn text(&self, field: &str) -> &str {
        self.json[field]
            .as_str()
            .unwrap_or_else(|| panic!("no {field} in {}", self.json))
    }
}

/// The tablets' side: a key, JSON and no cookies.
fn call(s: &Server, from: &str, key: Option<&str>, call: &str, body: &str) -> Answer {
    let (method, path) = call.split_once(' ').unwrap();
    let mut request = ureq::http::Request::builder()
        .method(method)
        .uri(format!("{}{path}", s.base))
        .header("cf-connecting-ip", from);
    if let Some(key) = key {
        request = request.header("authorization", format!("Bearer {key}"));
    }
    let mut r = s
        .browser()
        .agent
        .run(request.body(body.to_owned()).unwrap())
        .unwrap();
    let body = r.body_mut().read_to_string().unwrap();
    Answer {
        status: r.status().as_u16(),
        headers: r.headers().clone(),
        json: serde_json::from_str(&body).unwrap_or_default(),
    }
}

fn api(s: &Server, key: &str, what: &str, body: Value) -> Answer {
    call(s, "192.0.2.1", Some(key), what, &body.to_string())
}

/// `people` are the names on the tablet. Their ids there are the names in lowercase.
fn on_tablet(people: &[&str]) -> Value {
    people
        .iter()
        .map(|name| json!({"local_id": name.to_lowercase(), "name": name}))
        .collect()
}

fn start(s: &Server, name: &str, people: &[&str]) -> Answer {
    let ask = json!({"kind": "treadmill", "name": name, "people": on_tablet(people)});
    // Another address each time, so only the test about the limit meets it.
    let from = format!("2001:db8:{:x}::1", rand_u16());
    let a = call(s, &from, None, "POST /v1/pairings", &ask.to_string());
    assert_eq!(a.status, 201, "{}", a.json);
    a
}

fn rand_u16() -> u16 {
    uuid::Uuid::new_v4().as_u128() as u16
}

fn link(pairing: &Answer) -> String {
    let url = pairing.text("url");
    let path = url.strip_prefix(SITE).unwrap().to_owned();
    assert_eq!(
        path,
        format!("/link/{}", pairing.text("code").replace('-', ""))
    );
    path
}

fn state(s: &Server, key: &str, pairing: &Answer) -> String {
    let a = api(
        s,
        key,
        &format!("GET /v1/pairings/{}", pairing.text("id")),
        json!(null),
    );
    assert_eq!(a.status, 200, "{}", a.json);
    a.text("state").to_owned()
}

fn approve(b: &mut Browser, path: &str, form: &[(&str, &str)]) -> Page {
    let csrf = b.get(path).csrf();
    let form: Vec<_> = form
        .iter()
        .copied()
        .chain([("csrf", csrf.as_str())])
        .collect();
    b.post(path, &form)
}

/// A treadmill in this person's household, with everyone on it added. Returns its key.
fn treadmill(s: &Server, b: &mut Browser, people: &[&str]) -> String {
    let pairing = start(s, "Kitchen treadmill", people);
    let names: Vec<_> = (0..people.len()).map(|i| format!("person{i}")).collect();
    let mut form = vec![("household", "Home")];
    form.extend(names.iter().map(|n| (n.as_str(), "new")));
    assert_eq!(approve(b, &link(&pairing), &form).status, 303);
    pairing.text("key").to_owned()
}

fn send_people(s: &Server, key: &str, people: &[&str]) -> Answer {
    api(
        s,
        key,
        "PUT /v1/people",
        json!({"people": on_tablet(people)}),
    )
}

fn states(a: &Answer) -> Vec<&str> {
    let people = a.json["people"].as_array().unwrap();
    people
        .iter()
        .map(|p| p["state"].as_str().unwrap())
        .collect()
}

#[test]
fn a_new_household_and_treadmill_from_one_scan() {
    let s = Server::start();
    let mut b = s.owner();
    let pairing = start(&s, "Kitchen treadmill", &["Scott", "Joy", "Kid"]);
    let key = pairing.text("key");
    assert!(key.starts_with("tsd_") && key.len() == 47);
    assert_eq!(
        (&pairing.json["expires_in"], &pairing.json["poll_every"]),
        (&json!(600), &json!(3))
    );
    let qr = pairing.json["qr"].as_array().unwrap();
    assert!(qr.len() >= 21);
    for row in qr {
        let row = row.as_str().unwrap();
        assert_eq!(row.len(), qr.len());
        assert!(row.bytes().all(|c| c == b'0' || c == b'1'));
    }
    assert_eq!(state(&s, key, &pairing), "waiting");

    // Typed by hand, in lowercase and with the dash.
    let typed = format!("/link/{}", pairing.text("code").to_lowercase());
    let page = b.get(&typed);
    assert_eq!(page.status, 200);
    for shown in [
        "Kitchen treadmill",
        pairing.text("code"),
        "Joy",
        "technically see",
    ] {
        assert!(page.body.contains(shown), "{shown}");
    }
    let form = [
        ("household", "Home"),
        ("person0", "me"),
        ("person1", "new"),
        ("person2", "skip"),
    ];
    let path = link(&pairing);
    assert_eq!(approve(&mut b, &path, &form).location, path);
    let done = b.get(&path);
    assert!(done.body.contains("Kitchen treadmill") && done.body.contains("Home"));

    assert_eq!(state(&s, key, &pairing), "done");
    let sent = send_people(&s, key, &["Scott", "Joy", "Kid"]);
    assert_eq!(sent.status, 200);
    assert_eq!(
        (sent.text("household"), sent.text("treadmill")),
        ("Home", "Kitchen treadmill")
    );
    assert_eq!(states(&sent), ["linked", "member", "removed"]);
    assert_eq!(sent.json["people"][0]["runs"], 0);
}

#[test]
fn scanning_while_signed_out_comes_back_to_the_link() {
    let s = Server::start();
    s.owner();
    let path = link(&start(&s, "T", &[]));
    let mut b = s.browser();
    let to = b.get(&path).location;
    assert_eq!(
        to,
        format!("/auth/start?link={}", path.strip_prefix("/link/").unwrap())
    );
    let callback = b.callback_url_from(&to, "g-scott", OWNER);
    assert_eq!(b.get(&callback).location, path);
}

#[test]
fn a_first_visit_comes_back_after_welcome() {
    let s = Server::start();
    let path = link(&start(&s, "T", &[]));
    let mut b = s.browser();
    let to = b.get(&path).location;
    let callback = b.callback_url_from(&to, "g-scott", OWNER);
    assert_eq!(b.get(&callback).location, "/welcome");
    assert_eq!(b.accept("Scott").location, path);
}

#[test]
fn signing_in_never_leads_anywhere_but_a_link() {
    let s = Server::start();
    s.owner();
    for bad in [
        "https://evil.example",
        "//evil.example",
        "..%2Faccount",
        "ABCD-EFG",
        "ABCDEFGU",
        "",
    ] {
        let mut b = s.browser();
        let callback = b.callback_url_from(&format!("/auth/start?link={bad}"), "g-scott", OWNER);
        assert_eq!(b.get(&callback).location, "/", "{bad}");
    }
}

#[test]
fn an_unapproved_key_opens_nothing() {
    let s = Server::start();
    let mut b = s.owner();
    let pairing = start(&s, "T", &["Joy"]);
    let key = pairing.text("key");
    for (what, body) in [
        ("PUT /v1/people", json!({"people": []})),
        ("POST /v1/runs", json!({"local_id": "joy", "runs": []})),
        ("DELETE /v1/treadmill", json!(null)),
        (
            "POST /v1/pairings",
            json!({"kind": "phone", "local_id": "joy"}),
        ),
    ] {
        for key in [key, "tsd_made-up", ""] {
            let a = api(&s, key, what, body.clone());
            assert_eq!((a.status, a.text("error")), (401, "removed"), "{what}");
        }
        // A signed-in browser's cookie is not a key.
        let cookies = b.cookies();
        let (method, path) = what.split_once(' ').unwrap();
        let request = ureq::http::Request::builder()
            .method(method)
            .uri(format!("{}{path}", s.base))
            .header("cookie", cookies)
            .body(body.to_string())
            .unwrap();
        assert_eq!(b.agent.run(request).unwrap().status(), 401, "{what}");
    }
    // Nor does a key sign anyone in, or read someone else's pairing.
    b.jar.clear();
    let r = b.agent.get(format!("{}/account", s.base));
    let r = r
        .header("authorization", format!("Bearer {key}"))
        .call()
        .unwrap();
    assert_eq!(r.headers()["location"], "/");
    let other = start(&s, "T2", &[]);
    let poll = format!("GET /v1/pairings/{}", pairing.text("id"));
    assert_eq!(api(&s, other.text("key"), &poll, json!(null)).status, 404);
    assert_eq!(call(&s, "192.0.2.1", None, &poll, "").status, 401);
}

#[test]
fn approving_twice_adds_one_treadmill() {
    let s = Server::start();
    let mut b = s.owner();
    let pairing = start(&s, "T", &["Joy"]);
    let path = link(&pairing);
    let csrf = b.get(&path).csrf();
    let form = [
        ("csrf", csrf.as_str()),
        ("household", "Home"),
        ("person0", "new"),
    ];
    for _ in 0..2 {
        assert_eq!(b.post(&path, &form).location, path);
    }
    assert_eq!((s.count("treadmills"), s.count("households")), (1, 1));
    assert_eq!(s.count("profiles"), 2);
    // Somebody else learns nothing from the used code.
    let gone = s.member().get(&path);
    assert_eq!(gone.status, 404);
    assert!(!gone.body.contains("Home"));
}

#[test]
fn polling_after_done_still_says_done() {
    let s = Server::start();
    let mut b = s.owner();
    let pairing = start(&s, "T", &[]);
    approve(&mut b, &link(&pairing), &[("household", "Home")]);
    s.db()
        .execute("UPDATE pairings SET expires_at = unixepoch() - 864000", [])
        .unwrap();
    start(&s, "Another", &[]); // which clears out old ones
    for _ in 0..2 {
        assert_eq!(state(&s, pairing.text("key"), &pairing), "done");
    }
}

#[test]
fn an_expired_or_unknown_code_says_so() {
    let s = Server::start();
    let mut b = s.owner();
    let pairing = start(&s, "Kitchen treadmill", &["Joy"]);
    let path = link(&pairing);
    let csrf = b.get(&path).csrf();
    s.db()
        .execute("UPDATE pairings SET expires_at = unixepoch()", [])
        .unwrap();
    assert_eq!(state(&s, pairing.text("key"), &pairing), "expired");
    let expired = b.get(&path);
    let unknown = b.get("/link/00000000");
    let nonsense = b.get("/link/nonsense!");
    assert_eq!(
        (expired.status, unknown.status, nonsense.status),
        (404, 404, 404)
    );
    assert_eq!(expired.body, unknown.body);
    assert_eq!(expired.body, nonsense.body);
    assert!(expired.body.contains("new code"));
    let form = [
        ("csrf", csrf.as_str()),
        ("household", "Home"),
        ("person0", "new"),
    ];
    assert_eq!(b.post(&path, &form).status, 404);
    assert_eq!((s.count("treadmills"), s.count("households")), (0, 0));
}

#[test]
fn two_people_cannot_both_be_me() {
    let s = Server::start();
    let mut b = s.owner();
    let path = link(&start(&s, "T", &["Scott", "Joy"]));
    let mut refused = |form: &[(&str, &str)], why: &str| {
        let page = approve(&mut b, &path, form);
        assert_eq!(page.status, 422, "{form:?}");
        assert!(page.body.contains(why), "{form:?}: {}", page.body);
        // What they had chosen is still there.
        assert_eq!(
            page.body.contains("value=\"skip\" selected"),
            form.contains(&("person1", "skip"))
        );
    };
    refused(
        &[("household", "Home"), ("person0", "me"), ("person1", "me")],
        "same person",
    );
    refused(&[("household", "Home"), ("person0", "me")], "Choose");
    refused(
        &[("household", " "), ("person0", "me"), ("person1", "skip")],
        "1 to 40",
    );
    assert_eq!((s.count("treadmills"), s.count("households")), (0, 0));
    assert_eq!((s.count("profiles"), s.count("treadmill_people")), (1, 0));
}

#[test]
fn a_second_treadmill_can_name_people_already_here_but_nobody_elses() {
    let s = Server::start();
    let mut b = s.owner();
    let first = treadmill(&s, &mut b, &["Joy"]);
    let id = |name: &str| -> String {
        s.db()
            .query_row("SELECT id FROM profiles WHERE name = ?1", [name], |r| {
                r.get(0)
            })
            .unwrap()
    };
    let joy = id("Joy");
    let mut other = s.member();
    treadmill(&s, &mut other, &["Stranger"]);

    let pairing = start(&s, "Garage", &["Joyce"]);
    let path = link(&pairing);
    let page = b.get(&path);
    assert!(page.body.contains("Same as Joy") && !page.body.contains("Stranger"));
    assert!(!page.body.contains("name=\"household\""));
    let theirs = id("Stranger");
    let account = s
        .db()
        .query_row(
            "SELECT id FROM profiles WHERE account_id IS NOT NULL LIMIT 1",
            [],
            |r| r.get::<_, String>(0),
        )
        .unwrap();
    for bad in [&theirs, &account, "nobody"] {
        assert_eq!(approve(&mut b, &path, &[("person0", bad)]).status, 422);
    }
    assert_eq!(approve(&mut b, &path, &[("person0", &joy)]).status, 303);
    assert_eq!(s.count("households"), 2);
    let sent = send_people(&s, pairing.text("key"), &["Joyce"]);
    assert_eq!(
        (sent.text("household"), states(&sent)),
        ("Home", vec!["member"])
    );
    assert_eq!(states(&send_people(&s, &first, &["Joy"])), ["member"]);
    assert_eq!(s.count("profiles"), 4);
}

/// Puts someone with an account into the first household, as linking their phone does.
fn add_member(s: &Server, email: &str) {
    s.db()
        .execute(
            "INSERT INTO members SELECT h.id, p.id, 'member', 0 FROM households h, profiles p
             JOIN accounts a ON a.id = p.account_id WHERE a.email = ?1",
            [email],
        )
        .unwrap();
}

#[test]
fn a_member_who_is_not_a_manager_cannot_add_a_treadmill() {
    let s = Server::start();
    treadmill(&s, &mut s.owner(), &[]);
    let mut joy = s.member();
    add_member(&s, "joy@example.com");
    let path = link(&start(&s, "Garage", &["Kid"]));
    let page = joy.get(&path);
    assert_eq!(page.status, 403);
    assert!(page.body.contains("Home") && !page.body.contains("<form"));
    let csrf = joy.get("/account").csrf();
    let form = [
        ("csrf", csrf.as_str()),
        ("household", "Mine"),
        ("person0", "new"),
    ];
    assert_eq!(joy.post(&path, &form).status, 403);
    assert_eq!((s.count("treadmills"), s.count("households")), (1, 1));
}

#[test]
fn a_tablet_polling_does_not_use_up_the_sign_in_limit() {
    let s = Server::start();
    let mut b = s.browser(); // the same address as the tablet below
    let ask = json!({"kind": "treadmill", "name": "T", "people": []}).to_string();
    let pairing = call(&s, "127.0.0.1", None, "POST /v1/pairings", &ask);
    let poll = format!("GET /v1/pairings/{}", pairing.text("id"));
    let key = Some(pairing.text("key"));
    let slowed = (0..130)
        .map(|_| call(&s, "127.0.0.1", key, &poll, ""))
        .find(|a| a.status != 200)
        .expect("polling has a limit too");
    assert_eq!((slowed.status, slowed.text("error")), (429, "slow_down"));
    assert_eq!(b.get("/auth/start").status, 303);
    assert_eq!(
        call(&s, "127.0.0.1", None, "POST /v1/pairings", &ask).status,
        201
    );
}

#[test]
fn the_eleventh_pairing_in_an_hour_is_slowed_down() {
    let s = Server::start();
    let ask = json!({"kind": "treadmill", "name": "T", "people": []}).to_string();
    let start = |from: &str| call(&s, from, None, "POST /v1/pairings", &ask);
    for _ in 0..10 {
        assert_eq!(start("192.0.2.7").status, 201);
    }
    let eleventh = start("192.0.2.7");
    assert_eq!(
        (eleventh.status, eleventh.text("error")),
        (429, "slow_down")
    );
    let wait: i64 = eleventh.headers["retry-after"]
        .to_str()
        .unwrap()
        .parse()
        .unwrap();
    assert!((3500..=3600).contains(&wait), "{wait}");
    // Nor may the whole world fill it up.
    for i in 0..9 {
        for _ in 0..10 {
            assert_eq!(start(&format!("192.0.2.1{i}")).status, 201);
        }
    }
    let full = start("192.0.2.99");
    assert_eq!((full.status, full.text("error")), (429, "slow_down"));
    assert!(full.headers.contains_key("retry-after"));
    s.db()
        .execute("UPDATE pairings SET expires_at = 1", [])
        .unwrap();
    assert_eq!(start("192.0.2.98").status, 201);
    assert_eq!(s.count("pairings"), 1);
}

#[test]
fn a_person_the_phone_did_not_know_about_is_added_on_the_next_send() {
    let s = Server::start();
    let mut b = s.owner();
    let key = treadmill(&s, &mut b, &["Joy"]);
    // No tablet limits its names, and one odd name must not hold up everyone.
    let long = "x".repeat(60);
    let sent = send_people(&s, &key, &["Joy", "Kid", &long, " \u{7} "]);
    assert_eq!(states(&sent), ["member"; 4]);
    let clipped = s
        .db()
        .query_row(
            "SELECT count(*) FROM profiles WHERE length(name) = 40",
            [],
            |r| r.get::<_, i64>(0),
        )
        .unwrap();
    assert_eq!(clipped, 1);
    // Scott and these four are five. The household holds 20.
    let many: Vec<_> = (6..=21).map(|i| format!("P{i}")).collect();
    let many: Vec<_> = many.iter().map(String::as_str).collect();
    let sent = send_people(&s, &key, &many);
    let states = states(&sent);
    assert!(states[..15].iter().all(|s| *s == "member"), "{states:?}");
    assert_eq!(states[15], "full");
    assert_eq!(s.count("members"), 20);
    // The phone can't go past it either.
    let path = link(&start(&s, "Garage", &["One more"]));
    let page = approve(&mut b, &path, &[("person0", "new")]);
    assert!(page.status == 422 && page.body.contains("20 people"));
    assert_eq!(approve(&mut b, &path, &[("person0", "skip")]).status, 303);
}

#[test]
fn a_new_name_on_the_tablet_is_followed_once() {
    let s = Server::start();
    let mut b = s.owner();
    let key = treadmill(&s, &mut b, &["Joy"]);
    let other = start(&s, "Garage", &["Joyce"]);
    let joy = s
        .db()
        .query_row("SELECT id FROM profiles WHERE name = 'Joy'", [], |r| {
            r.get::<_, String>(0)
        });
    let form = [("person0", joy.as_deref().unwrap())];
    assert_eq!(approve(&mut b, &link(&other), &form).status, 303);
    let names = |b: &mut Browser| {
        let page = b.get("/household").body;
        ["Joy<", "Joyce<", "Joanna<"].map(|name| page.contains(name))
    };
    let send = |key: &str, id: &str, name: &str| {
        let people = json!({"people": [{"local_id": id, "name": name}]});
        assert_eq!(api(&s, key, "PUT /v1/people", people).status, 200);
    };
    // The other tablet always called her Joyce, so that isn't news.
    send(other.text("key"), "joyce", "Joyce");
    assert_eq!(names(&mut b), [true, false, false]);
    send(&key, "joy", "Joanna");
    assert_eq!(names(&mut b), [false, false, true]);
    send(other.text("key"), "joyce", "Joyce");
    assert_eq!(names(&mut b), [false, false, true]);
}

#[test]
fn a_bad_message_from_a_tablet_is_refused_in_json() {
    let s = Server::start();
    let key = treadmill(&s, &mut s.owner(), &["Joy"]);
    for (what, body) in [
        ("POST /v1/pairings", "{"),
        ("POST /v1/pairings", "{}"),
        ("POST /v1/pairings", r#"{"kind":"toaster"}"#),
        (
            "POST /v1/pairings",
            r#"{"kind":"treadmill","name":" ","people":[]}"#,
        ),
        (
            "POST /v1/pairings",
            r#"{"kind":"treadmill","name":"T","people":[{"name":"x"}]}"#,
        ),
        ("PUT /v1/people", "nope"),
        (
            "PUT /v1/people",
            r#"{"people":[{"local_id":null,"name":"x"}]}"#,
        ),
    ] {
        let a = call(&s, "192.0.2.1", Some(&key), what, body);
        assert_eq!(
            (a.status, a.text("error")),
            (422, "invalid"),
            "{what} {body}"
        );
    }
    let a = call(&s, "192.0.2.1", Some(&key), "GET /v1/nope", "");
    assert_eq!((a.status, a.text("error")), (404, "unknown"));
    // Unknown fields and nulls are fine.
    let kind = r#"{"kind":"treadmill","name":"T","people":null,"new_thing":{"a":1}}"#;
    assert_eq!(
        call(&s, "192.0.2.1", None, "POST /v1/pairings", kind).status,
        201
    );
}

#[test]
fn an_oversized_upload_is_refused_and_the_next_call_works() {
    let s = Server::start();
    let key = treadmill(&s, &mut s.owner(), &["Joy"]);
    let agent = s.browser().agent;
    let send = |size: usize| {
        let body = json!({"people": on_tablet(&["Joy"]), "pad": "x".repeat(size)}).to_string();
        agent
            .put(format!("{}/v1/people", s.base))
            .header("authorization", format!("Bearer {key}"))
            .send(&body)
            .unwrap()
            .status()
            .as_u16()
    };
    let body = "x".repeat(300 * 1024);
    let refused = call(&s, "192.0.2.1", Some(&key), "PUT /v1/people", &body);
    assert_eq!((refused.status, refused.text("error")), (413, "too_big"));
    for _ in 0..20 {
        assert_eq!(send(5_000_000), 413);
        assert_eq!(send(200 * 1024), 200);
    }
}

// --- Linking a phone ---

/// The tablet asks to link this person's phone.
fn ask_to_link(s: &Server, key: &str, local_id: &str) -> Answer {
    let ask = json!({"kind": "phone", "local_id": local_id});
    api(s, key, "POST /v1/pairings", ask)
}

fn add_runs(s: &Server, name: &str, count: i64) {
    for i in 0..count {
        s.db()
            .execute(
                "INSERT INTO runs SELECT id, ?2, NULL, '{}', 0, 0, '2026-01-01', 60, 1, 1, NULL, 0
                 FROM profiles WHERE name = ?1",
                (name, format!("{name}-{i}")),
            )
            .unwrap();
    }
}

#[test]
fn linking_keeps_runs_and_hides_them_from_the_manager() {
    let s = Server::start();
    let mut scott = s.owner();
    let key = treadmill(&s, &mut scott, &["Joy", "Kid"]);
    add_runs(&s, "Joy", 12);
    let pairing = ask_to_link(&s, &key, "joy");
    assert_eq!(pairing.status, 201);
    assert!(pairing.json.get("key").is_none());
    let path = link(&pairing);

    let mut joy = s.member();
    let page = joy.get(&path);
    for shown in [
        "Joy",
        "12 runs",
        "Kitchen treadmill",
        "undone",
        pairing.text("code"),
    ] {
        assert!(page.body.contains(shown), "{shown}");
    }
    assert_eq!(state(&s, &key, &pairing), "waiting");
    assert_eq!(approve(&mut joy, &path, &[]).location, path);
    assert!(joy.get(&path).body.contains("Your phone is linked"));
    assert_eq!(state(&s, &key, &pairing), "done");
    assert_eq!(
        states(&send_people(&s, &key, &["Joy", "Kid"])),
        ["linked", "member"]
    );
    let hers: i64 = s
        .db()
        .query_row(
            "SELECT count(*) FROM runs r JOIN profiles p ON p.id = r.profile_id
             JOIN accounts a ON a.id = p.account_id WHERE a.email = 'joy@example.com'",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(hers, 12);
    let page = scott.get("/household").body;
    assert_eq!(page.matches("See their runs").count(), 1, "only the kid's");
}

#[test]
fn a_person_already_linked_cannot_be_linked_again() {
    let s = Server::start();
    let mut scott = s.owner();
    let key = treadmill(&s, &mut scott, &["Joy"]);
    let (first, second) = (ask_to_link(&s, &key, "joy"), ask_to_link(&s, &key, "joy"));
    let mut joy = s.member();
    let csrf = scott.get(&link(&second)).csrf();
    approve(&mut joy, &link(&first), &[]);
    let again = ask_to_link(&s, &key, "joy");
    assert_eq!((again.status, again.text("error")), (409, "already_linked"));
    // Another code from before is spent too, whoever still has its page open.
    assert_eq!(state(&s, &key, &second), "done");
    scott.post(&link(&second), &[("csrf", &csrf)]);
    assert_eq!(states(&send_people(&s, &key, &["Joy"])), ["linked"]);
    assert_eq!(s.count("profiles"), 2);
    assert!(joy.get(&link(&second)).body.contains("linked"));

    // And one that was somehow left waiting says why it won't do.
    s.db()
        .execute(
            "UPDATE pairings SET done_at = NULL WHERE local_id = 'joy'",
            [],
        )
        .unwrap();
    let page = scott.get(&link(&second));
    assert_eq!(page.status, 409);
    assert!(!page.body.contains("<form"));
    assert_eq!(scott.post(&link(&second), &[("csrf", &csrf)]).status, 409);
}

#[test]
fn someone_in_another_household_is_told_that_is_not_possible_yet() {
    let s = Server::start();
    let key = treadmill(&s, &mut s.owner(), &["Joy"]);
    let mut joy = s.member();
    treadmill(&s, &mut joy, &[]);
    let path = link(&ask_to_link(&s, &key, "joy"));
    let page = joy.get(&path);
    assert_eq!(page.status, 409);
    assert!(page.body.contains("possible yet"));
    let csrf = joy.get("/account").csrf();
    assert_eq!(joy.post(&path, &[("csrf", &csrf)]).status, 409);
    assert_eq!(states(&send_people(&s, &key, &["Joy"])), ["member"]);
}

#[test]
fn another_treadmills_person_cannot_be_named() {
    let s = Server::start();
    let key = treadmill(&s, &mut s.owner(), &["Joy", "Kid"]);
    let other = treadmill(&s, &mut s.member(), &["Alex"]);
    for unknown in ["alex", "nobody"] {
        let a = ask_to_link(&s, &key, unknown);
        assert_eq!((a.status, a.text("error")), (404, "unknown"));
    }
    assert_eq!(ask_to_link(&s, &other, "alex").status, 201);
    s.db()
        .execute(
            "UPDATE treadmill_people SET profile_id = NULL WHERE local_id = 'kid'",
            [],
        )
        .unwrap();
    assert_eq!(ask_to_link(&s, &key, "kid").status, 201);
}

#[test]
fn linking_twice_with_the_same_phone_is_harmless() {
    let s = Server::start();
    let mut scott = s.owner();
    let key = treadmill(&s, &mut scott, &["Scott"]);
    add_runs(&s, "Scott", 3);
    let path = link(&ask_to_link(&s, &key, "scott"));
    let csrf = scott.get(&path).csrf();
    for _ in 0..2 {
        assert_eq!(scott.post(&path, &[("csrf", &csrf)]).location, path);
    }
    assert_eq!(
        (s.count("runs"), s.count("profiles"), s.count("members")),
        (3, 1, 1)
    );
    // Still the one who runs it.
    assert_eq!(scott.get(&link(&start(&s, "Garage", &[]))).status, 200);
}

#[test]
fn linking_settles_every_code_still_open_for_that_person() {
    let s = Server::start();
    let mut scott = s.owner();
    let kitchen = treadmill(&s, &mut scott, &["Joy"]);
    let garage = start(&s, "Garage", &["Joy"]);
    let joy = s
        .db()
        .query_row("SELECT id FROM profiles WHERE name = 'Joy'", [], |r| {
            r.get::<_, String>(0)
        });
    let form = [("person0", joy.as_deref().unwrap())];
    assert_eq!(approve(&mut scott, &link(&garage), &form).status, 303);
    let garage = garage.text("key");

    let expired = ask_to_link(&s, &kitchen, "joy");
    s.db()
        .execute(
            "UPDATE pairings SET expires_at = unixepoch() WHERE done_at IS NULL",
            [],
        )
        .unwrap();
    let (one, two) = (
        ask_to_link(&s, &kitchen, "joy"),
        ask_to_link(&s, garage, "joy"),
    );
    assert_eq!(approve(&mut s.member(), &link(&one), &[]).status, 303);
    let state = |key: &str, pairing: &Answer| {
        let path = format!("GET /v1/pairings/{}", pairing.text("id"));
        api(&s, key, &path, json!(null)).text("state").to_owned()
    };
    assert_eq!(state(&kitchen, &one), "done");
    assert_eq!(state(garage, &two), "done");
    assert_eq!(state(&kitchen, &expired), "expired");
}

#[test]
fn old_pairings_are_cleared_away() {
    let s = Server::start();
    let mut b = s.owner();
    treadmill(&s, &mut b, &[]);
    let age = |days: i64| {
        s.db()
            .execute(
                "UPDATE pairings SET expires_at = unixepoch() - ?1 * 86400",
                [days],
            )
            .unwrap();
        start(&s, "Garage", &[]);
        s.count("pairings")
    };
    // A tablet that was offline for a while can still learn that it was added.
    assert_eq!(age(20), 2);
    assert_eq!(age(40), 1);
}

#[test]
fn a_code_from_a_treadmill_since_removed_is_worth_nothing() {
    let s = Server::start();
    let key = treadmill(&s, &mut s.owner(), &["Joy"]);
    let path = link(&ask_to_link(&s, &key, "joy"));
    let mut joy = s.member();
    let csrf = joy.get(&path).csrf();
    assert_eq!(
        api(&s, &key, "DELETE /v1/treadmill", json!(null)).status,
        204
    );
    assert_eq!(joy.post(&path, &[("csrf", &csrf)]).status, 404);
    let after = send_people(&s, &key, &["Joy"]);
    assert_eq!((after.status, after.text("error")), (401, "removed"));
    assert_eq!(s.count("profiles"), 3);
}

// --- Runs ---

const CONTRACT: &str = include_str!("../../docs/sync/device-api.json");

fn run_id(n: u32) -> String {
    format!("0c7e3f7a-52a4-5b0e-8f5d-{n:012}")
}

fn run(n: u32, ended_at: &str, seconds: f64, miles: f64) -> Value {
    json!({
        "id": run_id(n), "started_at": null, "ended_at": ended_at, "utc_offset_min": -480,
        "elapsed": seconds, "distance": miles, "vert_feet": 10.0, "calories": 50.0,
        "end_reason": "user_stop", "program_name": "Easy walk", "program_completed": false,
        "is_manual": false,
    })
}

/// `days` ago, as the tablet writes it.
fn ago(days: i64) -> String {
    let format = &time::format_description::well_known::Rfc3339;
    let then = time::OffsetDateTime::now_utc() - time::Duration::days(days);
    then.replace_nanosecond(0).unwrap().format(format).unwrap()
}

fn send_runs(s: &Server, key: &str, local_id: &str, runs: Value) -> Answer {
    api(
        s,
        key,
        "POST /v1/runs",
        json!({"local_id": local_id, "runs": runs}),
    )
}

fn profile(s: &Server, name: &str) -> String {
    s.db()
        .query_row("SELECT id FROM profiles WHERE name = ?1", [name], |r| {
            r.get(0)
        })
        .unwrap()
}

#[test]
fn sending_the_same_runs_twice_changes_nothing() {
    let s = Server::start();
    let key = treadmill(&s, &mut s.owner(), &["Joy"]);
    let runs = json!([run(1, &ago(1), 600.0, 1.0), run(2, &ago(0), 600.0, 1.0)]);
    let all = |s: &Server| -> Vec<(String, String, i64)> {
        let db = s.db();
        let mut q = db
            .prepare("SELECT id, body_json, received_at FROM runs ORDER BY id")
            .unwrap();
        let rows = q
            .query_map([], |r| Ok((r.get(0)?, r.get(1)?, r.get(2)?)))
            .unwrap();
        rows.map(Result::unwrap).collect()
    };
    let first = send_runs(&s, &key, "joy", runs.clone());
    assert_eq!(
        (first.status, &first.json),
        (
            200,
            &json!({"saved": [run_id(1), run_id(2)], "refused": []})
        )
    );
    s.db()
        .execute("UPDATE runs SET received_at = 5", [])
        .unwrap();
    let before = all(&s);
    assert_eq!(send_runs(&s, &key, "joy", runs).json, first.json);
    assert_eq!(all(&s), before);
    assert_eq!(send_people(&s, &key, &["Joy"]).json["people"][0]["runs"], 2);
}

/// Else a tablet that was removed and added again would be told its runs are missing, for ever.
#[test]
fn a_treadmill_added_again_gets_credit_for_the_runs_it_sent_before() {
    let s = Server::start();
    let mut b = s.owner();
    let key = treadmill(&s, &mut b, &["Joy"]);
    let runs = json!([run(1, &ago(1), 600.0, 1.0)]);
    send_runs(&s, &key, "joy", runs.clone());
    api(&s, &key, "DELETE /v1/treadmill", json!(null));
    let pairing = start(&s, "Kitchen treadmill", &["Joy"]);
    let joy = profile(&s, "Joy");
    approve(&mut b, &link(&pairing), &[("person0", &joy)]);
    let key = pairing.text("key");
    send_runs(&s, key, "joy", runs);
    assert_eq!(s.count("runs"), 1);
    assert_eq!(send_people(&s, key, &["Joy"]).json["people"][0]["runs"], 1);
}

#[test]
fn one_bad_run_does_not_block_the_rest() {
    let s = Server::start();
    let key = treadmill(&s, &mut s.owner(), &["Joy"]);
    let with = |n: u32, field: &str, value: Value| {
        let mut run = run(n, &ago(1), 600.0, 1.0);
        run[field] = value;
        run
    };
    let mut runs = vec![run(1, &ago(1), 600.0, 1.0)];
    let bad = [
        ("elapsed", json!(-1.0)),
        ("elapsed", json!(86_401.0)),
        ("distance", json!(200.5)),
        ("distance", json!(-0.1)),
        ("vert_feet", json!(-1)),
        ("calories", json!(1e12)),
        ("ended_at", json!("yesterday")),
        ("utc_offset_min", json!(5000)),
        ("elapsed", json!("long")),
        ("program_name", json!("x".repeat(9000))),
    ];
    for (n, (field, value)) in (2..).zip(&bad) {
        runs.push(with(n, field, value.clone()));
    }
    runs.push(with(50, "id", json!("7")));
    runs.push(run(51, &ago(1), 600.0, 1.0));
    // A number too big for any computer is one bad run, not a bad upload.
    let body = json!({"local_id": "joy", "runs": runs}).to_string();
    let body = body.replace("200.5", "1e999");
    let a = call(&s, "192.0.2.1", Some(&key), "POST /v1/runs", &body);
    assert_eq!(a.status, 200);
    assert_eq!(a.json["saved"], json!([run_id(1), run_id(51)]));
    let refused = a.json["refused"].as_array().unwrap();
    let reasons: Vec<_> = refused
        .iter()
        .map(|r| r["reason"].as_str().unwrap())
        .collect();
    assert_eq!(
        reasons,
        [
            "elapsed",
            "elapsed",
            "unreadable",
            "distance",
            "vert_feet",
            "calories",
            "ended_at",
            "utc_offset_min",
            "unreadable",
            "too_big",
            "id"
        ]
    );
    assert_eq!(refused[2]["id"], run_id(4));
    assert_eq!(s.count("runs"), 2);

    let many: Vec<_> = (0..101).map(|n| run(n, &ago(1), 1.0, 0.0)).collect();
    assert_eq!(send_runs(&s, &key, "joy", json!(many)).status, 422);
}

#[test]
fn a_removed_person_gets_403() {
    let s = Server::start();
    let mut b = s.owner();
    let key = treadmill(&s, &mut b, &["Joy", "Kid"]);
    let runs = json!([run(1, &ago(1), 600.0, 1.0)]);
    send_runs(&s, &key, "joy", runs.clone());
    let joy = profile(&s, "Joy");
    let path = format!("/household/people/remove?person={joy}");
    let page = b.get(&path);
    assert!(
        page.body.contains("Joy") && page.body.contains("1 run") && page.body.contains("undone")
    );
    assert_eq!(
        s.count("runs"),
        1,
        "nothing goes before the button is pressed"
    );
    let form = [("csrf", &*page.csrf()), ("person", &joy)];
    assert_eq!(
        b.post("/household/people/remove", &form).location,
        "/household"
    );
    let a = send_runs(&s, &key, "joy", runs.clone());
    assert_eq!((a.status, a.text("error")), (403, "person_removed"));
    let a = send_runs(&s, &key, "nobody", runs);
    assert_eq!((a.status, a.text("error")), (404, "unknown"));
    assert_eq!(
        states(&send_people(&s, &key, &["Joy", "Kid"])),
        ["removed", "member"]
    );
    assert_eq!(s.count("runs"), 0);
}

#[test]
fn a_removed_treadmill_gets_401_removed() {
    let s = Server::start();
    let mut b = s.owner();
    let key = treadmill(&s, &mut b, &["Joy"]);
    send_runs(&s, &key, "joy", json!([run(1, &ago(1), 600.0, 1.0)]));
    let id: String = s
        .db()
        .query_row("SELECT id FROM treadmills", [], |r| r.get(0))
        .unwrap();
    let page = b.get(&format!("/household/treadmills/remove?treadmill={id}"));
    assert!(page.body.contains("Kitchen treadmill") && page.body.contains("stay"));
    let form = [("csrf", &*page.csrf()), ("treadmill", &id)];
    assert_eq!(
        b.post("/household/treadmills/remove", &form).location,
        "/household"
    );
    for what in ["PUT /v1/people", "POST /v1/runs", "DELETE /v1/treadmill"] {
        let a = api(&s, &key, what, json!({}));
        assert_eq!((a.status, a.text("error")), (401, "removed"), "{what}");
    }
    assert!(!b.get("/household").body.contains("Kitchen treadmill"));
    let run = format!("/runs/{}?person={}", run_id(1), profile(&s, "Joy"));
    assert!(b.get(&run).body.contains("Kitchen treadmill"));
}

#[test]
fn unknown_fields_are_ignored() {
    let s = Server::start();
    let key = treadmill(&s, &mut s.owner(), &["Joy"]);
    let mut extra = run(1, &ago(1), 600.0, 1.0);
    extra["shoes"] = json!({"left": 1});
    let nulls = json!({"id": run_id(2), "ended_at": null, "elapsed": null, "program_name": null});
    let body = json!({"local_id": "joy", "runs": [extra, nulls], "later": [1]});
    let a = api(&s, &key, "POST /v1/runs", body);
    assert_eq!(
        a.json,
        json!({"saved": [run_id(1), run_id(2)], "refused": []})
    );
    let recent: i64 = s
        .db()
        .query_row(
            "SELECT count(*) FROM runs WHERE ended_at > unixepoch() - 60",
            [],
            |r| r.get(0),
        )
        .unwrap();
    assert_eq!(recent, 1, "a missing end is the moment it arrived");
}

#[test]
fn an_evening_run_lands_on_the_walkers_day() {
    let s = Server::start();
    let mut b = s.owner();
    let key = treadmill(&s, &mut b, &["Joy"]);
    // 23:30 on Tuesday the 22nd at -480 minutes.
    send_runs(
        &s,
        &key,
        "joy",
        json!([run(1, "2026-12-23T07:30:00.614Z", 600.0, 1.0)]),
    );
    let day: String = s
        .db()
        .query_row("SELECT local_day FROM runs", [], |r| r.get(0))
        .unwrap();
    assert_eq!(day, "2026-12-22");
    let person = profile(&s, "Joy");
    assert!(
        b.get(&format!("/runs?person={person}"))
            .body
            .contains("Tue, Dec 22")
    );
    let page = b.get(&format!("/runs/{}?person={person}", run_id(1))).body;
    assert!(page.contains("11:30 pm"), "{page}");
}

#[test]
fn short_runs_are_folded_but_counted() {
    let s = Server::start();
    let mut b = s.owner();
    let pairing = start(&s, "T", &["Scott"]);
    approve(
        &mut b,
        &link(&pairing),
        &[("household", "Home"), ("person0", "me")],
    );
    let key = pairing.text("key");
    assert!(b.get("/").body.contains("No runs yet"));
    let mut runs: Vec<_> = (0..30).map(|n| run(n, &ago(1), 1200.0, 1.0)).collect();
    runs.extend((30..42).map(|n| run(n, &ago(2), 59.0, 0.25)));
    assert_eq!(send_runs(&s, key, "scott", json!(runs)).status, 200);

    let shown = |page: &str| page.matches("href=\"/runs/").count();
    let home = b.get("/").body;
    assert_eq!(shown(&home), 10);
    assert!(home.contains("Show 12 short runs"));
    assert!(
        home.contains("33.00 mi") && home.contains("<b>42</b>"),
        "{home}"
    );

    // Page by page, every run once.
    for (query, want) in [("", 30), ("?short=1", 42)] {
        let mut path = format!("/runs{query}");
        let mut seen = std::collections::HashSet::new();
        for _ in 0..5 {
            let page = b.get(&path).body;
            for piece in page.split("href=\"/runs/").skip(1) {
                assert!(seen.insert(piece[..36].to_owned()), "twice");
            }
            let Some((before, _)) = page.split_once("\">Older runs") else {
                break;
            };
            path = before.rsplit('"').next().unwrap().replace("&#38;", "&");
        }
        assert_eq!(seen.len(), want, "{query}");
    }
    assert!(b.get("/runs?short=1").body.contains("Hide short runs"));
    let older = b
        .get("/runs?short=1&before=9999999999_z")
        .body
        .replace("&#38;", "&");
    assert!(
        older.contains("href=\"/runs?short=1\">Newest runs"),
        "{older}"
    );
    assert_eq!(b.get("/runs?before=nonsense").status, 200);
}

#[test]
fn adding_a_treadmill_again_finds_the_same_people() {
    let s = Server::start();
    let mut scott = s.owner();
    let key = treadmill(&s, &mut scott, &["Joy", "Kid"]);
    let mut joy = s.member();
    approve(&mut joy, &link(&ask_to_link(&s, &key, "joy")), &[]);
    api(&s, &key, "DELETE /v1/treadmill", json!(null));

    let again = start(
        &s,
        "Kitchen treadmill",
        &["scott", "Joy ", "Kid", "Kid ", "New"],
    );
    let page = scott.get(&link(&again));
    let chosen: Vec<_> = page
        .body
        .split(" selected>")
        .skip(1)
        .map(|rest| rest.split('<').next().unwrap())
        .collect();
    assert_eq!(
        chosen,
        [
            "Me",
            "Same as Joy",
            "Same as Kid",
            "New person, no phone",
            "New person, no phone"
        ]
    );
    // Sent as it stands, her runs reach her and nobody else.
    let values: Vec<_> = page
        .body
        .split("\" selected>")
        .map(|before| before.rsplit('"').next().unwrap().to_owned())
        .collect();
    let names: Vec<_> = (0..5).map(|i| format!("person{i}")).collect();
    let form: Vec<_> = names
        .iter()
        .map(String::as_str)
        .zip(values.iter().map(String::as_str))
        .collect();
    assert_eq!(approve(&mut scott, &link(&again), &form).status, 303);
    let a = send_runs(
        &s,
        again.text("key"),
        "joy ",
        json!([run(1, &ago(1), 1200.0, 1.0)]),
    );
    assert_eq!(a.status, 200, "{}", a.json);
    assert!(joy.get("/runs").body.contains("1.00 mi"));
    // Scott, Joy, Kid, and the second Kid and New.
    assert_eq!(s.count("members"), 5);
    // The manager may open the runs of those three only.
    assert_eq!(
        scott
            .get("/household")
            .body
            .matches("See their runs")
            .count(),
        3
    );
}

#[test]
fn someone_who_left_comes_back_by_linking_again() {
    let s = Server::start();
    let mut scott = s.owner();
    let key = treadmill(&s, &mut scott, &["Joy"]);
    let mut joy = s.member();
    approve(&mut joy, &link(&ask_to_link(&s, &key, "joy")), &[]);
    let page = joy.get("/household").body;
    let id = page
        .split("remove?person=")
        .nth(1)
        .unwrap()
        .split('"')
        .next()
        .unwrap();
    let csrf = joy
        .get(&format!("/household/people/remove?person={id}"))
        .csrf();
    assert_eq!(
        joy.post(
            "/household/people/remove",
            &[("csrf", &csrf), ("person", id)]
        )
        .status,
        303
    );
    assert_eq!(states(&send_people(&s, &key, &["Joy"])), ["removed"]);

    let back = ask_to_link(&s, &key, "joy");
    assert_eq!(back.status, 201, "{}", back.json);
    let page = joy.get(&link(&back)).body;
    assert!(
        page.contains("Joy") && page.contains("Kitchen treadmill"),
        "{page}"
    );
    assert_eq!(approve(&mut joy, &link(&back), &[]).status, 303);
    assert_eq!(state(&s, &key, &back), "done");
    assert_eq!(states(&send_people(&s, &key, &["Joy"])), ["linked"]);
    assert_eq!((s.count("profiles"), s.count("members")), (2, 2));
}

#[test]
fn a_household_made_by_mistake_can_be_closed() {
    let s = Server::start();
    let mut b = s.owner();
    let key = treadmill(&s, &mut b, &["Kid"]);
    add_runs(&s, "Kid", 3);
    let mut joy = s.member();
    // Not while a treadmill still sends runs there, and not by someone else.
    assert!(!b.get("/household").body.contains("/household/close"));
    assert_eq!(b.get("/household/close").status, 404);
    let csrf = b.get("/account").csrf();
    assert_eq!(b.post("/household/close", &[("csrf", &csrf)]).status, 404);
    api(&s, &key, "DELETE /v1/treadmill", json!(null));
    assert_eq!(joy.get("/household/close").status, 404);
    let csrf = joy.get("/account").csrf();
    assert_eq!(joy.post("/household/close", &[("csrf", &csrf)]).status, 404);

    assert!(b.get("/household").body.contains("/household/close"));
    let page = b.get("/household/close");
    assert!(
        page.body.contains("3 runs") && page.body.contains("Kid"),
        "{}",
        page.body
    );
    assert_eq!(
        b.post("/household/close", &[("csrf", &page.csrf())])
            .location,
        "/household"
    );
    assert!(b.get("/household").body.contains("not in a household yet"));
    assert_eq!(
        (s.count("households"), s.count("runs"), s.count("profiles")),
        (0, 0, 2)
    );
}

#[test]
fn an_odd_run_never_breaks_a_page() {
    let s = Server::start();
    let mut b = s.owner();
    let pairing = start(&s, "T", &["Scott"]);
    approve(
        &mut b,
        &link(&pairing),
        &[("household", "Home"), ("person0", "me")],
    );
    let deep = format!("{}{}", "[".repeat(3000), "]".repeat(3000));
    let mut odd = run(1, &ago(0), 1e-300, 1.0).to_string();
    odd.insert_str(1, &format!("\"extra\":{deep},"));
    let body = format!("{{\"local_id\":\"scott\",\"runs\":[{odd}]}}");
    let a = call(
        &s,
        "192.0.2.1",
        Some(pairing.text("key")),
        "POST /v1/runs",
        &body,
    );
    assert_eq!(a.status, 200, "{}", a.json);
    assert_eq!(b.get("/").status, 200);
    if a.json["saved"] != json!([]) {
        let page = b.get(&format!("/runs/{}", run_id(1)));
        assert_eq!(page.status, 200);
        assert!(!page.body.contains("Average speed"), "{}", page.body);
    }
}

#[test]
fn another_households_account_sees_nothing() {
    let s = Server::start();
    let mut scott = s.owner();
    let key = treadmill(&s, &mut scott, &["Kid"]);
    send_runs(&s, &key, "kid", json!([run(1, &ago(1), 600.0, 1.0)]));
    let kid = profile(&s, "Kid");
    let treadmill_id: String = s
        .db()
        .query_row("SELECT id FROM treadmills", [], |r| r.get(0))
        .unwrap();
    let pages = [
        format!("/?person={kid}"),
        format!("/runs?person={kid}"),
        format!("/runs/{}?person={kid}", run_id(1)),
        format!("/household/people/remove?person={kid}"),
        format!("/household/treadmills/remove?treadmill={treadmill_id}"),
    ];
    for path in &pages {
        assert_eq!(scott.get(path).status, 200, "{path}");
        assert_ne!(s.browser().get(path).status, 404, "{path}");
        assert!(!s.browser().get(path).body.contains("Kid"), "{path}");
    }
    let mut joy = s.member();
    // First with no household, then running their own, then as an ordinary member of this one.
    for step in 0..3 {
        if step == 1 {
            treadmill(&s, &mut joy, &["Hers"]);
        }
        if step == 2 {
            s.db().execute("DELETE FROM households WHERE id NOT IN (SELECT managed_by FROM profiles WHERE name = 'Kid')", []).unwrap();
            add_member(&s, "joy@example.com");
        }
        for path in &pages {
            assert_eq!(joy.get(path).status, 404, "{step} {path}");
        }
        assert_eq!(joy.get(&format!("/runs/{}", run_id(1))).status, 404);
        assert_eq!(joy.get("/household").body.contains("Kid"), step == 2);
        assert!(!joy.get("/").body.contains("Kid"));
        let csrf = joy.get("/account").csrf();
        let form = [
            ("csrf", &*csrf),
            ("person", &kid),
            ("treadmill", &treadmill_id),
        ];
        for path in ["/household/people/remove", "/household/treadmills/remove"] {
            assert_eq!(joy.post(path, &form).status, 404, "{step} {path}");
        }
    }
    assert_eq!(states(&send_people(&s, &key, &["Kid"])), ["member"]);
}

#[test]
fn another_households_key_reaches_nobody_here() {
    let s = Server::start();
    let key = treadmill(&s, &mut s.owner(), &["Kid"]);
    let theirs = treadmill(&s, &mut s.member(), &["Hers"]);
    send_runs(&s, &key, "kid", json!([run(1, &ago(1), 600.0, 1.0)]));
    let a = send_runs(&s, &theirs, "kid", json!([run(2, &ago(1), 600.0, 1.0)]));
    assert_eq!((a.status, a.text("error")), (404, "unknown"));
    // The same name and id there is another person.
    let sent = send_people(&s, &theirs, &["Kid"]);
    assert_eq!(
        (states(&sent), &sent.json["people"][0]["runs"]),
        (vec!["member"], &json!(0))
    );
    api(&s, &theirs, "DELETE /v1/treadmill", json!(null));
    assert_eq!(send_people(&s, &key, &["Kid"]).json["people"][0]["runs"], 1);
}

#[test]
fn someone_can_leave_a_household_but_the_one_who_runs_it_cannot() {
    let s = Server::start();
    let mut scott = s.owner();
    let key = treadmill(&s, &mut scott, &["Joy"]);
    let mut joy = s.member();
    approve(&mut joy, &link(&ask_to_link(&s, &key, "joy")), &[]);
    send_runs(&s, &key, "joy", json!([run(1, &ago(1), 600.0, 1.0)]));
    let id = |email: &str| -> String {
        let sql =
            "SELECT p.id FROM profiles p JOIN accounts a ON a.id = p.account_id WHERE email = ?1";
        s.db().query_row(sql, [email], |r| r.get(0)).unwrap()
    };
    let (me, her) = (id(OWNER), id("joy@example.com"));
    // Her runs are hers alone, though he runs the household.
    for path in ["/", "/runs", &format!("/runs/{}", run_id(1))] {
        assert_eq!(
            scott.get(&format!("{path}?person={her}")).status,
            404,
            "{path}"
        );
    }
    assert_eq!(
        scott
            .get(&format!("/household/people/remove?person={me}"))
            .status,
        404
    );
    let csrf = scott.get("/account").csrf();
    let form = [("csrf", &*csrf), ("person", &me)];
    assert_eq!(scott.post("/household/people/remove", &form).status, 404);
    let page = joy.get(&format!("/household/people/remove?person={her}"));
    assert!(page.body.contains("keep your runs"));
    let form = [("csrf", &*page.csrf()), ("person", &her)];
    assert_eq!(joy.post("/household/people/remove", &form).status, 303);
    assert!(joy.get("/household").body.contains("not in a household"));
    assert_eq!(states(&send_people(&s, &key, &["Joy"])), ["removed"]);
    assert_eq!(joy.get(&format!("/runs/{}", run_id(1))).status, 200);
}

#[test]
fn names_from_a_tablet_are_escaped() {
    let s = Server::start();
    let mut b = s.owner();
    let evil = "<script>x</script>";
    let pairing = start(&s, evil, &[evil]);
    let path = link(&pairing);
    let mut pages = vec![b.get(&path).body];
    approve(&mut b, &path, &[("household", evil), ("person0", "new")]);
    let mut odd = run(1, &ago(1), 600.0, 1.0);
    odd["program_name"] = json!(evil);
    odd["end_reason"] = json!(evil);
    send_runs(&s, pairing.text("key"), &evil.to_lowercase(), json!([odd]));
    let person = profile(&s, evil);
    let ask = ask_to_link(&s, pairing.text("key"), evil);
    for path in [
        path,
        link(&ask),
        "/household".into(),
        format!("/?person={person}"),
        format!("/runs?person={person}"),
        format!("/runs/{}?person={person}", run_id(1)),
        format!("/household/people/remove?person={person}"),
    ] {
        pages.push(b.get(&path).body);
    }
    for page in pages {
        assert!(!page.contains("<script"), "{page}");
        assert!(page.contains("&#60;script&#62;"), "{page}");
    }
}

/// The shape of a value: field names, and one example of what lists hold.
fn shape(v: &Value) -> Value {
    match v {
        Value::Object(o) => o.iter().map(|(k, v)| (k.clone(), shape(v))).collect(),
        Value::Array(a) => a.first().map_or(json!([]), |v| json!([shape(v)])),
        Value::String(_) => json!("text"),
        Value::Number(_) => json!("number"),
        other => json!(other.is_boolean()),
    }
}

#[test]
fn every_contract_example_is_accepted() {
    let contract: Value = serde_json::from_str(CONTRACT).unwrap();
    let s = Server::start();
    let mut b = s.owner();
    let ask = |name: &str, key: Option<&str>, path_id: &str| {
        let example = &contract[name];
        let what = example["call"].as_str().unwrap().replace("{id}", path_id);
        let a = call(&s, "192.0.2.1", key, &what, &example["send"].to_string());
        assert_eq!(json!(a.status), example["status"], "{name}: {}", a.json);
        assert_eq!(shape(&a.json), shape(&example["get"]), "{name}");
        a
    };
    let pairing = ask("start_treadmill", None, "");
    let key = Some(pairing.text("key"));
    assert_eq!(
        ask("poll", key, pairing.text("id")).json,
        contract["poll"]["get"]
    );
    let form = [("household", "Home"), ("person0", "me"), ("person1", "new")];
    approve(&mut b, &link(&pairing), &form);
    ask("people", key, "");
    assert_eq!(ask("runs", key, "").json, contract["runs"]["get"]);
    ask("start_phone", key, "");
    ask("leave", key, "");
}
