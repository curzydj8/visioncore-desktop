#![forbid(unsafe_code)]

use serde::Deserialize;
use std::{
    collections::BTreeMap,
    env, fs,
    net::{IpAddr, Ipv4Addr, SocketAddr},
    path::PathBuf,
    sync::Arc,
    time::Duration,
};
use tokio::sync::watch;
use tracing::Level;
use visioncore_api::{
    ApiState, PrivacyPolicy, bind_loopback, control_channel, is_allowed_bind_ip, router,
};
use visioncore_common::CoreError;
use visioncore_runtime::{
    LatestFrameQueue, RuntimeControlSignals, RuntimeMetrics, run_control_worker, run_x11_capture,
};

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
        if !is_allowed_bind_ip(IpAddr::V4(config.server.host)) {
            return Err(CoreError::InvalidConfiguration(
                "server.host must be an IPv4 loopback or Tailscale address".to_owned(),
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

fn required_token() -> Result<String, Box<dyn std::error::Error + Send + Sync>> {
    let token = env::var("VISIONCORE_TOKEN").map_err(|_| "VISIONCORE_TOKEN is required")?;
    if token.len() < 32 {
        return Err("VISIONCORE_TOKEN must be at least 32 bytes".into());
    }
    Ok(token)
}

async fn shutdown_signal(stop_tx: watch::Sender<bool>) {
    #[cfg(unix)]
    {
        use tokio::signal::unix::{SignalKind, signal};
        match signal(SignalKind::terminate()) {
            Ok(mut terminate) => {
                tokio::select! {
                    _ = tokio::signal::ctrl_c() => {}
                    _ = terminate.recv() => {}
                }
            }
            Err(_) => {
                let _ = tokio::signal::ctrl_c().await;
            }
        }
    }
    #[cfg(not(unix))]
    {
        let _ = tokio::signal::ctrl_c().await;
    }
    let _ = stop_tx.send(true);
}

#[tokio::main]
async fn main() -> Result<(), Box<dyn std::error::Error + Send + Sync>> {
    tracing_subscriber::fmt()
        .with_max_level(Level::INFO)
        .try_init()?;

    let config = load_config()?;
    let token = required_token()?;
    let (control_tx, control_rx) = control_channel();
    let state = ApiState::new_with_privacy(token, control_tx, config.privacy_policy())
        .map_err(|error| format!("could not initialize API state: {error:?}"))?;

    let latest_frames = Arc::new(LatestFrameQueue::default());
    let metrics = Arc::new(RuntimeMetrics::default());
    let signals = RuntimeControlSignals::new();
    let (stop_tx, stop_rx) = watch::channel(false);

    let control_task = tokio::spawn(run_control_worker(
        control_rx,
        signals.clone(),
        latest_frames.clone(),
        stop_rx.clone(),
    ));

    let capture_enabled = env::var_os("DISPLAY").is_some();
    let (_fps_tx, fps_rx) = watch::channel(15_u32);
    let capture_task = if capture_enabled {
        Some(tokio::spawn(run_x11_capture(
            latest_frames.clone(),
            metrics.clone(),
            None,
            0,
            fps_rx,
            signals.subscribe_paused(),
            stop_rx.clone(),
        )))
    } else {
        tracing::warn!("DISPLAY is unset; running in headless degraded mode");
        None
    };

    {
        let mut components = BTreeMap::new();
        components.insert("api".to_owned(), "ready".to_owned());
        components.insert("capture".to_owned(),
            if capture_enabled { "running" } else { "unavailable" }.to_owned());
        components.insert("accessibility".to_owned(), "not_started".to_owned());
        components.insert("vision".to_owned(), "not_started".to_owned());
        components.insert("ocr".to_owned(), "not_started".to_owned());
        state.set_health(if capture_enabled { "ready" } else { "degraded" }, components).await;
    }
    let metrics_state = state.clone();
    let metrics_runtime = metrics.clone();
    let mut metrics_stop = stop_rx.clone();
    let metrics_task = tokio::spawn(async move {
        loop {
            tokio::select! {
                _ = tokio::time::sleep(Duration::from_secs(2)) => {
                    let (captured, replaced) = metrics_runtime.frame_counters();
                    metrics_state.set_metrics(captured, replaced).await;
                    let mut components = BTreeMap::new();
                    components.insert("api".to_owned(), "ready".to_owned());
                    components.insert("capture".to_owned(),
                        if capture_enabled { "running" } else { "unavailable" }.to_owned());
                    components.insert("accessibility".to_owned(), "not_started".to_owned());
                    components.insert("vision".to_owned(), "not_started".to_owned());
                    components.insert("ocr".to_owned(), "not_started".to_owned());
                    metrics_state.set_health(
                        if capture_enabled { "ready" } else { "degraded" }, components).await;
                }
                changed = metrics_stop.changed() => {
                    if changed.is_err() || *metrics_stop.borrow() { break; }
                }
            }
        }
    });

    // Always retain loopback for local tooling. A configured Tailscale
    // address adds a second, tailnet-only listener on the same port.
    let mut addresses = vec![SocketAddr::new(
        IpAddr::V4(Ipv4Addr::LOCALHOST),
        config.server.port,
    )];
    let configured = SocketAddr::new(IpAddr::V4(config.server.host), config.server.port);
    if !addresses.contains(&configured) {
        addresses.push(configured);
    }
    let mut listeners = Vec::with_capacity(addresses.len());
    for address in &addresses {
        listeners.push(bind_loopback(*address).await?);
    }
    tracing::info!(?addresses, capture_enabled, "VisionCore service listening");
    let (serve_stop_tx, serve_stop_rx) = watch::channel(false);
    let mut serve_tasks = Vec::with_capacity(listeners.len());
    for listener in listeners {
        let mut stop = serve_stop_rx.clone();
        let app = router(state.clone());
        serve_tasks.push(tokio::spawn(async move {
            axum::serve(listener, app)
                .with_graceful_shutdown(async move {
                    let _ = stop.changed().await;
                })
                .await
        }));
    }
    tokio::select! {
        _ = shutdown_signal(stop_tx.clone()) => {}
        result = async {
            for task in &mut serve_tasks {
                match task.await {
                    Ok(Ok(())) => {}
                    Ok(Err(error)) => return Err(error),
                    Err(error) => return Err(std::io::Error::other(error)),
                }
            }
            Ok::<(), std::io::Error>(())
        } => {
            let _ = serve_stop_tx.send(true);
            let _ = stop_tx.send(true);
            return result.map_err(Into::into);
        }
    }
    let _ = serve_stop_tx.send(true);
    let mut serve_result = Ok(());
    for task in serve_tasks {
        match tokio::time::timeout(Duration::from_secs(5), task).await {
            Ok(Ok(result)) => {
                if serve_result.is_ok() {
                    serve_result = result;
                }
            }
            Ok(Err(error)) => {
                if serve_result.is_ok() {
                    serve_result = Err(std::io::Error::other(error));
                }
            }
            Err(_) => {
                if serve_result.is_ok() {
                    serve_result = Err(std::io::Error::new(
                        std::io::ErrorKind::TimedOut,
                        "API listener did not stop within five seconds",
                    ));
                }
            }
        }
    }
    let _ = stop_tx.send(true);
    let _ = tokio::time::timeout(Duration::from_secs(5), metrics_task).await;
    let _ = tokio::time::timeout(Duration::from_secs(5), control_task).await;
    if let Some(task) = capture_task {
        match tokio::time::timeout(Duration::from_secs(5), task).await {
            Ok(Ok(Err(error))) => tracing::warn!(%error, "capture worker ended with error"),
            Ok(Err(error)) => tracing::warn!(%error, "capture worker panicked"),
            Err(_) => tracing::warn!("capture worker did not stop within five seconds"),
            Ok(Ok(Ok(()))) => {}
        }
    }
    serve_result?;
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
        assert!(Config::parse("[server]\nhost = '192.168.1.10'\nport = 8765\n").is_err());
        assert!(Config::parse("[server]\nhost = '100.100.0.1'\nport = 8766\n").is_ok());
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
