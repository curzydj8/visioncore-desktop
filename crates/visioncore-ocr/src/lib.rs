#![forbid(unsafe_code)]

use std::{
    collections::{hash_map::DefaultHasher, HashMap, VecDeque},
    hash::{Hash, Hasher},
    io::Write,
    process::{Command, Stdio},
    time::{SystemTime, UNIX_EPOCH},
};
use serde::Serialize;
use visioncore_common::{Bounds, Confidence, Frame, PixelFormat};

const MAX_OCR_PIXELS: u64 = 8_000_000;
const MAX_CACHE_ENTRIES: usize = 512;

#[derive(Debug)]
pub enum OcrError {
    InvalidInput,
    InvalidLanguage,
    SensitiveRegion,
    InvalidCacheCapacity,
    Io(String),
    EngineExit(Option<i32>),
    InvalidTsv(String),
    ClockUnavailable,
}

impl std::fmt::Display for OcrError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::InvalidInput => write!(formatter, "invalid OCR frame or region"),
            Self::InvalidLanguage => write!(formatter, "invalid OCR language identifier"),
            Self::SensitiveRegion => write!(formatter, "OCR is disabled for sensitive regions"),
            Self::InvalidCacheCapacity => write!(formatter, "OCR cache capacity is invalid"),
            Self::Io(message) => write!(formatter, "OCR process I/O failed: {message}"),
            Self::EngineExit(code) => write!(formatter, "Tesseract exited unsuccessfully: {code:?}"),
            Self::InvalidTsv(message) => write!(formatter, "invalid Tesseract TSV output: {message}"),
            Self::ClockUnavailable => write!(formatter, "system clock is before the Unix epoch"),
        }
    }
}

impl std::error::Error for OcrError {}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct OcrWord {
    pub text: String,
    pub bounds: Bounds,
    pub confidence: Confidence,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct OcrResult {
    pub language: String,
    pub words: Vec<OcrWord>,
    pub text: String,
    pub mean_confidence: Option<Confidence>,
    pub timestamp_ns: u128,
}

#[derive(Debug, Clone, PartialEq)]
pub enum OcrOutcome {
    SkippedSemanticText,
    SkippedSensitiveRegion,
    Cached(OcrResult),
    Recognized(OcrResult),
}

pub struct OcrEngine {
    binary: String,
}

impl Default for OcrEngine {
    fn default() -> Self {
        Self {
            binary: "tesseract".to_owned(),
        }
    }
}

impl OcrEngine {
    pub fn with_binary(binary: impl Into<String>) -> Self {
        Self {
            binary: binary.into(),
        }
    }

    pub fn recognize(
        &self,
        frame: &Frame,
        roi: &Bounds,
        language: &str,
        sensitive_region: bool,
    ) -> Result<OcrResult, OcrError> {
        if sensitive_region {
            return Err(OcrError::SensitiveRegion);
        }
        validate_language(language)?;
        let ppm = encode_ppm(frame, roi)?;

        let mut child = Command::new(&self.binary)
            .arg("stdin")
            .arg("stdout")
            .arg("-l")
            .arg(language)
            .arg("--psm")
            .arg("7")
            .arg("tsv")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .spawn()
            .map_err(|error| OcrError::Io(error.to_string()))?;
        let input_result = child
            .stdin
            .take()
            .ok_or_else(|| OcrError::Io("Tesseract stdin was unavailable".to_owned()))?
            .write_all(&ppm);
        let output = child
            .wait_with_output()
            .map_err(|error| OcrError::Io(error.to_string()))?;
        input_result.map_err(|error| OcrError::Io(error.to_string()))?;
        if !output.status.success() {
            return Err(OcrError::EngineExit(output.status.code()));
        }

        let tsv = std::str::from_utf8(&output.stdout)
            .map_err(|error| OcrError::InvalidTsv(error.to_string()))?;
        let words = parse_tsv(tsv, roi)?;
        let text = words
            .iter()
            .map(|word| word.text.as_str())
            .collect::<Vec<_>>()
            .join(" ");
        let mean_confidence = if words.is_empty() {
            None
        } else {
            let mean = words
                .iter()
                .map(|word| word.confidence.get())
                .sum::<f32>()
                / words.len() as f32;
            Some(Confidence::new(mean).map_err(|error| OcrError::InvalidTsv(error.to_string()))?)
        };
        let timestamp_ns = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(|_| OcrError::ClockUnavailable)?
            .as_nanos();

        Ok(OcrResult {
            language: language.to_owned(),
            words,
            text,
            mean_confidence,
            timestamp_ns,
        })
    }
}

pub struct OcrCache {
    capacity: usize,
    entries: HashMap<CacheKey, OcrResult>,
    order: VecDeque<CacheKey>,
}

impl OcrCache {
    pub fn new(capacity: usize) -> Result<Self, OcrError> {
        if !(1..=MAX_CACHE_ENTRIES).contains(&capacity) {
            return Err(OcrError::InvalidCacheCapacity);
        }
        Ok(Self {
            capacity,
            entries: HashMap::new(),
            order: VecDeque::new(),
        })
    }

    pub fn clear(&mut self) {
        self.entries.clear();
        self.order.clear();
    }

    pub fn recognize(
        &mut self,
        engine: &OcrEngine,
        frame: &Frame,
        roi: &Bounds,
        language: &str,
        semantic_text_available: bool,
        sensitive_region: bool,
    ) -> Result<OcrOutcome, OcrError> {
        if sensitive_region {
            return Ok(OcrOutcome::SkippedSensitiveRegion);
        }
        if semantic_text_available {
            return Ok(OcrOutcome::SkippedSemanticText);
        }
        validate_language(language)?;
        let key = cache_key(frame, roi, language)?;
        if let Some(result) = self.entries.get(&key).cloned() {
            self.touch(&key);
            return Ok(OcrOutcome::Cached(result));
        }

        let result = engine.recognize(frame, roi, language, false)?;
        self.insert(key, result.clone());
        Ok(OcrOutcome::Recognized(result))
    }

    fn touch(&mut self, key: &CacheKey) {
        if let Some(index) = self.order.iter().position(|candidate| candidate == key) {
            self.order.remove(index);
        }
        self.order.push_back(key.clone());
    }

    fn insert(&mut self, key: CacheKey, result: OcrResult) {
        if self.entries.contains_key(&key) {
            self.order.retain(|candidate| candidate != &key);
        } else if self.entries.len() == self.capacity {
            if let Some(expired) = self.order.pop_front() {
                self.entries.remove(&expired);
            }
        }
        self.order.push_back(key.clone());
        self.entries.insert(key, result);
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
struct CacheKey {
    x: i32,
    y: i32,
    width: u32,
    height: u32,
    language: String,
    fingerprint: u64,
}

fn cache_key(frame: &Frame, roi: &Bounds, language: &str) -> Result<CacheKey, OcrError> {
    validate_roi(frame, roi)?;
    let channels = frame.pixel_format.bytes_per_pixel();
    let mut hasher = DefaultHasher::new();
    roi.width.hash(&mut hasher);
    roi.height.hash(&mut hasher);
    for y in roi.y as usize..roi.y as usize + roi.height as usize {
        let start = y * frame.stride + roi.x as usize * channels;
        let end = start + roi.width as usize * channels;
        frame.pixels[start..end].hash(&mut hasher);
    }
    Ok(CacheKey {
        x: roi.x,
        y: roi.y,
        width: roi.width,
        height: roi.height,
        language: language.to_owned(),
        fingerprint: hasher.finish(),
    })
}

fn validate_language(language: &str) -> Result<(), OcrError> {
    if language.is_empty()
        || !language
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'_' || byte == b'+')
    {
        return Err(OcrError::InvalidLanguage);
    }
    Ok(())
}

fn validate_roi(frame: &Frame, roi: &Bounds) -> Result<(), OcrError> {
    frame.validate().map_err(|_| OcrError::InvalidInput)?;
    let x = u32::try_from(roi.x).map_err(|_| OcrError::InvalidInput)?;
    let y = u32::try_from(roi.y).map_err(|_| OcrError::InvalidInput)?;
    let right = x.checked_add(roi.width).ok_or(OcrError::InvalidInput)?;
    let bottom = y.checked_add(roi.height).ok_or(OcrError::InvalidInput)?;
    let pixels = u64::from(roi.width) * u64::from(roi.height);
    if roi.width == 0
        || roi.height == 0
        || right > frame.width
        || bottom > frame.height
        || pixels > MAX_OCR_PIXELS
    {
        return Err(OcrError::InvalidInput);
    }
    Ok(())
}

fn encode_ppm(frame: &Frame, roi: &Bounds) -> Result<Vec<u8>, OcrError> {
    validate_roi(frame, roi)?;
    let capacity = usize::try_from(u64::from(roi.width) * u64::from(roi.height) * 3)
        .map_err(|_| OcrError::InvalidInput)?;
    let header = format!("P6\n{} {}\n255\n", roi.width, roi.height);
    let mut ppm = Vec::with_capacity(header.len() + capacity);
    ppm.extend_from_slice(header.as_bytes());
    let channels = frame.pixel_format.bytes_per_pixel();
    for y in roi.y as usize..roi.y as usize + roi.height as usize {
        for x in roi.x as usize..roi.x as usize + roi.width as usize {
            let offset = y * frame.stride + x * channels;
            let source = &frame.pixels[offset..offset + channels];
            match frame.pixel_format {
                PixelFormat::Rgb8 | PixelFormat::Rgba8 => {
                    ppm.extend_from_slice(&source[..3]);
                }
                PixelFormat::Bgr8 | PixelFormat::Bgra8 => {
                    ppm.extend_from_slice(&[source[2], source[1], source[0]]);
                }
            }
        }
    }
    Ok(ppm)
}

fn parse_tsv(tsv: &str, roi: &Bounds) -> Result<Vec<OcrWord>, OcrError> {
    let mut words = Vec::new();
    for (line_number, line) in tsv.lines().enumerate().skip(1) {
        let fields = line.splitn(12, '\t').collect::<Vec<_>>();
        if fields.len() != 12 {
            return Err(OcrError::InvalidTsv(format!(
                "line {} has {} columns",
                line_number + 1,
                fields.len()
            )));
        }
        if fields[0] != "5" || fields[11].trim().is_empty() {
            continue;
        }
        let confidence = fields[10]
            .parse::<f32>()
            .map_err(|error| OcrError::InvalidTsv(error.to_string()))?;
        if confidence < 0.0 {
            continue;
        }
        let left = parse_i32(fields[6])?;
        let top = parse_i32(fields[7])?;
        let width = parse_u32(fields[8])?;
        let height = parse_u32(fields[9])?;
        let bounds = Bounds {
            x: roi.x.checked_add(left).ok_or(OcrError::InvalidInput)?,
            y: roi.y.checked_add(top).ok_or(OcrError::InvalidInput)?,
            width,
            height,
        };
        words.push(OcrWord {
            text: fields[11].trim().to_owned(),
            bounds,
            confidence: Confidence::new((confidence / 100.0).clamp(0.0, 1.0))
                .map_err(|error| OcrError::InvalidTsv(error.to_string()))?,
        });
    }
    Ok(words)
}

fn parse_i32(value: &str) -> Result<i32, OcrError> {
    value
        .parse()
        .map_err(|error: std::num::ParseIntError| OcrError::InvalidTsv(error.to_string()))
}

fn parse_u32(value: &str) -> Result<u32, OcrError> {
    value
        .parse()
        .map_err(|error: std::num::ParseIntError| OcrError::InvalidTsv(error.to_string()))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn text_fixture() -> Frame {
        let scale = 12_u32;
        let margin = 20_u32;
        let glyphs: [[&str; 7]; 4] = [
            ["11111", "00100", "00100", "00100", "00100", "00100", "00100"],
            ["11111", "10000", "10000", "11110", "10000", "10000", "11111"],
            ["01111", "10000", "10000", "01110", "00001", "00001", "11110"],
            ["11111", "00100", "00100", "00100", "00100", "00100", "00100"],
        ];
        let width = margin * 2 + 23 * scale;
        let height = margin * 2 + 7 * scale;
        let mut pixels = vec![255_u8; width as usize * height as usize * 4];
        for (glyph_index, glyph) in glyphs.iter().enumerate() {
            for (row, line) in glyph.iter().enumerate() {
                for (column, bit) in line.bytes().enumerate() {
                    if bit != b'1' {
                        continue;
                    }
                    for dy in 0..scale {
                        for dx in 0..scale {
                            let x = margin + (glyph_index as u32 * 6 + column as u32) * scale + dx;
                            let y = margin + row as u32 * scale + dy;
                            let offset = (y as usize * width as usize + x as usize) * 4;
                            pixels[offset..offset + 3].fill(0);
                            pixels[offset + 3] = 255;
                        }
                    }
                }
            }
        }
        Frame {
            display_id: "synthetic-fixture".to_owned(),
            width,
            height,
            stride: width as usize * 4,
            pixel_format: PixelFormat::Rgba8,
            timestamp_ns: 1,
            sequence: 1,
            pixels,
        }
    }

    fn full_roi(frame: &Frame) -> Bounds {
        Bounds {
            x: 0,
            y: 0,
            width: frame.width,
            height: frame.height,
        }
    }

    #[test]
    fn local_tesseract_recognizes_synthetic_fixture_without_logging_text() {
        let frame = text_fixture();
        let roi = full_roi(&frame);
        let engine = OcrEngine::default();
        let mut cache = OcrCache::new(2).unwrap();
        let first = cache
            .recognize(&engine, &frame, &roi, "eng", false, false)
            .unwrap();
        let OcrOutcome::Recognized(result) = first else {
            panic!("first OCR request must invoke Tesseract");
        };
        assert!(result.text.to_ascii_uppercase().contains("TEST"));
        assert!(!result.words.is_empty());
        assert!(result.mean_confidence.is_some());
        assert!(matches!(
            cache
                .recognize(&engine, &frame, &roi, "eng", false, false)
                .unwrap(),
            OcrOutcome::Cached(_)
        ));
        println!(
            "P5_OCR_EVIDENCE fixture_match=true words={} confidence_present={} cache_hit=true",
            result.words.len(),
            result.mean_confidence.is_some()
        );
    }

    #[test]
    fn semantic_and_sensitive_regions_skip_ocr() {
        let frame = text_fixture();
        let roi = full_roi(&frame);
        let unavailable_engine = OcrEngine::with_binary("/not/a/tesseract/binary");
        let mut cache = OcrCache::new(1).unwrap();
        assert_eq!(
            cache
                .recognize(&unavailable_engine, &frame, &roi, "eng", true, false)
                .unwrap(),
            OcrOutcome::SkippedSemanticText
        );
        assert_eq!(
            cache
                .recognize(&unavailable_engine, &frame, &roi, "eng", false, true)
                .unwrap(),
            OcrOutcome::SkippedSensitiveRegion
        );
        assert!(matches!(
            unavailable_engine.recognize(&frame, &roi, "eng", true),
            Err(OcrError::SensitiveRegion)
        ));
    }

    #[test]
    fn rejects_invalid_languages_and_unbounded_regions() {
        let frame = text_fixture();
        let engine = OcrEngine::default();
        assert!(matches!(
            engine.recognize(&frame, &full_roi(&frame), "eng;sh", false),
            Err(OcrError::InvalidLanguage)
        ));
        let out_of_bounds = Bounds {
            x: -1,
            y: 0,
            width: 1,
            height: 1,
        };
        assert!(matches!(
            engine.recognize(&frame, &out_of_bounds, "eng", false),
            Err(OcrError::InvalidInput)
        ));
    }

    #[test]
    fn parses_word_tsv_without_assuming_a_fixed_confidence() {
        let roi = Bounds {
            x: 10,
            y: 20,
            width: 50,
            height: 30,
        };
        let tsv = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n5\t1\t1\t1\t1\t1\t2\t3\t20\t10\t82.5\tfixture\n";
        let words = parse_tsv(tsv, &roi).unwrap();
        assert_eq!(words[0].bounds.x, 12);
        assert_eq!(words[0].bounds.y, 23);
        assert!((words[0].confidence.get() - 0.825).abs() < 0.001);
    }

    #[test]
    fn changed_region_produces_a_different_cache_key() {
        let frame = text_fixture();
        let roi = full_roi(&frame);
        let mut changed = frame.clone();
        changed.pixels[0] = changed.pixels[0].wrapping_sub(1);
        assert_ne!(
            cache_key(&frame, &roi, "eng").unwrap(),
            cache_key(&changed, &roi, "eng").unwrap()
        );
    }

    #[test]
    fn clearing_cache_removes_entries_and_lru_order() {
        let mut cache = OcrCache::new(1).unwrap();
        cache.insert(
            CacheKey {
                x: 0,
                y: 0,
                width: 1,
                height: 1,
                language: "eng".to_owned(),
                fingerprint: 1,
            },
            OcrResult {
                language: "eng".to_owned(),
                words: Vec::new(),
                text: "fixture".to_owned(),
                mean_confidence: None,
                timestamp_ns: 1,
            },
        );
        assert_eq!(cache.entries.len(), 1);
        assert_eq!(cache.order.len(), 1);

        cache.clear();

        assert!(cache.entries.is_empty());
        assert!(cache.order.is_empty());
    }
}
