//! Who may come in: invites, accounts and browser sessions.

use base64::{Engine, engine::general_purpose::URL_SAFE_NO_PAD};
use rusqlite::{Connection, OptionalExtension, Row, Transaction, params};
use sha2::{Digest, Sha256};

use crate::db::Result;
use crate::handoff::Identity;
use crate::households;

const DAY_S: i64 = 86_400;
const SESSION_S: i64 = 30 * DAY_S;
const MAX_NAME_CHARS: usize = 40;

#[derive(Clone, Debug, PartialEq)]
pub struct Account {
    pub id: String,
    pub email: String,
    pub display_name: String,
    pub owner: bool,
}

pub enum SignIn {
    Known(Account),
    Invited,
    NotInvited,
    Replayed,
}

/// Lowercased and trimmed, or `None` if it isn't shaped like an address.
pub fn normalize_email(raw: &str) -> Option<String> {
    let email = raw.trim().to_ascii_lowercase();
    let (local, domain) = email.split_once('@')?;
    let ok = email.len() <= 320
        && !local.is_empty()
        && email.bytes().all(|b| b.is_ascii_graphic())
        && !domain.contains('@')
        && domain.split('.').count() >= 2
        && domain.split('.').all(|label| !label.is_empty());
    ok.then_some(email)
}

/// 1 to 40 characters, or `None`.
pub fn valid_name(raw: &str) -> Option<String> {
    let name = raw.trim();
    let ok =
        (1..=MAX_NAME_CHARS).contains(&name.chars().count()) && !name.chars().any(char::is_control);
    ok.then(|| name.to_owned())
}

/// For a name nobody here can correct, such as one typed on a tablet, which has no limit.
pub fn shortened_name(raw: &str) -> String {
    let short: String = raw
        .trim()
        .chars()
        .filter(|c| !c.is_control())
        .take(MAX_NAME_CHARS)
        .collect();
    valid_name(&short).unwrap_or_else(|| "No name".to_owned())
}

/// 256 random bits, safe in a cookie, URL or form.
pub fn random_token() -> String {
    let mut bytes = [0u8; 32];
    getrandom::fill(&mut bytes).expect("the system has no randomness");
    URL_SAFE_NO_PAD.encode(bytes)
}

pub fn hash(secret: &str) -> Vec<u8> {
    Sha256::digest(secret).to_vec()
}

fn account(r: &Row) -> rusqlite::Result<Account> {
    Ok(Account {
        id: r.get("id")?,
        email: r.get("email")?,
        display_name: r.get("display_name")?,
        owner: r.get::<_, String>("role")? == "owner",
    })
}

fn find_by_sub(c: &Connection, sub: &str) -> Result<Option<Account>> {
    Ok(c.query_row(
        "SELECT * FROM accounts WHERE google_sub = ?1",
        [sub],
        account,
    )
    .optional()?)
}

fn owner(c: &Connection) -> Result<Option<Account>> {
    Ok(
        c.query_row("SELECT * FROM accounts WHERE role = 'owner'", [], account)
            .optional()?,
    )
}

/// The name to give in "who can see your data".
pub fn run_by(c: &Connection) -> Result<String> {
    Ok(owner(c)?.map_or("its owner".to_owned(), |o| o.display_name))
}

pub fn accounts(c: &Connection) -> Result<Vec<Account>> {
    let mut q = c.prepare("SELECT * FROM accounts ORDER BY created_at, id")?;
    Ok(q.query_map([], account)?.collect::<rusqlite::Result<_>>()?)
}

// --- Invites ---

/// Until the owner has signed in once, their address is always invited.
pub fn ensure_owner_invite(t: &Transaction, owner_email: &str, now: i64) -> Result<()> {
    if owner(t)?.is_none() {
        add_invite(t, owner_email, None, now)?;
    }
    Ok(())
}

/// False if that address is already invited or already has an account.
pub fn add_invite(t: &Transaction, email: &str, by: Option<&str>, now: i64) -> Result<bool> {
    let added = t.execute(
        "INSERT INTO invites (email, invited_by, created_at) SELECT ?1, ?2, ?3
         WHERE NOT EXISTS (SELECT 1 FROM accounts WHERE email = ?1)
         ON CONFLICT DO NOTHING",
        params![email, by, now],
    )?;
    Ok(added == 1)
}

pub fn remove_invite(t: &Transaction, email: &str) -> Result<()> {
    t.execute(
        "DELETE FROM invites WHERE email = ?1 AND accepted_at IS NULL",
        [email],
    )?;
    Ok(())
}

pub fn waiting_invites(c: &Connection) -> Result<Vec<String>> {
    let mut q = c.prepare(
        "SELECT email FROM invites WHERE accepted_at IS NULL ORDER BY created_at, email",
    )?;
    Ok(q.query_map([], |r| r.get(0))?
        .collect::<rusqlite::Result<_>>()?)
}

fn is_waiting(c: &Connection, email: &str) -> Result<bool> {
    Ok(c.query_row(
        "SELECT 1 FROM invites WHERE email = ?1 AND accepted_at IS NULL",
        [email],
        |_| Ok(()),
    )
    .optional()?
    .is_some())
}

// --- Signing in ---

/// Uses up the broker's token and says what this person may do next.
pub fn sign_in(t: &Transaction, who: &Identity, now: i64) -> Result<SignIn> {
    t.execute("DELETE FROM used_jti WHERE expires_at < ?1", [now])?;
    let fresh = t.execute(
        "INSERT INTO used_jti (jti, expires_at) VALUES (?1, ?2) ON CONFLICT DO NOTHING",
        params![who.jti, who.exp],
    )?;
    if fresh == 0 {
        return Ok(SignIn::Replayed);
    }
    if let Some(mut account) = find_by_sub(t, &who.sub)? {
        // Google's subject is the person. Their address can change.
        t.execute(
            "UPDATE accounts SET email = ?1 WHERE id = ?2",
            [&who.email, &account.id],
        )?;
        remove_invite(t, &who.email)?;
        account.email.clone_from(&who.email);
        return Ok(SignIn::Known(account));
    }
    Ok(if is_waiting(t, &who.email)? {
        SignIn::Invited
    } else {
        SignIn::NotInvited
    })
}

pub enum Accepted {
    Joined(Account),
    /// The form was sent twice. Only a fresh sign-in may open another session.
    AlreadyJoined,
    /// The invite has gone since they signed in.
    NoInvite,
}

pub fn accept_invite(
    t: &Transaction,
    sub: &str,
    email: &str,
    name: &str,
    owner_email: &str,
    now: i64,
) -> Result<Accepted> {
    if find_by_sub(t, sub)?.is_some() {
        return Ok(Accepted::AlreadyJoined);
    }
    if !is_waiting(t, email)? {
        return Ok(Accepted::NoInvite);
    }
    let is_owner = is_owner_to_be(t, email, owner_email)?;
    let account = Account {
        id: uuid::Uuid::new_v4().to_string(),
        email: email.to_owned(),
        display_name: name.to_owned(),
        owner: is_owner,
    };
    t.execute(
        "INSERT INTO accounts
           (id, google_sub, email, display_name, role, created_at, disclosure_accepted_at)
         VALUES (?1, ?2, ?3, ?4, ?5, ?6, ?7)",
        params![
            account.id,
            sub,
            email,
            name,
            if is_owner { "owner" } else { "member" },
            now,
            (!is_owner).then_some(now),
        ],
    )?;
    households::add_profile_for_account(t, &account.id, now)?;
    t.execute(
        "UPDATE invites SET accepted_at = ?1 WHERE email = ?2",
        params![now, email],
    )?;
    Ok(Accepted::Joined(account))
}

pub fn is_owner_to_be(c: &Connection, email: &str, owner_email: &str) -> Result<bool> {
    Ok(email == owner_email && owner(c)?.is_none())
}

pub fn rename(t: &Transaction, account_id: &str, name: &str) -> Result<()> {
    t.execute(
        "UPDATE accounts SET display_name = ?1 WHERE id = ?2",
        [name, account_id],
    )?;
    Ok(())
}

// --- Sessions ---

/// Returns the secret for the cookie. Only its hash is kept.
pub fn create_session(t: &Transaction, account_id: &str, now: i64) -> Result<String> {
    t.execute("DELETE FROM web_sessions WHERE expires_at <= ?1", [now])?;
    let secret = random_token();
    t.execute(
        "INSERT INTO web_sessions (id_hash, account_id, csrf, created_at, expires_at)
         VALUES (?1, ?2, ?3, ?4, ?5)",
        params![
            hash(&secret),
            account_id,
            random_token(),
            now,
            now + SESSION_S
        ],
    )?;
    Ok(secret)
}

/// The browser is about to forget its old session, so the server ends it too.
pub fn replace_session(
    t: &Transaction,
    old: Option<&str>,
    account_id: &str,
    now: i64,
) -> Result<String> {
    if let Some(old) = old {
        end_session(t, old)?;
    }
    create_session(t, account_id, now)
}

pub struct Session {
    pub account: Account,
    pub csrf: String,
    expires_at: i64,
}

impl Session {
    /// Sliding expiry, written at most once a day.
    pub fn needs_extending(&self, now: i64) -> bool {
        self.expires_at < now + SESSION_S - DAY_S
    }
}

pub fn session(c: &Connection, secret: &str, now: i64) -> Result<Option<Session>> {
    Ok(c.query_row(
        "SELECT a.*, s.csrf, s.expires_at FROM web_sessions s JOIN accounts a ON a.id = s.account_id
         WHERE s.id_hash = ?1 AND s.expires_at > ?2",
        params![hash(secret), now],
        |r| {
            Ok(Session {
                account: account(r)?,
                csrf: r.get("csrf")?,
                expires_at: r.get("expires_at")?,
            })
        },
    )
    .optional()?)
}

pub fn extend_session(t: &Transaction, secret: &str, now: i64) -> Result<()> {
    t.execute(
        "UPDATE web_sessions SET expires_at = ?1 WHERE id_hash = ?2",
        params![now + SESSION_S, hash(secret)],
    )?;
    Ok(())
}

pub fn end_session(t: &Transaction, secret: &str) -> Result<()> {
    t.execute(
        "DELETE FROM web_sessions WHERE id_hash = ?1",
        [hash(secret)],
    )?;
    Ok(())
}

/// For a lost phone or laptop. False if nobody has that address.
pub fn end_all_sessions(t: &Transaction, email: &str) -> Result<bool> {
    let known = t
        .query_row("SELECT 1 FROM accounts WHERE email = ?1", [email], |_| {
            Ok(())
        })
        .optional()?
        .is_some();
    t.execute(
        "DELETE FROM web_sessions WHERE account_id IN (SELECT id FROM accounts WHERE email = ?1)",
        [email],
    )?;
    Ok(known)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::db::Db;

    fn join(t: &Transaction) -> Account {
        match accept_invite(t, "g", "a@b.c", "A", "a@b.c", 0) {
            Ok(Accepted::Joined(account)) => account,
            _ => panic!("couldn't join"),
        }
    }

    #[test]
    fn sessions_expire_after_30_idle_days() {
        let dir = tempfile::tempdir().unwrap();
        let db = Db::open(&dir.path().join("t.db")).unwrap();
        let secret = db
            .write(|t| {
                ensure_owner_invite(t, "a@b.c", 0)?;
                create_session(t, &join(t).id, 0)
            })
            .unwrap();
        let at = |now| db.read(|c| session(c, &secret, now)).unwrap();
        assert!(!at(DAY_S - 1).unwrap().needs_extending(DAY_S - 1));
        assert!(at(29 * DAY_S).unwrap().needs_extending(29 * DAY_S));
        assert!(at(30 * DAY_S).is_none());
        db.write(|t| extend_session(t, &secret, 29 * DAY_S))
            .unwrap();
        assert!(at(58 * DAY_S).is_some());
        assert!(at(59 * DAY_S).is_none());
    }

    #[test]
    fn an_address_with_an_account_is_never_also_waiting() {
        let dir = tempfile::tempdir().unwrap();
        let db = Db::open(&dir.path().join("t.db")).unwrap();
        db.write(|t| {
            ensure_owner_invite(t, "a@b.c", 0)?;
            join(t);
            add_invite(t, "new@b.c", None, 0)?;
            let who = Identity {
                sub: "g".into(),
                email: "new@b.c".into(),
                jti: "j".into(),
                exp: 9,
            };
            assert!(matches!(sign_in(t, &who, 0)?, SignIn::Known(_)));
            assert!(waiting_invites(t)?.is_empty());
            assert!(!add_invite(t, "new@b.c", None, 0)?);
            assert!(waiting_invites(t)?.is_empty());
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn emails_are_checked_for_shape() {
        for bad in [
            "", "a", "@b.c", "a@b", "a@b.", "a@.c", "a b@c.d", "a@b@c.d", "é@b.c",
        ] {
            assert_eq!(normalize_email(bad), None, "{bad}");
        }
        assert_eq!(normalize_email(" A.b+c@D.Co ").unwrap(), "a.b+c@d.co");
    }
}
