#![forbid(unsafe_code)]

use serde::Deserialize;
use std::{env, fs, net::Ipv4Addr, path::PathBuf};
use tracing::Level;
use visioncore_common::CoreError;
use visioncore_api::PrivacyPolicy;

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Config {
    server: ServerConfig,
    #[serde(default)]
    privacy: PrivacyConfig,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct ServerConfig {
    host: Ipv4Addr,
    port: u16,
}

#[derive(Debug, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct PrivacyConfig {
    exclude_password_fields: bool,
    exclude_sensitive_windows: bool,
    sensitive_window_title_patterns: Vec<String>,
    persist_screen_frames: bool,
    external_upload_enabled: bool,
    redact_sensitive_values: bool,
}

impl Default for PrivacyConfig {
    fn default() -> Self {
        Self {
            exclude_password_fields: true,
            exclude_sensitive_windows: true,
            sensitive_window_title_patterns: vec![
                "password".to_owned(),
                "private".to_owned(),
                "incognito".to_owned(),
                "confidential".to_owned(),
                "secret".to_owned(),
            ],
            persist_screen_frames: false,
            external_upload_enabled: false,
            redact_sensitive_values: true,
        }
    }
}

impl Config {
    fn parse(source: &str) -> Result<Self, CoreError> {
        let config: Self = toml::from_str(source)
            .map_err(|_| CoreError::InvalidConfiguration("configuration is invalid".to_owned()))?;
        if !config.server.host.is_loopback() {
            return Err(CoreError::InvalidConfiguration(
                "server.host must be an IPv4 loopback address".to_owned(),
            ));
        }
        if config.server.port == 0 {
            return Err(CoreError::InvalidConfiguration(
                "server.port must be between 1 and 65535".to_owned(),
            ));
        }
        if !config.privacy.exclude_password_fields
            || config.privacy.persist_screen_frames
            || config.privacy.external_upload_enabled
            || !config.privacy.redact_sensitive_values
            || config.privacy.sensitive_window_title_patterns.len() > 32
            || config
                .privacy
                .sensitive_window_title_patterns
                .iter()
                .any(|pattern| pattern.is_empty() || pattern.len() > 128)
        {
            return Err(CoreError::InvalidConfiguration(
                "privacy settings violate enforced safety requirements".to_owned(),
            ));
        }
        Ok(config)
    }

    fn privacy_policy(&self) -> PrivacyPolicy {
        PrivacyPolicy {
            exclude_sensitive_windows: self.privacy.exclude_sensitive_windows,
            sensitive_window_title_patterns: self
                .privacy
                .sensitive_window_title_patterns
                .clone(),
        }
    }
}

fn load_config() -> Result<Config, Box<dyn std::error::Error + Send + Sync>> {
    let path = env::var_os("VISIONCORE_CONFIG")
        .map(PathBuf::from)
        .unwrap_or_else(|| PathBuf::from("config/default.toml"));
    let source = fs::read_to_string(&path)?;
    Ok(Config::parse(&source)?)
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    tracing_subscriber::fmt()
        .with_max_level(Level::INFO)
        .try_init()?;

    let config = load_config()?;
    let privacy_policy = config.privacy_policy();
    tracing::info!(
        host = %config.server.host,
        port = config.server.port,
        exclude_sensitive_windows = privacy_policy.exclude_sensitive_windows,
        "configuration validated; service is not started in this stage"
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn accepts_loopback_configuration() {
        let config = Config::parse("[server]\nhost = '127.0.0.1'\nport = 8765\n").unwrap();
        assert_eq!(config.server.host, Ipv4Addr::LOCALHOST);
        assert_eq!(config.server.port, 8765);
        assert!(config.privacy.exclude_password_fields);
        assert!(config.privacy.exclude_sensitive_windows);
        assert!(!config.privacy.persist_screen_frames);
        assert!(!config.privacy.external_upload_enabled);
        assert!(config.privacy.redact_sensitive_values);
        assert_eq!(
            config.privacy_policy().sensitive_window_title_patterns,
            config.privacy.sensitive_window_title_patterns
        );
    }

    #[test]
    fn rejects_non_loopback_bind_addresses() {
        assert!(Config::parse("[server]\nhost = '0.0.0.0'\nport = 8765\n").is_err());
    }

    #[test]
    fn rejects_zero_port() {
        assert!(Config::parse("[server]\nhost = '127.0.0.1'\nport = 0\n").is_err());
    }

    #[test]
    fn rejects_unknown_configuration_keys() {
        assert!(Config::parse(
            "[server]\nhost = '127.0.0.1'\nport = 8765\nunknown = true\n"
        )
        .is_err());
    }

    #[test]
    fn rejects_persistence_upload_and_unredacted_privacy_options() {
        for privacy in [
            "persist_screen_frames = true",
            "external_upload_enabled = true",
            "exclude_password_fields = false",
            "redact_sensitive_values = false",
        ] {
            let source = format!("[server]\nhost = '127.0.0.1'\nport = 8765\n[privacy]\n{privacy}\n");
            assert!(Config::parse(&source).is_err());
        }
    }

    #[test]
    fn accepts_configured_sensitive_window_patterns() {
        let config = Config::parse(
            "[server]\nhost = '127.0.0.1'\nport = 8765\n[privacy]\nsensitive_window_title_patterns = ['private', 'account']\n",
        )
        .unwrap();
        assert_eq!(
            config.privacy_policy().sensitive_window_title_patterns,
            vec!["private", "account"]
        );
    }

    #[test]
    fn checked_in_default_configuration_enforces_privacy_defaults() {
        let config = Config::parse(include_str!("../../../config/default.toml")).unwrap();
        assert!(config.privacy.exclude_password_fields);
        assert!(config.privacy.exclude_sensitive_windows);
        assert!(!config.privacy.persist_screen_frames);
        assert!(!config.privacy.external_upload_enabled);
        assert!(config.privacy.redact_sensitive_values);
    }
}
