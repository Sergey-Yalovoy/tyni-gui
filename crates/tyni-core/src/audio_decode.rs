use std::fs::File;
use std::io::{BufReader, Read, Write};
use std::path::Path;
use std::process::{Command, Stdio};

use anyhow::{Context, Result, bail};
use tempfile::NamedTempFile;

pub const TARGET_SAMPLE_RATE: u32 = 16_000;

/// Decode arbitrary audio/video bytes into 16 kHz mono f32 PCM samples.
pub fn decode_bytes_to_f32(bytes: &[u8], filename_hint: Option<&str>) -> Result<Vec<f32>> {
    if bytes.len() >= 12 && &bytes[0..4] == b"RIFF" && &bytes[8..12] == b"WAVE"
        && let Ok(samples) = decode_wav_bytes(bytes)
    {
        return Ok(samples);
    }

    let suffix = filename_hint
        .and_then(|name| Path::new(name).extension().and_then(|e| e.to_str()))
        .map(|ext| format!(".{ext}"))
        .unwrap_or_else(|| ".audio".to_string());

    let mut tmp = tempfile::Builder::new()
        .suffix(&suffix)
        .tempfile()
        .context("failed to create temporary audio file")?;
    tmp.write_all(bytes)
        .context("failed to write temporary audio file")?;
    tmp.flush()?;
    decode_file_to_f32(tmp.path())
}

/// Decode an audio or video file on disk into 16 kHz mono f32 PCM samples.
pub fn decode_file_to_f32(path: &Path) -> Result<Vec<f32>> {
    if path.extension().and_then(|e| e.to_str()).is_some_and(|ext| ext.eq_ignore_ascii_case("wav"))
        && let Ok(bytes) = std::fs::read(path)
        && let Ok(samples) = decode_wav_bytes(&bytes)
    {
        return Ok(samples);
    }

    if let Ok(samples) = decode_with_gstreamer(path) {
        return Ok(samples);
    }

    if let Ok(samples) = decode_with_ffmpeg(path) {
        return Ok(samples);
    }

    bail!(
        "failed to decode {}: neither GStreamer (`gst-launch-1.0`) nor `ffmpeg` succeeded",
        path.display()
    )
}

fn decode_with_gstreamer(path: &Path) -> Result<Vec<f32>> {
    let tmp = NamedTempFile::new().context("failed to create temp raw output")?;
    let status = Command::new("gst-launch-1.0")
        .args(["-q", "filesrc"])
        .arg(format!("location={}", path.display()))
        .args([
            "!",
            "decodebin",
            "!",
            "audioconvert",
            "!",
            "audioresample",
            "!",
            "audio/x-raw,format=F32LE,channels=1,rate=16000",
            "!",
            "filesink",
        ])
        .arg(format!("location={}", tmp.path().display()))
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .output()
        .context("failed to run gst-launch-1.0")?;

    if !status.status.success() {
        let err = String::from_utf8_lossy(&status.stderr);
        bail!("gst-launch-1.0 failed: {err}");
    }

    let file = File::open(tmp.path()).context("failed to open gstreamer PCM output")?;
    let expected_samples = file.metadata().map(|m| (m.len() / 4) as usize).unwrap_or(0);
    let mut reader = BufReader::new(file);
    let mut samples = Vec::with_capacity(expected_samples);
    let mut buf = [0u8; 64 * 1024];
    let mut carry = 0usize;
    loop {
        let n = reader
            .read(&mut buf[carry..])
            .context("failed to read gstreamer PCM output")?;
        if n == 0 {
            break;
        }
        let total = carry + n;
        let aligned = (total / 4) * 4;
        for chunk in buf[..aligned].chunks_exact(4) {
            samples.push(f32::from_le_bytes([chunk[0], chunk[1], chunk[2], chunk[3]]));
        }
        carry = total - aligned;
        if carry > 0 {
            buf.copy_within(aligned..total, 0);
        }
    }
    Ok(samples)
}

fn decode_with_ffmpeg(path: &Path) -> Result<Vec<f32>> {
    let output = Command::new("ffmpeg")
        .args(["-v", "error", "-i"])
        .arg(path)
        .args(["-ac", "1", "-ar", "16000", "-f", "f32le", "-"])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .context("failed to run ffmpeg")?;

    if !output.status.success() {
        let err = String::from_utf8_lossy(&output.stderr);
        bail!("ffmpeg failed: {err}");
    }

    Ok(bytes_to_f32_le(&output.stdout))
}

pub fn bytes_to_f32_le(raw: &[u8]) -> Vec<f32> {
    raw.chunks_exact(4)
        .map(|c| f32::from_le_bytes([c[0], c[1], c[2], c[3]]))
        .collect()
}

/// Fast in-process WAV parser for uncompressed PCM (16-bit int) and IEEE float (32-bit).
pub fn decode_wav_bytes(data: &[u8]) -> Result<Vec<f32>> {
    if data.len() < 44 || &data[0..4] != b"RIFF" || &data[8..12] != b"WAVE" {
        bail!("not a RIFF/WAVE file");
    }

    let mut pos = 12usize;
    let mut audio_format: Option<u16> = None;
    let mut channels: u16 = 1;
    let mut sample_rate: u32 = TARGET_SAMPLE_RATE;
    let mut bits_per_sample: u16 = 16;
    let mut pcm_data: Option<&[u8]> = None;

    while pos + 8 <= data.len() {
        let chunk_id = &data[pos..pos + 4];
        let chunk_size = u32::from_le_bytes([data[pos + 4], data[pos + 5], data[pos + 6], data[pos + 7]]) as usize;
        pos += 8;
        if pos + chunk_size > data.len() {
            break;
        }
        let chunk = &data[pos..pos + chunk_size];
        if chunk_id == b"fmt " && chunk.len() >= 16 {
            audio_format = Some(u16::from_le_bytes([chunk[0], chunk[1]]));
            channels = u16::from_le_bytes([chunk[2], chunk[3]]);
            sample_rate = u32::from_le_bytes([chunk[4], chunk[5], chunk[6], chunk[7]]);
            bits_per_sample = u16::from_le_bytes([chunk[14], chunk[15]]);
        } else if chunk_id == b"data" {
            pcm_data = Some(chunk);
        }
        pos += chunk_size + (chunk_size % 2);
    }

    let (Some(fmt), Some(raw)) = (audio_format, pcm_data) else {
        bail!("WAV missing fmt or data chunk");
    };
    if channels == 0 || sample_rate == 0 {
        bail!("invalid WAV channel count or sample rate");
    }

    let ch = channels as usize;
    let mono: Vec<f32> = match (fmt, bits_per_sample) {
        (1, 16) => {
            let frame_bytes = 2 * ch;
            raw.chunks_exact(frame_bytes)
                .map(|frame| {
                    let mut sum = 0.0f32;
                    for i in 0..ch {
                        let s = i16::from_le_bytes([frame[2 * i], frame[2 * i + 1]]);
                        sum += s as f32 / 32768.0;
                    }
                    sum / ch as f32
                })
                .collect()
        }
        (3, 32) => {
            let frame_bytes = 4 * ch;
            raw.chunks_exact(frame_bytes)
                .map(|frame| {
                    let mut sum = 0.0f32;
                    for i in 0..ch {
                        let b = &frame[4 * i..4 * i + 4];
                        sum += f32::from_le_bytes([b[0], b[1], b[2], b[3]]);
                    }
                    sum / ch as f32
                })
                .collect()
        }
        _ => bail!("unsupported WAV format={fmt} bits={bits_per_sample}"),
    };

    if sample_rate == TARGET_SAMPLE_RATE {
        Ok(mono)
    } else {
        Ok(resample_linear(&mono, sample_rate, TARGET_SAMPLE_RATE))
    }
}

pub fn resample_linear(input: &[f32], src_rate: u32, dst_rate: u32) -> Vec<f32> {
    if input.is_empty() || src_rate == dst_rate || src_rate == 0 || dst_rate == 0 {
        return input.to_vec();
    }
    let ratio = src_rate as f64 / dst_rate as f64;
    let out_len = ((input.len() as f64) / ratio).round() as usize;
    let mut out = Vec::with_capacity(out_len);
    for i in 0..out_len {
        let src_pos = i as f64 * ratio;
        let idx = src_pos.floor() as usize;
        let frac = (src_pos - idx as f64) as f32;
        let s0 = input[idx.min(input.len() - 1)];
        let s1 = input[(idx + 1).min(input.len() - 1)];
        out.push(s0 + (s1 - s0) * frac);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Helper to wrap mono f32 samples into a minimal 16-bit PCM WAV byte buffer.
    fn encode_wav_i16(samples: &[f32], sample_rate: u32) -> Vec<u8> {
        let data_len = (samples.len() * 2) as u32;
        let mut out = Vec::with_capacity(44 + data_len as usize);
        out.extend_from_slice(b"RIFF");
        out.extend_from_slice(&(36 + data_len).to_le_bytes());
        out.extend_from_slice(b"WAVE");
        out.extend_from_slice(b"fmt ");
        out.extend_from_slice(&16u32.to_le_bytes());
        out.extend_from_slice(&1u16.to_le_bytes()); // PCM
        out.extend_from_slice(&1u16.to_le_bytes()); // mono
        out.extend_from_slice(&sample_rate.to_le_bytes());
        out.extend_from_slice(&(sample_rate * 2).to_le_bytes());
        out.extend_from_slice(&2u16.to_le_bytes());
        out.extend_from_slice(&16u16.to_le_bytes());
        out.extend_from_slice(b"data");
        out.extend_from_slice(&data_len.to_le_bytes());
        for &s in samples {
            let clamped = s.clamp(-1.0, 1.0);
            let q = (clamped * 32767.0).round() as i16;
            out.extend_from_slice(&q.to_le_bytes());
        }
        out
    }

    #[test]
    fn wav_roundtrip_16k() {
        let samples: Vec<f32> = (0..1600)
            .map(|i| (i as f32 * 0.05).sin() * 0.5)
            .collect();
        let wav = encode_wav_i16(&samples, 16_000);
        let decoded = decode_wav_bytes(&wav).unwrap();
        assert_eq!(decoded.len(), samples.len());
        let max_err = samples
            .iter()
            .zip(decoded.iter())
            .map(|(a, b)| (a - b).abs())
            .fold(0.0f32, f32::max);
        assert!(max_err < 1e-3, "max_err={max_err}");
    }

    #[test]
    fn resample_48k_to_16k() {
        let input = vec![0.25f32; 4800];
        let out = resample_linear(&input, 48_000, 16_000);
        assert_eq!(out.len(), 1600);
        assert!((out[0] - 0.25).abs() < 1e-6);
    }

    #[test]
    fn gstreamer_decode_pipeline() {
        let samples: Vec<f32> = (0..1600)
            .map(|i| (i as f32 * 0.05).sin() * 0.5)
            .collect();
        let wav = encode_wav_i16(&samples, 16_000);
        let mut tmp = tempfile::Builder::new().suffix(".wav").tempfile().unwrap();
        tmp.write_all(&wav).unwrap();
        tmp.flush().unwrap();

        let decoded = decode_with_gstreamer(tmp.path()).unwrap();
        assert_eq!(decoded.len(), samples.len());
        let max_err = samples
            .iter()
            .zip(decoded.iter())
            .map(|(a, b)| (a - b).abs())
            .fold(0.0f32, f32::max);
        assert!(max_err < 1e-2, "max_err={max_err}");
    }
}
