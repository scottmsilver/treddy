//! Environment-variable configuration and validation for `treddy-sync`.

use std::fmt;
use std::net::SocketAddr;
use std::path::PathBuf;

use url::{Host, Url};

use crate::accounts::normalize_email;
use crate::handoff::HandoffConfig;

/// Holds secrets, so it deliberately has no `Debug`.
pub struct Config {
    pub public_base_url: String,
    pub handoff: HandoffConfig,
    pub db_path: PathBuf,
    pub backup_dir: PathBuf,
    pub backup_keep_days: usize,
    pub owner_email: String,
    pub listen_addr: SocketAddr,
}

#[derive(Debug, PartialEq)]
pub struct ConfigError {
    pub name: &'static str,
    pub problem: &'static str,
}

impl fmt::Display for ConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} {}", self.name, self.problem)
    }
}

impl Config {
    pub fn from_env(get: impl Fn(&str) -> Option<String>) -> Result<Config, ConfigError> {
        let var = |name: &'static str| {
            get(name)
                .map(|v| v.trim().to_owned())
                .filter(|v| !v.is_empty())
                .ok_or(ConfigError {
                    name,
                    problem: "is not set",
                })
        };
        let bad = |name, problem| ConfigError { name, problem };

        let slug = var("BROKER_APP_SLUG")?;
        if !slug
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
        {
            return Err(bad("BROKER_APP_SLUG", "may only hold a-z, 0-9 and -"));
        }
        let secret = var("BROKER_HANDOFF_SECRET")?;
        if secret.len() < 32 {
            return Err(bad(
                "BROKER_HANDOFF_SECRET",
                "must be at least 32 characters",
            ));
        }
        let backup_keep_days = match var("BACKUP_KEEP_DAYS") {
            Err(_) => 3,
            Ok(days) => days
                .parse()
                .ok()
                .filter(|days| (1..=365).contains(days))
                .ok_or(bad("BACKUP_KEEP_DAYS", "must be a number from 1 to 365"))?,
        };
        Ok(Config {
            public_base_url: origin("PUBLIC_BASE_URL", var("PUBLIC_BASE_URL")?)?,
            handoff: HandoffConfig {
                issuer: origin("BROKER_URL", var("BROKER_URL")?)?,
                audience: slug,
                secret,
            },
            db_path: var("DB_PATH")?.into(),
            backup_dir: var("BACKUP_DIR")?.into(),
            backup_keep_days,
            owner_email: normalize_email(&var("OWNER_EMAIL")?)
                .ok_or(bad("OWNER_EMAIL", "is not an email address"))?,
            listen_addr: var("LISTEN_ADDR")?
                .parse()
                .map_err(|_| bad("LISTEN_ADDR", "must look like 0.0.0.0:8080"))?,
        })
    }
}

/// Both URLs are compared byte for byte (with `Origin` and `iss`), so only a bare origin will do.
fn origin(name: &'static str, value: String) -> Result<String, ConfigError> {
    let problem = "must be https://host with nothing after it (http only for this computer)";
    let url = Url::parse(&value).map_err(|_| ConfigError { name, problem })?;
    let loopback = match url.host() {
        Some(Host::Domain(host)) => host == "localhost",
        Some(Host::Ipv4(ip)) => ip.is_loopback(),
        Some(Host::Ipv6(ip)) => ip.is_loopback(),
        None => false,
    };
    let allowed = url.scheme() == "https" || (url.scheme() == "http" && loopback);
    if allowed && url.origin().ascii_serialization() == value {
        Ok(value)
    } else {
        Err(ConfigError { name, problem })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn env(changes: &[(&str, Option<&str>)]) -> Result<Config, ConfigError> {
        let mut vars = vec![
            ("PUBLIC_BASE_URL", "https://sync.example"),
            ("BROKER_URL", "https://broker.example"),
            ("BROKER_APP_SLUG", "treddy-sync"),
            ("BROKER_HANDOFF_SECRET", "0123456789abcdef0123456789abcdef"),
            ("DB_PATH", "/data/treddy.db"),
            ("BACKUP_DIR", "/data/backups"),
            ("OWNER_EMAIL", " Owner@Example.com "),
            ("LISTEN_ADDR", "127.0.0.1:8080"),
        ];
        for (name, value) in changes {
            vars.retain(|(n, _)| n != name);
            if let Some(value) = value {
                vars.push((name, value));
            }
        }
        Config::from_env(|name| {
            vars.iter()
                .find(|(n, _)| *n == name)
                .map(|(_, v)| v.to_string())
        })
    }

    fn error(name: &str, value: Option<&str>) -> ConfigError {
        env(&[(name, value)])
            .err()
            .unwrap_or_else(|| panic!("{name}={value:?} was accepted"))
    }

    #[test]
    fn a_complete_environment_is_accepted() {
        let config = env(&[]).ok().unwrap();
        assert_eq!(config.owner_email, "owner@example.com");
        assert_eq!(config.backup_keep_days, 3);
        assert_eq!(config.handoff.issuer, "https://broker.example");
    }

    #[test]
    fn missing_variable_is_named_without_its_value() {
        for name in [
            "PUBLIC_BASE_URL",
            "BROKER_URL",
            "BROKER_APP_SLUG",
            "BROKER_HANDOFF_SECRET",
            "DB_PATH",
            "BACKUP_DIR",
            "OWNER_EMAIL",
            "LISTEN_ADDR",
        ] {
            assert_eq!(error(name, None).name, name);
            assert_eq!(error(name, Some("  ")).name, name);
        }
        for (name, value) in [
            ("BROKER_HANDOFF_SECRET", "hunter2"),
            ("OWNER_EMAIL", "hunter2"),
            ("LISTEN_ADDR", "hunter2"),
            ("BACKUP_KEEP_DAYS", "0"),
            ("BROKER_APP_SLUG", "Hunter2 app"),
        ] {
            let error = error(name, Some(value));
            assert_eq!(error.name, name);
            assert!(!error.to_string().contains(value));
        }
    }

    #[test]
    fn http_base_url_is_refused_except_loopback() {
        for name in ["PUBLIC_BASE_URL", "BROKER_URL"] {
            for bad in [
                "http://sync.example",
                "http://127.0.0.1.example",
                "https://sync.example/",
                "https://sync.example/path",
                "https://user@sync.example",
                "ftp://localhost",
                "sync.example",
            ] {
                assert_eq!(error(name, Some(bad)).name, name, "{bad}");
            }
            for good in ["http://127.0.0.1:8080", "http://localhost:8080"] {
                assert!(env(&[(name, Some(good))]).is_ok(), "{good}");
            }
        }
    }

    #[test]
    fn short_handoff_secret_is_refused() {
        let short = "x".repeat(31);
        assert_eq!(
            error("BROKER_HANDOFF_SECRET", Some(&short)).name,
            "BROKER_HANDOFF_SECRET"
        );
    }
}
