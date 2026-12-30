use std::fs;
use std::path::PathBuf;
use std::process::Command;

use anyhow::{Context, Result, bail};
use clap::{Parser, Subcommand};
use reqwest::blocking::multipart;
use tyni_core::audio_decode::decode_file_to_f32;
use tyni_core::{AsrEngine, Config, ModelManager, TranscribeOptions, render_transcription};

#[derive(Parser)]
#[command(name = "tyni", version, about = "CLI for tyni-gui / tinyasr")]
struct Cli {
    #[command(subcommand)]
    command: Commands,
}

#[derive(Subcommand)]
enum Commands {
    /// Check tynid daemon status and installed models
    Status,
    /// Manage tinyasr models
    Models {
        #[command(subcommand)]
        action: ModelsAction,
    },
    /// Transcribe an audio or video file
    Transcribe {
        /// Path to audio or video file
        file: PathBuf,
        /// Language code: auto, ru, en, uk
        #[arg(long, default_value = "auto")]
        lang: String,
        /// Output format: txt, srt, vtt, json
        #[arg(long, default_value = "txt")]
        format: String,
        /// Optional output file path (defaults to stdout)
        #[arg(short, long)]
        output: Option<PathBuf>,
        /// Optional context prompt / domain terms (comma-separated)
        #[arg(long)]
        prompt: Option<String>,
        /// Comma-separated language codes to exclude from auto-detection (e.g. uk)
        #[arg(long)]
        exclude_langs: Option<String>,
    },
    /// Trigger an action in the running tyni-gui desktop app via D-Bus
    Trigger {
        /// Action name: popup, instant, subtitles, transcribe, stop
        action: String,
    },
}

#[derive(Subcommand)]
enum ModelsAction {
    /// List model pack status
    List,
    /// Download required and optional models from Hugging Face
    Download,
}

fn daemon_url(cfg: &Config, path: &str) -> String {
    format!("http://{}:{}{}", cfg.server.host, cfg.server.port, path)
}

fn cmd_status(cfg: &Config) -> Result<()> {
    let url = daemon_url(cfg, "/health");
    let client = reqwest::blocking::Client::builder()
        .timeout(std::time::Duration::from_secs(2))
        .build()?;
    match client.get(&url).send() {
        Ok(resp) if resp.status().is_success() => {
            let val: serde_json::Value = resp.json()?;
            println!("tynid: online ({url})");
            println!("  loaded:  {}", val["loaded"]);
            println!("  loading: {}", val["loading"]);
            println!("  langs:   {}", val["langs"]);
            if !val["error"].is_null() {
                println!("  error:   {}", val["error"]);
            }
        }
        Ok(resp) => {
            println!("tynid: HTTP {} ({url})", resp.status());
        }
        Err(_) => {
            println!("tynid: offline ({url})");
        }
    }

    let mgr = ModelManager::new(cfg.models_dir(), cfg.models.default_pack.clone());
    println!("models dir: {}", mgr.dir().display());
    for st in mgr.status() {
        let state = if st.installed {
            format!("installed ({:.1} MiB)", st.size_bytes as f64 / (1024.0 * 1024.0))
        } else {
            "missing".to_string()
        };
        println!("  - {:<16} {}", st.filename, state);
    }
    Ok(())
}

fn cmd_models_list(cfg: &Config) {
    let mgr = ModelManager::new(cfg.models_dir(), cfg.models.default_pack.clone());
    println!("Models directory: {}", mgr.dir().display());
    for st in mgr.status() {
        let req = if st.required { "required" } else { "optional" };
        let state = if st.installed {
            format!("{:.1} MiB", st.size_bytes as f64 / (1024.0 * 1024.0))
        } else {
            "missing".to_string()
        };
        println!("{:<18} {:<10} {:<12} {}", st.filename, req, state, st.description);
    }
}

fn cmd_models_download(cfg: &Config) -> Result<()> {
    let mgr = ModelManager::new(cfg.models_dir(), cfg.models.default_pack.clone());
    println!("Downloading models to {}", mgr.dir().display());
    mgr.download_all(|msg| println!("  {msg}"))?;
    println!("Done.");
    Ok(())
}

fn cmd_transcribe(
    cfg: &Config,
    file: PathBuf,
    lang: String,
    format: String,
    output: Option<PathBuf>,
    prompt: Option<String>,
    exclude_langs: Option<String>,
) -> Result<()> {
    if !file.exists() {
        bail!("file does not exist: {}", file.display());
    }

    let api_format = match format.as_str() {
        "txt" | "text" => "text",
        "srt" => "srt",
        "vtt" => "vtt",
        "json" | "verbose_json" => "verbose_json",
        other => bail!("unsupported format '{other}' (expected txt, srt, vtt, json)"),
    };

    // Try running daemon first; fall back to local AsrEngine if offline.
    let rendered = match transcribe_via_daemon(
        cfg,
        &file,
        &lang,
        api_format,
        prompt.as_deref(),
        exclude_langs.as_deref(),
    ) {
        Ok(text) => text,
        Err(daemon_err) => {
            eprintln!("note: daemon unavailable ({daemon_err}); running local engine");
            let engine = AsrEngine::new(cfg.clone());
            let pcm = decode_file_to_f32(&file)?;
            let parsed_excl: Option<Vec<String>> = exclude_langs.as_deref().map(|raw| {
                raw.split([',', ';', ' '])
                    .map(|s| s.trim().to_lowercase())
                    .filter(|s| !s.is_empty())
                    .collect()
            });
            let tx = engine.transcribe_pcm_with_progress(
                &pcm,
                TranscribeOptions {
                    lang: Some(&lang),
                    beam: None,
                    prompt: prompt.as_deref(),
                    exclude_langs: parsed_excl.as_deref(),
                },
                |_| true,
            )?;
            render_transcription(&tx, api_format).1
        }
    };

    if let Some(out_path) = output {
        fs::write(&out_path, &rendered)
            .with_context(|| format!("failed to write {}", out_path.display()))?;
        eprintln!("wrote {}", out_path.display());
    } else {
        println!("{rendered}");
    }
    Ok(())
}

fn transcribe_via_daemon(
    cfg: &Config,
    file: &PathBuf,
    lang: &str,
    api_format: &str,
    prompt: Option<&str>,
    exclude_langs: Option<&str>,
) -> Result<String> {
    let url = daemon_url(cfg, "/v1/audio/transcriptions");
    let client = reqwest::blocking::Client::builder()
        .timeout(std::time::Duration::from_secs(600))
        .build()?;

    let mut form = multipart::Form::new()
        .file("file", file)?
        .text("language", lang.to_string())
        .text("response_format", api_format.to_string());
    if let Some(p) = prompt.map(str::trim).filter(|s| !s.is_empty()) {
        form = form.text("prompt", p.to_string());
    }
    if let Some(ex) = exclude_langs.map(str::trim).filter(|s| !s.is_empty()) {
        form = form.text("exclude_langs", ex.to_string());
    }

    let mut req = client.post(&url).multipart(form);
    if let Some(key) = cfg.normalized_api_key() {
        req = req.bearer_auth(key);
    }
    let resp = req.send()?;
    if !resp.status().is_success() {
        bail!("HTTP {}: {}", resp.status(), resp.text().unwrap_or_default());
    }
    Ok(resp.text()?)
}

fn cmd_trigger(action: &str) -> Result<()> {
    let valid = ["popup", "instant", "subtitles", "transcribe", "stop"];
    if !valid.contains(&action) {
        bail!("invalid action '{action}' (expected one of: {})", valid.join(", "));
    }
    let output = Command::new("gdbus")
        .args([
            "call",
            "--session",
            "--dest",
            "io.github.tyni_gui.App",
            "--object-path",
            "/io/github/tyni_gui/App",
            "--method",
            "io.github.tyni_gui.App.Trigger",
            action,
        ])
        .output()
        .context("failed to run gdbus")?;

    if !output.status.success() {
        let err = String::from_utf8_lossy(&output.stderr);
        bail!("D-Bus trigger failed (is tyni-gui running?): {}", err.trim());
    }
    Ok(())
}

fn main() -> Result<()> {
    let cli = Cli::parse();
    let cfg = Config::load()?;
    match cli.command {
        Commands::Status => cmd_status(&cfg),
        Commands::Models { action } => match action {
            ModelsAction::List => {
                cmd_models_list(&cfg);
                Ok(())
            }
            ModelsAction::Download => cmd_models_download(&cfg),
        },
        Commands::Transcribe {
            file,
            lang,
            format,
            output,
            prompt,
            exclude_langs,
        } => cmd_transcribe(&cfg, file, lang, format, output, prompt, exclude_langs),
        Commands::Trigger { action } => cmd_trigger(&action),
    }
}
