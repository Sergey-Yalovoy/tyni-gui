use std::sync::{Arc, Mutex, RwLock, mpsc};
use std::thread;
use std::time::{Duration, Instant};

use anyhow::{Context, Result, anyhow, bail};
use serde::{Deserialize, Serialize};
use tinyasr::{Event, Models, Options, Session, Transcription, lid};

use crate::config::Config;
use crate::format::{StreamEvent, WordDto, words_to_text};
use crate::models::ModelManager;
pub use crate::stream_lid::filter_candidate_langs;
use crate::stream_lid::{
    AUTO_DETECT_MAX_SAMPLES, AUTO_DETECT_MIN_CHECK_SAMPLES, AUTO_DETECT_STEP_SAMPLES,
    AUTO_MONITOR_STEP_SAMPLES, AUTO_MONITOR_WINDOW_SAMPLES, AUTO_REDETECT_SILENCE_SAMPLES,
    AUTO_REPLAY_MAX_SAMPLES, AUTO_SILENCE_PREROLL_SAMPLES, SILENCE_RMS_THRESHOLD,
    SpeechLidOutcome, StreamLidState, chunk_rms, concrete_fallback, detect_language,
    initial_stream_lang, normalize_lang, probe_speech_language, should_switch_active_lang,
    system_locale_lang, trim_tail, try_detect_speech_language,
};

#[derive(Debug)]
pub enum StreamInput {
    Audio(Vec<f32>),
    Finish,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct EngineHealth {
    pub loaded: bool,
    pub loading: bool,
    pub langs: Vec<String>,
    pub error: Option<String>,
}

#[derive(Debug, Clone, Default)]
pub struct TranscribeOptions<'a> {
    pub lang: Option<&'a str>,
    pub beam: Option<usize>,
    pub prompt: Option<&'a str>,
    pub exclude_langs: Option<&'a [String]>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TranscribeProgress {
    pub position: f32,
    pub duration: f32,
    pub fraction: f32,
    pub lang: String,
}

/// Split an OpenAI-style prompt into hotword phrases for `tinyasr` context biasing.
///
/// Short comma/semicolon/newline-separated segments (<= 6 words) are kept intact to
/// preserve multi-word domain terms (e.g. `"Apache Kafka"`). Longer prose segments are
/// split into individual punctuation-trimmed words of length >= 2. Duplicates are removed
/// while preserving insertion order.
pub fn parse_prompt_phrases(prompt: &str) -> Vec<String> {
    let mut out = Vec::new();
    let trim_chars = |c: char| matches!(c, '.' | ',' | ':' | ';' | '!' | '?' | '(' | ')' | '[' | ']' | '{' | '}' | '"' | '\'');

    let push_unique = |out: &mut Vec<String>, candidate: &str| {
        if !candidate.is_empty() && !out.iter().any(|existing| existing == candidate) {
            out.push(candidate.to_string());
        }
    };

    for seg in prompt.split([',', ';', '\n']) {
        let trimmed = seg.trim();
        if trimmed.is_empty() {
            continue;
        }
        let words: Vec<&str> = trimmed.split_whitespace().collect();
        if words.len() <= 6 {
            push_unique(&mut out, trimmed);
        } else {
            for w in words {
                let cleaned = w.trim_matches(trim_chars);
                if cleaned.chars().count() >= 2 {
                    push_unique(&mut out, cleaned);
                }
            }
        }
    }
    out
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct TranscriptionResult {
    pub lang: String,
    pub duration: f32,
    pub text: String,
    pub words: Vec<WordDto>,
}

/// Render a completed transcription into the requested OpenAI-compatible format.
pub fn render_transcription(tx: &TranscriptionResult, response_format: &str) -> (&'static str, String) {
    match response_format {
        "text" => ("text/plain; charset=utf-8", tx.text.clone()),
        "srt" => ("application/x-subrip; charset=utf-8", crate::format::words_to_srt(&tx.words)),
        "vtt" => ("text/vtt; charset=utf-8", crate::format::words_to_vtt(&tx.words)),
        "verbose_json" => {
            let words: Vec<serde_json::Value> = tx
                .words
                .iter()
                .map(|w| {
                    serde_json::json!({
                        "word": w.text,
                        "start": w.start,
                        "end": w.end,
                        "join": w.join,
                    })
                })
                .collect();
            let payload = serde_json::json!({
                "task": "transcribe",
                "language": tx.lang,
                "duration": tx.duration,
                "text": tx.text,
                "words": words,
            });
            (
                "application/json",
                serde_json::to_string_pretty(&payload).unwrap_or_else(|_| "{}".to_string()),
            )
        }
        _ => (
            "application/json",
            serde_json::to_string(&serde_json::json!({ "text": tx.text }))
                .unwrap_or_else(|_| "{}".to_string()),
        ),
    }
}

struct LoadedBundle<M = Models> {
    models: Arc<M>,
    lid: Option<Arc<Mutex<lid::Model>>>,
    langs: Vec<String>,
    last_used: Instant,
}

struct LastUsedGuard<M = Models>(Arc<RwLock<Option<LoadedBundle<M>>>>);

impl<M> Drop for LastUsedGuard<M> {
    fn drop(&mut self) {
        if let Ok(mut guard) = self.0.write()
            && let Some(b) = guard.as_mut()
        {
            b.last_used = Instant::now();
        }
    }
}

pub struct AsrEngine {
    cfg: Config,
    auto_download: bool,
    bundle: Arc<RwLock<Option<LoadedBundle>>>,
    loading: RwLock<bool>,
    last_error: RwLock<Option<String>>,
    last_detected_lang: Arc<RwLock<Option<String>>>,
    load_lock: Mutex<()>,
}

impl AsrEngine {
    pub fn new(cfg: Config) -> Self {
        Self::with_auto_download(cfg, true)
    }

    pub fn with_auto_download(cfg: Config, auto_download: bool) -> Self {
        Self {
            cfg,
            auto_download,
            bundle: Arc::new(RwLock::new(None)),
            loading: RwLock::new(false),
            last_error: RwLock::new(None),
            last_detected_lang: Arc::new(RwLock::new(None)),
            load_lock: Mutex::new(()),
        }
    }

    pub fn config(&self) -> &Config {
        &self.cfg
    }

    pub fn model_manager(&self) -> ModelManager {
        ModelManager::new(self.cfg.models_dir(), self.cfg.models.default_pack.clone())
    }

    pub fn health(&self) -> EngineHealth {
        let guard = self.bundle.read().expect("bundle lock poisoned");
        let loading = *self.loading.read().expect("loading lock poisoned");
        let error = self.last_error.read().expect("error lock poisoned").clone();
        match guard.as_ref() {
            Some(b) => EngineHealth {
                loaded: true,
                loading,
                langs: b.langs.clone(),
                error,
            },
            None => EngineHealth {
                loaded: false,
                loading,
                langs: Vec::new(),
                error,
            },
        }
    }

    pub fn ensure_loaded(&self, auto_download: bool) -> Result<(Arc<Models>, Option<Arc<Mutex<lid::Model>>>, Vec<String>)> {
        {
            let mut guard = self.bundle.write().expect("bundle lock poisoned");
            if let Some(b) = guard.as_mut() {
                b.last_used = Instant::now();
                return Ok((Arc::clone(&b.models), b.lid.clone(), b.langs.clone()));
            }
        }

        let _single = self.load_lock.lock().expect("load lock poisoned");
        // Double-check after acquiring load lock.
        {
            let mut guard = self.bundle.write().expect("bundle lock poisoned");
            if let Some(b) = guard.as_mut() {
                b.last_used = Instant::now();
                return Ok((Arc::clone(&b.models), b.lid.clone(), b.langs.clone()));
            }
        }

        *self.loading.write().expect("loading lock poisoned") = true;
        *self.last_error.write().expect("error lock poisoned") = None;

        let result = self.load_models_inner(auto_download);
        *self.loading.write().expect("loading lock poisoned") = false;

        match result {
            Ok((models, lid, langs)) => {
                let mut guard = self.bundle.write().expect("bundle lock poisoned");
                *guard = Some(LoadedBundle {
                    models: Arc::clone(&models),
                    lid: lid.clone(),
                    langs: langs.clone(),
                    last_used: Instant::now(),
                });
                Ok((models, lid, langs))
            }
            Err(err) => {
                *self.last_error.write().expect("error lock poisoned") = Some(err.to_string());
                Err(err)
            }
        }
    }

    fn load_models_inner(&self, auto_download: bool) -> Result<(Arc<Models>, Option<Arc<Mutex<lid::Model>>>, Vec<String>)> {
        let mgr = self.model_manager();
        let paths = mgr.ensure_models(auto_download)?;

        tracing::info!(
            asr = %paths.asr.display(),
            vad = %paths.vad.display(),
            threads = self.cfg.models.threads,
            "loading tinyasr models"
        );

        let mut models = Models::load_file(&paths.asr, &paths.vad)
            .map_err(|e| anyhow!("failed to load tinyasr models: {e}"))?;

        if let Some(para_path) = &paths.para {
            match models.set_para_file(Some(para_path.as_path())) {
                Ok(()) => tracing::info!(para = %para_path.display(), "loaded tinypar formatter"),
                Err(e) => tracing::warn!(para = %para_path.display(), error = e, "failed to load tinypar; continuing without paragraphing"),
            }
        }

        let threads = self.cfg.models.threads.max(1);
        models.set_threads(threads);

        let langs: Vec<String> = models.langs().into_iter().map(|s| s.to_string()).collect();

        let lid_model = if let Some(lid_path) = &paths.lid {
            match lid::Model::from_file(lid_path) {
                Ok(mut m) => {
                    m.set_threads(threads);
                    if let Ok(vad_bytes) = std::fs::read(&paths.vad)
                        && let Err(e) = m.set_vad(&vad_bytes)
                    {
                        tracing::warn!(error = e, "failed to attach silero VAD to tinylid");
                    }
                    tracing::info!(lid = %lid_path.display(), "loaded tinylid model");
                    Some(Arc::new(Mutex::new(m)))
                }
                Err(e) => {
                    tracing::warn!(lid = %lid_path.display(), error = e, "failed to load tinylid; auto-detect will fall back to default_lang");
                    None
                }
            }
        } else {
            None
        };

        tracing::info!(langs = ?langs, "tinyasr models ready");
        Ok((Arc::new(models), lid_model, langs))
    }

    pub fn unload_if_idle(&self) -> bool {
        let idle_secs = self.cfg.models.idle_unload_secs;
        if idle_secs == 0 {
            return false;
        }
        let mut guard = self.bundle.write().expect("bundle lock poisoned");
        if let Some(b) = guard.as_ref()
            && b.last_used.elapsed() >= Duration::from_secs(idle_secs)
            && Arc::strong_count(&b.models) == 1
        {
            tracing::info!(idle_secs, "unloading idle tinyasr models");
            *guard = None;
            return true;
        }
        false
    }

    pub fn transcribe_pcm_with_progress<F>(
        &self,
        samples: &[f32],
        opts: TranscribeOptions<'_>,
        mut on_progress: F,
    ) -> Result<TranscriptionResult>
    where
        F: FnMut(TranscribeProgress) -> bool,
    {
        let (models, lid_opt, langs) = self.ensure_loaded(self.auto_download)?;
        let _touch = LastUsedGuard(Arc::clone(&self.bundle));
        let req = opts
            .lang
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or(self.cfg.dictation.default_lang.as_str());

        let excluded = opts
            .exclude_langs
            .unwrap_or(&self.cfg.dictation.exclude_langs);

        let lang = if req.eq_ignore_ascii_case("auto") {
            detect_language(
                lid_opt.as_ref(),
                samples,
                &langs,
                excluded,
                &self.cfg.dictation.default_lang,
            )
            .0
        } else {
            normalize_lang(req, &langs, &self.cfg.dictation.default_lang)
        };

        let total_duration = samples.len() as f32 / 16_000.0;
        let beam = opts.beam.unwrap_or(self.cfg.models.beam).max(1);
        let mut tx = Transcription::new(&models, &lang, beam)
            .map_err(|e| anyhow!("failed to create transcription for '{lang}': {e}"))?;

        if let Some(raw_prompt) = opts.prompt {
            let phrases = parse_prompt_phrases(raw_prompt);
            if !phrases.is_empty() {
                let refs: Vec<&str> = phrases.iter().map(String::as_str).collect();
                tx.set_context_phrases(&refs, 0.0);
            }
        }

        let emit_progress = |pos_raw: f32, dur: f32, on_progress: &mut F| -> Result<()> {
            let pos = if dur > 0.0 {
                pos_raw.clamp(0.0, dur)
            } else {
                0.0
            };
            let fraction = if dur > 0.0 {
                (pos / dur).clamp(0.0, 1.0)
            } else {
                1.0
            };
            let keep_going = on_progress(TranscribeProgress {
                position: pos,
                duration: dur,
                fraction,
                lang: lang.clone(),
            });
            if !keep_going {
                bail!("transcription cancelled");
            }
            Ok(())
        };

        emit_progress(0.0, total_duration, &mut on_progress)?;

        const CHUNK: usize = 16_000 * 10;
        let mut words: Vec<tinyasr::Word> = Vec::new();
        for chunk in samples.chunks(CHUNK) {
            tx.push(chunk);
            while let Some(piece) = tx.next() {
                words.extend(piece);
                emit_progress(tx.position(), total_duration, &mut on_progress)?;
            }
            emit_progress(tx.position(), total_duration, &mut on_progress)?;
        }
        tx.finish();

        while let Some(piece) = tx.next() {
            words.extend(piece);
            emit_progress(tx.position(), total_duration, &mut on_progress)?;
        }
        let duration = tx.duration();
        emit_progress(duration, duration, &mut on_progress)?;

        let text = words_to_text(&words).trim().to_string();
        let word_dtos: Vec<WordDto> = words.iter().map(WordDto::from).collect();

        Ok(TranscriptionResult {
            lang,
            duration,
            text,
            words: word_dtos,
        })
    }

    /// Spawn a dedicated streaming session thread owning `Arc<Models>`.
    pub fn spawn_stream_session(
        &self,
        requested_lang: Option<String>,
        beam: Option<usize>,
        low_cpu: Option<bool>,
        exclude_langs: Option<Vec<String>>,
        prompt: Option<String>,
    ) -> Result<(mpsc::Sender<StreamInput>, mpsc::Receiver<StreamEvent>)> {
        let (models, lid_opt, langs) = self.ensure_loaded(self.auto_download)?;
        let default_lang = self.cfg.dictation.default_lang.clone();
        let excluded = exclude_langs.unwrap_or_else(|| self.cfg.dictation.exclude_langs.clone());
        let beam = beam.unwrap_or(self.cfg.models.beam).max(1);
        let low_cpu = low_cpu.unwrap_or(self.cfg.models.low_cpu);
        let req_lang = requested_lang
            .map(|s| s.trim().to_string())
            .filter(|s| !s.is_empty())
            .unwrap_or_else(|| default_lang.clone());

        let (in_tx, in_rx) = mpsc::channel::<StreamInput>();
        let (out_tx, out_rx) = mpsc::channel::<StreamEvent>();
        let last_detected_lang = Arc::clone(&self.last_detected_lang);
        let touch_guard = LastUsedGuard(Arc::clone(&self.bundle));

        thread::Builder::new()
            .name("tinyasr-stream".to_string())
            .spawn(move || {
                // Keep a clone of `models` alive longer than `_touch` (LIFO drop order)
                // so `last_used` refreshes before `Arc::strong_count` drops to 1.
                let _models_hold = Arc::clone(&models);
                let _touch = touch_guard;
                run_stream_thread(
                    models,
                    lid_opt,
                    langs,
                    excluded,
                    default_lang,
                    req_lang,
                    beam,
                    low_cpu,
                    prompt,
                    last_detected_lang,
                    in_rx,
                    out_tx,
                );
            })
            .context("failed to spawn tinyasr stream thread")?;

        Ok((in_tx, out_rx))
    }
}

fn emit_stream_events(
    events: Vec<Event>,
    committed: &mut Vec<WordDto>,
    allow_replace: bool,
    had_commit: &mut bool,
    open_partial: &mut bool,
    out_tx: &mpsc::Sender<StreamEvent>,
) -> (bool, bool) {
    let mut emitted_partial = false;
    let mut emitted_commit = false;
    for ev in events {
        match ev {
            Event::Partial { open, tail } => {
                let open_text = words_to_text(&open);
                let tail_text = words_to_text(&tail);
                let mut combined = open;
                combined.extend(tail);
                let text = words_to_text(&combined);
                *open_partial = !text.trim().is_empty();
                emitted_partial = true;
                let _ = out_tx.send(StreamEvent::Partial {
                    open_text,
                    tail_text,
                    text,
                });
            }
            Event::Commit(words) => {
                let text = words_to_text(&words);
                let dtos: Vec<WordDto> = words.iter().map(WordDto::from).collect();
                if !text.trim().is_empty() {
                    *had_commit = true;
                }
                *open_partial = false;
                emitted_commit = true;
                committed.extend(dtos.iter().cloned());
                let _ = out_tx.send(StreamEvent::Commit { text, words: dtos });
            }
            Event::Replace(words) => {
                if allow_replace {
                    let text = words_to_text(&words);
                    let dtos: Vec<WordDto> = words.iter().map(WordDto::from).collect();
                    if !text.trim().is_empty() {
                        *had_commit = true;
                    }
                    *open_partial = false;
                    *committed = dtos.clone();
                    let _ = out_tx.send(StreamEvent::Replace { text, words: dtos });
                }
            }
            Event::Eou { at, p } => {
                let _ = out_tx.send(StreamEvent::Eou { at, p });
            }
        }
    }
    (emitted_partial, emitted_commit)
}

#[allow(clippy::too_many_arguments)]
fn switch_session_with_replay<'m>(
    models: &'m Models,
    detected: &str,
    prob: f32,
    make_opts: &impl Fn() -> Options,
    apply_context: &impl Fn(&mut Session<'_>),
    lid_state: &mut StreamLidState,
    committed_words: &mut Vec<WordDto>,
    prior_segments: &mut usize,
    out_tx: &mpsc::Sender<StreamEvent>,
    emit_empty_partial: bool,
) -> Option<Session<'m>> {
    match Session::new(models, detected, make_opts()) {
        Ok(mut new_s) => {
            apply_context(&mut new_s);
            let _ = out_tx.send(StreamEvent::Lang {
                lang: detected.to_string(),
                prob,
            });
            let allow_replace = committed_words.is_empty();
            lid_state.had_commit_in_segment = false;
            lid_state.has_open_partial = false;
            let replay_events = new_s.push(&lid_state.segment_buf);
            let (emitted_partial, emitted_commit) = emit_stream_events(
                replay_events,
                committed_words,
                allow_replace,
                &mut lid_state.had_commit_in_segment,
                &mut lid_state.has_open_partial,
                out_tx,
            );
            if emit_empty_partial && !emitted_partial && !emitted_commit {
                let _ = out_tx.send(StreamEvent::Partial {
                    open_text: String::new(),
                    tail_text: String::new(),
                    text: String::new(),
                });
            }
            if !committed_words.is_empty() {
                *prior_segments += 1;
            }
            lid_state.reset_buffers();
            Some(new_s)
        }
        Err(err) => {
            let _ = out_tx.send(StreamEvent::Error {
                message: format!("failed to switch session to '{detected}': {err}"),
            });
            None
        }
    }
}

#[allow(clippy::too_many_arguments)]
fn run_stream_thread(
    models: Arc<Models>,
    lid_opt: Option<Arc<Mutex<lid::Model>>>,
    langs: Vec<String>,
    excluded: Vec<String>,
    default_lang: String,
    req_lang: String,
    beam: usize,
    low_cpu: bool,
    prompt: Option<String>,
    last_detected_lang: Arc<RwLock<Option<String>>>,
    in_rx: mpsc::Receiver<StreamInput>,
    out_tx: mpsc::Sender<StreamEvent>,
) {
    let context_phrases: Vec<String> = prompt
        .as_deref()
        .map(parse_prompt_phrases)
        .unwrap_or_default();
    let apply_context = |s: &mut Session<'_>| {
        if !context_phrases.is_empty() {
            let refs: Vec<&str> = context_phrases.iter().map(String::as_str).collect();
            s.set_context_phrases(&refs, 0.0);
        }
    };
    let make_opts = || {
        let start = Instant::now();
        Options {
            clock: Some(Box::new(move || start.elapsed().as_secs_f64())),
            beam,
            low_cpu,
            ..Options::default()
        }
    };

    let is_auto = req_lang.eq_ignore_ascii_case("auto");
    let filtered_candidates = filter_candidate_langs(&langs, &excluded);
    let fallback_lang = concrete_fallback(&default_lang, &filtered_candidates);
    let needs_lid = is_auto && filtered_candidates.len() > 1 && lid_opt.is_some();

    let mut lid_state = StreamLidState::new();
    let mut committed_words: Vec<WordDto> = Vec::new();
    let mut prior_segments = 0usize;
    let mut lang_confirmed = !needs_lid;
    let mut probing_segment = needs_lid;

    let last_detected = last_detected_lang.read().ok().and_then(|g| g.clone());
    let locale_lang = system_locale_lang();
    let start_lang = if is_auto {
        initial_stream_lang(
            &default_lang,
            last_detected.as_deref(),
            locale_lang.as_deref(),
            &filtered_candidates,
        )
    } else {
        normalize_lang(&req_lang, &langs, &default_lang)
    };
    let decide_fallback = fallback_lang
        .clone()
        .or_else(|| if is_auto { Some(start_lang.clone()) } else { None });
    let record_detected_lang = |lang: &str| {
        if needs_lid && let Ok(mut g) = last_detected_lang.write() {
            *g = Some(lang.to_string());
        }
    };

    let mut session: Session<'_> = match Session::new(&models, &start_lang, make_opts()) {
        Ok(mut s) => {
            apply_context(&mut s);
            if is_auto {
                let _ = out_tx.send(StreamEvent::Ready {
                    lang: "auto".to_string(),
                });
                if !needs_lid {
                    let prob = if filtered_candidates.len() == 1 {
                        1.0
                    } else {
                        0.0
                    };
                    let _ = out_tx.send(StreamEvent::Lang {
                        lang: start_lang.clone(),
                        prob,
                    });
                }
            } else {
                let _ = out_tx.send(StreamEvent::Ready {
                    lang: start_lang.clone(),
                });
            }
            s
        }
        Err(err) => {
            let _ = out_tx.send(StreamEvent::Error {
                message: format!("failed to start session for '{start_lang}': {err}"),
            });
            return;
        }
    };
    let mut active_lang = start_lang;

    while let Ok(msg) = in_rx.recv() {
        match msg {
            StreamInput::Audio(samples) => {
                if samples.is_empty() {
                    continue;
                }
                // Always stream into the live session immediately (zero startup/post-pause delay).
                let events = session.push(&samples);
                emit_stream_events(
                    events,
                    &mut committed_words,
                    prior_segments == 0,
                    &mut lid_state.had_commit_in_segment,
                    &mut lid_state.has_open_partial,
                    &out_tx,
                );

                if !needs_lid {
                    continue;
                }

                lid_state.monitor_buf.extend_from_slice(&samples);
                trim_tail(&mut lid_state.monitor_buf, AUTO_MONITOR_WINDOW_SAMPLES);
                lid_state.samples_since_monitor += samples.len();

                // Re-arm speculative probing after a quiet pause without tearing down the session.
                if lid_state.had_commit_in_segment
                    && !lid_state.has_open_partial
                    && chunk_rms(&samples) < SILENCE_RMS_THRESHOLD
                {
                    lid_state.silent_samples_after_commit += samples.len();
                    if lid_state.silent_samples_after_commit >= AUTO_REDETECT_SILENCE_SAMPLES {
                        probing_segment = true;
                        lid_state.reset_after_switch();
                    }
                } else {
                    lid_state.silent_samples_after_commit = 0;
                }

                if probing_segment {
                    if lid_state.had_commit_in_segment {
                        probing_segment = false;
                        lid_state.segment_buf.clear();
                        lid_state.segment_has_speech = false;
                        lid_state.samples_since_check = 0;
                    } else {
                        lid_state.segment_buf.extend_from_slice(&samples);
                        lid_state.samples_since_check += samples.len();
                        if lid_state.has_open_partial || chunk_rms(&samples) >= SILENCE_RMS_THRESHOLD {
                            lid_state.segment_has_speech = true;
                        }
                        if !lid_state.segment_has_speech {
                            trim_tail(&mut lid_state.segment_buf, AUTO_SILENCE_PREROLL_SAMPLES);
                        } else {
                            trim_tail(&mut lid_state.segment_buf, AUTO_REPLAY_MAX_SAMPLES);
                        }

                        if lid_state.segment_buf.len() >= AUTO_DETECT_MIN_CHECK_SAMPLES
                            && lid_state.samples_since_check >= AUTO_DETECT_STEP_SAMPLES
                        {
                            lid_state.samples_since_check = 0;
                            let prev_arg = if lang_confirmed {
                                Some(active_lang.as_str())
                            } else {
                                None
                            };
                            let force_decide = lid_state.segment_buf.len() >= AUTO_DETECT_MAX_SAMPLES;
                            match try_detect_speech_language(
                                lid_opt.as_ref(),
                                &lid_state.segment_buf,
                                &langs,
                                &excluded,
                                prev_arg,
                                decide_fallback.as_deref(),
                                force_decide,
                                false,
                            ) {
                                SpeechLidOutcome::Detected(detected, prob) => {
                                    lang_confirmed = true;
                                    probing_segment = false;
                                    record_detected_lang(&detected);
                                    if detected.eq_ignore_ascii_case(&active_lang) {
                                        let _ = out_tx.send(StreamEvent::Lang {
                                            lang: active_lang.clone(),
                                            prob,
                                        });
                                        lid_state.segment_buf.clear();
                                        lid_state.segment_has_speech = false;
                                    } else {
                                        tracing::debug!(
                                            from = %active_lang,
                                            to = %detected,
                                            prob,
                                            replay_ms = lid_state.segment_buf.len() / 16,
                                            "auto-LID switching language with replay"
                                        );
                                        let Some(new_s) = switch_session_with_replay(
                                            &models,
                                            &detected,
                                            prob,
                                            &make_opts,
                                            &apply_context,
                                            &mut lid_state,
                                            &mut committed_words,
                                            &mut prior_segments,
                                            &out_tx,
                                            true,
                                        ) else {
                                            return;
                                        };
                                        session = new_s;
                                        active_lang = detected;
                                    }
                                }
                                SpeechLidOutcome::Silence => {
                                    if !lid_state.has_open_partial {
                                        lid_state.segment_has_speech = false;
                                        trim_tail(&mut lid_state.segment_buf, AUTO_SILENCE_PREROLL_SAMPLES);
                                    }
                                }
                                SpeechLidOutcome::WaitingMoreSpeech => {
                                    if !lid_state.segment_has_speech
                                        && lid_state.segment_buf.len() >= AUTO_DETECT_MAX_SAMPLES
                                    {
                                        trim_tail(&mut lid_state.segment_buf, AUTO_SILENCE_PREROLL_SAMPLES);
                                    }
                                }
                            }
                        }
                    }
                } else if !lid_state.has_open_partial
                    && lid_state.samples_since_monitor >= AUTO_MONITOR_STEP_SAMPLES
                {
                    lid_state.samples_since_monitor = 0;
                    if let Some((best_lang, best_prob, second_prob, core_speech)) =
                        probe_speech_language(
                            lid_opt.as_ref(),
                            &lid_state.monitor_buf,
                            &filtered_candidates,
                        )
                    {
                        let (should_switch, next_lang, next_count) = should_switch_active_lang(
                            &active_lang,
                            &best_lang,
                            best_prob,
                            second_prob,
                            core_speech,
                            (&lid_state.switch_streak_lang, lid_state.switch_streak_count),
                        );
                        lid_state.switch_streak_lang = next_lang;
                        lid_state.switch_streak_count = next_count;

                        if should_switch {
                            tracing::debug!(
                                from = %active_lang,
                                to = %best_lang,
                                prob = best_prob,
                                second_prob,
                                core_speech_ms = core_speech / 16,
                                "auto-LID mid-stream language switch"
                            );
                            let tail_events = session.finish();
                            emit_stream_events(
                                tail_events,
                                &mut committed_words,
                                false,
                                &mut lid_state.had_commit_in_segment,
                                &mut lid_state.has_open_partial,
                                &out_tx,
                            );
                            match Session::new(&models, &best_lang, make_opts()) {
                                Ok(mut new_s) => {
                                    apply_context(&mut new_s);
                                    record_detected_lang(&best_lang);
                                    let _ = out_tx.send(StreamEvent::Lang {
                                        lang: best_lang.clone(),
                                        prob: best_prob,
                                    });
                                    session = new_s;
                                    active_lang = best_lang;
                                    lang_confirmed = true;
                                    lid_state.reset_after_switch();
                                    if !committed_words.is_empty() {
                                        prior_segments += 1;
                                    }
                                }
                                Err(err) => {
                                    let _ = out_tx.send(StreamEvent::Error {
                                        message: format!(
                                            "failed to switch session to '{best_lang}': {err}"
                                        ),
                                    });
                                    return;
                                }
                            }
                        }
                    }
                }
            }
            StreamInput::Finish => {
                break;
            }
        }
    }

    if needs_lid && probing_segment && !lid_state.had_commit_in_segment && !lid_state.segment_buf.is_empty() {
        let prev_arg = if lang_confirmed {
            Some(active_lang.as_str())
        } else {
            None
        };
        if let SpeechLidOutcome::Detected(detected, prob) = try_detect_speech_language(
            lid_opt.as_ref(),
            &lid_state.segment_buf,
            &langs,
            &excluded,
            prev_arg,
            decide_fallback.as_deref(),
            true,
            true,
        ) {
            record_detected_lang(&detected);
            if detected.eq_ignore_ascii_case(&active_lang) {
                let _ = out_tx.send(StreamEvent::Lang {
                    lang: detected.clone(),
                    prob,
                });
            } else {
                let Some(new_s) = switch_session_with_replay(
                    &models,
                    &detected,
                    prob,
                    &make_opts,
                    &apply_context,
                    &mut lid_state,
                    &mut committed_words,
                    &mut prior_segments,
                    &out_tx,
                    false,
                ) else {
                    return;
                };
                session = new_s;
                active_lang = detected;
            }
        }
    }

    let events = session.finish();
    emit_stream_events(
        events,
        &mut committed_words,
        prior_segments == 0,
        &mut lid_state.had_commit_in_segment,
        &mut lid_state.has_open_partial,
        &out_tx,
    );

    let final_text = crate::format::word_dtos_to_text(&committed_words)
        .trim()
        .to_string();
    tracing::debug!(lang = %active_lang, chars = final_text.len(), "stream session finished");
    let _ = out_tx.send(StreamEvent::Final { text: final_text });
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parse_prompt_phrases_handles_terms_phrases_prose_and_dedup() {
        assert!(parse_prompt_phrases("   \n , ; ").is_empty());

        let terms = parse_prompt_phrases("Kubernetes, Apache Kafka; Prometheus\nKubernetes, gRPC");
        assert_eq!(terms, vec!["Kubernetes", "Apache Kafka", "Prometheus", "gRPC"]);

        let prose = parse_prompt_phrases(
            "This engineering sync covers Kubernetes Prometheus Grafana Loki Tempo and OpenTelemetry deployment pipelines.",
        );
        assert!(prose.contains(&"Kubernetes".to_string()));
        assert!(prose.contains(&"OpenTelemetry".to_string()));
        assert!(prose.contains(&"pipelines".to_string()));
        assert!(!prose.iter().any(|p| p.ends_with('.')));
    }

    #[test]
    fn last_used_guard_refreshes_timestamp_on_drop() {
        let old = Instant::now() - Duration::from_secs(60);
        let slot: Arc<RwLock<Option<LoadedBundle<()>>>> = Arc::new(RwLock::new(Some(LoadedBundle {
            models: Arc::new(()),
            lid: None,
            langs: Vec::new(),
            last_used: old,
        })));
        {
            let _guard = LastUsedGuard(Arc::clone(&slot));
            // Still old while guard is held.
            assert_eq!(slot.read().unwrap().as_ref().unwrap().last_used, old);
        }
        let refreshed = slot.read().unwrap().as_ref().unwrap().last_used;
        assert!(refreshed > old);
    }
}
