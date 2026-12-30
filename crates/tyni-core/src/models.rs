use std::fs::{self, File};
use std::io::{BufReader, Read, Write};
use std::path::{Path, PathBuf};
use std::time::Duration;

use anyhow::{Context, Result, bail};
use flate2::read::GzDecoder;
use serde::{Deserialize, Serialize};

const HF_BASE: &str = "https://huggingface.co/TelegramMessenger/TinyASR/resolve/main";

#[derive(Debug, Clone, Copy)]
pub struct ModelSpec {
    pub id: &'static str,
    pub filename: &'static str,
    pub remote_path: &'static str,
    pub description: &'static str,
    pub approx_gz_bytes: u64,
    pub required: bool,
}

pub const DEFAULT_MODELS: &[ModelSpec] = &[
    ModelSpec {
        id: "en-ru-uk",
        filename: "en-ru-uk.tzf",
        remote_path: "models/en-ru-uk.tzf.gz",
        description: "ASR pack: English, Russian, Ukrainian (INT4)",
        approx_gz_bytes: 33_400_935,
        required: true,
    },
    ModelSpec {
        id: "silero_vad",
        filename: "silero_vad.onnx",
        remote_path: "models/silero_vad.onnx.gz",
        description: "Silero VAD voice activity detector",
        approx_gz_bytes: 1_936_861,
        required: true,
    },
    ModelSpec {
        id: "tinylid",
        filename: "tinylid.bin",
        remote_path: "models/tinylid.bin.gz",
        description: "Spoken language identification (78 languages)",
        approx_gz_bytes: 3_877_996,
        required: false,
    },
    ModelSpec {
        id: "tinypar",
        filename: "tinypar.tpar",
        remote_path: "models/tinypar.tpar.gz",
        description: "Paragraph and line-break formatter",
        approx_gz_bytes: 714_826,
        required: false,
    },
];

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ModelStatus {
    pub id: String,
    pub filename: String,
    pub description: String,
    pub installed: bool,
    pub size_bytes: u64,
    pub path: String,
    pub required: bool,
}

#[derive(Debug, Clone)]
pub struct ModelPaths {
    pub asr: PathBuf,
    pub vad: PathBuf,
    pub lid: Option<PathBuf>,
    pub para: Option<PathBuf>,
}

pub struct ModelManager {
    dir: PathBuf,
    pack: String,
}

impl ModelManager {
    pub fn new(dir: PathBuf, pack: String) -> Self {
        Self { dir, pack }
    }

    pub fn dir(&self) -> &Path {
        &self.dir
    }

    fn validate_pack_name(&self) -> Result<&str> {
        let trimmed = self.pack.trim();
        if trimmed.is_empty()
            || trimmed == "."
            || trimmed.contains('/')
            || trimmed.contains('\\')
            || trimmed.contains("..")
        {
            bail!("invalid model pack name '{}'", self.pack);
        }
        Ok(trimmed)
    }

    pub fn asr_filename(&self) -> String {
        if self.pack.ends_with(".tzf") {
            self.pack.clone()
        } else {
            format!("{}.tzf", self.pack)
        }
    }

    fn resolved_specs(&self) -> Result<Vec<(String, String, String, String, u64, bool)>> {
        let valid_pack = self.validate_pack_name()?;
        let pack_id = valid_pack.strip_suffix(".tzf").unwrap_or(valid_pack);
        let asr_file = format!("{pack_id}.tzf");
        let mut out = Vec::with_capacity(DEFAULT_MODELS.len());
        for (idx, spec) in DEFAULT_MODELS.iter().enumerate() {
            if idx == 0 {
                let desc = if pack_id == spec.id {
                    spec.description.to_string()
                } else {
                    format!("ASR pack: {pack_id}")
                };
                out.push((
                    pack_id.to_string(),
                    asr_file.clone(),
                    format!("models/{asr_file}.gz"),
                    desc,
                    spec.approx_gz_bytes,
                    spec.required,
                ));
            } else {
                out.push((
                    spec.id.to_string(),
                    spec.filename.to_string(),
                    spec.remote_path.to_string(),
                    spec.description.to_string(),
                    spec.approx_gz_bytes,
                    spec.required,
                ));
            }
        }
        Ok(out)
    }

    pub fn paths(&self) -> ModelPaths {
        let asr = self.dir.join(self.asr_filename());
        let vad = self.dir.join("silero_vad.onnx");
        let lid_path = self.dir.join("tinylid.bin");
        let para_path = self.dir.join("tinypar.tpar");
        ModelPaths {
            asr,
            vad,
            lid: lid_path.exists().then_some(lid_path),
            para: para_path.exists().then_some(para_path),
        }
    }

    pub fn has_required(&self) -> bool {
        let p = self.paths();
        p.asr.exists() && p.vad.exists()
    }

    pub fn status(&self) -> Vec<ModelStatus> {
        let specs = match self.resolved_specs() {
            Ok(s) => s,
            Err(_) => DEFAULT_MODELS
                .iter()
                .map(|spec| {
                    (
                        spec.id.to_string(),
                        spec.filename.to_string(),
                        spec.remote_path.to_string(),
                        spec.description.to_string(),
                        spec.approx_gz_bytes,
                        spec.required,
                    )
                })
                .collect(),
        };
        specs
            .into_iter()
            .map(|(id, filename, _remote_path, description, _approx, required)| {
                let path = self.dir.join(&filename);
                let size_bytes = fs::metadata(&path).map(|m| m.len()).unwrap_or(0);
                ModelStatus {
                    id,
                    filename,
                    description,
                    installed: path.exists(),
                    size_bytes,
                    path: path.to_string_lossy().to_string(),
                    required,
                }
            })
            .collect()
    }

    pub fn ensure_models(&self, auto_download: bool) -> Result<ModelPaths> {
        if self.has_required() {
            return Ok(self.paths());
        }
        if !auto_download {
            let p = self.paths();
            bail!(
                "required models missing (expected {} and {}); run `tyni models download`",
                p.asr.display(),
                p.vad.display()
            );
        }
        self.download_all(|msg| tracing::info!("{msg}"))?;
        if !self.has_required() {
            let p = self.paths();
            bail!(
                "models still missing after download: {} / {}",
                p.asr.display(),
                p.vad.display()
            );
        }
        Ok(self.paths())
    }

    pub fn download_all<F>(&self, mut progress: F) -> Result<()>
    where
        F: FnMut(String),
    {
        let specs = self.resolved_specs()?;
        fs::create_dir_all(&self.dir)
            .with_context(|| format!("failed to create models dir {}", self.dir.display()))?;

        let client = reqwest::blocking::Client::builder()
            .user_agent("tyni-gui/0.1.0")
            .connect_timeout(Duration::from_secs(15))
            .timeout(Duration::from_secs(300))
            .build()
            .context("failed to construct HTTP client")?;

        for (_id, filename, remote_path, _desc, approx_gz_bytes, _req) in specs {
            let dest = self.dir.join(&filename);
            if dest.exists() {
                progress(format!("skip {filename} (already installed)"));
                continue;
            }
            let url = format!("{HF_BASE}/{remote_path}");
            let part_path = self.dir.join(format!("{filename}.gz.part"));
            let tmp_path = self.dir.join(format!("{filename}.tmp"));

            progress(format!(
                "downloading {filename} ({:.1} MiB gz)...",
                approx_gz_bytes as f64 / (1024.0 * 1024.0)
            ));

            let mut resp = client
                .get(&url)
                .send()
                .with_context(|| format!("failed to download {url}"))?
                .error_for_status()
                .with_context(|| format!("unexpected HTTP status for {url}"))?;

            let mut part_file = File::create(&part_path)
                .with_context(|| format!("failed to create {}", part_path.display()))?;
            let mut copied = 0u64;
            let mut buf = [0u8; 64 * 1024];
            loop {
                let n = resp
                    .read(&mut buf)
                    .with_context(|| format!("read error while downloading {url}"))?;
                if n == 0 {
                    break;
                }
                part_file
                    .write_all(&buf[..n])
                    .with_context(|| format!("write error on {}", part_path.display()))?;
                copied += n as u64;
            }
            part_file.flush()?;
            drop(part_file);

            progress(format!(
                "unpacking {filename} ({:.1} MiB downloaded)...",
                copied as f64 / (1024.0 * 1024.0)
            ));

            let gz_file = File::open(&part_path)
                .with_context(|| format!("failed to reopen {}", part_path.display()))?;
            let mut decoder = GzDecoder::new(BufReader::new(gz_file));
            let mut out_file = File::create(&tmp_path)
                .with_context(|| format!("failed to create {}", tmp_path.display()))?;
            let written = std::io::copy(&mut decoder, &mut out_file)
                .with_context(|| format!("failed to gunzip {}", part_path.display()))?;
            out_file.flush()?;
            drop(out_file);

            fs::rename(&tmp_path, &dest)
                .with_context(|| format!("failed to finalize {}", dest.display()))?;
            let _ = fs::remove_file(&part_path);

            progress(format!(
                "ready {filename} ({:.1} MiB)",
                written as f64 / (1024.0 * 1024.0)
            ));
        }

        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn custom_pack_matches_paths_and_status_and_rejects_traversal() {
        let dir = PathBuf::from("/tmp/tyni-models-test-nonexistent");
        let mgr = ModelManager::new(dir.clone(), "en".to_string());
        assert_eq!(mgr.paths().asr, dir.join("en.tzf"));
        let st = mgr.status();
        assert_eq!(st[0].id, "en");
        assert_eq!(st[0].filename, "en.tzf");
        let specs = mgr.resolved_specs().unwrap();
        assert_eq!(specs[0].2, "models/en.tzf.gz");

        let bad = ModelManager::new(dir, "../bad".to_string());
        assert!(bad.resolved_specs().is_err());
        assert!(bad.download_all(|_| {}).is_err());
    }
}
