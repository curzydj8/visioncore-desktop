#![forbid(unsafe_code)]

use serde::{Deserialize, Serialize};
use std::collections::BTreeMap;
use visioncore_common::{Bounds, Confidence, CoreError, ObjectSource};

const MAX_OBSERVATIONS: usize = 10_000;

#[derive(Debug)]
pub enum FusionError {
    EmptyAssociationKey,
    TooManyObservations,
    InvalidConfidence(CoreError),
}

impl std::fmt::Display for FusionError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::EmptyAssociationKey => write!(formatter, "association key must not be empty"),
            Self::TooManyObservations => write!(formatter, "observation limit exceeded"),
            Self::InvalidConfidence(error) => error.fmt(formatter),
        }
    }
}

impl std::error::Error for FusionError {}

#[derive(Debug, Clone)]
pub struct Observation {
    association_key: String,
    source: ObjectSource,
    confidence: Confidence,
    observed_at_ns: u128,
    sensitive: bool,
    application_id: Option<String>,
    window_id: Option<String>,
    parent_id: Option<String>,
    role: Option<String>,
    name: Option<String>,
    text: Option<String>,
    bounds: Option<Bounds>,
    visible: Option<bool>,
    enabled: Option<bool>,
    focused: Option<bool>,
    selected: Option<bool>,
}

impl Observation {
    pub fn new(
        association_key: impl Into<String>,
        source: ObjectSource,
        confidence: f32,
        observed_at_ns: u128,
        sensitive: bool,
    ) -> Result<Self, FusionError> {
        let association_key = association_key.into();
        if association_key.trim().is_empty() {
            return Err(FusionError::EmptyAssociationKey);
        }
        let confidence =
            Confidence::new(confidence).map_err(FusionError::InvalidConfidence)?;
        Ok(Self {
            association_key,
            source,
            confidence,
            observed_at_ns,
            sensitive,
            application_id: None,
            window_id: None,
            parent_id: None,
            role: None,
            name: None,
            text: None,
            bounds: None,
            visible: None,
            enabled: None,
            focused: None,
            selected: None,
        })
    }

    pub fn with_application_id(mut self, value: impl Into<String>) -> Self {
        self.application_id = Some(value.into());
        self
    }

    pub fn with_window_id(mut self, value: impl Into<String>) -> Self {
        self.window_id = Some(value.into());
        self
    }

    pub fn with_parent_id(mut self, value: impl Into<String>) -> Self {
        self.parent_id = Some(value.into());
        self
    }

    pub fn with_role(mut self, value: impl Into<String>) -> Self {
        self.role = Some(value.into());
        self
    }

    pub fn with_name(mut self, value: impl Into<String>) -> Self {
        if !self.sensitive {
            self.name = Some(value.into());
        }
        self
    }

    pub fn with_text(mut self, value: impl Into<String>) -> Self {
        if !self.sensitive {
            self.text = Some(value.into());
        }
        self
    }

    pub fn with_bounds(mut self, value: Bounds) -> Self {
        self.bounds = Some(value);
        self
    }

    pub fn with_visibility(mut self, value: bool) -> Self {
        self.visible = Some(value);
        self
    }

    pub fn with_enabled(mut self, value: bool) -> Self {
        self.enabled = Some(value);
        self
    }

    pub fn with_focused(mut self, value: bool) -> Self {
        self.focused = Some(value);
        self
    }

    pub fn with_selected(mut self, value: bool) -> Self {
        self.selected = Some(value);
        self
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FieldCandidate<T> {
    pub value: T,
    pub source: ObjectSource,
    pub confidence: Confidence,
    pub observed_at_ns: u128,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FusedField<T> {
    pub selected: Option<T>,
    pub candidates: Vec<FieldCandidate<T>>,
    pub conflict: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct FusedObject {
    pub object_id: String,
    pub application_id: FusedField<String>,
    pub window_id: FusedField<String>,
    pub parent_id: FusedField<String>,
    pub role: FusedField<String>,
    pub name: FusedField<String>,
    pub text: FusedField<String>,
    pub bounds: FusedField<Bounds>,
    pub visible: FusedField<bool>,
    pub enabled: FusedField<bool>,
    pub focused: FusedField<bool>,
    pub selected: FusedField<bool>,
    pub sources: Vec<ObjectSource>,
    pub first_observed_at_ns: u128,
    pub last_observed_at_ns: u128,
}

struct FieldValues<T> {
    candidates: Vec<FieldCandidate<T>>,
}

impl<T> Default for FieldValues<T> {
    fn default() -> Self {
        Self {
            candidates: Vec::new(),
        }
    }
}

impl<T> FieldValues<T> {
    fn add(&mut self, value: Option<T>, observation: &Observation) {
        if let Some(value) = value {
            self.candidates.push(FieldCandidate {
                value,
                source: observation.source.clone(),
                confidence: observation.confidence,
                observed_at_ns: observation.observed_at_ns,
            });
        }
    }
}

impl<T: Clone + PartialEq> FieldValues<T> {
    fn finish(mut self) -> FusedField<T> {
        self.candidates.sort_by(|left, right| {
            source_score(&right.source, right.confidence)
                .total_cmp(&source_score(&left.source, left.confidence))
                .then_with(|| right.observed_at_ns.cmp(&left.observed_at_ns))
        });
        let selected = self.candidates.first().map(|candidate| candidate.value.clone());
        let conflict = selected.as_ref().is_some_and(|best| {
            self.candidates
                .iter()
                .any(|candidate| &candidate.value != best)
        });
        FusedField {
            selected,
            candidates: self.candidates,
            conflict,
        }
    }
}

#[derive(Default)]
struct ObjectValues {
    observations: usize,
    sources: Vec<ObjectSource>,
    first_observed_at_ns: Option<u128>,
    last_observed_at_ns: Option<u128>,
    application_id: FieldValues<String>,
    window_id: FieldValues<String>,
    parent_id: FieldValues<String>,
    role: FieldValues<String>,
    name: FieldValues<String>,
    text: FieldValues<String>,
    bounds: FieldValues<Bounds>,
    visible: FieldValues<bool>,
    enabled: FieldValues<bool>,
    focused: FieldValues<bool>,
    selected: FieldValues<bool>,
}

impl ObjectValues {
    fn add(&mut self, observation: Observation) {
        self.observations += 1;
        if !self.sources.contains(&observation.source) {
            self.sources.push(observation.source.clone());
        }
        self.first_observed_at_ns = Some(
            self.first_observed_at_ns
                .map_or(observation.observed_at_ns, |value| {
                    value.min(observation.observed_at_ns)
                }),
        );
        self.last_observed_at_ns = Some(
            self.last_observed_at_ns
                .map_or(observation.observed_at_ns, |value| {
                    value.max(observation.observed_at_ns)
                }),
        );
        self.application_id
            .add(observation.application_id.clone(), &observation);
        self.window_id
            .add(observation.window_id.clone(), &observation);
        self.parent_id.add(observation.parent_id.clone(), &observation);
        self.role.add(observation.role.clone(), &observation);
        self.name.add(observation.name.clone(), &observation);
        self.text.add(observation.text.clone(), &observation);
        self.bounds.add(observation.bounds.clone(), &observation);
        self.visible.add(observation.visible, &observation);
        self.enabled.add(observation.enabled, &observation);
        self.focused.add(observation.focused, &observation);
        self.selected.add(observation.selected, &observation);
    }

    fn finish(self, object_id: String) -> FusedObject {
        FusedObject {
            object_id,
            application_id: self.application_id.finish(),
            window_id: self.window_id.finish(),
            parent_id: self.parent_id.finish(),
            role: self.role.finish(),
            name: self.name.finish(),
            text: self.text.finish(),
            bounds: self.bounds.finish(),
            visible: self.visible.finish(),
            enabled: self.enabled.finish(),
            focused: self.focused.finish(),
            selected: self.selected.finish(),
            sources: self.sources,
            first_observed_at_ns: self.first_observed_at_ns.unwrap_or_default(),
            last_observed_at_ns: self.last_observed_at_ns.unwrap_or_default(),
        }
    }
}

pub struct FusionEngine;

impl FusionEngine {
    pub fn fuse(
        observations: impl IntoIterator<Item = Observation>,
    ) -> Result<Vec<FusedObject>, FusionError> {
        let mut objects = BTreeMap::<String, ObjectValues>::new();
        let mut count = 0;
        for observation in observations {
            count += 1;
            if count > MAX_OBSERVATIONS {
                return Err(FusionError::TooManyObservations);
            }
            objects
                .entry(observation.association_key.clone())
                .or_default()
                .add(observation);
        }
        Ok(objects
            .into_iter()
            .map(|(object_id, values)| values.finish(object_id))
            .collect())
    }
}

fn source_score(source: &ObjectSource, confidence: Confidence) -> f32 {
    let priority = match source {
        ObjectSource::AtSpi => 1.0,
        ObjectSource::WindowManager => 0.9,
        ObjectSource::Ocr => 0.7,
        ObjectSource::Visual => 0.4,
    };
    priority * confidence.get()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn confidence(value: f32) -> Confidence {
        Confidence::new(value).unwrap()
    }

    #[test]
    fn preserves_conflicting_values_and_selects_by_source_confidence() {
        let atspi = Observation::new("native:42", ObjectSource::AtSpi, 0.85, 100, false)
            .unwrap()
            .with_name("Save")
            .with_text("Save");
        let ocr = Observation::new("native:42", ObjectSource::Ocr, 0.99, 110, false)
            .unwrap()
            .with_text("Save as");
        let objects = FusionEngine::fuse([atspi, ocr]).unwrap();
        assert_eq!(objects.len(), 1);
        assert_eq!(objects[0].name.selected.as_deref(), Some("Save"));
        assert_eq!(objects[0].text.selected.as_deref(), Some("Save"));
        assert!(objects[0].text.conflict);
        assert_eq!(objects[0].text.candidates.len(), 2);
        assert_eq!(objects[0].text.candidates[1].source, ObjectSource::Ocr);
        assert_eq!(objects[0].text.candidates[1].confidence, confidence(0.99));
        assert_eq!(objects[0].first_observed_at_ns, 100);
        assert_eq!(objects[0].last_observed_at_ns, 110);
    }

    #[test]
    fn does_not_merge_observations_only_because_bounds_match() {
        let first = Observation::new("atspi:object-a", ObjectSource::AtSpi, 0.9, 1, false)
            .unwrap()
            .with_bounds(Bounds {
                x: 10,
                y: 20,
                width: 40,
                height: 20,
            });
        let second = Observation::new("visual:region-b", ObjectSource::Visual, 0.8, 2, false)
            .unwrap()
            .with_bounds(Bounds {
                x: 10,
                y: 20,
                width: 40,
                height: 20,
            });
        let objects = FusionEngine::fuse([first, second]).unwrap();
        assert_eq!(objects.len(), 2);
    }

    #[test]
    fn sensitive_observations_discard_name_and_text_at_construction() {
        let observation = Observation::new("entry:password", ObjectSource::AtSpi, 1.0, 1, true)
            .unwrap()
            .with_name("redacted-label")
            .with_text("synthetic-secret");
        let object = FusionEngine::fuse([observation]).unwrap().remove(0);
        assert_eq!(object.name.selected, None);
        assert_eq!(object.text.selected, None);
    }

    #[test]
    fn serialized_fusion_retains_field_candidates() {
        let a = Observation::new("object:1", ObjectSource::AtSpi, 0.9, 10, false)
            .unwrap()
            .with_role("button");
        let b = Observation::new("object:1", ObjectSource::Visual, 0.7, 11, false)
            .unwrap()
            .with_role("rectangle");
        let json = serde_json::to_string(&FusionEngine::fuse([a, b]).unwrap()).unwrap();
        assert!(json.contains("\"candidates\""));
        assert!(json.contains("\"conflict\":true"));
    }
}
