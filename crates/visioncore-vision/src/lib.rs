#![forbid(unsafe_code)]

use std::collections::VecDeque;
use visioncore_common::{Bounds, Confidence, CoreError, Frame, ObjectSource, PixelFormat};

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum VisionError {
    InvalidRoi,
    DimensionMismatch,
    InvalidImageData,
    Core(String),
}

impl std::fmt::Display for VisionError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::InvalidRoi => write!(formatter, "ROI is outside the frame or empty"),
            Self::DimensionMismatch => write!(formatter, "input image dimensions do not match"),
            Self::InvalidImageData => write!(formatter, "image buffer is inconsistent"),
            Self::Core(message) => write!(formatter, "vision data error: {message}"),
        }
    }
}

impl std::error::Error for VisionError {}

impl From<CoreError> for VisionError {
    fn from(error: CoreError) -> Self {
        Self::Core(error.to_string())
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct GrayImage {
    pub width: u32,
    pub height: u32,
    pub pixels: Vec<u8>,
}

impl GrayImage {
    pub fn from_frame(frame: &Frame, roi: &Bounds) -> Result<Self, VisionError> {
        frame.validate()?;
        validate_roi(frame.width, frame.height, roi)?;
        let channels = frame.pixel_format.bytes_per_pixel();
        let width = roi.width as usize;
        let height = roi.height as usize;
        let mut pixels = Vec::with_capacity(width * height);

        for y in roi.y as usize..roi.y as usize + height {
            for x in roi.x as usize..roi.x as usize + width {
                let offset = y * frame.stride + x * channels;
                let source = &frame.pixels[offset..offset + channels];
                let (red, green, blue) = match frame.pixel_format {
                    PixelFormat::Rgb8 | PixelFormat::Rgba8 => {
                        (source[0], source[1], source[2])
                    }
                    PixelFormat::Bgr8 | PixelFormat::Bgra8 => {
                        (source[2], source[1], source[0])
                    }
                };
                let value = (u32::from(red) * 299
                    + u32::from(green) * 587
                    + u32::from(blue) * 114
                    + 500)
                    / 1000;
                pixels.push(value as u8);
            }
        }
        Ok(Self {
            width: roi.width,
            height: roi.height,
            pixels,
        })
    }

    fn validate(&self) -> Result<(), VisionError> {
        let expected = (self.width as usize)
            .checked_mul(self.height as usize)
            .ok_or(VisionError::InvalidImageData)?;
        if self.width == 0 || self.height == 0 || self.pixels.len() != expected {
            return Err(VisionError::InvalidImageData);
        }
        Ok(())
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EdgeMap {
    pub width: u32,
    pub height: u32,
    pub magnitude: Vec<u8>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct BinaryImage {
    pub width: u32,
    pub height: u32,
    pub pixels: Vec<u8>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ConnectedComponent {
    pub bounds: Bounds,
    pub area_pixels: u32,
    pub contour: Vec<(u32, u32)>,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ColorHistogram {
    pub hue: [u32; 16],
    pub saturation: [u32; 8],
    pub value: [u32; 8],
    pub sample_count: u64,
}

#[derive(Debug, Clone, PartialEq)]
pub struct VisionCandidate {
    pub bounds: Bounds,
    pub source: ObjectSource,
    pub confidence: Confidence,
    pub area_pixels: u32,
    pub edge_density: f32,
}

#[derive(Debug, Clone, PartialEq)]
pub struct AnalysisResult {
    pub roi: Bounds,
    pub grayscale: GrayImage,
    pub edges: EdgeMap,
    pub histogram: ColorHistogram,
    pub candidates: Vec<VisionCandidate>,
}

pub fn sobel(image: &GrayImage) -> Result<EdgeMap, VisionError> {
    image.validate()?;
    let width = image.width as usize;
    let height = image.height as usize;
    let mut magnitude = vec![0_u8; width * height];
    if width < 3 || height < 3 {
        return Ok(EdgeMap {
            width: image.width,
            height: image.height,
            magnitude,
        });
    }

    for y in 1..height - 1 {
        for x in 1..width - 1 {
            let pixel = |dx: usize, dy: usize| -> i32 {
                i32::from(image.pixels[(y + dy - 1) * width + x + dx - 1])
            };
            let gx = -pixel(0, 0) + pixel(2, 0) - 2 * pixel(0, 1)
                + 2 * pixel(2, 1)
                - pixel(0, 2)
                + pixel(2, 2);
            let gy = -pixel(0, 0) - 2 * pixel(1, 0) - pixel(2, 0) + pixel(0, 2)
                + 2 * pixel(1, 2)
                + pixel(2, 2);
            let value = ((gx * gx + gy * gy) as f64).sqrt().round().min(255.0) as u8;
            magnitude[y * width + x] = value;
        }
    }
    Ok(EdgeMap {
        width: image.width,
        height: image.height,
        magnitude,
    })
}

pub fn threshold(image: &EdgeMap, threshold: u8) -> Result<BinaryImage, VisionError> {
    validate_image_len(image.width, image.height, image.magnitude.len())?;
    Ok(BinaryImage {
        width: image.width,
        height: image.height,
        pixels: image
            .magnitude
            .iter()
            .map(|value| u8::from(*value >= threshold))
            .collect(),
    })
}

pub fn connected_components(
    image: &BinaryImage,
    minimum_area: u32,
) -> Result<Vec<ConnectedComponent>, VisionError> {
    validate_image_len(image.width, image.height, image.pixels.len())?;
    let width = image.width as usize;
    let height = image.height as usize;
    let mut visited = vec![false; width * height];
    let mut components = Vec::new();

    for start in 0..image.pixels.len() {
        if image.pixels[start] == 0 || visited[start] {
            continue;
        }
        let mut queue = VecDeque::from([start]);
        let mut points = Vec::new();
        visited[start] = true;
        let (mut min_x, mut min_y, mut max_x, mut max_y) =
            (width as u32, height as u32, 0_u32, 0_u32);

        while let Some(index) = queue.pop_front() {
            let x = (index % width) as u32;
            let y = (index / width) as u32;
            points.push((x, y));
            min_x = min_x.min(x);
            min_y = min_y.min(y);
            max_x = max_x.max(x);
            max_y = max_y.max(y);
            for (next_x, next_y) in neighbors(x, y, image.width, image.height) {
                let next = next_y as usize * width + next_x as usize;
                if image.pixels[next] != 0 && !visited[next] {
                    visited[next] = true;
                    queue.push_back(next);
                }
            }
        }

        let area_pixels = u32::try_from(points.len()).unwrap_or(u32::MAX);
        if area_pixels < minimum_area {
            continue;
        }
        let contour = points
            .iter()
            .copied()
            .filter(|(x, y)| {
                neighbors(*x, *y, image.width, image.height)
                    .into_iter()
                    .any(|(nx, ny)| image.pixels[ny as usize * width + nx as usize] == 0)
                    || *x == 0
                    || *y == 0
                    || *x + 1 == image.width
                    || *y + 1 == image.height
            })
            .collect();
        components.push(ConnectedComponent {
            bounds: Bounds {
                x: min_x as i32,
                y: min_y as i32,
                width: max_x - min_x + 1,
                height: max_y - min_y + 1,
            },
            area_pixels,
            contour,
        });
    }
    Ok(components)
}

pub fn merge_rois(mut regions: Vec<Bounds>, gap: u32) -> Vec<Bounds> {
    let mut index = 0;
    while index < regions.len() {
        let mut other = index + 1;
        while other < regions.len() {
            if should_merge(&regions[index], &regions[other], gap) {
                let merged = union(&regions[index], &regions[other]);
                regions[index] = merged;
                regions.swap_remove(other);
                index = 0;
                other = 1;
            } else {
                other += 1;
            }
        }
        index += 1;
    }
    regions
}

pub fn frame_difference(
    current: &GrayImage,
    previous: &GrayImage,
    threshold: u8,
) -> Result<BinaryImage, VisionError> {
    current.validate()?;
    previous.validate()?;
    if current.width != previous.width || current.height != previous.height {
        return Err(VisionError::DimensionMismatch);
    }
    Ok(BinaryImage {
        width: current.width,
        height: current.height,
        pixels: current
            .pixels
            .iter()
            .zip(&previous.pixels)
            .map(|(current, previous)| u8::from(current.abs_diff(*previous) >= threshold))
            .collect(),
    })
}

pub struct VisionEngine {
    edge_threshold: u8,
    minimum_component_area: u32,
    roi_merge_gap: u32,
}

impl Default for VisionEngine {
    fn default() -> Self {
        Self {
            edge_threshold: 48,
            minimum_component_area: 8,
            roi_merge_gap: 2,
        }
    }
}

impl VisionEngine {
    pub fn analyze_frame(&self, frame: &Frame, roi: Bounds) -> Result<AnalysisResult, VisionError> {
        let grayscale = GrayImage::from_frame(frame, &roi)?;
        let edges = sobel(&grayscale)?;
        let binary = threshold(&edges, self.edge_threshold)?;
        let components = connected_components(&binary, self.minimum_component_area)?;
        let histogram = color_histogram(frame, &roi)?;
        let candidate_bounds = merge_rois(
            components
                .iter()
                .map(|component| Bounds {
                    x: component.bounds.x + roi.x,
                    y: component.bounds.y + roi.y,
                    width: component.bounds.width,
                    height: component.bounds.height,
                })
                .collect(),
            self.roi_merge_gap,
        );
        let roi_area = (roi.width as f32) * (roi.height as f32);
        let candidates = candidate_bounds
            .into_iter()
            .map(|bounds| {
                let area_pixels = bounds.width.saturating_mul(bounds.height);
                let edge_density = if roi_area > 0.0 {
                    (area_pixels as f32 / roi_area).clamp(0.0, 1.0)
                } else {
                    0.0
                };
                let score = (0.15 + edge_density * 0.7).clamp(0.0, 0.85);
                Ok(VisionCandidate {
                    bounds,
                    source: ObjectSource::Visual,
                    confidence: Confidence::new(score)?,
                    area_pixels,
                    edge_density,
                })
            })
            .collect::<Result<Vec<_>, CoreError>>()?;

        Ok(AnalysisResult {
            roi,
            grayscale,
            edges,
            histogram,
            candidates,
        })
    }
}

pub fn color_histogram(frame: &Frame, roi: &Bounds) -> Result<ColorHistogram, VisionError> {
    frame.validate()?;
    validate_roi(frame.width, frame.height, roi)?;
    let channels = frame.pixel_format.bytes_per_pixel();
    let mut histogram = ColorHistogram {
        hue: [0; 16],
        saturation: [0; 8],
        value: [0; 8],
        sample_count: 0,
    };

    for y in roi.y as usize..roi.y as usize + roi.height as usize {
        for x in roi.x as usize..roi.x as usize + roi.width as usize {
            let offset = y * frame.stride + x * channels;
            let pixel = &frame.pixels[offset..offset + channels];
            let (r, g, b) = match frame.pixel_format {
                PixelFormat::Rgb8 | PixelFormat::Rgba8 => (pixel[0], pixel[1], pixel[2]),
                PixelFormat::Bgr8 | PixelFormat::Bgra8 => (pixel[2], pixel[1], pixel[0]),
            };
            let (hue, saturation, value) = rgb_to_hsv(r, g, b);
            histogram.hue[usize::from(hue) * 16 / 256] += 1;
            histogram.saturation[usize::from(saturation) * 8 / 256] += 1;
            histogram.value[usize::from(value) * 8 / 256] += 1;
            histogram.sample_count += 1;
        }
    }
    Ok(histogram)
}

fn rgb_to_hsv(red: u8, green: u8, blue: u8) -> (u8, u8, u8) {
    let red = f32::from(red) / 255.0;
    let green = f32::from(green) / 255.0;
    let blue = f32::from(blue) / 255.0;
    let max = red.max(green).max(blue);
    let min = red.min(green).min(blue);
    let delta = max - min;
    let mut hue = if delta == 0.0 {
        0.0
    } else if max == red {
        60.0 * (((green - blue) / delta) % 6.0)
    } else if max == green {
        60.0 * ((blue - red) / delta + 2.0)
    } else {
        60.0 * ((red - green) / delta + 4.0)
    };
    if hue < 0.0 {
        hue += 360.0;
    }
    let saturation = if max == 0.0 { 0.0 } else { delta / max };
    (
        (hue / 360.0 * 255.0).round() as u8,
        (saturation * 255.0).round() as u8,
        (max * 255.0).round() as u8,
    )
}

fn validate_roi(width: u32, height: u32, roi: &Bounds) -> Result<(), VisionError> {
    let x = u32::try_from(roi.x).map_err(|_| VisionError::InvalidRoi)?;
    let y = u32::try_from(roi.y).map_err(|_| VisionError::InvalidRoi)?;
    if roi.width == 0
        || roi.height == 0
        || x.checked_add(roi.width).is_none_or(|right| right > width)
        || y.checked_add(roi.height).is_none_or(|bottom| bottom > height)
    {
        return Err(VisionError::InvalidRoi);
    }
    Ok(())
}

fn validate_image_len(width: u32, height: u32, length: usize) -> Result<(), VisionError> {
    let expected = (width as usize)
        .checked_mul(height as usize)
        .ok_or(VisionError::InvalidImageData)?;
    if width == 0 || height == 0 || length != expected {
        return Err(VisionError::InvalidImageData);
    }
    Ok(())
}

fn neighbors(x: u32, y: u32, width: u32, height: u32) -> Vec<(u32, u32)> {
    let mut result = Vec::with_capacity(4);
    if x > 0 {
        result.push((x - 1, y));
    }
    if x + 1 < width {
        result.push((x + 1, y));
    }
    if y > 0 {
        result.push((x, y - 1));
    }
    if y + 1 < height {
        result.push((x, y + 1));
    }
    result
}

fn should_merge(a: &Bounds, b: &Bounds, gap: u32) -> bool {
    let a_right = i64::from(a.x) + i64::from(a.width) + i64::from(gap);
    let b_right = i64::from(b.x) + i64::from(b.width) + i64::from(gap);
    let a_bottom = i64::from(a.y) + i64::from(a.height) + i64::from(gap);
    let b_bottom = i64::from(b.y) + i64::from(b.height) + i64::from(gap);
    i64::from(a.x) <= b_right
        && i64::from(b.x) <= a_right
        && i64::from(a.y) <= b_bottom
        && i64::from(b.y) <= a_bottom
}

fn union(a: &Bounds, b: &Bounds) -> Bounds {
    let left = a.x.min(b.x);
    let top = a.y.min(b.y);
    let right = (i64::from(a.x) + i64::from(a.width))
        .max(i64::from(b.x) + i64::from(b.width));
    let bottom = (i64::from(a.y) + i64::from(a.height))
        .max(i64::from(b.y) + i64::from(b.height));
    Bounds {
        x: left,
        y: top,
        width: (right - i64::from(left)).clamp(0, i64::from(u32::MAX)) as u32,
        height: (bottom - i64::from(top)).clamp(0, i64::from(u32::MAX)) as u32,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use visioncore_capture::X11Capture;

    fn fixture_frame(width: u32, height: u32, pixels: Vec<u8>) -> Frame {
        Frame {
            display_id: "fixture-display".to_owned(),
            width,
            height,
            stride: width as usize * 4,
            pixel_format: PixelFormat::Rgba8,
            timestamp_ns: 1,
            sequence: 1,
            pixels,
        }
    }

    #[test]
    fn converts_fixture_rgb_to_grayscale() {
        let frame = fixture_frame(
            2,
            1,
            vec![255, 0, 0, 255, 0, 255, 0, 255],
        );
        let gray = GrayImage::from_frame(
            &frame,
            &Bounds {
                x: 0,
                y: 0,
                width: 2,
                height: 1,
            },
        )
        .unwrap();
        assert_eq!(gray.pixels, [76, 150]);
    }

    #[test]
    fn sobel_finds_a_fixture_edge_and_thresholds_it() {
        let image = GrayImage {
            width: 5,
            height: 5,
            pixels: vec![
                0, 0, 0, 0, 0, 0, 0, 0, 255, 255, 0, 0, 0, 255, 255, 0, 0, 0, 255,
                255, 0, 0, 0, 0, 0,
            ],
        };
        let edges = sobel(&image).unwrap();
        assert!(edges.magnitude.iter().any(|value| *value > 0));
        let binary = threshold(&edges, 40).unwrap();
        assert!(binary.pixels.iter().any(|value| *value == 1));
    }

    #[test]
    fn components_include_bounds_and_contour_points() {
        let image = BinaryImage {
            width: 4,
            height: 3,
            pixels: vec![0, 0, 0, 0, 0, 1, 1, 0, 0, 1, 1, 0],
        };
        let components = connected_components(&image, 2).unwrap();
        assert_eq!(components.len(), 1);
        assert_eq!(components[0].area_pixels, 4);
        assert_eq!(components[0].bounds, Bounds {
            x: 1,
            y: 1,
            width: 2,
            height: 2,
        });
        assert_eq!(components[0].contour.len(), 4);
    }

    #[test]
    fn histogram_and_difference_preserve_sample_dimensions() {
        let previous = fixture_frame(2, 1, vec![0, 0, 0, 255, 0, 0, 0, 255]);
        let current = fixture_frame(2, 1, vec![255, 0, 0, 255, 0, 0, 0, 255]);
        let roi = Bounds {
            x: 0,
            y: 0,
            width: 2,
            height: 1,
        };
        let histogram = color_histogram(&current, &roi).unwrap();
        assert_eq!(histogram.sample_count, 2);
        assert_eq!(histogram.value.iter().sum::<u32>(), 2);

        let previous_gray = GrayImage::from_frame(&previous, &roi).unwrap();
        let current_gray = GrayImage::from_frame(&current, &roi).unwrap();
        let difference = frame_difference(&current_gray, &previous_gray, 10).unwrap();
        assert_eq!(difference.pixels, [1, 0]);
    }

    #[test]
    fn merges_overlapping_and_nearby_rois() {
        let regions = vec![
            Bounds {
                x: 0,
                y: 0,
                width: 4,
                height: 4,
            },
            Bounds {
                x: 5,
                y: 1,
                width: 3,
                height: 3,
            },
            Bounds {
                x: 20,
                y: 20,
                width: 2,
                height: 2,
            },
        ];
        let merged = merge_rois(regions, 1);
        assert_eq!(merged.len(), 2);
        assert!(merged.contains(&Bounds {
            x: 0,
            y: 0,
            width: 8,
            height: 4,
        }));
    }

    #[test]
    fn analyzes_a_real_x11_frame_as_candidates_not_controls() {
        let mut capture = X11Capture::connect(None).expect("current X11 must be available");
        let frame = capture.capture_display(0).expect("real frame capture must succeed");
        let result = VisionEngine::default()
            .analyze_frame(
                &frame,
                Bounds {
                    x: 0,
                    y: 0,
                    width: frame.width,
                    height: frame.height,
                },
            )
            .expect("real frame analysis must succeed");
        assert_eq!(result.grayscale.width, frame.width);
        assert_eq!(result.histogram.sample_count, u64::from(frame.width) * u64::from(frame.height));
        assert!(result.candidates.iter().all(|candidate| {
            candidate.source == ObjectSource::Visual
                && (0.0..=1.0).contains(&candidate.confidence.get())
        }));
        println!(
            "P4_REAL_FRAME_EVIDENCE width={} height={} candidates={} samples={}",
            frame.width,
            frame.height,
            result.candidates.len(),
            result.histogram.sample_count
        );
    }

    #[test]
    fn fixture_pipeline_benchmark_smoke() {
        use std::time::Instant;

        let frame = fixture_frame(64, 64, vec![127, 80, 200, 255].repeat(64 * 64));
        let engine = VisionEngine::default();
        let roi = Bounds {
            x: 0,
            y: 0,
            width: frame.width,
            height: frame.height,
        };
        let started = Instant::now();
        for _ in 0..100 {
            let _ = engine.analyze_frame(&frame, roi.clone()).unwrap();
        }
        println!(
            "P4_FIXTURE_BENCHMARK iterations=100 elapsed_ms={:.3}",
            started.elapsed().as_secs_f64() * 1000.0
        );
    }
}
