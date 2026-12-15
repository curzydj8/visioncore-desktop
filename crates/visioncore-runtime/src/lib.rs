#![forbid(unsafe_code)]

use serde::Serialize;
use std::{
    collections::VecDeque,
    fmt,
    fs,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, AtomicU64, Ordering},
    },
    time::{Duration, Instant},
};
use tokio::{
    sync::{Notify, broadcast, mpsc, oneshot, watch},
    task,
    time::{MissedTickBehavior, interval},
};
use visioncore_api::ControlCommand;
use visioncore_capture::{CaptureError, X11Capture};
use visioncore_common::{Bounds, CoreError, DesktopObject, Display, Event, Frame, Window};
use visioncore_ocr::{OcrCache, OcrEngine, OcrOutcome};
use visioncore_vision::{AnalysisResult, VisionEngine};

const EVENT_QUEUE_CAPACITY: usize = 256;
const OCR_RESULT_QUEUE_CAPACITY: usize = 16;
const VISION_RESULT_QUEUE_CAPACITY: usize = 2;
const ON_DEMAND_QUEUE_CAPACITY: usize = 4;
const LOAD_SAMPLE_QUEUE_CAPACITY: usize = 8;
const MAX_OCR_QUEUE_CAPACITY: usize = 64;
const LATENCY_SAMPLE_CAPACITY: usize = 8192;
const MAX_TARGET_FPS: u32 = 60;

#[derive(Debug, Clone, Copy)]
pub struct RuntimeConfig {
    pub target_fps: u32,
    pub min_fps: u32,
    pub ocr_queue_capacity: usize,
}

impl Default for RuntimeConfig {
    fn default() -> Self {
        Self {
            target_fps: 15,
            min_fps: 2,
            ocr_queue_capacity: 8,
        }
    }
}

impl RuntimeConfig {
    pub fn validate(self) -> Result<Self, RuntimeError> {
        if self.min_fps == 0
            || self.target_fps < self.min_fps
            || self.target_fps > MAX_TARGET_FPS
            || !(1..=MAX_OCR_QUEUE_CAPACITY).contains(&self.ocr_queue_capacity)
        {
            return Err(RuntimeError::InvalidConfiguration);
        }
        Ok(self)
    }
}

#[derive(Debug)]
pub enum RuntimeError {
    InvalidConfiguration,
    InvalidFrame(String),
    Capture(String),
    Vision(String),
    Ocr(String),
    Worker(String),
    MetricsUnavailable,
    EventQueueFull,
    OcrQueueFull,
    OcrSuppressed,
    OnDemandQueueFull,
}

impl fmt::Display for RuntimeError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidConfiguration => write!(formatter, "runtime configuration is invalid"),
            Self::InvalidFrame(message) => write!(formatter, "runtime frame is invalid: {message}"),
            Self::Capture(message) => write!(formatter, "capture worker failed: {message}"),
            Self::Vision(message) => write!(formatter, "vision worker failed: {message}"),
            Self::Ocr(message) => write!(formatter, "OCR worker failed: {message}"),
            Self::Worker(message) => write!(formatter, "runtime worker failed: {message}"),
            Self::MetricsUnavailable => write!(formatter, "runtime metrics are unavailable"),
            Self::EventQueueFull => write!(formatter, "critical event queue is full"),
            Self::OcrQueueFull => write!(formatter, "OCR queue is full"),
            Self::OcrSuppressed => write!(formatter, "OCR is suppressed by adaptive load control"),
            Self::OnDemandQueueFull => write!(formatter, "on-demand queue is full"),
        }
    }
}

impl std::error::Error for RuntimeError {}

impl From<CoreError> for RuntimeError {
    fn from(error: CoreError) -> Self {
        Self::InvalidFrame(error.to_string())
    }
}

#[derive(Default)]
pub struct LatestFrameQueue {
    slot: Mutex<Option<Arc<Frame>>>,
    ready: Notify,
    replaced: AtomicU64,
}

impl LatestFrameQueue {
    pub fn publish(&self, frame: Frame) -> Result<bool, RuntimeError> {
        frame.validate()?;
        let frame = Arc::new(frame);
        let mut slot = self
            .slot
            .lock()
            .map_err(|_| RuntimeError::MetricsUnavailable)?;
        let replaced = slot.replace(frame).is_some();
        if replaced {
            self.replaced.fetch_add(1, Ordering::Relaxed);
        }
        drop(slot);
        self.ready.notify_one();
        Ok(replaced)
    }

    pub async fn take(&self) -> Result<Arc<Frame>, RuntimeError> {
        loop {
            let notified = self.ready.notified();
            if let Some(frame) = self
                .slot
                .lock()
                .map_err(|_| RuntimeError::MetricsUnavailable)?
                .take()
            {
                return Ok(frame);
            }
            notified.await;
        }
    }

    pub fn clear(&self) -> Result<bool, RuntimeError> {
        Ok(self
            .slot
            .lock()
            .map_err(|_| RuntimeError::MetricsUnavailable)?
            .take()
            .is_some())
    }

    pub fn depth(&self) -> Result<usize, RuntimeError> {
        Ok(usize::from(
            self.slot
                .lock()
                .map_err(|_| RuntimeError::MetricsUnavailable)?
                .is_some(),
        ))
    }

    pub fn replaced_frames(&self) -> u64 {
        self.replaced.load(Ordering::Relaxed)
    }
}

#[derive(Debug, Clone)]
pub struct OcrJob {
    pub frame: Arc<Frame>,
    pub roi: Bounds,
    pub language: String,
    pub semantic_text_available: bool,
    pub sensitive_region: bool,
}

#[derive(Debug)]
pub struct OcrJobResult {
    pub frame_sequence: u64,
    pub result: Result<OcrOutcome, String>,
}

pub struct OnDemandSnapshotRequest {
    pub response: oneshot::Sender<RuntimeSnapshot>,
}

#[derive(Debug, Clone, Default)]
pub struct RuntimeSnapshot {
    pub displays: Vec<Display>,
    pub windows: Vec<Window>,
    pub objects: Vec<DesktopObject>,
    pub events: Vec<Event>,
}

pub struct RuntimeQueues {
    latest_frames: Arc<LatestFrameQueue>,
    events_tx: mpsc::Sender<Event>,
    ocr_tx: mpsc::Sender<OcrJob>,
    ocr_results_tx: mpsc::Sender<OcrJobResult>,
    vision_results_tx: mpsc::Sender<AnalysisResult>,
    on_demand_tx: mpsc::Sender<OnDemandSnapshotRequest>,
    load_samples_tx: mpsc::Sender<LoadSample>,
    metrics: Arc<RuntimeMetrics>,
}

pub struct RuntimeWorkers {
    pub events: mpsc::Receiver<Event>,
    pub ocr_jobs: mpsc::Receiver<OcrJob>,
    pub ocr_results: mpsc::Receiver<OcrJobResult>,
    pub vision_results: mpsc::Receiver<AnalysisResult>,
    pub on_demand: mpsc::Receiver<OnDemandSnapshotRequest>,
    pub load_samples: mpsc::Receiver<LoadSample>,
}

impl RuntimeQueues {
    pub fn new(
        config: RuntimeConfig,
    ) -> Result<(Self, RuntimeWorkers), RuntimeError> {
        let config = config.validate()?;
        let latest_frames = Arc::new(LatestFrameQueue::default());
        let (events_tx, events) = mpsc::channel(EVENT_QUEUE_CAPACITY);
        let (ocr_tx, ocr_jobs) = mpsc::channel(config.ocr_queue_capacity);
        let (ocr_results_tx, ocr_results) = mpsc::channel(OCR_RESULT_QUEUE_CAPACITY);
        let (vision_results_tx, vision_results) = mpsc::channel(VISION_RESULT_QUEUE_CAPACITY);
        let (on_demand_tx, on_demand) = mpsc::channel(ON_DEMAND_QUEUE_CAPACITY);
        let (load_samples_tx, load_samples) = mpsc::channel(LOAD_SAMPLE_QUEUE_CAPACITY);
        Ok((
            Self {
                latest_frames,
                events_tx,
                ocr_tx,
                ocr_results_tx,
                vision_results_tx,
                on_demand_tx,
                load_samples_tx,
                metrics: Arc::new(RuntimeMetrics::default()),
            },
            RuntimeWorkers {
                events,
                ocr_jobs,
                ocr_results,
                vision_results,
                on_demand,
                load_samples,
            },
        ))
    }

    pub fn latest_frames(&self) -> Arc<LatestFrameQueue> {
        Arc::clone(&self.latest_frames)
    }

    pub async fn publish_frame(&self, frame: Frame) -> Result<(), RuntimeError> {
        let replaced = self.latest_frames.publish(frame)?;
        self.metrics.frames_captured.fetch_add(1, Ordering::Relaxed);
        if replaced {
            self.metrics.frames_replaced.fetch_add(1, Ordering::Relaxed);
        }
        Ok(())
    }

    pub fn try_publish_event(&self, event: Event) -> Result<(), RuntimeError> {
        match self.events_tx.try_send(event) {
            Ok(()) => {
                self.metrics.events_enqueued.fetch_add(1, Ordering::Relaxed);
                Ok(())
            }
            Err(_) => {
                self.metrics.events_dropped.fetch_add(1, Ordering::Relaxed);
                Err(RuntimeError::EventQueueFull)
            }
        }
    }

    pub fn try_queue_ocr(&self, job: OcrJob) -> Result<(), RuntimeError> {
        if !self.metrics.allow_ocr.load(Ordering::Relaxed) {
            self.metrics.ocr_dropped.fetch_add(1, Ordering::Relaxed);
            return Err(RuntimeError::OcrSuppressed);
        }
        match self.ocr_tx.try_send(job) {
            Ok(()) => {
                self.metrics.ocr_enqueued.fetch_add(1, Ordering::Relaxed);
                Ok(())
            }
            Err(_) => {
                self.metrics.ocr_dropped.fetch_add(1, Ordering::Relaxed);
                Err(RuntimeError::OcrQueueFull)
            }
        }
    }

    pub fn try_request_snapshot(
        &self,
        request: OnDemandSnapshotRequest,
    ) -> Result<(), RuntimeError> {
        self.on_demand_tx
            .try_send(request)
            .map_err(|_| RuntimeError::OnDemandQueueFull)
    }

    pub fn try_report_load(&self, sample: LoadSample) -> Result<(), RuntimeError> {
        self.load_samples_tx
            .try_send(sample)
            .map_err(|_| RuntimeError::Worker("adaptive load queue is full".to_owned()))
    }

    pub fn metrics(&self) -> Result<RuntimeMetricsSnapshot, RuntimeError> {
        let latencies = self.metrics.latency_summary()?;
        let event_capacity = self.events_tx.max_capacity();
        let ocr_capacity = self.ocr_tx.max_capacity();
        let on_demand_capacity = self.on_demand_tx.max_capacity();
        let ocr_results_capacity = self.ocr_results_tx.max_capacity();
        let vision_results_capacity = self.vision_results_tx.max_capacity();
        let event_depth = event_capacity.saturating_sub(self.events_tx.capacity());
        let ocr_depth = ocr_capacity.saturating_sub(self.ocr_tx.capacity());
        let on_demand_depth = on_demand_capacity.saturating_sub(self.on_demand_tx.capacity());
        let ocr_result_depth =
            ocr_results_capacity.saturating_sub(self.ocr_results_tx.capacity());
        let vision_result_depth =
            vision_results_capacity.saturating_sub(self.vision_results_tx.capacity());
        Ok(RuntimeMetricsSnapshot {
            frames_captured: self.metrics.frames_captured.load(Ordering::Relaxed),
            frames_replaced: self.metrics.frames_replaced.load(Ordering::Relaxed),
            frame_drop_rate: ratio(
                self.metrics.frames_replaced.load(Ordering::Relaxed),
                self.metrics.frames_captured.load(Ordering::Relaxed),
            ),
            events_enqueued: self.metrics.events_enqueued.load(Ordering::Relaxed),
            events_dropped: self.metrics.events_dropped.load(Ordering::Relaxed),
            event_loss_rate: ratio(
                self.metrics.events_dropped.load(Ordering::Relaxed),
                self.metrics.events_enqueued.load(Ordering::Relaxed)
                    + self.metrics.events_dropped.load(Ordering::Relaxed),
            ),
            ocr_enqueued: self.metrics.ocr_enqueued.load(Ordering::Relaxed),
            ocr_dropped: self.metrics.ocr_dropped.load(Ordering::Relaxed),
            ocr_queue_depth: ocr_depth,
            event_queue_depth: event_depth,
            frame_queue_depth: self.latest_frames.depth()?,
            ocr_result_queue_depth: ocr_result_depth,
            vision_result_queue_depth: vision_result_depth,
            on_demand_queue_depth: on_demand_depth,
            load_sample_queue_depth: self
                .load_samples_tx
                .max_capacity()
                .saturating_sub(self.load_samples_tx.capacity()),
            vision_dropped: self.metrics.vision_dropped.load(Ordering::Relaxed),
            vision_latency: latencies,
        })
    }
}

#[derive(Debug, Clone, Serialize)]
pub struct LatencySummary {
    pub samples: usize,
    pub p50_us: u64,
    pub p95_us: u64,
    pub p99_us: u64,
    pub mean_us: u64,
    pub max_us: u64,
}

#[derive(Debug, Clone, Serialize)]
pub struct RuntimeMetricsSnapshot {
    pub frames_captured: u64,
    pub frames_replaced: u64,
    pub frame_drop_rate: f64,
    pub events_enqueued: u64,
    pub events_dropped: u64,
    pub event_loss_rate: f64,
    pub ocr_enqueued: u64,
    pub ocr_dropped: u64,
    pub ocr_queue_depth: usize,
    pub event_queue_depth: usize,
    pub frame_queue_depth: usize,
    pub ocr_result_queue_depth: usize,
    pub vision_result_queue_depth: usize,
    pub on_demand_queue_depth: usize,
    pub load_sample_queue_depth: usize,
    pub vision_dropped: u64,
    pub vision_latency: LatencySummary,
}

pub struct RuntimeMetrics {
    frames_captured: AtomicU64,
    frames_replaced: AtomicU64,
    events_enqueued: AtomicU64,
    events_dropped: AtomicU64,
    ocr_enqueued: AtomicU64,
    ocr_dropped: AtomicU64,
    ocr_completed: AtomicU64,
    vision_completed: AtomicU64,
    vision_dropped: AtomicU64,
    allow_ocr: AtomicBool,
    latency_samples_us: Mutex<VecDeque<u64>>,
}

impl Default for RuntimeMetrics {
    fn default() -> Self {
        Self {
            frames_captured: AtomicU64::default(),
            frames_replaced: AtomicU64::default(),
            events_enqueued: AtomicU64::default(),
            events_dropped: AtomicU64::default(),
            ocr_enqueued: AtomicU64::default(),
            ocr_dropped: AtomicU64::default(),
            ocr_completed: AtomicU64::default(),
            vision_completed: AtomicU64::default(),
            vision_dropped: AtomicU64::default(),
            allow_ocr: AtomicBool::new(true),
            latency_samples_us: Mutex::default(),
        }
    }
}

impl RuntimeMetrics {
    pub fn record_vision_latency(&self, elapsed: Duration) -> Result<(), RuntimeError> {
        let sample = u64::try_from(elapsed.as_micros()).unwrap_or(u64::MAX);
        let mut samples = self
            .latency_samples_us
            .lock()
            .map_err(|_| RuntimeError::MetricsUnavailable)?;
        if samples.len() == LATENCY_SAMPLE_CAPACITY {
            samples.pop_front();
        }
        samples.push_back(sample);
        Ok(())
    }

    pub fn frame_counters(&self) -> (u64, u64) {
        (
            self.frames_captured.load(Ordering::Relaxed),
            self.frames_replaced.load(Ordering::Relaxed),
        )
    }

    fn latency_summary(&self) -> Result<LatencySummary, RuntimeError> {
        let mut samples = self
            .latency_samples_us
            .lock()
            .map_err(|_| RuntimeError::MetricsUnavailable)?
            .iter()
            .copied()
            .collect::<Vec<_>>();
        if samples.is_empty() {
            return Ok(LatencySummary {
                samples: 0,
                p50_us: 0,
                p95_us: 0,
                p99_us: 0,
                mean_us: 0,
                max_us: 0,
            });
        }
        samples.sort_unstable();
        let total = samples.iter().map(|sample| u128::from(*sample)).sum::<u128>();
        Ok(LatencySummary {
            samples: samples.len(),
            p50_us: percentile(&samples, 50),
            p95_us: percentile(&samples, 95),
            p99_us: percentile(&samples, 99),
            mean_us: u64::try_from(total / samples.len() as u128).unwrap_or(u64::MAX),
            max_us: *samples.last().unwrap_or(&0),
        })
    }
}

fn percentile(sorted: &[u64], percentile: usize) -> u64 {
    let index = percentile
        .saturating_mul(sorted.len())
        .div_ceil(100)
        .saturating_sub(1)
        .min(sorted.len() - 1);
    sorted[index]
}

fn ratio(numerator: u64, denominator: u64) -> f64 {
    if denominator == 0 {
        0.0
    } else {
        numerator as f64 / denominator as f64
    }
}

#[derive(Debug, Clone, Copy, Serialize)]
pub struct ProcessResources {
    pub rss_bytes: u64,
    pub cpu_time_ticks: u64,
}

pub fn process_resources() -> Result<ProcessResources, RuntimeError> {
    let status = fs::read_to_string("/proc/self/status")
        .map_err(|error| RuntimeError::Worker(error.to_string()))?;
    let rss_kib = status
        .lines()
        .find_map(|line| {
            line.strip_prefix("VmRSS:")
                .and_then(|value| value.split_whitespace().next())
                .and_then(|value| value.parse::<u64>().ok())
        })
        .ok_or(RuntimeError::MetricsUnavailable)?;
    let stat = fs::read_to_string("/proc/self/stat")
        .map_err(|error| RuntimeError::Worker(error.to_string()))?;
    let close = stat.rfind(')').ok_or(RuntimeError::MetricsUnavailable)?;
    let fields = stat[close + 1..].split_whitespace().collect::<Vec<_>>();
    let user_ticks = fields
        .get(11)
        .and_then(|value| value.parse::<u64>().ok())
        .ok_or(RuntimeError::MetricsUnavailable)?;
    let system_ticks = fields
        .get(12)
        .and_then(|value| value.parse::<u64>().ok())
        .ok_or(RuntimeError::MetricsUnavailable)?;
    Ok(ProcessResources {
        rss_bytes: rss_kib.saturating_mul(1024),
        cpu_time_ticks: user_ticks.saturating_add(system_ticks),
    })
}

#[derive(Debug, Clone, Copy)]
pub struct LoadSample {
    pub cpu_percent: Option<f32>,
    pub frame_queue_depth: usize,
    pub frame_queue_capacity: usize,
    pub ocr_queue_depth: usize,
    pub ocr_queue_capacity: usize,
    pub event_queue_depth: usize,
    pub event_queue_capacity: usize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct AdaptiveDecision {
    pub target_fps: u32,
    pub allow_ocr: bool,
    pub changed_rois_only: bool,
}

pub struct AdaptiveLoadController {
    min_fps: u32,
    max_fps: u32,
    target_fps: u32,
    overload_samples: u8,
    healthy_samples: u8,
}

impl AdaptiveLoadController {
    pub fn new(min_fps: u32, target_fps: u32, max_fps: u32) -> Result<Self, RuntimeError> {
        if min_fps == 0 || target_fps < min_fps || max_fps < target_fps || max_fps > MAX_TARGET_FPS
        {
            return Err(RuntimeError::InvalidConfiguration);
        }
        Ok(Self {
            min_fps,
            max_fps,
            target_fps,
            overload_samples: 0,
            healthy_samples: 0,
        })
    }

    pub fn observe(&mut self, sample: LoadSample) -> AdaptiveDecision {
        let overloaded = sample.cpu_percent.is_some_and(|cpu| cpu >= 85.0)
            || saturated(sample.frame_queue_depth, sample.frame_queue_capacity)
            || saturated(sample.ocr_queue_depth, sample.ocr_queue_capacity)
            || saturated(sample.event_queue_depth, sample.event_queue_capacity);
        if overloaded {
            self.overload_samples = self.overload_samples.saturating_add(1);
            self.healthy_samples = 0;
            if self.overload_samples >= 2 {
                self.target_fps = (self.target_fps.saturating_mul(3) / 4).max(self.min_fps);
            }
        } else {
            self.overload_samples = 0;
            self.healthy_samples = self.healthy_samples.saturating_add(1);
            if self.healthy_samples >= 5 {
                self.target_fps = self.target_fps.saturating_add(1).min(self.max_fps);
                self.healthy_samples = 0;
            }
        }
        AdaptiveDecision {
            target_fps: self.target_fps,
            allow_ocr: !overloaded,
            changed_rois_only: overloaded,
        }
    }
}

#[derive(Clone)]
pub struct AdaptiveSignals {
    target_fps: watch::Sender<u32>,
    allow_ocr: watch::Sender<bool>,
    changed_rois_only: watch::Sender<bool>,
}

pub struct AdaptiveReceivers {
    pub target_fps: watch::Receiver<u32>,
    pub allow_ocr: watch::Receiver<bool>,
    pub changed_rois_only: watch::Receiver<bool>,
}

pub fn adaptive_channels(
    initial_fps: u32,
) -> Result<(AdaptiveSignals, AdaptiveReceivers), RuntimeError> {
    if !(1..=MAX_TARGET_FPS).contains(&initial_fps) {
        return Err(RuntimeError::InvalidConfiguration);
    }
    let (target_fps, target_rx) = watch::channel(initial_fps);
    let (allow_ocr, allow_ocr_rx) = watch::channel(true);
    let (changed_rois_only, changed_rois_rx) = watch::channel(false);
    Ok((
        AdaptiveSignals {
            target_fps,
            allow_ocr,
            changed_rois_only,
        },
        AdaptiveReceivers {
            target_fps: target_rx,
            allow_ocr: allow_ocr_rx,
            changed_rois_only: changed_rois_rx,
        },
    ))
}

pub async fn run_adaptive_worker(
    mut samples: mpsc::Receiver<LoadSample>,
    mut controller: AdaptiveLoadController,
    signals: AdaptiveSignals,
    metrics: Arc<RuntimeMetrics>,
    mut stop: watch::Receiver<bool>,
) {
    if *stop.borrow() {
        return;
    }
    loop {
        tokio::select! {
            sample = samples.recv() => {
                let Some(sample) = sample else {
                    return;
                };
                let decision = controller.observe(sample);
                signals.target_fps.send_replace(decision.target_fps);
                signals.allow_ocr.send_replace(decision.allow_ocr);
                signals.changed_rois_only.send_replace(decision.changed_rois_only);
                metrics.allow_ocr.store(decision.allow_ocr, Ordering::Relaxed);
            }
            changed = stop.changed() => {
                if changed.is_err() || *stop.borrow() {
                    return;
                }
            }
        }
    }
}

fn saturated(depth: usize, capacity: usize) -> bool {
    capacity > 0 && depth.saturating_mul(4) >= capacity.saturating_mul(3)
}

#[derive(Clone)]
pub struct RuntimeControlSignals {
    paused: watch::Sender<bool>,
    cache_clear: broadcast::Sender<()>,
}

impl RuntimeControlSignals {
    pub fn new() -> Self {
        let (paused, _) = watch::channel(false);
        let (cache_clear, _) = broadcast::channel(8);
        Self { paused, cache_clear }
    }

    pub fn subscribe_paused(&self) -> watch::Receiver<bool> {
        self.paused.subscribe()
    }

    pub fn subscribe_cache_clear(&self) -> broadcast::Receiver<()> {
        self.cache_clear.subscribe()
    }
}

impl Default for RuntimeControlSignals {
    fn default() -> Self {
        Self::new()
    }
}

pub async fn run_control_worker(
    mut commands: mpsc::Receiver<ControlCommand>,
    signals: RuntimeControlSignals,
    latest_frames: Arc<LatestFrameQueue>,
    mut stop: watch::Receiver<bool>,
) {
    if *stop.borrow() {
        return;
    }
    loop {
        tokio::select! {
            command = commands.recv() => {
                match command {
                    Some(ControlCommand::Pause(reply)) => {
                        signals.paused.send_replace(true);
                        let _ = latest_frames.clear();
                        let _ = signals.cache_clear.send(());
                        let _ = reply.send(Ok(()));
                    }
                    Some(ControlCommand::Resume(reply)) => {
                        signals.paused.send_replace(false);
                        let _ = reply.send(Ok(()));
                    }
                    Some(ControlCommand::ClearCache(reply)) => {
                        let _ = signals.cache_clear.send(());
                        let _ = reply.send(Ok(()));
                    }
                    None => return,
                }
            }
            changed = stop.changed() => {
                if changed.is_err() || *stop.borrow() {
                    return;
                }
            }
        }
    }
}

pub async fn run_x11_capture(
    latest_frames: Arc<LatestFrameQueue>,
    metrics: Arc<RuntimeMetrics>,
    display_name: Option<String>,
    display_index: usize,
    mut target_fps: watch::Receiver<u32>,
    mut paused: watch::Receiver<bool>,
    mut stop: watch::Receiver<bool>,
) -> Result<(), RuntimeError> {
    let initial_display = display_name.clone();
    let mut capture = task::spawn_blocking(move || X11Capture::connect(initial_display.as_deref()))
        .await
        .map_err(|error| RuntimeError::Worker(error.to_string()))?
        .map_err(capture_error)?;

    // Deadline pacing (Astra design): interval ticks are scheduled from a
    // fixed timeline, so capture duration no longer adds to the frame period.
    // Missed ticks are skipped instead of bursting to catch up.
    let mut ticker = {
        let fps = (*target_fps.borrow()).clamp(1, MAX_TARGET_FPS);
        let mut ticker = interval(Duration::from_secs_f64(1.0 / f64::from(fps)));
        ticker.set_missed_tick_behavior(MissedTickBehavior::Skip);
        ticker
    };
    loop {
        if *stop.borrow() {
            return Ok(());
        }
        let fps = *target_fps.borrow();
        if !(1..=MAX_TARGET_FPS).contains(&fps) {
            return Err(RuntimeError::InvalidConfiguration);
        }
        tokio::select! {
            _ = ticker.tick() => {
                if *paused.borrow() {
                    let _ = latest_frames.clear();
                    continue;
                }
                let (next_capture, frame_result) = task::spawn_blocking(move || {
                    let result = capture.capture_display(display_index);
                    (capture, result)
                })
                .await
                .map_err(|error| RuntimeError::Worker(error.to_string()))?;
                capture = next_capture;
                let frame = frame_result.map_err(capture_error)?;
                if *paused.borrow() {
                    continue;
                }
                let replaced = latest_frames.publish(frame)?;
                metrics.frames_captured.fetch_add(1, Ordering::Relaxed);
                if replaced {
                    metrics.frames_replaced.fetch_add(1, Ordering::Relaxed);
                }
            }
            changed = target_fps.changed() => {
                if changed.is_err() {
                    return Ok(());
                }
                let fps = (*target_fps.borrow()).clamp(1, MAX_TARGET_FPS);
                ticker = interval(Duration::from_secs_f64(1.0 / f64::from(fps)));
                ticker.set_missed_tick_behavior(MissedTickBehavior::Skip);
            }
            changed = paused.changed() => {
                if changed.is_err() {
                    return Ok(());
                }
                if *paused.borrow() {
                    let _ = latest_frames.clear();
                }
            }
            changed = stop.changed() => {
                if changed.is_err() || *stop.borrow() {
                    return Ok(());
                }
            }
        }
    }
}

fn capture_error(error: CaptureError) -> RuntimeError {
    RuntimeError::Capture(error.to_string())
}

pub async fn run_vision_worker(
    latest_frames: Arc<LatestFrameQueue>,
    results: mpsc::Sender<AnalysisResult>,
    metrics: Arc<RuntimeMetrics>,
    mut paused: watch::Receiver<bool>,
    mut stop: watch::Receiver<bool>,
) -> Result<(), RuntimeError> {
    if *stop.borrow() {
        return Ok(());
    }
    loop {
        tokio::select! {
            changed = stop.changed() => {
                if changed.is_err() || *stop.borrow() {
                    return Ok(());
                }
            }
            changed = paused.changed() => {
                if changed.is_err() {
                    return Ok(());
                }
                if *paused.borrow() {
                    let _ = latest_frames.clear();
                }
            }
            frame = latest_frames.take() => {
                let frame = frame?;
                if *paused.borrow() {
                    continue;
                }
                let started = Instant::now();
                let analysis = task::spawn_blocking(move || {
                    let roi = Bounds {
                        x: 0,
                        y: 0,
                        width: frame.width,
                        height: frame.height,
                    };
                    VisionEngine::default().analyze_frame(&frame, roi)
                })
                .await
                .map_err(|error| RuntimeError::Worker(error.to_string()))?
                .map_err(|error| RuntimeError::Vision(error.to_string()))?;
                metrics.record_vision_latency(started.elapsed())?;
                if results.try_send(analysis).is_ok() {
                    metrics.vision_completed.fetch_add(1, Ordering::Relaxed);
                } else {
                    metrics.vision_dropped.fetch_add(1, Ordering::Relaxed);
                }
            }
        }
    }
}

pub async fn run_ocr_worker(
    mut jobs: mpsc::Receiver<OcrJob>,
    results: mpsc::Sender<OcrJobResult>,
    mut cache_clear: broadcast::Receiver<()>,
    mut paused: watch::Receiver<bool>,
    mut stop: watch::Receiver<bool>,
    metrics: Arc<RuntimeMetrics>,
) -> Result<(), RuntimeError> {
    if *stop.borrow() {
        return Ok(());
    }
    let mut cache = OcrCache::new(MAX_OCR_QUEUE_CAPACITY)
        .map_err(|error| RuntimeError::Ocr(error.to_string()))?;
    loop {
        tokio::select! {
            job = jobs.recv() => {
                let Some(job) = job else {
                    return Ok(());
                };
                if *paused.borrow() {
                    metrics.ocr_dropped.fetch_add(1, Ordering::Relaxed);
                    continue;
                }
                let cache_for_worker = cache;
                let frame_sequence = job.frame.sequence;
                let (next_cache, outcome) = task::spawn_blocking(move || {
                    let mut cache = cache_for_worker;
                    let result = cache.recognize(
                        &OcrEngine::default(),
                        &job.frame,
                        &job.roi,
                        &job.language,
                        job.semantic_text_available,
                        job.sensitive_region,
                    );
                    (cache, result)
                })
                .await
                .map_err(|error| RuntimeError::Worker(error.to_string()))?;
                cache = next_cache;
                let result = outcome.map_err(|error| error.to_string());
                if results.try_send(OcrJobResult {
                    frame_sequence,
                    result,
                })
                .is_ok()
                {
                    metrics.ocr_completed.fetch_add(1, Ordering::Relaxed);
                } else {
                    metrics.ocr_dropped.fetch_add(1, Ordering::Relaxed);
                }
            }
            cleared = cache_clear.recv() => {
                match cleared {
                    Ok(()) | Err(broadcast::error::RecvError::Lagged(_)) => cache.clear(),
                    Err(broadcast::error::RecvError::Closed) => return Ok(()),
                }
            }
            changed = paused.changed() => {
                if changed.is_err() {
                    return Ok(());
                }
                if *paused.borrow() {
                    cache.clear();
                    while jobs.try_recv().is_ok() {
                        metrics.ocr_dropped.fetch_add(1, Ordering::Relaxed);
                    }
                }
            }
            changed = stop.changed() => {
                if changed.is_err() || *stop.borrow() {
                    return Ok(());
                }
            }
        }
    }
}

pub async fn run_accessibility_snapshot(
    max_elements: usize,
    max_depth: usize,
) -> Result<visioncore_accessibility::AtspiSnapshot, RuntimeError> {
    task::spawn_blocking(move || {
        let client = visioncore_accessibility::AtspiClient::connect()
            .map_err(|error| RuntimeError::Worker(error.to_string()))?;
        client
            .snapshot(max_elements, max_depth)
            .map_err(|error| RuntimeError::Worker(error.to_string()))
    })
    .await
    .map_err(|error| RuntimeError::Worker(error.to_string()))?
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{
        process::Command,
        sync::atomic::AtomicBool,
        thread,
    };
    use visioncore_common::{Confidence, PixelFormat};

    fn fixture_frame(sequence: u64, width: u32, height: u32) -> Frame {
        Frame {
            display_id: "synthetic-fixture-display".to_owned(),
            width,
            height,
            stride: width as usize * 4,
            pixel_format: PixelFormat::Rgba8,
            timestamp_ns: sequence as u128,
            sequence,
            pixels: (0..width * height)
                .flat_map(|index| {
                    let value = if index % 16 < 8 { 0 } else { 255 };
                    [value, value, value, 255]
                })
                .collect(),
        }
    }

    fn fixture_event(sequence: u64) -> Event {
        Event {
            event_id: sequence,
            sequence,
            event_type: "CHANGED".to_owned(),
            object_id: Some("fixture-object".to_owned()),
            timestamp_ns: sequence as u128,
            confidence: Confidence::new(0.9).unwrap(),
        }
    }

    #[tokio::test]
    async fn latest_frame_queue_replaces_old_frames_and_preserves_latest_sequence() {
        let queue = LatestFrameQueue::default();
        assert!(!queue.publish(fixture_frame(1, 2, 2)).unwrap());
        assert!(queue.publish(fixture_frame(2, 2, 2)).unwrap());
        assert!(queue.publish(fixture_frame(3, 2, 2)).unwrap());
        assert_eq!(queue.replaced_frames(), 2);
        assert_eq!(queue.depth().unwrap(), 1);
        assert_eq!(queue.take().await.unwrap().sequence, 3);
        assert_eq!(queue.depth().unwrap(), 0);
    }

    #[tokio::test]
    async fn bounded_priority_queues_report_backpressure_instead_of_silent_loss() {
        let (queues, _workers) = RuntimeQueues::new(RuntimeConfig {
            target_fps: 15,
            min_fps: 2,
            ocr_queue_capacity: 2,
        })
        .unwrap();
        let frame = Arc::new(fixture_frame(1, 2, 2));
        let job = || OcrJob {
            frame: Arc::clone(&frame),
            roi: Bounds {
                x: 0,
                y: 0,
                width: 2,
                height: 2,
            },
            language: "eng".to_owned(),
            semantic_text_available: false,
            sensitive_region: false,
        };
        assert!(queues.try_queue_ocr(job()).is_ok());
        assert!(queues.try_queue_ocr(job()).is_ok());
        assert!(matches!(
            queues.try_queue_ocr(job()),
            Err(RuntimeError::OcrQueueFull)
        ));
        let metrics = queues.metrics().unwrap();
        assert_eq!(metrics.ocr_queue_depth, 2);
        assert_eq!(metrics.ocr_dropped, 1);

        for sequence in 1..=EVENT_QUEUE_CAPACITY as u64 {
            queues.try_publish_event(fixture_event(sequence)).unwrap();
        }
        assert!(matches!(
            queues.try_publish_event(fixture_event(EVENT_QUEUE_CAPACITY as u64 + 1)),
            Err(RuntimeError::EventQueueFull)
        ));
        assert_eq!(queues.metrics().unwrap().events_dropped, 1);
    }

    #[tokio::test]
    async fn adaptive_worker_updates_capture_and_ocr_signals() {
        let (queues, workers) = RuntimeQueues::new(RuntimeConfig::default()).unwrap();
        let (signals, mut receivers) = adaptive_channels(16).unwrap();
        let (stop_tx, stop_rx) = watch::channel(false);
        let worker = tokio::spawn(run_adaptive_worker(
            workers.load_samples,
            AdaptiveLoadController::new(2, 16, 20).unwrap(),
            signals,
            Arc::clone(&queues.metrics),
            stop_rx,
        ));
        let overloaded = LoadSample {
            cpu_percent: Some(90.0),
            frame_queue_depth: 0,
            frame_queue_capacity: 1,
            ocr_queue_depth: 0,
            ocr_queue_capacity: 8,
            event_queue_depth: 0,
            event_queue_capacity: 256,
        };
        queues.try_report_load(overloaded).unwrap();
        queues.try_report_load(overloaded).unwrap();
        tokio::time::timeout(Duration::from_secs(1), receivers.target_fps.changed())
            .await
            .unwrap()
            .unwrap();
        receivers.allow_ocr.changed().await.unwrap();
        receivers.changed_rois_only.changed().await.unwrap();
        assert_eq!(*receivers.target_fps.borrow(), 12);
        assert!(!*receivers.allow_ocr.borrow());
        assert!(*receivers.changed_rois_only.borrow());

        let job = OcrJob {
            frame: Arc::new(fixture_frame(1, 2, 2)),
            roi: Bounds {
                x: 0,
                y: 0,
                width: 2,
                height: 2,
            },
            language: "eng".to_owned(),
            semantic_text_available: false,
            sensitive_region: false,
        };
        assert!(matches!(
            queues.try_queue_ocr(job),
            Err(RuntimeError::OcrSuppressed)
        ));

        let _ = stop_tx.send(true);
        worker.await.unwrap();
    }

    #[test]
    fn adaptive_controller_degrades_low_priority_work_and_recovers_gradually() {
        let mut controller = AdaptiveLoadController::new(2, 16, 20).unwrap();
        let overloaded = LoadSample {
            cpu_percent: Some(92.0),
            frame_queue_depth: 1,
            frame_queue_capacity: 1,
            ocr_queue_depth: 8,
            ocr_queue_capacity: 8,
            event_queue_depth: 0,
            event_queue_capacity: 256,
        };
        controller.observe(overloaded);
        let degraded = controller.observe(overloaded);
        assert!(degraded.target_fps < 16);
        assert!(!degraded.allow_ocr);
        assert!(degraded.changed_rois_only);

        let healthy = LoadSample {
            cpu_percent: Some(10.0),
            frame_queue_depth: 0,
            frame_queue_capacity: 1,
            ocr_queue_depth: 0,
            ocr_queue_capacity: 8,
            event_queue_depth: 0,
            event_queue_capacity: 256,
        };
        for _ in 0..5 {
            controller.observe(healthy);
        }
        assert!(controller.observe(healthy).target_fps >= degraded.target_fps);
    }

    #[test]
    fn latency_percentiles_and_process_resources_are_measured() {
        let metrics = RuntimeMetrics::default();
        let resources_before = process_resources().unwrap();
        let tick_rate_output = Command::new("getconf")
            .arg("CLK_TCK")
            .output()
            .expect("getconf must expose Linux process tick frequency");
        assert!(tick_rate_output.status.success());
        let tick_rate = String::from_utf8(tick_rate_output.stdout)
            .unwrap()
            .trim()
            .parse::<f64>()
            .unwrap();
        assert!(tick_rate > 0.0);
        let sampling = Arc::new(AtomicBool::new(true));
        let samples = Arc::new(Mutex::new(Vec::new()));
        let sampler_flag = Arc::clone(&sampling);
        let sampler_samples = Arc::clone(&samples);
        let sampler = thread::spawn(move || {
            while sampler_flag.load(Ordering::Relaxed) {
                sampler_samples
                    .lock()
                    .unwrap()
                    .push((Instant::now(), process_resources().unwrap()));
                thread::sleep(Duration::from_millis(10));
            }
        });
        let frame = fixture_frame(1, 64, 64);
        let roi = Bounds {
            x: 0,
            y: 0,
            width: frame.width,
            height: frame.height,
        };
        let started = Instant::now();
        for _ in 0..200 {
            let sample_started = Instant::now();
            let _ = VisionEngine::default().analyze_frame(&frame, roi.clone()).unwrap();
            metrics
                .record_vision_latency(sample_started.elapsed())
                .unwrap();
        }
        let elapsed = started.elapsed();
        sampling.store(false, Ordering::Relaxed);
        sampler.join().unwrap();
        let resources_after = process_resources().unwrap();
        let latencies = metrics.latency_summary().unwrap();
        let samples = samples.lock().unwrap();
        assert!(samples.len() >= 2);
        let rss_average = samples
            .iter()
            .map(|(_, sample)| u128::from(sample.rss_bytes))
            .sum::<u128>()
            / samples.len() as u128;
        let mut cpu_samples = Vec::new();
        for pair in samples.windows(2) {
            let elapsed_seconds = pair[1].0.duration_since(pair[0].0).as_secs_f64();
            if elapsed_seconds > 0.0 {
                let tick_delta = pair[1]
                    .1
                    .cpu_time_ticks
                    .saturating_sub(pair[0].1.cpu_time_ticks);
                cpu_samples.push(tick_delta as f64 / tick_rate / elapsed_seconds * 100.0);
            }
        }
        let cpu_average = cpu_samples.iter().sum::<f64>() / cpu_samples.len() as f64;
        let cpu_peak = cpu_samples.iter().copied().fold(0.0_f64, f64::max);
        let rss_peak = samples
            .iter()
            .map(|(_, sample)| sample.rss_bytes)
            .max()
            .unwrap_or_default();
        assert_eq!(latencies.samples, 200);
        assert!(latencies.p50_us <= latencies.p95_us);
        assert!(latencies.p95_us <= latencies.p99_us);
        assert!(latencies.p99_us <= latencies.max_us);
        assert!(resources_after.rss_bytes > 0);
        assert!(!cpu_samples.is_empty());
        println!(
            "P9_SYNTHETIC_METRICS fixture=64x64 samples={} elapsed_ms={} p50_us={} p95_us={} p99_us={} mean_us={} max_us={} cpu_avg_percent={:.2} cpu_peak_percent={:.2} rss_avg_bytes={} rss_peak_bytes={} rss_before_bytes={} rss_after_bytes={} cpu_ticks_before={} cpu_ticks_after={} hardware_acceleration=false",
            latencies.samples,
            elapsed.as_millis(),
            latencies.p50_us,
            latencies.p95_us,
            latencies.p99_us,
            latencies.mean_us,
            latencies.max_us,
            cpu_average,
            cpu_peak,
            rss_average,
            rss_peak,
            resources_before.rss_bytes,
            resources_after.rss_bytes,
            resources_before.cpu_time_ticks,
            resources_after.cpu_time_ticks
        );
    }

    #[tokio::test]
    async fn runtime_pause_clears_the_latest_frame_and_signals_cache_clear() {
        let (command_tx, command_rx) = mpsc::channel(4);
        let signals = RuntimeControlSignals::new();
        let paused = signals.subscribe_paused();
        let mut cache_cleared = signals.subscribe_cache_clear();
        let queue = Arc::new(LatestFrameQueue::default());
        queue.publish(fixture_frame(1, 2, 2)).unwrap();
        let (stop_tx, stop_rx) = watch::channel(false);
        let worker = tokio::spawn(run_control_worker(
            command_rx,
            signals,
            Arc::clone(&queue),
            stop_rx,
        ));

        let (reply, result) = oneshot::channel();
        command_tx.send(ControlCommand::Pause(reply)).await.unwrap();
        result.await.unwrap().unwrap();
        assert!(*paused.borrow());
        assert_eq!(queue.depth().unwrap(), 0);
        cache_cleared.recv().await.unwrap();

        let _ = stop_tx.send(true);
        worker.await.unwrap();
    }

    #[test]
    fn runtime_configuration_rejects_unbounded_or_unsupported_rates() {
        assert!(
            RuntimeConfig {
                target_fps: 61,
                min_fps: 2,
                ocr_queue_capacity: 1,
            }
            .validate()
            .is_err()
        );
        assert!(
            RuntimeConfig {
                target_fps: 15,
                min_fps: 2,
                ocr_queue_capacity: MAX_OCR_QUEUE_CAPACITY + 1,
            }
            .validate()
            .is_err()
        );
    }

}
