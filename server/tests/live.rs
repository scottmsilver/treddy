//! Runs the real binary on a random port and talks to it the way browsers do.

use std::collections::HashMap;
use std::io::{BufRead, BufReader};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex, mpsc};
use std::time::Duration;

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
        let start = self.get("/auth/start");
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
fn logs_never_contain_the_token_or_email() {
    let s = Server::start();
    s.owner().get("/account");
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
    for private in [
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
