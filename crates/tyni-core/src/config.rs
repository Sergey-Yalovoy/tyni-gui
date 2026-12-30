use std::fs;
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct Config {
    pub server: ServerConfig,
    pub models: ModelsConfig,
    pub dictation: DictationConfig,
    pub subtitles: SubtitlesConfig,
    pub translation: TranslationConfig,
    pub diarization: DiarizationConfig,
    pub asr_refine: AsrRefineConfig,
    pub llm: LlmConfig,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            server: ServerConfig::default(),
            models: ModelsConfig::default(),
            dictation: DictationConfig::default(),
            subtitles: SubtitlesConfig::default(),
            translation: TranslationConfig::default(),
            diarization: DiarizationConfig::default(),
            asr_refine: AsrRefineConfig::default(),
            llm: LlmConfig::default(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct ServerConfig {
    pub host: String,
    pub port: u16,
    pub api_key: Option<String>,
}

impl Default for ServerConfig {
    fn default() -> Self {
        Self {
            host: "127.0.0.1".to_string(),
            port: 8765,
            api_key: None,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct ModelsConfig {
    pub dir: String,
    pub default_pack: String,
    pub threads: usize,
    pub idle_unload_secs: u64,
    pub beam: usize,
    pub low_cpu: bool,
}

impl Default for ModelsConfig {
    fn default() -> Self {
        Self {
            dir: default_models_dir().to_string_lossy().to_string(),
            default_pack: "en-ru-uk".to_string(),
            threads: 4,
            idle_unload_secs: 0,
            beam: 4,
            low_cpu: false,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct DictationConfig {
    pub default_lang: String,
    pub activation: String,
    pub vad_auto_stop_ms: u64,
    pub insertion_backend: String,
    pub history_enabled: bool,
    pub history_limit: usize,
    pub exclude_langs: Vec<String>,
    pub auto_learn_dictionary: bool,
    pub auto_replace_threshold: usize,
    pub mic_noise_filter: String,
}

impl Default for DictationConfig {
    fn default() -> Self {
        Self {
            default_lang: "ru".to_string(),
            activation: "toggle".to_string(),
            vad_auto_stop_ms: 2200,
            insertion_backend: "auto".to_string(),
            history_enabled: true,
            history_limit: 30,
            exclude_langs: Vec::new(),
            auto_learn_dictionary: true,
            auto_replace_threshold: 2,
            mic_noise_filter: "webrtc_moderate".to_string(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct SubtitlesConfig {
    pub source: String,
    pub lang: String,
    pub font_size: u32,
    pub opacity: f32,
    pub show_speaker_labels: bool,
    pub window_width: u32,
    pub window_height: u32,
    pub export_style: String,
    pub export_include_speakers: bool,
    pub export_include_timestamps: bool,
    pub export_include_translation: bool,
    pub record_audio: bool,
    pub record_dir: String,
    pub record_format: String,
}

impl Default for SubtitlesConfig {
    fn default() -> Self {
        Self {
            source: "system".to_string(),
            lang: "auto".to_string(),
            font_size: 18,
            opacity: 0.82,
            show_speaker_labels: true,
            window_width: 760,
            window_height: 220,
            export_style: "cues".to_string(),
            export_include_speakers: true,
            export_include_timestamps: false,
            export_include_translation: true,
            record_audio: false,
            record_dir: default_recordings_dir().to_string_lossy().to_string(),
            record_format: "ogg".to_string(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct DiarizationConfig {
    pub live_mode: String,
    pub timbre_threshold: f32,
    pub neural_threshold: f32,
    pub max_speakers: usize,
    pub min_segment_secs: f32,
    pub offline_threshold: f32,
    pub models_dir: String,
    pub venv_dir: String,
    pub threads: usize,
}

impl Default for DiarizationConfig {
    fn default() -> Self {
        Self {
            live_mode: "off".to_string(),
            timbre_threshold: 0.78,
            neural_threshold: 0.55,
            max_speakers: 8,
            min_segment_secs: 0.8,
            offline_threshold: 0.5,
            models_dir: default_diarize_models_dir().to_string_lossy().to_string(),
            venv_dir: default_diarize_venv_dir().to_string_lossy().to_string(),
            threads: 4,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct TranslationConfig {
    pub display_mode: String,
    pub target_lang: String,
    pub packages_dir: String,
    pub venv_dir: String,
    pub compute_type: String,
}

impl Default for TranslationConfig {
    fn default() -> Self {
        Self {
            display_mode: "off".to_string(),
            target_lang: "ru".to_string(),
            packages_dir: default_translate_models_dir().to_string_lossy().to_string(),
            venv_dir: default_translate_venv_dir().to_string_lossy().to_string(),
            compute_type: "int8".to_string(),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct AsrRefineConfig {
    pub popup_second_pass: String,
    pub models_dir: String,
    pub threads: usize,
}

impl Default for AsrRefineConfig {
    fn default() -> Self {
        Self {
            popup_second_pass: "off".to_string(),
            models_dir: default_asr_models_dir().to_string_lossy().to_string(),
            threads: 4,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(default)]
pub struct LlmConfig {
    pub provider: String,
    pub base_url: String,
    pub api_key: Option<String>,
    pub model: String,
    pub preset: String,
    pub custom_prompt: String,
    pub auto_polish_popup: bool,
    pub timeout_secs: u64,
}

impl Default for LlmConfig {
    fn default() -> Self {
        Self {
            provider: "off".to_string(),
            base_url: "http://127.0.0.1:11434".to_string(),
            api_key: None,
            model: String::new(),
            preset: "cleanup".to_string(),
            custom_prompt: String::new(),
            auto_polish_popup: false,
            timeout_secs: 20,
        }
    }
}

pub fn default_asr_models_dir() -> PathBuf {
    dirs::data_local_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join("tyni-gui")
        .join("asr-models")
}

pub fn default_translate_models_dir() -> PathBuf {
    dirs::data_local_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join("tyni-gui")
        .join("translate-models")
}

pub fn default_translate_venv_dir() -> PathBuf {
    dirs::data_local_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join("tyni-gui")
        .join("translate-venv")
}

pub fn default_recordings_dir() -> PathBuf {
    dirs::data_local_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join("tyni-gui")
        .join("recordings")
}

pub fn default_diarize_models_dir() -> PathBuf {
    dirs::data_local_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join("tyni-gui")
        .join("diarize-models")
}

pub fn default_diarize_venv_dir() -> PathBuf {
    dirs::data_local_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join("tyni-gui")
        .join("diarize-venv")
}

pub fn default_config_path() -> PathBuf {
    dirs::config_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join("tyni-gui")
        .join("config.toml")
}

pub fn default_models_dir() -> PathBuf {
    dirs::data_local_dir()
        .unwrap_or_else(|| PathBuf::from("."))
        .join("tyni-gui")
        .join("models")
}

pub fn expand_tilde(path: &str) -> PathBuf {
    if let Some(rest) = path.strip_prefix("~/")
        && let Some(home) = dirs::home_dir()
    {
        return home.join(rest);
    }
    PathBuf::from(path)
}

impl Config {
    pub fn load() -> Result<Self> {
        let path = default_config_path();
        Self::load_from(&path)
    }

    pub fn load_from(path: &Path) -> Result<Self> {
        if !path.exists() {
            return Ok(Self::default());
        }
        let raw = fs::read_to_string(path)
            .with_context(|| format!("failed to read config {}", path.display()))?;
        let cfg: Config = toml::from_str(&raw)
            .with_context(|| format!("failed to parse config {}", path.display()))?;
        Ok(cfg)
    }

    pub fn models_dir(&self) -> PathBuf {
        expand_tilde(&self.models.dir)
    }

    pub fn normalized_api_key(&self) -> Option<&str> {
        self.server
            .api_key
            .as_deref()
            .map(str::trim)
            .filter(|s| !s.is_empty())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_config_roundtrip() {
        let cfg = Config::default();
        let raw = toml::to_string_pretty(&cfg).unwrap();
        let parsed: Config = toml::from_str(&raw).unwrap();
        assert_eq!(parsed.server.host, "127.0.0.1");
        assert_eq!(parsed.server.port, 8765);
        assert_eq!(parsed.models.default_pack, "en-ru-uk");
        assert_eq!(parsed.dictation.default_lang, "ru");
        assert_eq!(parsed.dictation.history_limit, 30);
        assert!(parsed.dictation.exclude_langs.is_empty());
        assert!(parsed.dictation.auto_learn_dictionary);
        assert_eq!(parsed.dictation.auto_replace_threshold, 2);
        assert_eq!(parsed.dictation.mic_noise_filter, "webrtc_moderate");
        assert_eq!(parsed.asr_refine.popup_second_pass, "off");
        assert_eq!(parsed.asr_refine.threads, 4);
        assert_eq!(parsed.llm.provider, "off");
        assert_eq!(parsed.llm.base_url, "http://127.0.0.1:11434");
        assert_eq!(parsed.llm.preset, "cleanup");
        assert!(!parsed.llm.auto_polish_popup);
        assert_eq!(parsed.llm.timeout_secs, 20);
        assert_eq!(parsed.subtitles.source, "system");
        assert_eq!(parsed.subtitles.lang, "auto");
        assert_eq!(parsed.subtitles.font_size, 18);
        assert!((parsed.subtitles.opacity - 0.82).abs() < 1e-5);
        assert!(parsed.subtitles.show_speaker_labels);
    }

    #[test]
    fn subtitles_config_roundtrip() {
        let mut cfg = Config::default();
        cfg.subtitles.source = "both".to_string();
        cfg.subtitles.lang = "en".to_string();
        cfg.subtitles.font_size = 24;
        cfg.subtitles.opacity = 0.65;
        cfg.subtitles.show_speaker_labels = false;
        cfg.subtitles.window_width = 920;
        cfg.subtitles.window_height = 340;
        cfg.subtitles.export_style = "formatted".to_string();
        cfg.subtitles.export_include_speakers = false;
        cfg.subtitles.export_include_timestamps = true;
        cfg.subtitles.export_include_translation = false;

        let raw = toml::to_string_pretty(&cfg).unwrap();
        let parsed: Config = toml::from_str(&raw).unwrap();
        assert_eq!(parsed.subtitles.source, "both");
        assert_eq!(parsed.subtitles.lang, "en");
        assert_eq!(parsed.subtitles.font_size, 24);
        assert!((parsed.subtitles.opacity - 0.65).abs() < 1e-5);
        assert!(!parsed.subtitles.show_speaker_labels);
        assert_eq!(parsed.subtitles.window_width, 920);
        assert_eq!(parsed.subtitles.window_height, 340);
        assert_eq!(parsed.subtitles.export_style, "formatted");
        assert!(!parsed.subtitles.export_include_speakers);
        assert!(parsed.subtitles.export_include_timestamps);
        assert!(!parsed.subtitles.export_include_translation);
    }

    #[test]
    fn translation_config_roundtrip() {
        let mut cfg = Config::default();
        assert_eq!(cfg.translation.display_mode, "off");
        assert_eq!(cfg.translation.target_lang, "ru");
        assert_eq!(cfg.translation.compute_type, "int8");

        cfg.translation.display_mode = "both".to_string();
        cfg.translation.target_lang = "en".to_string();
        cfg.translation.compute_type = "auto".to_string();

        let raw = toml::to_string_pretty(&cfg).unwrap();
        let parsed: Config = toml::from_str(&raw).unwrap();
        assert_eq!(parsed.translation.display_mode, "both");
        assert_eq!(parsed.translation.target_lang, "en");
        assert_eq!(parsed.translation.compute_type, "auto");
    }

    #[test]
    fn diarization_and_recording_config_roundtrip() {
        let mut cfg = Config::default();
        assert!(!cfg.subtitles.record_audio);
        assert_eq!(cfg.subtitles.record_format, "ogg");
        assert_eq!(cfg.diarization.live_mode, "off");
        assert_eq!(cfg.diarization.max_speakers, 8);

        cfg.subtitles.record_audio = true;
        cfg.subtitles.record_dir = "/tmp/tyni-rec".to_string();
        cfg.subtitles.record_format = "mp3".to_string();
        cfg.diarization.live_mode = "timbre".to_string();
        cfg.diarization.timbre_threshold = 0.82;
        cfg.diarization.neural_threshold = 0.60;
        cfg.diarization.max_speakers = 5;
        cfg.diarization.min_segment_secs = 1.0;
        cfg.diarization.offline_threshold = 0.45;
        cfg.diarization.threads = 6;

        let raw = toml::to_string_pretty(&cfg).unwrap();
        let parsed: Config = toml::from_str(&raw).unwrap();
        assert!(parsed.subtitles.record_audio);
        assert_eq!(parsed.subtitles.record_dir, "/tmp/tyni-rec");
        assert_eq!(parsed.subtitles.record_format, "mp3");
        assert_eq!(parsed.diarization.live_mode, "timbre");
        assert!((parsed.diarization.timbre_threshold - 0.82).abs() < 1e-5);
        assert!((parsed.diarization.neural_threshold - 0.60).abs() < 1e-5);
        assert_eq!(parsed.diarization.max_speakers, 5);
        assert!((parsed.diarization.min_segment_secs - 1.0).abs() < 1e-5);
        assert!((parsed.diarization.offline_threshold - 0.45).abs() < 1e-5);
        assert_eq!(parsed.diarization.threads, 6);
    }

    #[test]
    fn exclude_langs_roundtrip() {
        let mut cfg = Config::default();
        cfg.dictation.exclude_langs = vec!["uk".to_string()];
        let raw = toml::to_string_pretty(&cfg).unwrap();
        let parsed: Config = toml::from_str(&raw).unwrap();
        assert_eq!(parsed.dictation.exclude_langs, vec!["uk".to_string()]);
    }

    #[test]
    fn partial_toml_uses_defaults() {
        let raw = r#"
[server]
port = 9000
api_key = "  secret  "
"#;
        let parsed: Config = toml::from_str(raw).unwrap();
        assert_eq!(parsed.server.host, "127.0.0.1");
        assert_eq!(parsed.server.port, 9000);
        assert_eq!(parsed.normalized_api_key(), Some("secret"));
        assert_eq!(parsed.models.beam, 4);
    }
}
