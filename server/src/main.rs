//! `treddy-sync` — the Treddy sync server CLI and HTTP daemon.
//!
//! Runs the Axum web server (`serve`) plus operator subcommands for invites,
//! forced sign-out, SQLite backups, and restore verification.
//!
//! ## Module map
//!
//! - [`config`]: environment-variable parsing and validation ([`config::Config`]).
//! - [`db`]: WAL-mode SQLite wrapper with dedicated writer/reader connections and migrations.
//! - [`accounts`]: invites, accounts, and browser sessions.
//! - [`handoff`]: identity-broker one-minute sign-in token verification.
//! - [`cookies`]: short-lived signed cookies for pre-session auth flows.
//! - [`backup`]: daily SQLite backup creation, retention, and restore check.
//! - [`web`]: Axum router, request guards, auth endpoints, pages, and owner admin UI.

mod accounts;
mod backup;
mod config;
mod cookies;
mod db;
mod handoff;
mod households;
mod pairing;
mod runs;
mod web;

use std::net::SocketAddr;
use std::path::Path;
use std::process::ExitCode;
use std::sync::Arc;
use std::time::Duration;

use config::Config;
use db::Db;
use tokio::signal::unix::{SignalKind, signal};

const USAGE: &str = "usage: treddy-sync [serve | admin invite <email> | admin sign-out <email> | backup | restore-check <file>]";
const SHUTDOWN_GRACE: Duration = Duration::from_secs(10);

pub fn now() -> i64 {
    time::OffsetDateTime::now_utc().unix_timestamp()
}

fn main() -> ExitCode {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let args: Vec<&str> = args.iter().map(String::as_str).collect();
    let result = match args[..] {
        [] | ["serve"] => load().and_then(serve),
        ["admin", "invite", email] => load().and_then(|c| invite(&c, email)),
        ["admin", "sign-out", email] => load().and_then(|c| sign_out(&c, email)),
        ["backup"] => load().and_then(|c| back_up(&c)),
        ["restore-check", file] => restore_check(file),
        _ => Err(USAGE.into()),
    };
    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(e) => {
            eprintln!("treddy-sync: {e}");
            ExitCode::FAILURE
        }
    }
}

fn load() -> Result<Config, String> {
    Config::from_env(|name| std::env::var(name).ok()).map_err(|e| e.to_string())
}

fn open(config: &Config) -> Result<Db, String> {
    let db = Db::open(&config.db_path).map_err(|e| e.to_string())?;
    db.write(|t| accounts::ensure_owner_invite(t, &config.owner_email, now()))
        .map_err(|e| e.to_string())?;
    Ok(db)
}

fn invite(config: &Config, email: &str) -> Result<(), String> {
    let email =
        accounts::normalize_email(email).ok_or("that doesn't look like an email address")?;
    let added = open(config)?
        .write(|t| accounts::add_invite(t, &email, None, now()))
        .map_err(|e| e.to_string())?;
    println!("{}", if added { "invited" } else { "already invited" });
    Ok(())
}

fn sign_out(config: &Config, email: &str) -> Result<(), String> {
    let email =
        accounts::normalize_email(email).ok_or("that doesn't look like an email address")?;
    let known = open(config)?
        .write(|t| accounts::end_all_sessions(t, &email))
        .map_err(|e| e.to_string())?;
    if !known {
        return Err("nobody has that address".into());
    }
    println!("signed out everywhere");
    Ok(())
}

fn back_up(config: &Config) -> Result<(), String> {
    // Never `open`, which would set up a new database where one has gone missing.
    std::fs::metadata(&config.db_path).map_err(|e| format!("no database to back up: {e}"))?;
    let db = Db::open(&config.db_path).map_err(|e| e.to_string())?;
    let bytes = backup::run_and_record(&db, &config.backup_dir, config.backup_keep_days, now())
        .map_err(|e| e.to_string())?;
    println!("backed up {bytes} bytes");
    Ok(())
}

fn restore_check(file: &str) -> Result<(), String> {
    let rows = backup::check(Path::new(file)).map_err(|e| e.to_string())?;
    println!("integrity ok");
    for (table, count) in rows {
        println!("{table} {count}");
    }
    Ok(())
}

fn serve(config: Config) -> Result<(), String> {
    let runtime = tokio::runtime::Runtime::new().map_err(|e| e.to_string())?;
    let result = runtime.block_on(run(config));
    // A long backup can't hold up a deploy either. The next one clears what it leaves.
    runtime.shutdown_timeout(SHUTDOWN_GRACE);
    result
}

async fn run(config: Config) -> Result<(), String> {
    tracing_subscriber::fmt().json().init();
    // Watch for signals before saying we're up, or an early stop would skip the clean shutdown.
    let mut term = signal(SignalKind::terminate()).map_err(|e| e.to_string())?;
    let mut int = signal(SignalKind::interrupt()).map_err(|e| e.to_string())?;
    let db = Arc::new(open(&config)?);
    let listener = tokio::net::TcpListener::bind(config.listen_addr)
        .await
        .map_err(|e| format!("can't listen: {e}"))?;
    let addr = listener.local_addr().map_err(|e| e.to_string())?;
    tracing::info!(listening = %addr, version = web::VERSION);

    tokio::spawn(backup::keep_backing_up(
        db.clone(),
        config.backup_dir.clone(),
        config.backup_keep_days,
    ));
    let app = web::router(web::AppState::new(config, db))
        .into_make_service_with_connect_info::<SocketAddr>();
    let (stopping, stopped) = tokio::sync::oneshot::channel();
    let server = axum::serve(listener, app).with_graceful_shutdown(async move {
        tokio::select! {
            _ = term.recv() => {}
            _ = int.recv() => {}
        }
        let _ = stopping.send(());
    });
    tokio::select! {
        done = server => done.map_err(|e| e.to_string()),
        // A client that never finishes can't hold up a deploy.
        () = async { let _ = stopped.await; tokio::time::sleep(SHUTDOWN_GRACE).await } => Ok(()),
    }
}
