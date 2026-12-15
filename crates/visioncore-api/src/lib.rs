#![forbid(unsafe_code)]

use axum::{
    Json, Router,
    body::Body,
    extract::{
        FromRequestParts, Query, State,
        ws::{Message, WebSocket, WebSocketUpgrade},
    },
    http::{HeaderValue, Request, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::{get, post},
};
use chrono::Local;
use futures_util::{SinkExt, StreamExt};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::{
    collections::{BTreeMap, HashMap, HashSet, VecDeque},
    net::{IpAddr, SocketAddr},
    sync::Arc,
    time::Duration,
};
use subtle::ConstantTimeEq;
use tokio::{
    net::TcpListener,
    sync::{RwLock, Semaphore, broadcast, mpsc, oneshot},
    time::{interval, timeout},
};
use visioncore_accessibility::{AtspiClient, AtspiSnapshot};
use visioncore_capture::X11Capture;
use visioncore_common::{Bounds, DesktopObject, Display, Event, Frame, PixelFormat, Window};
use visioncore_ocr::OcrEngine;

const TOKEN_MIN_BYTES: usize = 32;
const TOKEN_MAX_BYTES: usize = 4096;
const MAX_QUERY_BYTES: usize = 2048;
const MAX_SNAPSHOT_OBJECTS: usize = 10_000;
const MAX_SNAPSHOT_WINDOWS: usize = 1_000;
const MAX_SNAPSHOT_DISPLAYS: usize = 32;
const MAX_WS_MESSAGE_BYTES: usize = 16 * 1024;
const MAX_EVENT_HISTORY: usize = 10_000;
const MAX_EVENT_PAGE: usize = 1000;
const WS_BROADCAST_CAPACITY: usize = 128;
const MAX_WS_CONNECTIONS: usize = 32;
const WS_SEND_TIMEOUT: Duration = Duration::from_secs(5);
const WS_RESUME_TIMEOUT: Duration = Duration::from_secs(5);
const WS_HEARTBEAT: Duration = Duration::from_secs(30);
const MAX_SCREEN_PIXELS: u64 = 16_777_216;
const MAX_SCREEN_PNG_BYTES: usize = 64 * 1024 * 1024;
const MAX_ACCESSIBILITY_ELEMENTS: usize = 800;
const MAX_REDACTION_ELEMENTS: usize = 4096;
const MAX_ACCESSIBILITY_DEPTH: usize = 32;
const MAX_SENSITIVE_WINDOW_PATTERNS: usize = 32;
const MAX_SENSITIVE_WINDOW_PATTERN_BYTES: usize = 128;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ControlFailure {
    Unavailable,
    Rejected,
}

pub enum ControlCommand {
    Pause(oneshot::Sender<Result<(), ControlFailure>>),
    Resume(oneshot::Sender<Result<(), ControlFailure>>),
    ClearCache(oneshot::Sender<Result<(), ControlFailure>>),
}

#[derive(Clone)]
pub struct ApiState {
    token: Arc<Vec<u8>>,
    data: Arc<RwLock<ApiData>>,
    desktop: Arc<DesktopSource>,
    privacy: Arc<PrivacyPolicy>,
    events: broadcast::Sender<Event>,
    control: mpsc::Sender<ControlCommand>,
    ws_slots: Arc<Semaphore>,
}

#[derive(Debug)]
struct ApiData {
    health_status: String,
    component_health: BTreeMap<String, String>,
    metrics: Metrics,
    displays: Vec<Display>,
    windows: Vec<Window>,
    objects: BTreeMap<String, DesktopObject>,
    events: VecDeque<Event>,
    snapshot_version: u64,
    paused: bool,
    sensitive_window_bounds: Vec<Bounds>,
    excluded_object_ids: HashSet<String>,
}

#[derive(Debug, Clone)]
pub struct PrivacyPolicy {
    pub exclude_sensitive_windows: bool,
    pub sensitive_window_title_patterns: Vec<String>,
}

impl Default for PrivacyPolicy {
    fn default() -> Self {
        Self {
            exclude_sensitive_windows: true,
            sensitive_window_title_patterns: vec![
                "password".to_owned(),
                "private".to_owned(),
                "incognito".to_owned(),
                "confidential".to_owned(),
                "secret".to_owned(),
            ],
        }
    }
}

impl PrivacyPolicy {
    fn validate(mut self) -> Result<Self, ApiError> {
        if self.sensitive_window_title_patterns.len() > MAX_SENSITIVE_WINDOW_PATTERNS
            || self.sensitive_window_title_patterns.iter().any(|pattern| {
                pattern.is_empty() || pattern.len() > MAX_SENSITIVE_WINDOW_PATTERN_BYTES
            })
        {
            return Err(ApiError::bad_request("INVALID_PRIVACY_CONFIGURATION"));
        }
        self.sensitive_window_title_patterns = self
            .sensitive_window_title_patterns
            .into_iter()
            .map(|pattern| pattern.to_lowercase())
            .collect();
        Ok(self)
    }

    fn excludes_window(&self, title: Option<&str>) -> bool {
        self.exclude_sensitive_windows
            && title.is_some_and(|title| {
                let title = title.to_lowercase();
                self.sensitive_window_title_patterns
                    .iter()
                    .any(|pattern| title.contains(pattern))
            })
    }
}

#[derive(Clone)]
struct DesktopSource {
    ocr_language: String,
}

impl Default for DesktopSource {
    fn default() -> Self {
        Self {
            ocr_language: "chi_sim+eng".to_owned(),
        }
    }
}

impl DesktopSource {
    fn accessibility_snapshot(&self, max_elements: usize) -> Result<AtspiSnapshot, ()> {
        let client = AtspiClient::connect().map_err(|_| ())?;
        client
            .snapshot(max_elements, MAX_ACCESSIBILITY_DEPTH)
            .map_err(|_| ())
    }

    fn redacted_frame(
        &self,
        sensitive_window_bounds: Vec<Bounds>,
    ) -> Result<Frame, ApiError> {
        let (mut frame, origin_x, origin_y) = capture_desktop_frame()?;
        let snapshot = self
            .accessibility_snapshot(MAX_REDACTION_ELEMENTS)
            .map_err(|_| {
                ApiError::new(
                    StatusCode::SERVICE_UNAVAILABLE,
                    "ACCESSIBILITY_UNAVAILABLE",
                )
            })?;
        if !snapshot.available {
            return Err(ApiError::new(
                StatusCode::SERVICE_UNAVAILABLE,
                "ACCESSIBILITY_UNAVAILABLE",
            ));
        }
        if snapshot.truncated {
            return Err(ApiError::new(
                StatusCode::SERVICE_UNAVAILABLE,
                "ACCESSIBILITY_INCOMPLETE",
            ));
        }
        if !snapshot.issues.is_empty() {
            return Err(ApiError::new(
                StatusCode::SERVICE_UNAVAILABLE,
                "ACCESSIBILITY_SCAN_ERRORS",
            ));
        }
        let mut sensitive_bounds = snapshot
            .elements
            .iter()
            .filter(|element| element.sensitive)
            .map(|element| {
                element
                    .bounds
                    .clone()
                    .ok_or_else(|| {
                    ApiError::new(
                        StatusCode::SERVICE_UNAVAILABLE,
                        "SENSITIVE_REGION_UNBOUNDED",
                    )
                })
            })
            .collect::<Result<Vec<_>, _>>()?;
        sensitive_bounds.extend(sensitive_window_bounds);
        mask_sensitive_bounds(&mut frame, origin_x, origin_y, sensitive_bounds.iter())?;
        Ok(frame)
    }
}

#[derive(Debug, Clone, Serialize)]
struct Metrics {
    frames_captured: u64,
    frames_replaced: u64,
    tracked_objects: usize,
    event_sequence: u64,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct PageQuery {
    limit: Option<usize>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct EventsQuery {
    after: Option<u64>,
    limit: Option<usize>,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct ElementsQuery {
    max: Option<usize>,
}

#[derive(Debug, Deserialize)]
struct ResumeRequest {
    last_sequence: u64,
}

#[derive(Debug, Clone, Copy)]
enum ControlOperation {
    Pause,
    Resume,
    ClearCache,
}

#[derive(Debug)]
pub struct ApiError {
    status: StatusCode,
    code: &'static str,
}

impl ApiError {
    fn new(status: StatusCode, code: &'static str) -> Self {
        Self { status, code }
    }

    fn bad_request(code: &'static str) -> Self {
        Self::new(StatusCode::BAD_REQUEST, code)
    }

    fn unavailable() -> Self {
        Self::new(StatusCode::SERVICE_UNAVAILABLE, "RUNTIME_UNAVAILABLE")
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        (
            self.status,
            Json(timestamped(json!({"error": self.code}))),
        )
            .into_response()
    }
}

impl ApiState {
    pub fn new(
        token: impl Into<Vec<u8>>,
        control: mpsc::Sender<ControlCommand>,
    ) -> Result<Self, ApiError> {
        Self::new_with_privacy(token, control, PrivacyPolicy::default())
    }

    pub fn new_with_privacy(
        token: impl Into<Vec<u8>>,
        control: mpsc::Sender<ControlCommand>,
        privacy: PrivacyPolicy,
    ) -> Result<Self, ApiError> {
        let token = token.into();
        if !(TOKEN_MIN_BYTES..=TOKEN_MAX_BYTES).contains(&token.len()) {
            return Err(ApiError::bad_request("INVALID_API_TOKEN_CONFIGURATION"));
        }
        let privacy = privacy.validate()?;
        let (events, _) = broadcast::channel(WS_BROADCAST_CAPACITY);
        let mut component_health = BTreeMap::new();
        component_health.insert("api".to_owned(), "ready".to_owned());
        component_health.insert("capture".to_owned(), "not_started".to_owned());
        component_health.insert("accessibility".to_owned(), "not_started".to_owned());
        component_health.insert("vision".to_owned(), "not_started".to_owned());
        component_health.insert("ocr".to_owned(), "not_started".to_owned());
        Ok(Self {
            token: Arc::new(token),
            data: Arc::new(RwLock::new(ApiData {
                health_status: "starting".to_owned(),
                component_health,
                metrics: Metrics {
                    frames_captured: 0,
                    frames_replaced: 0,
                    tracked_objects: 0,
                    event_sequence: 0,
                },
                displays: Vec::new(),
                windows: Vec::new(),
                objects: BTreeMap::new(),
                events: VecDeque::new(),
                snapshot_version: 0,
                paused: false,
                sensitive_window_bounds: Vec::new(),
                excluded_object_ids: HashSet::new(),
            })),
            desktop: Arc::new(DesktopSource::default()),
            privacy: Arc::new(privacy),
            events,
            control,
            ws_slots: Arc::new(Semaphore::new(MAX_WS_CONNECTIONS)),
        })
    }

    pub async fn replace_desktop_state(
        &self,
        displays: Vec<Display>,
        windows: Vec<Window>,
        objects: Vec<DesktopObject>,
    ) -> Result<u64, ApiError> {
        if displays.len() > MAX_SNAPSHOT_DISPLAYS
            || windows.len() > MAX_SNAPSHOT_WINDOWS
            || objects.len() > MAX_SNAPSHOT_OBJECTS
        {
            return Err(ApiError::new(
                StatusCode::PAYLOAD_TOO_LARGE,
                "SNAPSHOT_LIMIT_EXCEEDED",
            ));
        }
        ensure_unique(displays.iter().map(|item| item.display_id.as_str()))?;
        ensure_unique(windows.iter().map(|item| item.window_id.as_str()))?;
        ensure_unique(objects.iter().map(|item| item.object_id.as_str()))?;
        if windows.iter().any(|window| {
            window.window_id.len() > 1024
                || window.title.as_ref().is_some_and(|title| title.len() > 2048)
        }) || objects.iter().any(|object| {
            object.object_id.len() > 1024
                || object
                    .name
                    .as_ref()
                    .is_some_and(|name| name.len() > 2048)
                || object.text.as_ref().is_some_and(|text| text.len() > 4096)
        }) {
            return Err(ApiError::bad_request("SNAPSHOT_FIELD_TOO_LARGE"));
        }
        let excluded_window_ids = windows
            .iter()
            .filter(|window| self.privacy.excludes_window(window.title.as_deref()))
            .map(|window| window.window_id.clone())
            .collect::<HashSet<_>>();
        let sensitive_window_bounds = windows
            .iter()
            .filter(|window| excluded_window_ids.contains(&window.window_id))
            .map(|window| window.bounds.clone())
            .collect();
        let mut excluded_object_ids = objects
            .iter()
            .filter(|object| {
                object
                    .window_id
                    .as_deref()
                    .is_some_and(|window_id| excluded_window_ids.contains(window_id))
            })
            .map(|object| object.object_id.clone())
            .collect::<HashSet<_>>();
        let mut children_by_parent: HashMap<String, Vec<String>> = HashMap::new();
        for object in &objects {
            if let Some(parent_id) = &object.parent_id {
                children_by_parent
                    .entry(parent_id.clone())
                    .or_default()
                    .push(object.object_id.clone());
            }
        }
        let mut pending = excluded_object_ids.iter().cloned().collect::<VecDeque<_>>();
        while let Some(parent_id) = pending.pop_front() {
            if let Some(children) = children_by_parent.get(&parent_id) {
                for child_id in children {
                    if excluded_object_ids.insert(child_id.clone()) {
                        pending.push_back(child_id.clone());
                    }
                }
            }
        }
        let windows = windows
            .into_iter()
            .filter(|window| !excluded_window_ids.contains(&window.window_id))
            .collect();
        let mut data = self.data.write().await;
        data.displays = displays;
        data.windows = windows;
        data.objects = objects
            .into_iter()
            .filter(|object| {
                !excluded_object_ids.contains(&object.object_id)
                    && !object
                        .parent_id
                        .as_ref()
                        .is_some_and(|parent_id| excluded_object_ids.contains(parent_id))
            })
            .map(|object| (object.object_id.clone(), object))
            .collect();
        data.sensitive_window_bounds = sensitive_window_bounds;
        data.excluded_object_ids = excluded_object_ids;
        let excluded_object_ids = data.excluded_object_ids.clone();
        data.events.retain(|event| {
            !event
                .object_id
                .as_ref()
                .is_some_and(|object_id| excluded_object_ids.contains(object_id))
        });
        data.metrics.tracked_objects = data.objects.len();
        data.snapshot_version = data.snapshot_version.saturating_add(1);
        Ok(data.snapshot_version)
    }

    pub async fn set_health(
        &self,
        status: impl Into<String>,
        components: BTreeMap<String, String>,
    ) {
        let mut data = self.data.write().await;
        data.health_status = status.into();
        data.component_health = components;
    }

    pub async fn set_metrics(&self, frames_captured: u64, frames_replaced: u64) {
        let mut data = self.data.write().await;
        data.metrics.frames_captured = frames_captured;
        data.metrics.frames_replaced = frames_replaced;
    }

    pub async fn publish_event(&self, event: Event) -> Result<(), ApiError> {
        let mut data = self.data.write().await;
        let last_sequence = data.metrics.event_sequence;
        if event.sequence <= last_sequence {
            return Err(ApiError::new(
                StatusCode::CONFLICT,
                "EVENT_SEQUENCE_NOT_MONOTONIC",
            ));
        }
        data.metrics.event_sequence = event.sequence;
        if event
            .object_id
            .as_ref()
            .is_some_and(|object_id| data.excluded_object_ids.contains(object_id))
        {
            return Ok(());
        }
        data.events.push_back(event.clone());
        while data.events.len() > MAX_EVENT_HISTORY {
            data.events.pop_front();
        }
        drop(data);
        match self.events.send(event) {
            Ok(_) | Err(broadcast::error::SendError(_)) => Ok(()),
        }
    }
}

fn ensure_unique<'a>(ids: impl Iterator<Item = &'a str>) -> Result<(), ApiError> {
    let mut seen = HashSet::new();
    if ids.into_iter().all(|id| !id.is_empty() && seen.insert(id)) {
        Ok(())
    } else {
        Err(ApiError::bad_request("DUPLICATE_OR_EMPTY_ID"))
    }
}

pub fn control_channel() -> (
    mpsc::Sender<ControlCommand>,
    mpsc::Receiver<ControlCommand>,
) {
    mpsc::channel(32)
}

pub fn router(state: ApiState) -> Router {
    Router::new()
        .route("/health", get(health))
        .route("/windows", get(windows))
        .route("/screen/text", get(screen_text))
        .route("/elements", get(elements))
        .route("/snapshot", get(snapshot))
        .route("/screen.png", get(screen_image))
        .route("/api/v1/health", get(health))
        .route("/api/v1/metrics", get(metrics))
        .route("/api/v1/displays", get(displays))
        .route("/api/v1/desktop/snapshot", get(snapshot))
        .route("/api/v1/windows", get(windows))
        .route("/api/v1/windows/active", get(active_window))
        .route("/api/v1/objects", get(objects))
        .route("/api/v1/objects/{id}", get(object_detail))
        .route("/api/v1/objects/{id}/history", get(object_history))
        .route("/api/v1/events", get(events_route))
        .route("/api/v1/control/pause", post(pause))
        .route("/api/v1/control/resume", post(resume))
        .route("/api/v1/control/clear-cache", post(clear_cache))
        .fallback(not_found)
        .layer(middleware::from_fn_with_state(
            state.clone(),
            authenticate,
        ))
        .with_state(state)
}

/// Loopback and the Tailscale CGNAT range (100.64.0.0/10) are the only
/// permitted bind addresses. This deliberately excludes LAN and public
/// interfaces while allowing token-authenticated tailnet access.
pub fn is_allowed_bind_ip(ip: IpAddr) -> bool {
    match ip {
        IpAddr::V4(ip) => {
            ip.is_loopback() || (ip.octets()[0] == 100 && (64..128).contains(&ip.octets()[1]))
        }
        IpAddr::V6(ip) => ip.is_loopback(),
    }
}

pub async fn bind_loopback(address: SocketAddr) -> std::io::Result<TcpListener> {
    if !is_allowed_bind_ip(address.ip()) {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            "API listener must use a loopback or Tailscale address",
        ));
    }
    TcpListener::bind(address).await
}

pub async fn serve_on(address: SocketAddr, state: ApiState) -> std::io::Result<()> {
    let listener = bind_loopback(address).await?;
    serve(listener, state).await
}

async fn serve(listener: TcpListener, state: ApiState) -> std::io::Result<()> {
    let address = listener.local_addr()?;
    if !is_allowed_bind_ip(address.ip()) {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            "API listener must use a loopback or Tailscale address",
        ));
    }
    axum::serve(listener, router(state))
        .await
        .map_err(std::io::Error::other)
}

async fn authenticate(
    State(state): State<ApiState>,
    request: Request<Body>,
    next: Next,
) -> Response {
    if request.uri().to_string().len() > MAX_QUERY_BYTES {
        return ApiError::new(StatusCode::URI_TOO_LONG, "REQUEST_URI_TOO_LONG").into_response();
    }
    if request
        .headers()
        .get(axum::http::header::CONTENT_LENGTH)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.parse::<usize>().ok())
        .is_some_and(|length| length > 0)
        || request
            .headers()
            .contains_key(axum::http::header::TRANSFER_ENCODING)
    {
        return ApiError::new(StatusCode::PAYLOAD_TOO_LARGE, "REQUEST_BODY_TOO_LARGE")
            .into_response();
    }

    let authorized = request
        .headers()
        .get(axum::http::header::AUTHORIZATION)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.strip_prefix("Bearer "))
        .is_some_and(|supplied| {
            state
                .token
                .as_slice()
                .ct_eq(supplied.as_bytes())
                .unwrap_u8()
                == 1
        });
    if !authorized {
        let mut response = ApiError::new(StatusCode::UNAUTHORIZED, "UNAUTHORIZED").into_response();
        response.headers_mut().insert(
            axum::http::header::WWW_AUTHENTICATE,
            HeaderValue::from_static("Bearer"),
        );
        return response;
    }
    next.run(request).await
}

async fn health(State(state): State<ApiState>) -> Json<Value> {
    let data = state.data.read().await;
    Json(timestamped(json!({
        "status": data.health_status,
        "components": data.component_health,
        "paused": data.paused,
        "snapshot_version": data.snapshot_version,
        "event_sequence": data.metrics.event_sequence,
    })))
}

async fn metrics(State(state): State<ApiState>) -> Json<Value> {
    let data = state.data.read().await;
    Json(timestamped(json!({"metrics": data.metrics})))
}

async fn displays(State(state): State<ApiState>) -> Json<Value> {
    let data = state.data.read().await;
    Json(timestamped(json!({"displays": data.displays})))
}

async fn windows(State(state): State<ApiState>) -> Json<Value> {
    let data = state.data.read().await;
    Json(timestamped(json!({"windows": data.windows})))
}

async fn active_window(State(state): State<ApiState>) -> Result<Json<Value>, ApiError> {
    let data = state.data.read().await;
    let active = data.windows.iter().find(|window| window.is_active);
    match active {
        Some(window) => Ok(Json(timestamped(json!({"window": window})))),
        None => Err(ApiError::new(StatusCode::NOT_FOUND, "ACTIVE_WINDOW_NOT_FOUND")),
    }
}

async fn snapshot(State(state): State<ApiState>) -> Json<Value> {
    let data = state.data.read().await;
    Json(timestamped(json!({
        "snapshot_version": data.snapshot_version,
        "displays": data.displays,
        "windows": data.windows,
        "objects": data.objects.values().collect::<Vec<_>>(),
    })))
}

async fn objects(
    State(state): State<ApiState>,
    query: Result<Query<PageQuery>, axum::extract::rejection::QueryRejection>,
) -> Result<Json<Value>, ApiError> {
    let Query(query) = query.map_err(|_| ApiError::bad_request("INVALID_QUERY"))?;
    let limit = page_limit(query.limit)?;
    let data = state.data.read().await;
    Ok(Json(timestamped(json!({
        "objects": data.objects.values().take(limit).collect::<Vec<_>>(),
        "snapshot_version": data.snapshot_version,
    }))))
}

async fn object_detail(
    State(state): State<ApiState>,
    path: Result<axum::extract::Path<String>, axum::extract::rejection::PathRejection>,
) -> Result<Json<Value>, ApiError> {
    let axum::extract::Path(id) =
        path.map_err(|_| ApiError::bad_request("INVALID_OBJECT_ID"))?;
    let data = state.data.read().await;
    data.objects
        .get(&id)
        .map(|object| Json(timestamped(json!({"object": object}))))
        .ok_or_else(|| ApiError::new(StatusCode::NOT_FOUND, "OBJECT_NOT_FOUND"))
}

async fn object_history(
    State(state): State<ApiState>,
    path: Result<axum::extract::Path<String>, axum::extract::rejection::PathRejection>,
    query: Result<Query<EventsQuery>, axum::extract::rejection::QueryRejection>,
) -> Result<Json<Value>, ApiError> {
    let axum::extract::Path(id) =
        path.map_err(|_| ApiError::bad_request("INVALID_OBJECT_ID"))?;
    let Query(query) = query.map_err(|_| ApiError::bad_request("INVALID_QUERY"))?;
    let limit = page_limit(query.limit)?;
    let after = query.after.unwrap_or_default();
    let data = state.data.read().await;
    let history: Vec<&Event> = data
        .events
        .iter()
        .filter(|event| event.object_id.as_deref() == Some(id.as_str()))
        .filter(|event| event.sequence > after)
        .take(limit)
        .collect();
    if history.is_empty() && !data.objects.contains_key(&id) {
        return Err(ApiError::new(StatusCode::NOT_FOUND, "OBJECT_NOT_FOUND"));
    }
    Ok(Json(timestamped(json!({"events": history, "after": after}))))
}

async fn events_route(
    State(state): State<ApiState>,
    request: Request<Body>,
) -> Response {
    let query = match parse_events_query(request.uri().query()) {
        Ok(query) => query,
        Err(error) => return error.into_response(),
    };
    let is_websocket = request
        .headers()
        .get(axum::http::header::UPGRADE)
        .and_then(|value| value.to_str().ok())
        .is_some_and(|value| value.eq_ignore_ascii_case("websocket"));
    if is_websocket {
        let permit = state
            .ws_slots
            .clone()
            .try_acquire_owned()
            .map_err(|_| ApiError::unavailable());
        let permit = match permit {
            Ok(permit) => permit,
            Err(error) => return error.into_response(),
        };
        let (mut parts, _) = request.into_parts();
        let websocket = match WebSocketUpgrade::from_request_parts(&mut parts, &state).await {
            Ok(websocket) => websocket,
            Err(rejection) => return rejection.into_response(),
        };
        let query_after = query.after;
        let state_for_socket = state.clone();
        return websocket
            .max_message_size(MAX_WS_MESSAGE_BYTES)
            .max_frame_size(MAX_WS_MESSAGE_BYTES)
            .on_upgrade(move |socket| {
                websocket_session(socket, state_for_socket, query_after, permit)
            })
            .into_response();
    }
    let limit = match page_limit(query.limit) {
        Ok(limit) => limit,
        Err(error) => return error.into_response(),
    };
    let after = query.after.unwrap_or_default();
    let data = state.data.read().await;
    let events = match events_after(&data, after, limit) {
        Ok(events) => events,
        Err(error) => return error.into_response(),
    };
    Json(timestamped(json!({
        "events": events,
        "after": after,
        "latest_sequence": data.metrics.event_sequence,
    })))
    .into_response()
}

fn parse_events_query(query: Option<&str>) -> Result<EventsQuery, ApiError> {
    let mut parsed = EventsQuery {
        after: None,
        limit: None,
    };
    if let Some(query) = query {
        for field in query.split('&') {
            let (key, value) = field
                .split_once('=')
                .ok_or_else(|| ApiError::bad_request("INVALID_QUERY"))?;
            match key {
                "after" => {
                    parsed.after = Some(
                        value
                            .parse()
                            .map_err(|_| ApiError::bad_request("INVALID_SEQUENCE"))?,
                    );
                }
                "limit" => {
                    parsed.limit = Some(
                        value
                            .parse()
                            .map_err(|_| ApiError::bad_request("INVALID_PAGE_LIMIT"))?,
                    );
                }
                _ => return Err(ApiError::bad_request("UNKNOWN_QUERY_PARAMETER")),
            }
        }
    }
    Ok(parsed)
}

fn events_after(data: &ApiData, after: u64, limit: usize) -> Result<Vec<Event>, ApiError> {
    let latest = data.metrics.event_sequence;
    let oldest = data.events.front().map(|event| event.sequence);
    let expired = oldest.is_some_and(|oldest| after.saturating_add(1) < oldest);
    if after > latest || expired {
        return Err(ApiError::new(
            StatusCode::CONFLICT,
            "RESYNC_REQUIRED",
        ));
    }
    Ok(data
        .events
        .iter()
        .filter(|event| event.sequence > after)
        .take(limit)
        .cloned()
        .collect())
}

async fn websocket_session(
    socket: WebSocket,
    state: ApiState,
    query_after: Option<u64>,
    _permit: tokio::sync::OwnedSemaphorePermit,
) {
    let mut receiver = state.events.subscribe();
    let (mut sender, mut stream) = socket.split();
    let (snapshot_version, latest_sequence) = {
        let data = state.data.read().await;
        (data.snapshot_version, data.metrics.event_sequence)
    };
    if !send_ws_json(
        &mut sender,
        &json!({
            "type": "snapshot",
            "snapshot_version": snapshot_version,
            "latest_sequence": latest_sequence,
        }),
    )
    .await
    {
        return;
    }

    let fallback_sequence = query_after.unwrap_or(latest_sequence);
    let requested_sequence = match timeout(WS_RESUME_TIMEOUT, stream.next()).await {
        Ok(Some(Ok(Message::Text(text)))) => match serde_json::from_str::<ResumeRequest>(&text) {
            Ok(request) => request.last_sequence,
            Err(_) => {
                let _ = send_ws_json(
                    &mut sender,
                    &json!({"type": "error", "code": "INVALID_RESUME_REQUEST"}),
                )
                .await;
                return;
            }
        },
        Ok(Some(Ok(Message::Ping(payload)))) => {
            if sender.send(Message::Pong(payload)).await.is_err() {
                return;
            }
            fallback_sequence
        }
        Ok(Some(Ok(Message::Close(_)))) | Ok(None) | Ok(Some(Err(_))) => return,
        Ok(Some(Ok(_))) => {
            let _ = send_ws_json(
                &mut sender,
                &json!({"type": "error", "code": "INVALID_RESUME_REQUEST"}),
            )
            .await;
            return;
        }
        Err(_) => fallback_sequence,
    };

    let (replay, current_snapshot_version, current_latest_sequence) = {
        let data = state.data.read().await;
        (
            events_after(&data, requested_sequence, MAX_EVENT_HISTORY),
            data.snapshot_version,
            data.metrics.event_sequence,
        )
    };
    let mut delivered_sequence = requested_sequence;
    match replay {
        Ok(events) => {
            for event in events {
                delivered_sequence = event.sequence;
                if !send_ws_json(&mut sender, &event_payload(&event)).await {
                    return;
                }
            }
        }
        Err(_) => {
            let _ = send_ws_json(
                &mut sender,
                &json!({
                    "type": "resync_required",
                    "latest_sequence": current_latest_sequence,
                    "snapshot_version": current_snapshot_version,
                }),
            )
            .await;
            return;
        }
    }

    let mut heartbeat = interval(WS_HEARTBEAT);
    heartbeat.tick().await;
    loop {
        tokio::select! {
            message = receiver.recv() => {
                match message {
                    Ok(event) if event.sequence > delivered_sequence => {
                        delivered_sequence = event.sequence;
                        if !send_ws_json(&mut sender, &event_payload(&event)).await {
                            return;
                        }
                    }
                    Ok(_) => {}
                    Err(broadcast::error::RecvError::Lagged(_)) => {
                        let _ = send_ws_json(
                            &mut sender,
                            &json!({
                                "type": "resync_required",
                                "latest_sequence": current_latest_sequence,
                                "snapshot_version": current_snapshot_version,
                            }),
                        )
                        .await;
                        return;
                    }
                    Err(broadcast::error::RecvError::Closed) => return,
                }
            }
            incoming = stream.next() => {
                match incoming {
                    Some(Ok(Message::Ping(payload))) => {
                        if sender.send(Message::Pong(payload)).await.is_err() {
                            return;
                        }
                    }
                    Some(Ok(Message::Close(_))) | None | Some(Err(_)) => return,
                    Some(Ok(Message::Text(_))) | Some(Ok(Message::Binary(_))) => {
                        let _ = send_ws_json(
                            &mut sender,
                            &json!({"type": "error", "code": "UNEXPECTED_CLIENT_MESSAGE"}),
                        )
                        .await;
                        return;
                    }
                    Some(Ok(Message::Pong(_))) => {}
                }
            }
            _ = heartbeat.tick() => {
                if !matches!(
                    timeout(
                        WS_SEND_TIMEOUT,
                        sender.send(Message::Ping(Vec::new().into())),
                    )
                    .await,
                    Ok(Ok(()))
                ) {
                    return;
                }
            }
        }
    }
}

async fn send_ws_json<S>(sender: &mut S, value: &Value) -> bool
where
    S: futures_util::Sink<Message> + Unpin,
{
    timeout(
        WS_SEND_TIMEOUT,
        sender.send(Message::Text(value.to_string().into())),
    )
    .await
    .is_ok_and(|result| result.is_ok())
}

fn event_payload(event: &Event) -> Value {
    let event_type = match event.event_type.as_str() {
        "NEW" => "object.new",
        "CHANGED" => "object.changed",
        "MOVED" => "object.moved",
        "RESIZED" => "object.resized",
        "FOCUSED" => "object.focused",
        "VISIBLE" => "object.visible",
        "HIDDEN" => "object.hidden",
        "REMOVED" => "object.removed",
        other => other,
    };
    timestamped(json!({
        "type": event_type,
        "sequence": event.sequence,
        "event": event,
    }))
}

async fn pause(State(state): State<ApiState>) -> Result<Json<Value>, ApiError> {
    control(&state, ControlOperation::Pause).await
}

async fn resume(State(state): State<ApiState>) -> Result<Json<Value>, ApiError> {
    control(&state, ControlOperation::Resume).await
}

async fn clear_cache(State(state): State<ApiState>) -> Result<Json<Value>, ApiError> {
    control(&state, ControlOperation::ClearCache).await
}

async fn control(
    state: &ApiState,
    operation: ControlOperation,
) -> Result<Json<Value>, ApiError> {
    let (reply, result) = oneshot::channel();
    let command = match operation {
        ControlOperation::Pause => ControlCommand::Pause(reply),
        ControlOperation::Resume => ControlCommand::Resume(reply),
        ControlOperation::ClearCache => ControlCommand::ClearCache(reply),
    };
    state
        .control
        .try_send(command)
        .map_err(|_| ApiError::unavailable())?;
    match timeout(Duration::from_secs(2), result).await {
        Ok(Ok(Ok(()))) => {
            let mut data = state.data.write().await;
            match operation {
                ControlOperation::Pause => data.paused = true,
                ControlOperation::Resume => data.paused = false,
                ControlOperation::ClearCache => {}
            }
            Ok(Json(timestamped(json!({"ok": true}))))
        }
        Ok(Ok(Err(ControlFailure::Rejected))) => Err(ApiError::new(
            StatusCode::CONFLICT,
            "CONTROL_REJECTED",
        )),
        Ok(Ok(Err(ControlFailure::Unavailable))) | Ok(Err(_)) | Err(_) => {
            Err(ApiError::unavailable())
        }
    }
}

async fn screen_text(State(state): State<ApiState>) -> Result<Json<Value>, ApiError> {
    let frame = redacted_frame(&state).await?;
    let language = state.desktop.ocr_language.clone();
    let result = tokio::task::spawn_blocking(move || {
        let roi = Bounds {
            x: 0,
            y: 0,
            width: frame.width,
            height: frame.height,
        };
        OcrEngine::default().recognize(&frame, &roi, &language, false)
    })
    .await
    .map_err(|_| ApiError::unavailable())?
    .map_err(|_| {
        ApiError::new(
            StatusCode::SERVICE_UNAVAILABLE,
            "OCR_UNAVAILABLE",
        )
    })?;
    let mut payload = serde_json::to_value(result).map_err(|_| {
        ApiError::new(
            StatusCode::INTERNAL_SERVER_ERROR,
            "RESPONSE_ENCODING_FAILED",
        )
    })?;
    if let Value::Object(object) = &mut payload {
        object.insert("available".to_owned(), Value::Bool(true));
    }
    Ok(Json(timestamped(payload)))
}

async fn elements(
    State(state): State<ApiState>,
    Query(query): Query<ElementsQuery>,
) -> Result<Json<Value>, ApiError> {
    ensure_perception_active(&state).await?;
    let max_elements = query.max.unwrap_or(MAX_ACCESSIBILITY_ELEMENTS);
    if !(1..=MAX_ACCESSIBILITY_ELEMENTS).contains(&max_elements) {
        return Err(ApiError::bad_request("INVALID_ELEMENT_LIMIT"));
    }
    let source = Arc::clone(&state.desktop);
    let snapshot = tokio::task::spawn_blocking(move || {
        source.accessibility_snapshot(max_elements)
    })
    .await
    .map_err(|_| ApiError::unavailable())?;
    let payload = match snapshot {
        Ok(snapshot) => {
            let available = snapshot.available;
            let mut value = serde_json::to_value(snapshot).map_err(|_| {
                ApiError::new(
                    StatusCode::INTERNAL_SERVER_ERROR,
                    "RESPONSE_ENCODING_FAILED",
                )
            })?;
            if !available {
                if let Value::Object(object) = &mut value {
                    object.insert(
                        "reason".to_owned(),
                        Value::String("ACCESSIBILITY_UNAVAILABLE".to_owned()),
                    );
                }
            }
            value
        }
        Err(()) => json!({
            "available": false,
            "reason": "ACCESSIBILITY_UNAVAILABLE",
            "applications": [],
            "elements": [],
        }),
    };
    Ok(Json(timestamped(payload)))
}

async fn screen_image(State(state): State<ApiState>) -> Result<Response, ApiError> {
    let frame = redacted_frame(&state).await?;
    let png = tokio::task::spawn_blocking(move || encode_png(&frame))
        .await
        .map_err(|_| ApiError::unavailable())??;
    Ok((
        [
            (axum::http::header::CONTENT_TYPE, "image/png"),
            (axum::http::header::CACHE_CONTROL, "no-store"),
        ],
        png,
    )
        .into_response())
}

async fn redacted_frame(state: &ApiState) -> Result<Frame, ApiError> {
    let data = state.data.read().await;
    if data.paused {
        return Err(ApiError::new(StatusCode::SERVICE_UNAVAILABLE, "RUNTIME_PAUSED"));
    }
    let sensitive_window_bounds = data.sensitive_window_bounds.clone();
    drop(data);
    let source = Arc::clone(&state.desktop);
    tokio::task::spawn_blocking(move || source.redacted_frame(sensitive_window_bounds))
        .await
        .map_err(|_| ApiError::unavailable())?
}

async fn ensure_perception_active(state: &ApiState) -> Result<(), ApiError> {
    if state.data.read().await.paused {
        Err(ApiError::new(
            StatusCode::SERVICE_UNAVAILABLE,
            "RUNTIME_PAUSED",
        ))
    } else {
        Ok(())
    }
}

fn capture_desktop_frame() -> Result<(Frame, i32, i32), ApiError> {
    let mut capture = X11Capture::connect(None).map_err(|_| {
        ApiError::new(StatusCode::SERVICE_UNAVAILABLE, "CAPTURE_UNAVAILABLE")
    })?;
    let displays = capture.displays().to_vec();
    if displays.is_empty() || displays.len() > MAX_SNAPSHOT_DISPLAYS {
        return Err(ApiError::new(
            StatusCode::SERVICE_UNAVAILABLE,
            "DISPLAY_CONFIGURATION_UNAVAILABLE",
        ));
    }

    let min_x = displays
        .iter()
        .map(|display| i64::from(display.bounds.x))
        .min()
        .ok_or_else(|| ApiError::unavailable())?;
    let min_y = displays
        .iter()
        .map(|display| i64::from(display.bounds.y))
        .min()
        .ok_or_else(|| ApiError::unavailable())?;
    let max_x = displays
        .iter()
        .map(|display| i64::from(display.bounds.x) + i64::from(display.bounds.width))
        .max()
        .ok_or_else(|| ApiError::unavailable())?;
    let max_y = displays
        .iter()
        .map(|display| i64::from(display.bounds.y) + i64::from(display.bounds.height))
        .max()
        .ok_or_else(|| ApiError::unavailable())?;
    let width = u32::try_from(max_x - min_x).map_err(|_| {
        ApiError::new(
            StatusCode::SERVICE_UNAVAILABLE,
            "DISPLAY_CONFIGURATION_UNAVAILABLE",
        )
    })?;
    let height = u32::try_from(max_y - min_y).map_err(|_| {
        ApiError::new(
            StatusCode::SERVICE_UNAVAILABLE,
            "DISPLAY_CONFIGURATION_UNAVAILABLE",
        )
    })?;
    let pixel_count = u64::from(width)
        .checked_mul(u64::from(height))
        .filter(|count| (1..=MAX_SCREEN_PIXELS).contains(count))
        .ok_or_else(|| {
            ApiError::new(StatusCode::PAYLOAD_TOO_LARGE, "SCREEN_SIZE_LIMIT_EXCEEDED")
        })?;
    let byte_len = usize::try_from(pixel_count.checked_mul(4).ok_or_else(|| {
        ApiError::new(StatusCode::PAYLOAD_TOO_LARGE, "SCREEN_SIZE_LIMIT_EXCEEDED")
    })?)
    .map_err(|_| {
        ApiError::new(StatusCode::PAYLOAD_TOO_LARGE, "SCREEN_SIZE_LIMIT_EXCEEDED")
    })?;
    let mut pixels = vec![0_u8; byte_len];
    for alpha in pixels.iter_mut().skip(3).step_by(4) {
        *alpha = 255;
    }

    let mut timestamp_ns = 0;
    let mut sequence = 0;
    for (index, display) in displays.iter().enumerate() {
        let source = capture.capture_display(index).map_err(|_| {
            ApiError::new(StatusCode::SERVICE_UNAVAILABLE, "CAPTURE_UNAVAILABLE")
        })?;
        if source.pixel_format != PixelFormat::Rgba8 {
            return Err(ApiError::new(
                StatusCode::SERVICE_UNAVAILABLE,
                "UNSUPPORTED_CAPTURE_FORMAT",
            ));
        }
        let offset_x = usize::try_from(i64::from(display.bounds.x) - min_x)
            .map_err(|_| ApiError::unavailable())?;
        let offset_y = usize::try_from(i64::from(display.bounds.y) - min_y)
            .map_err(|_| ApiError::unavailable())?;
        let row_bytes = usize::try_from(source.width)
            .ok()
            .and_then(|value| value.checked_mul(4))
            .ok_or_else(|| ApiError::unavailable())?;
        for row in 0..source.height as usize {
            let source_start = row
                .checked_mul(source.stride)
                .ok_or_else(|| ApiError::unavailable())?;
            let target_start = (offset_y + row)
                .checked_mul(width as usize)
                .and_then(|value| value.checked_add(offset_x))
                .and_then(|value| value.checked_mul(4))
                .ok_or_else(|| ApiError::unavailable())?;
            let source_end = source_start
                .checked_add(row_bytes)
                .ok_or_else(|| ApiError::unavailable())?;
            let target_end = target_start
                .checked_add(row_bytes)
                .ok_or_else(|| ApiError::unavailable())?;
            pixels
                .get_mut(target_start..target_end)
                .ok_or_else(|| ApiError::unavailable())?
                .copy_from_slice(
                    source
                        .pixels
                        .get(source_start..source_end)
                        .ok_or_else(|| ApiError::unavailable())?,
                );
        }
        timestamp_ns = timestamp_ns.max(source.timestamp_ns);
        sequence = sequence.max(source.sequence);
    }

    let frame = Frame {
        display_id: "x11-desktop".to_owned(),
        width,
        height,
        stride: width as usize * 4,
        pixel_format: PixelFormat::Rgba8,
        timestamp_ns,
        sequence,
        pixels,
    };
    frame
        .validate()
        .map_err(|_| ApiError::unavailable())?;
    Ok((frame, min_x as i32, min_y as i32))
}

fn mask_sensitive_bounds<'a>(
    frame: &mut Frame,
    origin_x: i32,
    origin_y: i32,
    bounds: impl IntoIterator<Item = &'a Bounds>,
) -> Result<(), ApiError> {
    if frame.pixel_format != PixelFormat::Rgba8 {
        return Err(ApiError::new(
            StatusCode::SERVICE_UNAVAILABLE,
            "UNSUPPORTED_CAPTURE_FORMAT",
        ));
    }
    for bounds in bounds {
        if bounds.width == 0 || bounds.height == 0 {
            return Err(ApiError::new(
                StatusCode::SERVICE_UNAVAILABLE,
                "SENSITIVE_REGION_UNBOUNDED",
            ));
        }
        let x0 = (i64::from(bounds.x) - i64::from(origin_x)).max(0);
        let y0 = (i64::from(bounds.y) - i64::from(origin_y)).max(0);
        let x1 = (i64::from(bounds.x) + i64::from(bounds.width) - i64::from(origin_x))
            .min(i64::from(frame.width));
        let y1 = (i64::from(bounds.y) + i64::from(bounds.height) - i64::from(origin_y))
            .min(i64::from(frame.height));
        if x0 >= x1 || y0 >= y1 {
            continue;
        }
        for y in y0 as usize..y1 as usize {
            for x in x0 as usize..x1 as usize {
                let offset = y
                    .checked_mul(frame.stride)
                    .and_then(|value| value.checked_add(x.checked_mul(4)?))
                    .ok_or_else(|| ApiError::unavailable())?;
                frame.pixels[offset..offset + 4].copy_from_slice(&[0, 0, 0, 255]);
            }
        }
    }
    Ok(())
}

fn encode_png(frame: &Frame) -> Result<Vec<u8>, ApiError> {
    frame
        .validate()
        .map_err(|_| ApiError::new(StatusCode::INTERNAL_SERVER_ERROR, "INVALID_CAPTURE_FRAME"))?;
    let mut output = Vec::new();
    {
        let mut encoder = png::Encoder::new(&mut output, frame.width, frame.height);
        encoder.set_color(png::ColorType::Rgba);
        encoder.set_depth(png::BitDepth::Eight);
        encoder.set_compression(png::Compression::Fast);
        let mut writer = encoder.write_header().map_err(|_| {
            ApiError::new(StatusCode::INTERNAL_SERVER_ERROR, "PNG_ENCODING_FAILED")
        })?;
        writer.write_image_data(&frame.pixels).map_err(|_| {
            ApiError::new(StatusCode::INTERNAL_SERVER_ERROR, "PNG_ENCODING_FAILED")
        })?;
    }
    if output.len() > MAX_SCREEN_PNG_BYTES {
        return Err(ApiError::new(
            StatusCode::PAYLOAD_TOO_LARGE,
            "SCREEN_SIZE_LIMIT_EXCEEDED",
        ));
    }
    Ok(output)
}

async fn not_found() -> ApiError {
    ApiError::new(StatusCode::NOT_FOUND, "ROUTE_NOT_FOUND")
}

fn page_limit(limit: Option<usize>) -> Result<usize, ApiError> {
    let limit = limit.unwrap_or(MAX_EVENT_PAGE);
    if (1..=MAX_EVENT_PAGE).contains(&limit) {
        Ok(limit)
    } else {
        Err(ApiError::bad_request("INVALID_PAGE_LIMIT"))
    }
}

fn timestamped(mut value: Value) -> Value {
    if let Value::Object(object) = &mut value {
        object.insert(
            "timestamp".to_owned(),
            Value::String(Local::now().to_rfc3339()),
        );
    }
    value
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::http::{Request, header};
    use serde_json::Value;
    use std::{collections::BTreeMap, net::SocketAddr};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    use tokio_tungstenite::tungstenite::client::IntoClientRequest;
    use tower::ServiceExt;
    use visioncore_common::{Bounds, Confidence, ObjectSource};

    const TEST_TOKEN: &str = "test-token-with-at-least-thirty-two-bytes";

    fn test_state() -> (ApiState, mpsc::Receiver<ControlCommand>) {
        let (sender, receiver) = control_channel();
        (ApiState::new(TEST_TOKEN, sender).unwrap(), receiver)
    }

    fn authorized_request(uri: &str) -> Request<Body> {
        Request::builder()
            .uri(uri)
            .header(header::AUTHORIZATION, format!("Bearer {TEST_TOKEN}"))
            .body(Body::empty())
            .unwrap()
    }

    async fn response_json(response: Response) -> Value {
        let bytes = axum::body::to_bytes(response.into_body(), 1024 * 1024)
            .await
            .unwrap();
        serde_json::from_slice(&bytes).unwrap()
    }

    async fn loopback_get(address: SocketAddr, path: &str) -> Vec<u8> {
        timeout(Duration::from_secs(60), async {
            let mut stream = tokio::net::TcpStream::connect(address).await.unwrap();
            stream
                .write_all(
                    format!(
                        "GET {path} HTTP/1.1\r\nHost: {address}\r\nAuthorization: Bearer {TEST_TOKEN}\r\nConnection: close\r\n\r\n"
                    )
                    .as_bytes(),
                )
                .await
                .unwrap();
            let mut response = Vec::new();
            stream.read_to_end(&mut response).await.unwrap();
            response
        })
        .await
        .expect("ephemeral loopback request timed out")
    }

    fn response_status(response: &[u8]) -> u16 {
        let boundary = response
            .windows(4)
            .position(|window| window == b"\r\n\r\n")
            .unwrap();
        std::str::from_utf8(&response[..boundary])
            .unwrap()
            .lines()
            .next()
            .unwrap()
            .split_whitespace()
            .nth(1)
            .unwrap()
            .parse()
            .unwrap()
    }

    fn response_body(response: &[u8]) -> &[u8] {
        let boundary = response
            .windows(4)
            .position(|window| window == b"\r\n\r\n")
            .unwrap();
        &response[boundary + 4..]
    }

    fn response_header<'a>(response: &'a [u8], name: &str) -> Option<&'a str> {
        let boundary = response
            .windows(4)
            .position(|window| window == b"\r\n\r\n")?;
        std::str::from_utf8(&response[..boundary])
            .ok()?
            .lines()
            .skip(1)
            .find_map(|line| {
                let (header_name, value) = line.split_once(':')?;
                header_name
                    .eq_ignore_ascii_case(name)
                    .then_some(value.trim())
            })
    }

    fn fixture_event(sequence: u64) -> Event {
        Event {
            event_id: sequence,
            sequence,
            event_type: "MOVED".to_owned(),
            object_id: Some("fixture-object".to_owned()),
            timestamp_ns: sequence as u128,
            confidence: Confidence::new(0.9).unwrap(),
        }
    }

    fn fixture_object(
        object_id: &str,
        window_id: Option<&str>,
        parent_id: Option<&str>,
    ) -> DesktopObject {
        DesktopObject {
            object_id: object_id.to_owned(),
            application_id: Some("fixture-app".to_owned()),
            window_id: window_id.map(str::to_owned),
            parent_id: parent_id.map(str::to_owned),
            role: Some("button".to_owned()),
            name: Some("synthetic fixture".to_owned()),
            text: None,
            bounds: None,
            visible: Some(true),
            enabled: Some(true),
            confidence: Confidence::new(0.9).unwrap(),
            sources: vec![ObjectSource::AtSpi],
            observed_at_ns: 123,
        }
    }

    #[tokio::test]
    async fn protects_routes_and_returns_timestamped_compatibility_health() {
        let (state, _receiver) = test_state();
        let app = router(state);
        let unauthorized = app
            .clone()
            .oneshot(Request::builder().uri("/health").body(Body::empty()).unwrap())
            .await
            .unwrap();
        assert_eq!(unauthorized.status(), StatusCode::UNAUTHORIZED);
        let unauthorized_body = axum::body::to_bytes(unauthorized.into_body(), 1024 * 1024)
            .await
            .unwrap();
        let unauthorized_text = String::from_utf8(unauthorized_body.to_vec()).unwrap();
        assert!(!unauthorized_text.contains(TEST_TOKEN));
        assert!(unauthorized_text.contains("\"error\":\"UNAUTHORIZED\""));

        let authorized = app.oneshot(authorized_request("/health")).await.unwrap();
        assert_eq!(authorized.status(), StatusCode::OK);
        let body = response_json(authorized).await;
        assert!(body["timestamp"].as_str().is_some());
        assert_eq!(body["status"], "starting");
    }

    #[tokio::test]
    async fn rejects_request_bodies_and_returns_timestamped_errors() {
        let (state, _receiver) = test_state();
        let app = router(state);
        let body_request = Request::builder()
            .uri("/api/v1/control/pause")
            .method("POST")
            .header(header::AUTHORIZATION, format!("Bearer {TEST_TOKEN}"))
            .header(header::CONTENT_LENGTH, "1")
            .body(Body::empty())
            .unwrap();
        let body_response = app
            .clone()
            .oneshot(body_request)
            .await
            .unwrap();
        assert_eq!(body_response.status(), StatusCode::PAYLOAD_TOO_LARGE);
        assert!(
            response_json(body_response)
                .await
                .get("timestamp")
                .is_some()
        );

        let missing_route = app
            .oneshot(authorized_request("/not-a-route"))
            .await
            .unwrap();
        assert_eq!(missing_route.status(), StatusCode::NOT_FOUND);
        assert_eq!(response_json(missing_route).await["error"], "ROUTE_NOT_FOUND");
    }

    #[tokio::test]
    async fn serves_object_snapshot_and_compatibility_windows() {
        let (state, _receiver) = test_state();
        state
            .replace_desktop_state(
                Vec::new(),
                vec![Window {
                    window_id: "fixture-window".to_owned(),
                    display_id: None,
                    title: Some("fixture".to_owned()),
                    bounds: Bounds {
                        x: 1,
                        y: 2,
                        width: 30,
                        height: 40,
                    },
                    is_active: true,
                }],
                vec![DesktopObject {
                    object_id: "fixture-object".to_owned(),
                    application_id: Some("fixture-app".to_owned()),
                    window_id: Some("fixture-window".to_owned()),
                    parent_id: None,
                    role: Some("button".to_owned()),
                    name: Some("Fixture".to_owned()),
                    text: None,
                    bounds: None,
                    visible: Some(true),
                    enabled: Some(true),
                    confidence: Confidence::new(0.9).unwrap(),
                    sources: vec![ObjectSource::AtSpi],
                    observed_at_ns: 123,
                }],
            )
            .await
            .unwrap();
        let app = router(state);
        let object_response = app
            .clone()
            .oneshot(authorized_request("/api/v1/objects/fixture-object"))
            .await
            .unwrap();
        assert_eq!(object_response.status(), StatusCode::OK);
        assert_eq!(
            response_json(object_response).await["object"]["object_id"],
            "fixture-object"
        );
        let windows_response = app
            .oneshot(authorized_request("/windows"))
            .await
            .unwrap();
        assert_eq!(
            response_json(windows_response).await["windows"][0]["window_id"],
            "fixture-window"
        );
    }

    #[tokio::test]
    async fn till_core_routes_serve_live_data_on_ephemeral_loopback() {
        let (state, _receiver) = test_state();
        let listener = bind_loopback("127.0.0.1:0".parse().unwrap())
            .await
            .unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(serve(listener, state));

        let elements_response = loopback_get(address, "/elements?max=800").await;
        assert_eq!(response_status(&elements_response), 200);
        let elements: Value = serde_json::from_slice(response_body(&elements_response)).unwrap();
        assert_eq!(elements["available"], true);
        assert!(elements["timestamp"].as_str().is_some());
        println!(
            "P8_ATSPI_EVIDENCE applications={} elements={} issues={} truncated={}",
            elements["applications"].as_array().map_or(0, Vec::len),
            elements["elements"].as_array().map_or(0, Vec::len),
            elements["issues"].as_array().map_or(0, Vec::len),
            elements["truncated"]
        );
        assert!(
            elements["elements"]
                .as_array()
                .is_some_and(|elements| !elements.is_empty())
        );

        let text_response = loopback_get(address, "/screen/text").await;
        assert_eq!(
            response_status(&text_response),
            200,
            "screen-text endpoint error code: {}",
            serde_json::from_slice::<Value>(response_body(&text_response)).unwrap()["error"]
        );
        let text: Value = serde_json::from_slice(response_body(&text_response)).unwrap();
        assert_eq!(text["available"], true);
        assert_eq!(text["language"], "chi_sim+eng");
        assert!(text["text"].as_str().is_some());
        assert!(text["words"].as_array().is_some());
        assert!(text["timestamp"].as_str().is_some());

        let image_response = loopback_get(address, "/screen.png").await;
        assert_eq!(response_status(&image_response), 200);
        assert_eq!(
            response_header(&image_response, "content-type"),
            Some("image/png")
        );
        assert_eq!(
            response_header(&image_response, "cache-control"),
            Some("no-store")
        );
        assert!(
            response_body(&image_response).starts_with(&[137, 80, 78, 71, 13, 10, 26, 10])
        );
        let decoder = png::Decoder::new(std::io::Cursor::new(response_body(&image_response)));
        let mut reader = decoder.read_info().unwrap();
        let mut decoded = vec![0; reader.output_buffer_size().unwrap()];
        let image_info = reader.next_frame(&mut decoded).unwrap();
        assert!(image_info.width > 0);
        assert!(image_info.height > 0);

        server.abort();
        let _ = server.await;
    }

    #[tokio::test]
    async fn privacy_policy_excludes_sensitive_windows_objects_and_events() {
        let (control, _receiver) = control_channel();
        let state = ApiState::new_with_privacy(
            TEST_TOKEN,
            control,
            PrivacyPolicy {
                exclude_sensitive_windows: true,
                sensitive_window_title_patterns: vec!["private".to_owned()],
            },
        )
        .unwrap();
        state
            .replace_desktop_state(
                Vec::new(),
                vec![
                    Window {
                        window_id: "private-window".to_owned(),
                        display_id: None,
                        title: Some("PRIVATE Fixture".to_owned()),
                        bounds: Bounds {
                            x: 10,
                            y: 20,
                            width: 100,
                            height: 80,
                        },
                        is_active: true,
                    },
                    Window {
                        window_id: "public-window".to_owned(),
                        display_id: None,
                        title: Some("Fixture".to_owned()),
                        bounds: Bounds {
                            x: 120,
                            y: 20,
                            width: 100,
                            height: 80,
                        },
                        is_active: false,
                    },
                ],
                vec![
                    fixture_object("private-object", Some("private-window"), None),
                    fixture_object("private-child", None, Some("private-object")),
                    fixture_object("public-object", Some("public-window"), None),
                ],
            )
            .await
            .unwrap();

        {
            let data = state.data.read().await;
            assert_eq!(data.windows.len(), 1);
            assert_eq!(data.windows[0].window_id, "public-window");
            assert_eq!(data.objects.len(), 1);
            assert!(data.objects.contains_key("public-object"));
            assert_eq!(data.sensitive_window_bounds.len(), 1);
            assert!(data.events.is_empty());
        }

        let mut hidden_event = fixture_event(1);
        hidden_event.object_id = Some("private-object".to_owned());
        state.publish_event(hidden_event).await.unwrap();
        assert!(state.data.read().await.events.is_empty());

        state.publish_event(fixture_event(2)).await.unwrap();
        let data = state.data.read().await;
        assert_eq!(data.metrics.event_sequence, 2);
        assert_eq!(data.events.len(), 1);
        assert_eq!(data.events[0].sequence, 2);
    }

    #[test]
    fn rejects_unbounded_or_empty_sensitive_window_patterns() {
        let (control, _receiver) = control_channel();
        let empty_pattern = PrivacyPolicy {
            exclude_sensitive_windows: true,
            sensitive_window_title_patterns: vec![String::new()],
        };
        assert!(ApiState::new_with_privacy(TEST_TOKEN, control, empty_pattern).is_err());

        let (control, _receiver) = control_channel();
        let excessive_patterns = PrivacyPolicy {
            exclude_sensitive_windows: true,
            sensitive_window_title_patterns: vec!["x".to_owned(); 33],
        };
        assert!(ApiState::new_with_privacy(TEST_TOKEN, control, excessive_patterns).is_err());
    }

    #[tokio::test]
    async fn paused_api_refuses_new_screen_capture() {
        let (state, _receiver) = test_state();
        state.data.write().await.paused = true;
        let response = router(state)
            .oneshot(authorized_request("/screen.png"))
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        assert_eq!(response_json(response).await["error"], "RUNTIME_PAUSED");
    }

    #[test]
    fn masks_sensitive_pixels_before_api_output() {
        let mut frame = Frame {
            display_id: "fixture-display".to_owned(),
            width: 3,
            height: 3,
            stride: 12,
            pixel_format: PixelFormat::Rgba8,
            timestamp_ns: 1,
            sequence: 1,
            pixels: vec![255; 36],
        };
        let sensitive = Bounds {
            x: 1,
            y: 1,
            width: 1,
            height: 1,
        };
        mask_sensitive_bounds(&mut frame, 0, 0, [&sensitive]).unwrap();
        let offset = frame.stride + 4;
        assert_eq!(&frame.pixels[offset..offset + 4], &[0, 0, 0, 255]);
        assert_eq!(&frame.pixels[0..4], &[255, 255, 255, 255]);
    }

    #[tokio::test]
    async fn rejects_invalid_limits_and_reports_expired_event_history() {
        let (state, _receiver) = test_state();
        let app = router(state.clone());
        let invalid = app
            .clone()
            .oneshot(authorized_request("/api/v1/objects?limit=1001"))
            .await
            .unwrap();
        assert_eq!(invalid.status(), StatusCode::BAD_REQUEST);

        for sequence in 1..=MAX_EVENT_HISTORY as u64 + 1 {
            state
                .publish_event(Event {
                    event_id: sequence,
                    sequence,
                    event_type: "CHANGED".to_owned(),
                    object_id: None,
                    timestamp_ns: sequence as u128,
                    confidence: Confidence::new(0.5).unwrap(),
                })
                .await
                .unwrap();
        }
        let expired = app
            .oneshot(authorized_request("/api/v1/events?after=0"))
            .await
            .unwrap();
        assert_eq!(expired.status(), StatusCode::CONFLICT);
        assert_eq!(
            response_json(expired).await["error"],
            "RESYNC_REQUIRED"
        );
    }

    #[tokio::test]
    async fn controls_require_a_live_runtime_acknowledgement() {
        let (state, mut receiver) = test_state();
        let runtime = tokio::spawn(async move {
            if let Some(ControlCommand::Pause(reply)) = receiver.recv().await {
                let _ = reply.send(Ok(()));
            }
        });
        let app = router(state.clone());
        let response = app
            .oneshot(
                Request::builder()
                    .method("POST")
                    .uri("/api/v1/control/pause")
                    .header(header::AUTHORIZATION, format!("Bearer {TEST_TOKEN}"))
                    .body(Body::empty())
                    .unwrap(),
            )
            .await
            .unwrap();
        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(
            response_json(response).await["ok"],
            true
        );
        assert!(state.data.read().await.paused);
        runtime.await.unwrap();
    }

    #[tokio::test]
    async fn loopback_http_server_serves_authenticated_health_without_using_8765() {
        let (state, _receiver) = test_state();
        let listener = bind_loopback("127.0.0.1:0".parse().unwrap())
            .await
            .unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(serve(listener, state));

        let mut stream = tokio::net::TcpStream::connect(address).await.unwrap();
        stream
            .write_all(
                format!(
                    "GET /api/v1/health HTTP/1.1\r\nHost: {address}\r\nAuthorization: Bearer {TEST_TOKEN}\r\nConnection: close\r\n\r\n"
                )
                .as_bytes(),
            )
            .await
            .unwrap();
        let mut response = Vec::new();
        stream.read_to_end(&mut response).await.unwrap();
        let response = String::from_utf8(response).unwrap();
        assert!(response.starts_with("HTTP/1.1 200"));
        assert!(response.contains("\"status\":\"starting\""));
        server.abort();
        let _ = server.await;
    }

    #[tokio::test]
    async fn websocket_replays_and_streams_events_after_client_sequence() {
        let (state, _receiver) = test_state();
        state.publish_event(fixture_event(1)).await.unwrap();
        let listener = bind_loopback("127.0.0.1:0".parse().unwrap())
            .await
            .unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(serve(listener, state.clone()));

        let mut request = format!("ws://{address}/api/v1/events?after=0")
            .into_client_request()
            .unwrap();
        request.headers_mut().insert(
            header::AUTHORIZATION,
            HeaderValue::from_str(&format!("Bearer {TEST_TOKEN}")).unwrap(),
        );
        assert_eq!(
            request.headers().get(header::AUTHORIZATION).unwrap(),
            format!("Bearer {TEST_TOKEN}").as_str()
        );
        let stream = tokio::net::TcpStream::connect(address).await.unwrap();
        let (mut socket, _) = tokio_tungstenite::client_async(request, stream)
            .await
            .unwrap();
        let snapshot = socket.next().await.unwrap().unwrap();
        assert!(matches!(
            snapshot,
            tokio_tungstenite::tungstenite::Message::Text(ref text)
                if serde_json::from_str::<Value>(text).unwrap()["type"] == "snapshot"
        ));
        socket
            .send(tokio_tungstenite::tungstenite::Message::Text(
                json!({"last_sequence": 0}).to_string().into(),
            ))
            .await
            .unwrap();
        let replayed = socket.next().await.unwrap().unwrap();
        assert!(matches!(
            replayed,
            tokio_tungstenite::tungstenite::Message::Text(ref text)
                if serde_json::from_str::<Value>(text).unwrap()["type"] == "object.moved"
        ));

        state.publish_event(fixture_event(2)).await.unwrap();
        let live = socket.next().await.unwrap().unwrap();
        assert!(matches!(
            live,
            tokio_tungstenite::tungstenite::Message::Text(ref text)
                if serde_json::from_str::<Value>(text).unwrap()["event"]["sequence"] == 2
        ));
        socket.close(None).await.unwrap();
        server.abort();
        let _ = server.await;
    }

    #[test]
    fn refuses_non_loopback_listener_addresses() {
        let runtime = tokio::runtime::Runtime::new().unwrap();
        for raw in ["0.0.0.0:8765", "192.168.1.10:8765", "100.128.0.1:8765"] {
            let address: SocketAddr = raw.parse().unwrap();
            let result = runtime.block_on(bind_loopback(address));
            assert_eq!(result.unwrap_err().kind(), std::io::ErrorKind::InvalidInput);
        }
        assert!(is_allowed_bind_ip("100.100.0.1".parse().unwrap()));
    }

    #[test]
    fn event_names_map_to_the_public_websocket_contract() {
        let event = Event {
            event_id: 1,
            sequence: 1,
            event_type: "MOVED".to_owned(),
            object_id: Some("fixture".to_owned()),
            timestamp_ns: 1,
            confidence: Confidence::new(0.9).unwrap(),
        };
        assert_eq!(event_payload(&event)["type"], "object.moved");
        assert_eq!(event_payload(&event)["sequence"], 1);
    }

    #[test]
    fn rejects_too_short_api_tokens() {
        let (sender, _receiver) = control_channel();
        assert!(ApiState::new("short", sender).is_err());
    }

    #[test]
    fn health_components_are_explicit_before_runtime_startup() {
        let (state, _receiver) = test_state();
        let runtime = tokio::runtime::Runtime::new().unwrap();
        runtime.block_on(state.set_health(
            "degraded",
            BTreeMap::from([("capture".to_owned(), "not_started".to_owned())]),
        ));
        assert_eq!(
            runtime.block_on(state.data.read()).health_status,
            "degraded"
        );
    }
}
