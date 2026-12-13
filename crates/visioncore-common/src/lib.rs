#![forbid(unsafe_code)]

use serde::{Deserialize, Serialize};
use std::fmt;

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CoreError {
    InvalidFrame(&'static str),
    InvalidConfiguration(String),
}

impl fmt::Display for CoreError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::InvalidFrame(message) => write!(formatter, "invalid frame: {message}"),
            Self::InvalidConfiguration(message) => {
                write!(formatter, "invalid configuration: {message}")
            }
        }
    }
}

impl std::error::Error for CoreError {}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum PixelFormat {
    Rgb8,
    Bgr8,
    Rgba8,
    Bgra8,
}

impl PixelFormat {
    pub const fn bytes_per_pixel(self) -> usize {
        match self {
            Self::Rgb8 | Self::Bgr8 => 3,
            Self::Rgba8 | Self::Bgra8 => 4,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Frame {
    pub display_id: String,
    pub width: u32,
    pub height: u32,
    pub stride: usize,
    pub pixel_format: PixelFormat,
    pub timestamp_ns: u128,
    pub sequence: u64,
    pub pixels: Vec<u8>,
}

impl Frame {
    pub fn validate(&self) -> Result<(), CoreError> {
        if self.display_id.is_empty() {
            return Err(CoreError::InvalidFrame("display_id must not be empty"));
        }
        if self.width == 0 || self.height == 0 {
            return Err(CoreError::InvalidFrame("dimensions must be non-zero"));
        }

        let min_stride = (self.width as usize)
            .checked_mul(self.pixel_format.bytes_per_pixel())
            .ok_or(CoreError::InvalidFrame("row size overflow"))?;
        if self.stride < min_stride {
            return Err(CoreError::InvalidFrame("stride is smaller than a pixel row"));
        }

        let expected_len = self
            .stride
            .checked_mul(self.height as usize)
            .ok_or(CoreError::InvalidFrame("buffer size overflow"))?;
        if self.pixels.len() != expected_len {
            return Err(CoreError::InvalidFrame(
                "pixel buffer length does not match stride and height",
            ));
        }
        Ok(())
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Bounds {
    pub x: i32,
    pub y: i32,
    pub width: u32,
    pub height: u32,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Display {
    pub display_id: String,
    pub bounds: Bounds,
    pub scale_milli: Option<u32>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct Window {
    pub window_id: String,
    pub display_id: Option<String>,
    pub title: Option<String>,
    pub bounds: Bounds,
    pub is_active: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize)]
pub struct Confidence(f32);

impl Confidence {
    pub fn new(value: f32) -> Result<Self, CoreError> {
        if value.is_finite() && (0.0..=1.0).contains(&value) {
            Ok(Self(value))
        } else {
            Err(CoreError::InvalidConfiguration(
                "confidence must be finite and between 0 and 1".to_owned(),
            ))
        }
    }

    pub const fn get(self) -> f32 {
        self.0
    }
}

impl<'de> Deserialize<'de> for Confidence {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        let value = f32::deserialize(deserializer)?;
        Self::new(value).map_err(serde::de::Error::custom)
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ObjectSource {
    AtSpi,
    Ocr,
    Visual,
    WindowManager,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DesktopObject {
    pub object_id: String,
    pub application_id: Option<String>,
    pub window_id: Option<String>,
    pub parent_id: Option<String>,
    pub role: Option<String>,
    pub name: Option<String>,
    pub text: Option<String>,
    pub bounds: Option<Bounds>,
    pub visible: Option<bool>,
    pub enabled: Option<bool>,
    pub confidence: Confidence,
    pub sources: Vec<ObjectSource>,
    pub observed_at_ns: u128,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct Event {
    pub event_id: u64,
    pub sequence: u64,
    pub event_type: String,
    pub object_id: Option<String>,
    pub timestamp_ns: u128,
    pub confidence: Confidence,
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture_frame() -> Frame {
        Frame {
            display_id: "fixture-display".to_owned(),
            width: 2,
            height: 2,
            stride: 8,
            pixel_format: PixelFormat::Rgba8,
            timestamp_ns: 1,
            sequence: 1,
            pixels: vec![0; 16],
        }
    }

    #[test]
    fn validates_frame_with_padding() {
        let mut frame = fixture_frame();
        frame.stride = 12;
        frame.pixels = vec![0; 24];
        assert_eq!(frame.validate(), Ok(()));
    }

    #[test]
    fn rejects_frame_with_short_stride() {
        let mut frame = fixture_frame();
        frame.stride = 7;
        assert!(frame.validate().is_err());
    }

    #[test]
    fn rejects_frame_with_mismatched_buffer_length() {
        let mut frame = fixture_frame();
        frame.pixels.pop();
        assert!(frame.validate().is_err());
    }

    #[test]
    fn accepts_only_finite_unit_confidence() {
        assert_eq!(Confidence::new(0.75).unwrap().get(), 0.75);
        assert!(Confidence::new(f32::NAN).is_err());
        assert!(Confidence::new(1.01).is_err());
    }

    #[test]
    fn deserialization_rejects_out_of_range_confidence() {
        assert!(toml::from_str::<Confidence>("1.5").is_err());
    }
}
