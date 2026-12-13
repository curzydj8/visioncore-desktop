#![forbid(unsafe_code)]

use std::{
    fmt,
    sync::{
        atomic::{AtomicU64, Ordering},
        Mutex,
    },
    time::{SystemTime, UNIX_EPOCH},
};
use visioncore_common::{Bounds, CoreError, Display, Frame, PixelFormat};
use x11rb::{
    connection::{Connection, RequestConnection},
    protocol::{
        xinerama,
        xproto::{ConnectionExt as XProtoConnectionExt, ImageFormat, ImageOrder},
    },
    rust_connection::RustConnection,
};

#[derive(Debug)]
pub enum CaptureError {
    X11(String),
    InvalidDisplay(usize),
    UnsupportedPixelFormat(String),
    InvalidImageData,
    Paused,
    SequenceExhausted,
    ClockUnavailable,
    BufferPoisoned,
    Frame(CoreError),
}

impl fmt::Display for CaptureError {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::X11(message) => write!(formatter, "X11 capture failed: {message}"),
            Self::InvalidDisplay(index) => write!(formatter, "display index {index} is invalid"),
            Self::UnsupportedPixelFormat(message) => {
                write!(formatter, "unsupported X11 pixel format: {message}")
            }
            Self::InvalidImageData => write!(formatter, "X11 returned an incomplete image"),
            Self::Paused => write!(formatter, "capture is paused"),
            Self::SequenceExhausted => write!(formatter, "frame sequence number exhausted"),
            Self::ClockUnavailable => write!(formatter, "system clock is before the Unix epoch"),
            Self::BufferPoisoned => write!(formatter, "latest-frame buffer lock is poisoned"),
            Self::Frame(error) => error.fmt(formatter),
        }
    }
}

impl std::error::Error for CaptureError {}

impl From<CoreError> for CaptureError {
    fn from(error: CoreError) -> Self {
        Self::Frame(error)
    }
}

pub struct X11Capture {
    connection: RustConnection,
    root_window: u32,
    byte_order: ImageOrder,
    bits_per_pixel: u8,
    scanline_pad: u8,
    red_mask: u32,
    green_mask: u32,
    blue_mask: u32,
    displays: Vec<Display>,
    paused: bool,
    next_sequence: u64,
}

impl X11Capture {
    pub fn connect(display_name: Option<&str>) -> Result<Self, CaptureError> {
        let (connection, screen_index) = x11rb::connect(display_name)
            .map_err(|error| CaptureError::X11(error.to_string()))?;
        let screen = connection
            .setup()
            .roots
            .get(screen_index)
            .ok_or_else(|| CaptureError::X11("selected X11 screen does not exist".to_owned()))?;
        let root_visual = screen
            .allowed_depths
            .iter()
            .flat_map(|depth| depth.visuals.iter())
            .find(|visual| visual.visual_id == screen.root_visual)
            .ok_or_else(|| CaptureError::X11("root visual is missing".to_owned()))?;
        let pixmap_format = connection
            .setup()
            .pixmap_formats
            .iter()
            .find(|format| format.depth == screen.root_depth)
            .ok_or_else(|| CaptureError::X11("root pixmap format is missing".to_owned()))?;

        if pixmap_format.bits_per_pixel == 0
            || pixmap_format.bits_per_pixel > 32
            || pixmap_format.bits_per_pixel % 8 != 0
            || pixmap_format.scanline_pad == 0
        {
            return Err(CaptureError::UnsupportedPixelFormat(format!(
                "depth={}, bits_per_pixel={}, scanline_pad={}",
                screen.root_depth, pixmap_format.bits_per_pixel, pixmap_format.scanline_pad
            )));
        }
        if root_visual.red_mask == 0
            || root_visual.green_mask == 0
            || root_visual.blue_mask == 0
        {
            return Err(CaptureError::UnsupportedPixelFormat(
                "root visual has an empty color channel mask".to_owned(),
            ));
        }

        let mut displays = Vec::new();
        let xinerama_available = connection
            .extension_information(xinerama::X11_EXTENSION_NAME)
            .map_err(|error| CaptureError::X11(error.to_string()))?
            .is_some();
        if xinerama_available {
            let active = xinerama::is_active(&connection)
                .map_err(|error| CaptureError::X11(error.to_string()))?
                .reply()
                .map_err(|error| CaptureError::X11(error.to_string()))?
                .state;
            if active != 0 {
                let reply = xinerama::query_screens(&connection)
                    .map_err(|error| CaptureError::X11(error.to_string()))?
                    .reply()
                    .map_err(|error| CaptureError::X11(error.to_string()))?;
                for (index, monitor) in reply.screen_info.iter().enumerate() {
                    if monitor.width == 0 || monitor.height == 0 {
                        continue;
                    }
                    displays.push(Display {
                        display_id: format!("x11-{screen_index}-monitor-{index}"),
                        bounds: Bounds {
                            x: i32::from(monitor.x_org),
                            y: i32::from(monitor.y_org),
                            width: u32::from(monitor.width),
                            height: u32::from(monitor.height),
                        },
                        scale_milli: None,
                    });
                }
            }
        }

        if displays.is_empty() {
            displays.push(Display {
                display_id: format!("x11-screen-{screen_index}"),
                bounds: Bounds {
                    x: 0,
                    y: 0,
                    width: u32::from(screen.width_in_pixels),
                    height: u32::from(screen.height_in_pixels),
                },
                scale_milli: None,
            });
        }

        Ok(Self {
            root_window: screen.root,
            byte_order: connection.setup().image_byte_order,
            bits_per_pixel: pixmap_format.bits_per_pixel,
            scanline_pad: pixmap_format.scanline_pad,
            red_mask: root_visual.red_mask,
            green_mask: root_visual.green_mask,
            blue_mask: root_visual.blue_mask,
            connection,
            displays,
            paused: false,
            next_sequence: 1,
        })
    }

    pub fn displays(&self) -> &[Display] {
        &self.displays
    }

    pub fn pause(&mut self) {
        self.paused = true;
    }

    pub fn resume(&mut self) {
        self.paused = false;
    }

    pub fn capture_display(&mut self, display_index: usize) -> Result<Frame, CaptureError> {
        if self.paused {
            return Err(CaptureError::Paused);
        }
        let display = self
            .displays
            .get(display_index)
            .ok_or(CaptureError::InvalidDisplay(display_index))?;
        let x = i16::try_from(display.bounds.x)
            .map_err(|_| CaptureError::InvalidDisplay(display_index))?;
        let y = i16::try_from(display.bounds.y)
            .map_err(|_| CaptureError::InvalidDisplay(display_index))?;
        let width = u16::try_from(display.bounds.width)
            .map_err(|_| CaptureError::InvalidDisplay(display_index))?;
        let height = u16::try_from(display.bounds.height)
            .map_err(|_| CaptureError::InvalidDisplay(display_index))?;

        let reply = self
            .connection
            .get_image(
                ImageFormat::Z_PIXMAP,
                self.root_window,
                x,
                y,
                width,
                height,
                u32::MAX,
            )
            .map_err(|error| CaptureError::X11(error.to_string()))?
            .reply()
            .map_err(|error| CaptureError::X11(error.to_string()))?;

        let rgba = decode_rgba(
            &reply.data,
            width,
            height,
            self.bits_per_pixel,
            self.scanline_pad,
            self.byte_order,
            self.red_mask,
            self.green_mask,
            self.blue_mask,
        )?;
        let timestamp_ns = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(|_| CaptureError::ClockUnavailable)?
            .as_nanos();
        let frame = Frame {
            display_id: display.display_id.clone(),
            width: u32::from(width),
            height: u32::from(height),
            stride: usize::from(width) * 4,
            pixel_format: PixelFormat::Rgba8,
            timestamp_ns,
            sequence: self.next_sequence,
            pixels: rgba,
        };
        frame.validate()?;
        self.next_sequence = self
            .next_sequence
            .checked_add(1)
            .ok_or(CaptureError::SequenceExhausted)?;
        Ok(frame)
    }
}

pub struct LatestFrameBuffer {
    frame: Mutex<Option<Frame>>,
    dropped_frames: AtomicU64,
}

impl Default for LatestFrameBuffer {
    fn default() -> Self {
        Self {
            frame: Mutex::new(None),
            dropped_frames: AtomicU64::new(0),
        }
    }
}

impl LatestFrameBuffer {
    pub fn publish(&self, frame: Frame) -> Result<(), CaptureError> {
        frame.validate()?;
        let mut slot = self.frame.lock().map_err(|_| CaptureError::BufferPoisoned)?;
        if slot.replace(frame).is_some() {
            self.dropped_frames.fetch_add(1, Ordering::Relaxed);
        }
        Ok(())
    }

    pub fn take_latest(&self) -> Result<Option<Frame>, CaptureError> {
        self.frame
            .lock()
            .map(|mut slot| slot.take())
            .map_err(|_| CaptureError::BufferPoisoned)
    }

    pub fn dropped_frames(&self) -> u64 {
        self.dropped_frames.load(Ordering::Relaxed)
    }
}

#[allow(clippy::too_many_arguments)]
fn decode_rgba(
    source: &[u8],
    width: u16,
    height: u16,
    bits_per_pixel: u8,
    scanline_pad: u8,
    byte_order: ImageOrder,
    red_mask: u32,
    green_mask: u32,
    blue_mask: u32,
) -> Result<Vec<u8>, CaptureError> {
    let bytes_per_pixel = usize::from(bits_per_pixel / 8);
    if bytes_per_pixel == 0 || bytes_per_pixel > 4 || scanline_pad == 0 {
        return Err(CaptureError::UnsupportedPixelFormat(format!(
            "bits_per_pixel={bits_per_pixel}, scanline_pad={scanline_pad}"
        )));
    }
    let row_bits = usize::from(width)
        .checked_mul(usize::from(bits_per_pixel))
        .ok_or(CaptureError::InvalidImageData)?;
    let pad_bits = usize::from(scanline_pad);
    let padded_row_bits = row_bits
        .checked_add(pad_bits - 1)
        .ok_or(CaptureError::InvalidImageData)?
        / pad_bits
        * pad_bits;
    let source_stride = padded_row_bits / 8;
    let required = source_stride
        .checked_mul(usize::from(height))
        .ok_or(CaptureError::InvalidImageData)?;
    if source.len() < required {
        return Err(CaptureError::InvalidImageData);
    }

    let output_stride = usize::from(width)
        .checked_mul(4)
        .ok_or(CaptureError::InvalidImageData)?;
    let output_len = output_stride
        .checked_mul(usize::from(height))
        .ok_or(CaptureError::InvalidImageData)?;
    let mut output = vec![0; output_len];

    for row in 0..usize::from(height) {
        let source_row = &source[row * source_stride..(row + 1) * source_stride];
        let target_row = &mut output[row * output_stride..(row + 1) * output_stride];
        for column in 0..usize::from(width) {
            let offset = column * bytes_per_pixel;
            let pixel_bytes = &source_row[offset..offset + bytes_per_pixel];
            let pixel = match byte_order {
                ImageOrder::LSB_FIRST => pixel_bytes
                    .iter()
                    .enumerate()
                    .fold(0_u32, |value, (index, byte)| {
                        value | (u32::from(*byte) << (index * 8))
                    }),
                ImageOrder::MSB_FIRST => pixel_bytes
                    .iter()
                    .fold(0_u32, |value, byte| (value << 8) | u32::from(*byte)),
                _ => {
                    return Err(CaptureError::UnsupportedPixelFormat(format!(
                        "unknown X11 image byte order {byte_order:?}"
                    )));
                }
            };
            let target = &mut target_row[column * 4..column * 4 + 4];
            target[0] = channel(pixel, red_mask)?;
            target[1] = channel(pixel, green_mask)?;
            target[2] = channel(pixel, blue_mask)?;
            target[3] = 255;
        }
    }
    Ok(output)
}

fn channel(pixel: u32, mask: u32) -> Result<u8, CaptureError> {
    if mask == 0 {
        return Err(CaptureError::UnsupportedPixelFormat(
            "empty RGB channel mask".to_owned(),
        ));
    }
    let shift = mask.trailing_zeros();
    let max_value = mask >> shift;
    let value = (pixel & mask) >> shift;
    Ok(((u64::from(value) * 255 + u64::from(max_value) / 2) / u64::from(max_value)) as u8)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn fixture_frame(sequence: u64) -> Frame {
        Frame {
            display_id: "fixture-display".to_owned(),
            width: 1,
            height: 1,
            stride: 4,
            pixel_format: PixelFormat::Rgba8,
            timestamp_ns: sequence as u128,
            sequence,
            pixels: vec![0, 0, 0, 255],
        }
    }

    #[test]
    fn latest_frame_buffer_replaces_old_frames() {
        let buffer = LatestFrameBuffer::default();
        buffer.publish(fixture_frame(1)).unwrap();
        buffer.publish(fixture_frame(2)).unwrap();
        assert_eq!(buffer.dropped_frames(), 1);
        assert_eq!(buffer.take_latest().unwrap().unwrap().sequence, 2);
        assert_eq!(buffer.take_latest().unwrap(), None);
    }

    #[test]
    fn decodes_little_endian_truecolor_with_scanline_padding() {
        let bytes = [0x33, 0x22, 0x11, 0x00, 0xaa, 0xbb, 0xcc, 0xdd];
        let rgba = decode_rgba(
            &bytes,
            1,
            1,
            32,
            32,
            ImageOrder::LSB_FIRST,
            0x00ff0000,
            0x0000ff00,
            0x000000ff,
        )
        .unwrap();
        assert_eq!(rgba, [0x11, 0x22, 0x33, 255]);
    }

    #[test]
    fn captures_a_real_frame_from_the_current_x11_session() {
        assert!(
            std::env::var_os("DISPLAY").is_some(),
            "P2 requires a real X11 DISPLAY"
        );
        let mut capture = X11Capture::connect(None).unwrap();
        assert!(!capture.displays().is_empty());
        let frame = capture.capture_display(0).unwrap();
        assert_eq!(frame.pixel_format, PixelFormat::Rgba8);
        frame.validate().unwrap();
        println!(
            "P2_CAPTURE_EVIDENCE display={} width={} height={} stride={} format=rgba8 timestamp_ns={} sequence={} monitor_count={}",
            frame.display_id,
            frame.width,
            frame.height,
            frame.stride,
            frame.timestamp_ns,
            frame.sequence,
            capture.displays().len()
        );
        capture.pause();
        assert!(matches!(
            capture.capture_display(0),
            Err(CaptureError::Paused)
        ));
        capture.resume();
        assert!(capture.capture_display(0).is_ok());
    }

    #[test]
    #[ignore = "10-minute real X11 capture stability gate"]
    fn captures_continuously_for_ten_minutes_without_persisting_frames() {
        use std::{thread, time::Duration, time::Instant};

        let mut capture = X11Capture::connect(None).unwrap();
        let buffer = LatestFrameBuffer::default();
        let started = Instant::now();
        let mut frames = 0_u64;
        while started.elapsed() < Duration::from_secs(600) {
            let frame = capture.capture_display(0).unwrap();
            buffer.publish(frame).unwrap();
            frames += 1;
            thread::sleep(Duration::from_millis(200));
        }
        let elapsed = started.elapsed();
        let last = buffer.take_latest().unwrap().unwrap();
        println!(
            "P2_STABILITY_EVIDENCE duration_seconds={:.3} frames={} fps={:.3} dropped_frames={} display={} width={} height={} format=rgba8 stride={} timestamp_ns={}",
            elapsed.as_secs_f64(),
            frames,
            frames as f64 / elapsed.as_secs_f64(),
            buffer.dropped_frames(),
            last.display_id,
            last.width,
            last.height,
            last.stride,
            last.timestamp_ns
        );
        assert!(elapsed >= Duration::from_secs(600));
        assert!(frames > 0);
    }
}
