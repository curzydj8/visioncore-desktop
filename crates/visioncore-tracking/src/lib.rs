#![forbid(unsafe_code)]

use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use std::collections::{BTreeMap, HashSet};
use visioncore_fusion::{FusedField, FusedObject};
use visioncore_memory::{MemoryError, MetadataStore, StoredEvent};

const MISSING_SNAPSHOTS_BEFORE_HIDDEN: u8 = 2;
const REMOVAL_GRACE_NS: u128 = 30_000_000_000;

#[derive(Debug)]
pub enum TrackingError {
    Memory(MemoryError),
    Json(serde_json::Error),
    DuplicateSourceKey(String),
}

impl std::fmt::Display for TrackingError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Memory(error) => error.fmt(formatter),
            Self::Json(error) => write!(formatter, "tracking state serialization error: {error}"),
            Self::DuplicateSourceKey(key) => {
                write!(formatter, "snapshot contains duplicate source key: {key}")
            }
        }
    }
}

impl std::error::Error for TrackingError {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        match self {
            Self::Memory(error) => Some(error),
            Self::Json(error) => Some(error),
            Self::DuplicateSourceKey(_) => None,
        }
    }
}

impl From<MemoryError> for TrackingError {
    fn from(error: MemoryError) -> Self {
        Self::Memory(error)
    }
}

impl From<serde_json::Error> for TrackingError {
    fn from(error: serde_json::Error) -> Self {
        Self::Json(error)
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
struct TrackedObject {
    stable_id: String,
    source_key: String,
    fused: FusedObject,
    first_seen_ns: u128,
    last_seen_ns: u128,
    last_changed_ns: u128,
    state_version: u64,
    visible: bool,
    missing_snapshots: u8,
    removed: bool,
    pending_bounds: Option<visioncore_common::Bounds>,
    pending_bounds_count: u8,
    pending_visibility: Option<bool>,
    pending_visibility_count: u8,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EventKind {
    New,
    Visible,
    Changed,
    Moved,
    Resized,
    Focused,
    Unfocused,
    Enabled,
    Disabled,
    Selected,
    Deselected,
    Hidden,
    Removed,
    Unknown,
}

impl EventKind {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::New => "NEW",
            Self::Visible => "VISIBLE",
            Self::Changed => "CHANGED",
            Self::Moved => "MOVED",
            Self::Resized => "RESIZED",
            Self::Focused => "FOCUSED",
            Self::Unfocused => "UNFOCUSED",
            Self::Enabled => "ENABLED",
            Self::Disabled => "DISABLED",
            Self::Selected => "SELECTED",
            Self::Deselected => "DESELECTED",
            Self::Hidden => "HIDDEN",
            Self::Removed => "REMOVED",
            Self::Unknown => "UNKNOWN",
        }
    }
}

struct PendingEvent {
    kind: EventKind,
    object_id: String,
    timestamp_ns: u128,
    before: Option<Value>,
    after: Option<Value>,
    details: Value,
    confidence: f32,
}

enum MatchResult {
    Matched(String),
    Unmatched,
    Ambiguous,
}

pub struct Tracker {
    store: MetadataStore,
    objects: BTreeMap<String, TrackedObject>,
}

impl Tracker {
    pub fn new(store: MetadataStore) -> Result<Self, TrackingError> {
        let mut objects = BTreeMap::new();
        for stored in store.list_objects()? {
            let tracked: TrackedObject = serde_json::from_value(stored.payload)?;
            objects.insert(tracked.stable_id.clone(), tracked);
        }
        Ok(Self { store, objects })
    }

    pub fn update(
        &mut self,
        observations: Vec<FusedObject>,
        timestamp_ns: u128,
    ) -> Result<Vec<StoredEvent>, TrackingError> {
        let mut keys = HashSet::new();
        for object in &observations {
            if !keys.insert(object.object_id.clone()) {
                return Err(TrackingError::DuplicateSourceKey(object.object_id.clone()));
            }
        }

        let mut seen = HashSet::new();
        let mut pending_events = Vec::new();
        for incoming in observations {
            let match_result = self.find_match(&incoming, timestamp_ns);
            let stable_id = if let MatchResult::Matched(stable_id) = match_result {
                stable_id
            } else {
                let stable_id = self.store.allocate_object_id()?;
                let initially_visible = incoming.visible.selected.unwrap_or(true);
                let ambiguous = matches!(&match_result, MatchResult::Ambiguous);
                let tracked = TrackedObject {
                    stable_id: stable_id.clone(),
                    source_key: incoming.object_id.clone(),
                    fused: incoming.clone(),
                    first_seen_ns: timestamp_ns,
                    last_seen_ns: timestamp_ns,
                    last_changed_ns: timestamp_ns,
                    state_version: 1,
                    visible: initially_visible,
                    missing_snapshots: 0,
                    removed: false,
                    pending_bounds: None,
                    pending_bounds_count: 0,
                    pending_visibility: None,
                    pending_visibility_count: 0,
                };
                if ambiguous {
                    pending_events.push(PendingEvent {
                        kind: EventKind::Unknown,
                        object_id: stable_id.clone(),
                        timestamp_ns,
                        before: None,
                        after: None,
                        details: json!({"reason": "ambiguous_semantic_match"}),
                        confidence: confidence(&incoming),
                    });
                }
                pending_events.push(PendingEvent {
                    kind: EventKind::New,
                    object_id: stable_id.clone(),
                    timestamp_ns,
                    before: None,
                    after: Some(json!({"visible": initially_visible})),
                    details: json!({
                        "reason": if ambiguous {
                            "ambiguous_identity_reconstruction"
                        } else {
                            "first_observation"
                        }
                    }),
                    confidence: confidence(&incoming),
                });
                self.objects.insert(stable_id.clone(), tracked);
                stable_id
            };

            if !seen.insert(stable_id.clone()) {
                continue;
            }
            if let Some(tracked) = self.objects.get_mut(&stable_id) {
                if tracked.last_seen_ns != timestamp_ns || tracked.source_key != incoming.object_id {
                    collect_update_events(tracked, incoming, timestamp_ns, &mut pending_events);
                }
                tracked.source_key = tracked.fused.object_id.clone();
                tracked.last_seen_ns = timestamp_ns;
                tracked.missing_snapshots = 0;
                if tracked.removed {
                    tracked.removed = false;
                    tracked.visible = true;
                    tracked.state_version = tracked.state_version.saturating_add(1);
                    tracked.last_changed_ns = timestamp_ns;
                    pending_events.push(PendingEvent {
                        kind: EventKind::Visible,
                        object_id: stable_id.clone(),
                        timestamp_ns,
                        before: Some(json!({"visible": false})),
                        after: Some(json!({"visible": true})),
                        details: json!({"reason": "reappeared"}),
                        confidence: confidence(&tracked.fused),
                    });
                }
                self.store
                    .save_object(&stable_id, timestamp_ns, tracked)?;
            }
        }

        let existing_ids: Vec<String> = self.objects.keys().cloned().collect();
        for stable_id in existing_ids {
            if seen.contains(&stable_id) {
                continue;
            }
            let Some(tracked) = self.objects.get_mut(&stable_id) else {
                continue;
            };
            tracked.missing_snapshots = tracked.missing_snapshots.saturating_add(1);
            if tracked.visible && tracked.missing_snapshots >= MISSING_SNAPSHOTS_BEFORE_HIDDEN {
                tracked.visible = false;
                tracked.state_version = tracked.state_version.saturating_add(1);
                tracked.last_changed_ns = timestamp_ns;
                pending_events.push(PendingEvent {
                    kind: EventKind::Hidden,
                    object_id: stable_id.clone(),
                    timestamp_ns,
                    before: Some(json!({"visible": true})),
                    after: Some(json!({"visible": false})),
                    details: json!({"reason": "absent_from_consecutive_snapshots"}),
                    confidence: confidence(&tracked.fused),
                });
            }
            if !tracked.visible
                && !tracked.removed
                && timestamp_ns.saturating_sub(tracked.last_seen_ns) >= REMOVAL_GRACE_NS
            {
                tracked.removed = true;
                tracked.state_version = tracked.state_version.saturating_add(1);
                tracked.last_changed_ns = timestamp_ns;
                pending_events.push(PendingEvent {
                    kind: EventKind::Removed,
                    object_id: stable_id.clone(),
                    timestamp_ns,
                    before: Some(json!({"removed": false})),
                    after: Some(json!({"removed": true})),
                    details: json!({"reason": "removal_grace_elapsed"}),
                    confidence: confidence(&tracked.fused),
                });
            }
            self.store
                .save_object(&stable_id, tracked.last_seen_ns, tracked)?;
        }

        pending_events
            .into_iter()
            .map(|event| self.persist_event(event))
            .collect()
    }

    pub fn objects(&self) -> impl Iterator<Item = (&str, &FusedObject, u64, bool)> {
        self.objects.values().map(|tracked| {
            (
                tracked.stable_id.as_str(),
                &tracked.fused,
                tracked.state_version,
                tracked.visible,
            )
        })
    }

    pub fn events_after(
        &self,
        sequence: u64,
        limit: usize,
    ) -> Result<Vec<StoredEvent>, TrackingError> {
        Ok(self.store.events_after(sequence, limit)?)
    }

    pub fn prune_history_before(
        &self,
        timestamp_ns: u128,
    ) -> Result<usize, TrackingError> {
        Ok(self.store.delete_events_before(timestamp_ns)?)
    }

    fn find_match(&self, incoming: &FusedObject, timestamp_ns: u128) -> MatchResult {
        if let Some(exact) = self
            .objects
            .values()
            .find(|tracked| tracked.source_key == incoming.object_id)
        {
            return MatchResult::Matched(exact.stable_id.clone());
        }

        let mut candidates: Vec<(&TrackedObject, u8)> = self
            .objects
            .values()
            .filter_map(|tracked| {
                if tracked.removed
                    || timestamp_ns.saturating_sub(tracked.last_seen_ns) > REMOVAL_GRACE_NS
                {
                    return None;
                }
                let score = semantic_match_score(&tracked.fused, incoming)?;
                Some((tracked, score))
            })
            .collect();
        candidates.sort_by(|left, right| {
            right
                .1
                .cmp(&left.1)
                .then_with(|| left.0.stable_id.cmp(&right.0.stable_id))
        });
        match candidates.as_slice() {
            [(tracked, _)] => MatchResult::Matched(tracked.stable_id.clone()),
            [(best, best_score), (_, next_score), ..] if best_score > next_score => {
                MatchResult::Matched(best.stable_id.clone())
            }
            [] => MatchResult::Unmatched,
            _ => MatchResult::Ambiguous,
        }
    }

    fn persist_event(&self, event: PendingEvent) -> Result<StoredEvent, TrackingError> {
        let payload = json!({
            "before": event.before,
            "after": event.after,
            "details": event.details,
            "confidence": event.confidence,
        });
        Ok(self.store.append_event(
            event.kind.as_str(),
            Some(&event.object_id),
            event.timestamp_ns,
            &payload,
        )?)
    }
}

fn collect_update_events(
    tracked: &mut TrackedObject,
    incoming: FusedObject,
    timestamp_ns: u128,
    events: &mut Vec<PendingEvent>,
) {
    let stable_id = tracked.stable_id.clone();
    let old = tracked.fused.clone();
    let initial_event_count = events.len();
    let mut changed_fields = Vec::new();
    let old_bounds = old.bounds.selected.clone();
    let incoming_bounds = incoming.bounds.selected.clone();

    let accepted_bounds = if incoming_bounds.is_some() && incoming_bounds != old_bounds {
        if old_bounds.is_none() {
            tracked.pending_bounds = None;
            tracked.pending_bounds_count = 0;
            incoming_bounds.clone()
        } else if incoming_bounds == tracked.pending_bounds {
            tracked.pending_bounds_count = tracked.pending_bounds_count.saturating_add(1);
            if tracked.pending_bounds_count >= 2 {
                tracked.pending_bounds = None;
                tracked.pending_bounds_count = 0;
                incoming_bounds.clone()
            } else {
                old_bounds.clone()
            }
        } else {
            tracked.pending_bounds = incoming_bounds.clone();
            tracked.pending_bounds_count = 1;
            old_bounds.clone()
        }
    } else {
        tracked.pending_bounds = None;
        tracked.pending_bounds_count = 0;
        old_bounds.clone()
    };

    for (field, before, after) in [
        ("role", old.role.selected.as_ref(), incoming.role.selected.as_ref()),
        ("name", old.name.selected.as_ref(), incoming.name.selected.as_ref()),
        ("text", old.text.selected.as_ref(), incoming.text.selected.as_ref()),
    ] {
        if let (Some(before), Some(after)) = (before, after) {
            if before != after {
                changed_fields.push(field);
            }
        }
    }

    for (field, before, after, true_kind, false_kind) in [
        (
            "focused",
            old.focused.selected,
            incoming.focused.selected,
            EventKind::Focused,
            EventKind::Unfocused,
        ),
        (
            "enabled",
            old.enabled.selected,
            incoming.enabled.selected,
            EventKind::Enabled,
            EventKind::Disabled,
        ),
        (
            "selected",
            old.selected.selected,
            incoming.selected.selected,
            EventKind::Selected,
            EventKind::Deselected,
        ),
    ] {
        if let (Some(before), Some(after)) = (before, after) {
            if before != after {
                events.push(PendingEvent {
                    kind: if after { true_kind } else { false_kind },
                    object_id: stable_id.clone(),
                    timestamp_ns,
                    before: Some(json!({"value": before})),
                    after: Some(json!({"value": after})),
                    details: json!({"field": field}),
                    confidence: confidence(&incoming),
                });
            }
        }
    }

    if !changed_fields.is_empty() {
        events.push(PendingEvent {
            kind: EventKind::Changed,
            object_id: stable_id.clone(),
            timestamp_ns,
            before: None,
            after: None,
            details: json!({"fields": changed_fields}),
            confidence: confidence(&incoming),
        });
    }

    let desired_visible = incoming.visible.selected.unwrap_or(tracked.visible);
    if desired_visible != tracked.visible {
        if tracked.pending_visibility == Some(desired_visible) {
            tracked.pending_visibility_count = tracked.pending_visibility_count.saturating_add(1);
        } else {
            tracked.pending_visibility = Some(desired_visible);
            tracked.pending_visibility_count = 1;
        }
        if tracked.pending_visibility_count >= 2 {
            tracked.visible = desired_visible;
            tracked.pending_visibility = None;
            tracked.pending_visibility_count = 0;
            events.push(PendingEvent {
                kind: if desired_visible {
                    EventKind::Visible
                } else {
                    EventKind::Hidden
                },
                object_id: stable_id.clone(),
                timestamp_ns,
                before: Some(json!({"visible": !desired_visible})),
                after: Some(json!({"visible": desired_visible})),
                details: json!({"reason": "debounced_visibility_change"}),
                confidence: confidence(&incoming),
            });
        }
    } else {
        tracked.pending_visibility = None;
        tracked.pending_visibility_count = 0;
    }

    let mut next = incoming;
    retain_field(&mut next.application_id, &old.application_id);
    retain_field(&mut next.window_id, &old.window_id);
    retain_field(&mut next.parent_id, &old.parent_id);
    retain_field(&mut next.role, &old.role);
    retain_field(&mut next.name, &old.name);
    retain_field(&mut next.text, &old.text);
    retain_field(&mut next.bounds, &old.bounds);
    if accepted_bounds != incoming_bounds {
        next.bounds = old.bounds.clone();
    }
    retain_field(&mut next.visible, &old.visible);
    retain_field(&mut next.enabled, &old.enabled);
    retain_field(&mut next.focused, &old.focused);
    retain_field(&mut next.selected, &old.selected);
    if next
        .visible
        .selected
        .is_some_and(|visibility| visibility != tracked.visible)
    {
        next.visible = old.visible.clone();
    }
    tracked.fused = next;
    if accepted_bounds != old_bounds {
        if let (Some(old_bounds), Some(new_bounds)) = (old_bounds, accepted_bounds) {
            let before = json!(old_bounds);
            let after = json!(new_bounds);
            if old_bounds.x != new_bounds.x || old_bounds.y != new_bounds.y {
                events.push(PendingEvent {
                    kind: EventKind::Moved,
                    object_id: stable_id.clone(),
                    timestamp_ns,
                    before: Some(before.clone()),
                    after: Some(after.clone()),
                    details: json!({}),
                    confidence: confidence(&tracked.fused),
                });
            }
            if old_bounds.width != new_bounds.width || old_bounds.height != new_bounds.height {
                events.push(PendingEvent {
                    kind: EventKind::Resized,
                    object_id: stable_id.clone(),
                    timestamp_ns,
                    before: Some(before),
                    after: Some(after),
                    details: json!({}),
                    confidence: confidence(&tracked.fused),
                });
            }
        }
    }

    if events[initial_event_count..]
        .iter()
        .any(|event| event.object_id == stable_id)
    {
        tracked.state_version = tracked.state_version.saturating_add(1);
        tracked.last_changed_ns = timestamp_ns;
    }
}

fn retain_field<T: Clone + PartialEq>(current: &mut FusedField<T>, previous: &FusedField<T>) {
    if current.selected.is_none() {
        *current = previous.clone();
    }
}

fn semantic_match_score(left: &FusedObject, right: &FusedObject) -> Option<u8> {
    let same_role = same_selected(&left.role, &right.role);
    let same_name = same_selected(&left.name, &right.name);
    let same_application = same_selected(&left.application_id, &right.application_id);
    let same_window = same_selected(&left.window_id, &right.window_id);
    let same_parent = same_selected(&left.parent_id, &right.parent_id);
    let has_context = same_application || same_window || same_parent;
    if !same_role || !has_context || !(same_name || same_parent) {
        return None;
    }
    let mut score = 3;
    score += u8::from(same_name) * 3;
    score += u8::from(same_application) * 2;
    score += u8::from(same_window) * 2;
    score += u8::from(same_parent);
    if let (Some(left_bounds), Some(right_bounds)) =
        (left.bounds.selected.as_ref(), right.bounds.selected.as_ref())
    {
        let delta_x = (left_bounds.x as i64 - right_bounds.x as i64).unsigned_abs();
        let delta_y = (left_bounds.y as i64 - right_bounds.y as i64).unsigned_abs();
        if delta_x <= 80 && delta_y <= 80 {
            score += 1;
        }
    }
    Some(score)
}

fn same_selected<T: PartialEq>(left: &FusedField<T>, right: &FusedField<T>) -> bool {
    matches!((&left.selected, &right.selected), (Some(a), Some(b)) if a == b)
}

fn field_confidence<T>(field: &FusedField<T>) -> Option<f32> {
    field
        .candidates
        .iter()
        .map(|candidate| candidate.confidence.get())
        .max_by(f32::total_cmp)
}

fn confidence(object: &FusedObject) -> f32 {
    [
        field_confidence(&object.bounds),
        field_confidence(&object.role),
        field_confidence(&object.name),
        field_confidence(&object.text),
        field_confidence(&object.visible),
    ]
    .into_iter()
    .flatten()
    .max_by(f32::total_cmp)
    .unwrap_or(0.5)
}

#[cfg(test)]
mod tests {
    use super::*;
    use visioncore_common::{Bounds, ObjectSource};
    use visioncore_fusion::{FusionEngine, Observation};

    fn object(key: &str, x: i32, visible: bool, name: &str) -> FusedObject {
        contextual_object(
            key,
            x,
            visible,
            "fixture-app",
            "fixture-window",
            "fixture-parent",
            name,
        )
    }

    fn contextual_object(
        key: &str,
        x: i32,
        visible: bool,
        application: &str,
        window: &str,
        parent: &str,
        name: &str,
    ) -> FusedObject {
        let observation = Observation::new(key, ObjectSource::AtSpi, 0.9, 100, false)
            .unwrap()
            .with_application_id(application)
            .with_window_id(window)
            .with_parent_id(parent)
            .with_role("button")
            .with_name(name)
            .with_bounds(Bounds {
                x,
                y: 20,
                width: 40,
                height: 20,
            })
            .with_visibility(visible);
        FusionEngine::fuse([observation]).unwrap().remove(0)
    }

    fn tracker() -> Tracker {
        Tracker::new(MetadataStore::open_in_memory().unwrap()).unwrap()
    }

    #[test]
    fn stable_ids_survive_source_key_changes_and_debounced_movement() {
        let mut tracker = tracker();
        let created = tracker.update(vec![object("native:1", 10, true, "Save")], 100).unwrap();
        let stable_id = created[0].object_id.as_deref().unwrap();
        assert_eq!(created[0].event_type, "NEW");

        let first = tracker
            .update(vec![object("reconnected:1", 30, true, "Save")], 200)
            .unwrap();
        assert!(first.is_empty());
        let second = tracker
            .update(vec![object("reconnected:1", 30, true, "Save")], 300)
            .unwrap();
        assert!(second.iter().any(|event| event.event_type == "MOVED"));
        assert_eq!(tracker.objects().count(), 1);
        assert_eq!(tracker.objects().next().unwrap().0, stable_id);
    }

    #[test]
    fn missing_objects_are_hidden_before_removed_and_short_gaps_are_suppressed() {
        let mut tracker = tracker();
        tracker.update(vec![object("native:2", 10, true, "Close")], 100).unwrap();
        assert!(
            tracker
                .update(Vec::new(), 200)
                .unwrap()
                .iter()
                .all(|event| event.event_type != "HIDDEN")
        );
        let hidden = tracker.update(Vec::new(), 300).unwrap();
        assert!(hidden.iter().any(|event| event.event_type == "HIDDEN"));

        let removed = tracker
            .update(Vec::new(), 30_000_000_400)
            .unwrap();
        assert!(removed.iter().any(|event| event.event_type == "REMOVED"));
    }

    #[test]
    fn merges_semantic_changes_and_does_not_match_by_coordinates_alone() {
        let mut tracker = tracker();
        tracker.update(vec![object("native:3", 10, true, "Open")], 100).unwrap();
        let changed = tracker
            .update(vec![object("native:3", 10, true, "Open file")], 200)
            .unwrap();
        assert_eq!(
            changed
                .iter()
                .filter(|event| event.event_type == "CHANGED")
                .count(),
            1
        );

        let unrelated = Observation::new("other", ObjectSource::AtSpi, 0.9, 300, false)
            .unwrap()
            .with_role("checkbox")
            .with_bounds(Bounds {
                x: 10,
                y: 20,
                width: 40,
                height: 20,
            });
        tracker
            .update(vec![FusionEngine::fuse([unrelated]).unwrap().remove(0)], 300)
            .unwrap();
        assert_eq!(tracker.objects().count(), 2);
    }

    #[test]
    fn restores_tracker_state_from_sqlite_after_restart() {
        let directory = std::path::Path::new("target/p7-state-tests");
        std::fs::create_dir_all(directory).unwrap();
        let path = directory.join(format!("tracking-{}.sqlite3", std::process::id()));
        let stable_id = {
            let mut tracker = Tracker::new(MetadataStore::open(&path).unwrap()).unwrap();
            tracker
                .update(vec![object("native:restart", 10, true, "Refresh")], 100)
                .unwrap()[0]
                .object_id
                .clone()
                .unwrap()
        };

        let mut restarted = Tracker::new(MetadataStore::open(&path).unwrap()).unwrap();
        let events = restarted
            .update(vec![object("native:restart", 10, true, "Refresh")], 200)
            .unwrap();
        assert!(events.is_empty());
        assert_eq!(restarted.objects().next().unwrap().0, stable_id);
    }

    #[test]
    fn records_unknown_when_semantic_matching_is_ambiguous() {
        let mut tracker = tracker();
        tracker
            .update(
                vec![
                    contextual_object(
                        "native:a",
                        10,
                        true,
                        "app-a",
                        "window-a",
                        "parent-a",
                        "Apply",
                    ),
                    contextual_object(
                        "native:b",
                        10,
                        true,
                        "app-b",
                        "window-b",
                        "parent-b",
                        "Apply",
                    ),
                ],
                100,
            )
            .unwrap();
        let ambiguous = Observation::new("native:c", ObjectSource::AtSpi, 0.9, 200, false)
            .unwrap()
            .with_application_id("app-a")
            .with_window_id("window-b")
            .with_role("button")
            .with_name("Apply")
            .with_bounds(visioncore_common::Bounds {
                x: 10,
                y: 20,
                width: 40,
                height: 20,
            });
        let events = tracker
            .update(vec![FusionEngine::fuse([ambiguous]).unwrap().remove(0)], 200)
            .unwrap();
        assert!(events.iter().any(|event| event.event_type == "UNKNOWN"));
        assert!(events.iter().any(|event| event.event_type == "NEW"));
        assert_eq!(tracker.objects().count(), 3);
    }
}
