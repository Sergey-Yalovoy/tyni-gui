use std::sync::{Arc, Mutex};

use tinyasr::lid;

pub(crate) const AUTO_DETECT_MIN_CHECK_SAMPLES: usize = 16_000; // 1.0s at 16 kHz
pub(crate) const AUTO_DETECT_STEP_SAMPLES: usize = 4_000; // 0.25s between LID checks while waiting for speech
pub(crate) const AUTO_DETECT_MIN_SPEECH_SAMPLES: usize = 16_000; // 1.0s unpadded VAD speech for initial lock
pub(crate) const AUTO_DETECT_SWITCH_SPEECH_SAMPLES: usize = 24_000; // 1.5s unpadded speech to switch away from previous_lang
pub(crate) const AUTO_DETECT_MODERATE_SPEECH_SAMPLES: usize = 32_000; // 2.0s unpadded speech for moderate-confidence lock
pub(crate) const AUTO_DETECT_MAX_SAMPLES: usize = 48_000; // 3.0s cap while waiting for enough speech
pub(crate) const AUTO_SILENCE_PREROLL_SAMPLES: usize = 24_000; // 1.5s pre-roll kept during silence so soft onsets aren't clipped
pub(crate) const AUTO_REPLAY_MAX_SAMPLES: usize = 96_000; // 6.0s safety cap on speculative replay buffer
pub(crate) const AUTO_REDETECT_SILENCE_SAMPLES: usize = 40_000; // 2.5s silence after commit to re-arm auto LID
pub(crate) const AUTO_MONITOR_WINDOW_SAMPLES: usize = 64_000; // 4.0s rolling window while session is active
pub(crate) const AUTO_MONITOR_STEP_SAMPLES: usize = 48_000; // 3.0s between mid-stream LID checks
pub(crate) const SILENCE_RMS_THRESHOLD: f32 = 0.008;
const VAD_PAD_SAMPLES: usize = 3_200; // matches tinyasr::lid::VAD_PAD (200 ms at 16 kHz)

const LID_HIGH_PROB: f32 = 0.85; // 1.0s initial lock
const LID_MODERATE_PROB: f32 = 0.70; // 2.0s initial lock
const LID_MODERATE_MARGIN: f32 = 0.25;
const LID_KEEP_PREV_PROB: f32 = 0.55; // re-confirm previous_lang after a pause
const LID_KEEP_PREV_MARGIN: f32 = 0.15;
const LID_SWITCH_PROB: f32 = 0.82; // switch away from previous_lang / active_lang
const LID_SWITCH_MARGIN: f32 = 0.35;
const LID_MIDSTREAM_INSTANT_PROB: f32 = 0.92; // 1-check mid-stream switch on >= 2.0s speech
const LID_MIDSTREAM_INSTANT_MARGIN: f32 = 0.45;
const LID_FORCE_MIN_PROB: f32 = 0.50;
const LID_FORCE_MIN_MARGIN: f32 = 0.15;
const LID_MOVE_MIN_PROB: f32 = 0.40; // aligned with tinyasr LID_MOVE

#[derive(Debug, Clone, PartialEq)]
pub(crate) enum SpeechLidOutcome {
    Detected(String, f32),
    WaitingMoreSpeech,
    Silence,
}

pub(crate) struct StreamLidState {
    pub(crate) segment_buf: Vec<f32>,
    pub(crate) segment_has_speech: bool,
    pub(crate) samples_since_check: usize,
    pub(crate) monitor_buf: Vec<f32>,
    pub(crate) samples_since_monitor: usize,
    pub(crate) switch_streak_lang: Option<String>,
    pub(crate) switch_streak_count: u8,
    pub(crate) had_commit_in_segment: bool,
    pub(crate) has_open_partial: bool,
    pub(crate) silent_samples_after_commit: usize,
}

impl StreamLidState {
    pub(crate) fn new() -> Self {
        Self {
            segment_buf: Vec::new(),
            segment_has_speech: false,
            samples_since_check: 0,
            monitor_buf: Vec::new(),
            samples_since_monitor: 0,
            switch_streak_lang: None,
            switch_streak_count: 0,
            had_commit_in_segment: false,
            has_open_partial: false,
            silent_samples_after_commit: 0,
        }
    }

    pub(crate) fn reset_buffers(&mut self) {
        self.segment_buf.clear();
        self.segment_has_speech = false;
        self.samples_since_check = 0;
        self.monitor_buf.clear();
        self.samples_since_monitor = 0;
        self.switch_streak_lang = None;
        self.switch_streak_count = 0;
        self.silent_samples_after_commit = 0;
    }

    pub(crate) fn reset_after_switch(&mut self) {
        self.reset_buffers();
        self.had_commit_in_segment = false;
        self.has_open_partial = false;
    }
}

/// Filter out excluded language codes (case-insensitive) from available candidates.
///
/// If filtering would remove every available language, returns `available` unchanged
/// so auto-detection never gets stuck with an empty candidate list.
pub fn filter_candidate_langs(available: &[String], excluded: &[String]) -> Vec<String> {
    if excluded.is_empty() {
        return available.to_vec();
    }
    let filtered: Vec<String> = available
        .iter()
        .filter(|lang| {
            !excluded
                .iter()
                .map(|s| s.trim())
                .filter(|s| !s.is_empty())
                .any(|ex| ex.eq_ignore_ascii_case(lang))
        })
        .cloned()
        .collect();
    if filtered.is_empty() {
        available.to_vec()
    } else {
        filtered
    }
}

pub(crate) fn normalize_lang(requested: &str, available: &[String], fallback: &str) -> String {
    if available.iter().any(|l| l.eq_ignore_ascii_case(requested)) {
        return available
            .iter()
            .find(|l| l.eq_ignore_ascii_case(requested))
            .cloned()
            .unwrap_or_else(|| fallback.to_string());
    }
    if available.iter().any(|l| l.eq_ignore_ascii_case(fallback)) {
        return fallback.to_string();
    }
    available
        .first()
        .cloned()
        .unwrap_or_else(|| fallback.to_string())
}

pub(crate) fn chunk_rms(samples: &[f32]) -> f32 {
    if samples.is_empty() {
        return 0.0;
    }
    let sum_sq: f32 = samples.iter().map(|s| s * s).sum();
    (sum_sq / samples.len() as f32).sqrt()
}

pub(crate) fn trim_tail(buf: &mut Vec<f32>, keep_samples: usize) {
    if buf.len() > keep_samples {
        let drop_n = buf.len() - keep_samples;
        buf.drain(..drop_n);
    }
}

pub(crate) fn concrete_fallback(default_lang: &str, filtered: &[String]) -> Option<String> {
    let trimmed = default_lang.trim();
    if trimmed.is_empty() || trimmed.eq_ignore_ascii_case("auto") {
        return None;
    }
    filtered
        .iter()
        .find(|l| l.eq_ignore_ascii_case(trimmed))
        .cloned()
}

fn parse_locale_lang(raw: &str) -> Option<String> {
    let base = raw.trim().split(['_', '-', '.', '@']).next()?.to_lowercase();
    if base.len() < 2 || matches!(base.as_str(), "c" | "posix") {
        return None;
    }
    Some(base)
}

pub(crate) fn system_locale_lang() -> Option<String> {
    for key in ["LC_ALL", "LC_MESSAGES", "LANG"] {
        if let Ok(val) = std::env::var(key)
            && let Some(lang) = parse_locale_lang(&val)
        {
            return Some(lang);
        }
    }
    None
}

pub(crate) fn initial_stream_lang(
    default_lang: &str,
    last_detected: Option<&str>,
    locale_lang: Option<&str>,
    filtered: &[String],
) -> String {
    concrete_fallback(default_lang, filtered)
        .or_else(|| last_detected.and_then(|l| concrete_fallback(l, filtered)))
        .or_else(|| locale_lang.and_then(|l| concrete_fallback(l, filtered)))
        .unwrap_or_else(|| normalize_lang(default_lang, filtered, default_lang))
}

fn estimate_unpadded_speech_samples(ranges: &[(usize, usize)], total_samples: usize) -> usize {
    let mut core = 0usize;
    for &(s, e) in ranges {
        if e <= s {
            continue;
        }
        let left_pad = if s > 0 { VAD_PAD_SAMPLES } else { 0 };
        let right_pad = if e < total_samples { VAD_PAD_SAMPLES } else { 0 };
        core += (e - s).saturating_sub(left_pad + right_pad);
    }
    core
}

fn lang_base(code: &str) -> &str {
    code.split(['-', '_']).next().unwrap_or(code)
}

fn lang_allows(allowed: &str, lang: &str) -> bool {
    allowed.eq_ignore_ascii_case(lang)
        || lang_base(allowed).eq_ignore_ascii_case(lang)
        || (lang_base(allowed).len() == allowed.len()
            && allowed.eq_ignore_ascii_case(lang_base(lang)))
}

/// Extract `(best_code, best_prob, second_prob)` over `candidates` from restricted probs
/// while keeping `"other"` in the probability denominator (so unsure/non-target speech has low `best_prob`).
fn extract_top_candidates(
    model_langs: &[String],
    probs: &[f32],
    candidates: &[&str],
) -> Option<(String, f32, f32)> {
    let mut best: Option<(String, f32)> = None;
    let mut second_prob = 0.0f32;
    let len = probs.len().min(model_langs.len());

    for i in 0..len {
        let model_lang = model_langs[i].as_str();
        let code = if candidates.is_empty() {
            if model_lang == "other" || model_lang == "nospeech" {
                continue;
            }
            model_lang
        } else {
            let Some(listed) = candidates.iter().copied().find(|c| lang_allows(c, model_lang)) else {
                continue;
            };
            if listed.len() >= model_lang.len() {
                listed
            } else {
                model_lang
            }
        };

        let p = probs[i];
        match best.as_ref() {
            None => best = Some((code.to_string(), p)),
            Some((_, bp)) if p.total_cmp(bp).is_gt() => {
                second_prob = *bp;
                best = Some((code.to_string(), p));
            }
            Some(_) if p.total_cmp(&second_prob).is_gt() => {
                second_prob = p;
            }
            _ => {}
        }
    }

    best.map(|(code, p)| (code, p, second_prob))
}

#[allow(clippy::too_many_arguments)]
fn decide_speech_language(
    best_lang: &str,
    best_prob: f32,
    second_prob: f32,
    core_speech_samples: usize,
    previous_lang: Option<&str>,
    fallback_lang: Option<&str>,
    force_decide: bool,
    is_finishing: bool,
) -> SpeechLidOutcome {
    let margin = best_prob - second_prob;
    let matches_prev = previous_lang.is_some_and(|p| p.eq_ignore_ascii_case(best_lang));

    if !force_decide {
        if core_speech_samples < AUTO_DETECT_MIN_SPEECH_SAMPLES {
            return SpeechLidOutcome::WaitingMoreSpeech;
        }
        if matches_prev {
            return if best_prob >= LID_KEEP_PREV_PROB && margin >= LID_KEEP_PREV_MARGIN {
                SpeechLidOutcome::Detected(best_lang.to_string(), best_prob)
            } else {
                SpeechLidOutcome::WaitingMoreSpeech
            };
        }
        if previous_lang.is_some() {
            return if core_speech_samples >= AUTO_DETECT_SWITCH_SPEECH_SAMPLES
                && best_prob >= LID_SWITCH_PROB
                && margin >= LID_SWITCH_MARGIN
            {
                SpeechLidOutcome::Detected(best_lang.to_string(), best_prob)
            } else {
                SpeechLidOutcome::WaitingMoreSpeech
            };
        }
        return if best_prob >= LID_HIGH_PROB
            || (core_speech_samples >= AUTO_DETECT_MODERATE_SPEECH_SAMPLES
                && best_prob >= LID_MODERATE_PROB
                && margin >= LID_MODERATE_MARGIN)
        {
            SpeechLidOutcome::Detected(best_lang.to_string(), best_prob)
        } else {
            SpeechLidOutcome::WaitingMoreSpeech
        };
    }

    if let Some(prev) = previous_lang {
        if matches_prev {
            return SpeechLidOutcome::Detected(best_lang.to_string(), best_prob);
        }
        if best_prob >= LID_SWITCH_PROB
            && margin >= LID_SWITCH_MARGIN
            && (is_finishing || core_speech_samples >= AUTO_DETECT_SWITCH_SPEECH_SAMPLES)
        {
            return SpeechLidOutcome::Detected(best_lang.to_string(), best_prob);
        }
        return SpeechLidOutcome::Detected(prev.to_string(), 0.0);
    }

    if !is_finishing
        && best_prob < LID_MOVE_MIN_PROB
        && core_speech_samples < AUTO_DETECT_MIN_SPEECH_SAMPLES
    {
        return SpeechLidOutcome::WaitingMoreSpeech;
    }

    if best_prob >= LID_FORCE_MIN_PROB && margin >= LID_FORCE_MIN_MARGIN {
        SpeechLidOutcome::Detected(best_lang.to_string(), best_prob)
    } else if let Some(fb) = fallback_lang {
        SpeechLidOutcome::Detected(fb.to_string(), best_prob)
    } else {
        SpeechLidOutcome::Detected(best_lang.to_string(), best_prob)
    }
}

pub(crate) fn should_switch_active_lang(
    active_lang: &str,
    best_lang: &str,
    best_prob: f32,
    second_prob: f32,
    core_speech_samples: usize,
    prev_streak: (&Option<String>, u8),
) -> (bool, Option<String>, u8) {
    if best_lang.eq_ignore_ascii_case(active_lang)
        || core_speech_samples < AUTO_DETECT_SWITCH_SPEECH_SAMPLES
    {
        return (false, None, 0);
    }
    let margin = best_prob - second_prob;
    if core_speech_samples >= AUTO_DETECT_MODERATE_SPEECH_SAMPLES
        && best_prob >= LID_MIDSTREAM_INSTANT_PROB
        && margin >= LID_MIDSTREAM_INSTANT_MARGIN
    {
        return (true, None, 0);
    }
    if best_prob >= LID_SWITCH_PROB && margin >= LID_SWITCH_MARGIN {
        let count = match prev_streak.0 {
            Some(prev) if prev.eq_ignore_ascii_case(best_lang) => prev_streak.1.saturating_add(1),
            _ => 1,
        };
        if count >= 2 {
            return (true, None, 0);
        }
        return (false, Some(best_lang.to_string()), count);
    }
    (false, None, 0)
}

/// Run Silero VAD once on `samples`, returning `(best_lang, best_prob, second_prob, core_speech_samples)`.
pub(crate) fn probe_speech_language(
    lid_opt: Option<&Arc<Mutex<lid::Model>>>,
    samples: &[f32],
    filtered: &[String],
) -> Option<(String, f32, f32, usize)> {
    let lid_arc = lid_opt?;
    let lid_guard = lid_arc.lock().ok()?;
    let candidates: Vec<&str> = filtered.iter().map(|s| s.as_str()).collect();

    let (speech_owned, core_speech_samples) = match lid_guard.speech_ranges(samples) {
        Some(ranges) => {
            if ranges.is_empty() {
                return None;
            }
            let core = estimate_unpadded_speech_samples(&ranges, samples.len());
            let mut out = Vec::with_capacity(ranges.iter().map(|(s, e)| e - s).sum());
            for (s, e) in ranges {
                out.extend_from_slice(&samples[s..e]);
            }
            if out.is_empty() {
                return None;
            }
            (Some(out), core)
        }
        None => (None, samples.len()),
    };

    let audio = speech_owned.as_deref().unwrap_or(samples);
    if audio.is_empty() {
        return None;
    }
    let raw_probs = lid_guard.predict_parallel(audio, lid::Mode::Fast);
    let restricted = lid_guard.restrict(&raw_probs, &candidates);
    let (best_lang, best_prob, second_prob) =
        extract_top_candidates(lid_guard.languages(), &restricted, &candidates)?;
    Some((best_lang, best_prob, second_prob, core_speech_samples))
}

#[allow(clippy::too_many_arguments)]
pub(crate) fn try_detect_speech_language(
    lid_opt: Option<&Arc<Mutex<lid::Model>>>,
    samples: &[f32],
    available: &[String],
    excluded: &[String],
    previous_lang: Option<&str>,
    fallback_lang: Option<&str>,
    force_decide: bool,
    is_finishing: bool,
) -> SpeechLidOutcome {
    let filtered = filter_candidate_langs(available, excluded);
    if filtered.len() == 1 {
        return SpeechLidOutcome::Detected(filtered[0].clone(), 1.0);
    }
    let Some((best_lang, best_prob, second_prob, core_speech_samples)) =
        probe_speech_language(lid_opt, samples, &filtered)
    else {
        return SpeechLidOutcome::Silence;
    };
    decide_speech_language(
        &best_lang,
        best_prob,
        second_prob,
        core_speech_samples,
        previous_lang,
        fallback_lang,
        force_decide,
        is_finishing,
    )
}

pub(crate) fn detect_language(
    lid_opt: Option<&Arc<Mutex<lid::Model>>>,
    samples: &[f32],
    available: &[String],
    excluded: &[String],
    fallback: &str,
) -> (String, f32) {
    let filtered = filter_candidate_langs(available, excluded);
    if filtered.len() == 1 {
        return (filtered[0].clone(), 1.0);
    }
    let fb = concrete_fallback(fallback, &filtered);
    if let Some(lid_arc) = lid_opt
        && let Ok(lid_guard) = lid_arc.lock()
    {
        let candidates: Vec<&str> = filtered.iter().map(|s| s.as_str()).collect();
        if let Some((lang, prob)) = lid_guard.detect(samples, &candidates) {
            if prob < LID_MOVE_MIN_PROB
                && let Some(ref fb_lang) = fb
            {
                return (fb_lang.clone(), prob);
            }
            return (lang, prob);
        }
    }
    (fb.unwrap_or_else(|| normalize_lang(fallback, &filtered, fallback)), 0.0)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn filter_candidate_langs_excludes_case_insensitive_and_guards_empty() {
        let available = vec!["en".to_string(), "ru".to_string(), "uk".to_string()];

        assert_eq!(filter_candidate_langs(&available, &[]), available);
        assert_eq!(
            filter_candidate_langs(&available, &[" UK ".to_string()]),
            vec!["en".to_string(), "ru".to_string()]
        );
        assert_eq!(
            filter_candidate_langs(&available, &["en".to_string(), "ru".to_string(), "uk".to_string()]),
            available
        );
    }

    #[test]
    fn chunk_rms_and_trim_tail() {
        assert_eq!(chunk_rms(&[]), 0.0);
        assert_eq!(chunk_rms(&[0.0; 100]), 0.0);
        assert!((chunk_rms(&[0.5; 100]) - 0.5).abs() < 1e-6);

        let mut buf: Vec<f32> = (0..10).map(|i| i as f32).collect();
        trim_tail(&mut buf, 4);
        assert_eq!(buf, vec![6.0, 7.0, 8.0, 9.0]);
        trim_tail(&mut buf, 10);
        assert_eq!(buf, vec![6.0, 7.0, 8.0, 9.0]);
    }

    #[test]
    fn try_detect_speech_language_without_lid() {
        let available = vec!["en".to_string(), "ru".to_string(), "uk".to_string()];
        let samples = vec![0.0f32; 16_000];

        assert_eq!(
            try_detect_speech_language(None, &samples, &available, &[], None, Some("ru"), false, false),
            SpeechLidOutcome::Silence
        );
        assert_eq!(
            try_detect_speech_language(
                None,
                &samples,
                &available,
                &["en".to_string(), "uk".to_string()],
                None,
                Some("ru"),
                false,
                false,
            ),
            SpeechLidOutcome::Detected("ru".to_string(), 1.0)
        );
    }

    #[test]
    fn estimate_unpadded_speech_samples_strips_interior_vad_padding() {
        // Middle burst padded on both sides by 3200 samples.
        assert_eq!(
            estimate_unpadded_speech_samples(&[(1_600, 16_000)], 32_000),
            16_000 - 1_600 - 6_400
        );
        // Continuous speech spanning the entire buffer has no padding added.
        assert_eq!(
            estimate_unpadded_speech_samples(&[(0, 32_000)], 32_000),
            32_000
        );
        // Two separate bursts: first touches start (only right pad), second interior (both pads).
        assert_eq!(
            estimate_unpadded_speech_samples(&[(0, 10_000), (20_000, 32_000)], 40_000),
            (10_000 - 3_200) + (12_000 - 6_400)
        );
    }

    #[test]
    fn extract_top_candidates_preserves_other_mass_and_respects_exclusions() {
        let model_langs = vec![
            "en".to_string(),
            "ru".to_string(),
            "uk".to_string(),
            "other".to_string(),
        ];
        let probs = [0.11f32, 0.09, 0.0, 0.80];
        let (best, bp, sp) =
            extract_top_candidates(&model_langs, &probs, &["en", "ru"]).unwrap();
        assert_eq!(best, "en");
        assert!((bp - 0.11).abs() < 1e-6);
        assert!((sp - 0.09).abs() < 1e-6);

        let probs_ru = [0.15f32, 0.72, 0.05, 0.08];
        let (best, bp, sp) =
            extract_top_candidates(&model_langs, &probs_ru, &["en", "ru"]).unwrap();
        assert_eq!(best, "ru");
        assert!((bp - 0.72).abs() < 1e-6);
        assert!((sp - 0.15).abs() < 1e-6);

        // Excluded language is skipped.
        let probs_uk = [0.10f32, 0.25, 0.65, 0.0];
        let (best, bp, sp) =
            extract_top_candidates(&model_langs, &probs_uk, &["en", "ru"]).unwrap();
        assert_eq!(best, "ru");
        assert!((bp - 0.25).abs() < 1e-6);
        assert!((sp - 0.10).abs() < 1e-6);
    }

    #[test]
    fn decide_speech_language_guards_short_unsure_and_post_pause_flips() {
        // Short real speech (< 1.0s) waits.
        assert_eq!(
            decide_speech_language("en", 0.95, 0.02, 8_000, None, Some("ru"), false, false),
            SpeechLidOutcome::WaitingMoreSpeech
        );
        // Low-confidence en while streaming waits.
        assert_eq!(
            decide_speech_language("en", 0.25, 0.15, 20_000, None, Some("ru"), false, false),
            SpeechLidOutcome::WaitingMoreSpeech
        );
        // High-confidence ru at 1.0s locks immediately.
        assert_eq!(
            decide_speech_language("ru", 0.88, 0.08, 16_000, None, Some("ru"), false, false),
            SpeechLidOutcome::Detected("ru".to_string(), 0.88)
        );
        // After a pause with previous_lang = ru, moderate en guess does not switch.
        assert_eq!(
            decide_speech_language("en", 0.60, 0.30, 24_000, Some("ru"), Some("ru"), false, false),
            SpeechLidOutcome::WaitingMoreSpeech
        );
        // Same moderate ru quickly re-confirms previous_lang.
        assert_eq!(
            decide_speech_language("ru", 0.60, 0.25, 16_000, Some("ru"), Some("ru"), false, false),
            SpeechLidOutcome::Detected("ru".to_string(), 0.60)
        );
        // Strong en with >= 1.5s speech switches away from ru.
        assert_eq!(
            decide_speech_language("en", 0.90, 0.05, 24_000, Some("ru"), Some("ru"), false, false),
            SpeechLidOutcome::Detected("en".to_string(), 0.90)
        );
        // On force_decide with low confidence, keeps previous_lang or falls back to default_lang.
        assert_eq!(
            decide_speech_language("en", 0.35, 0.30, 20_000, Some("ru"), Some("ru"), true, false),
            SpeechLidOutcome::Detected("ru".to_string(), 0.0)
        );
        assert_eq!(
            decide_speech_language("en", 0.35, 0.30, 20_000, None, Some("ru"), true, false),
            SpeechLidOutcome::Detected("ru".to_string(), 0.35)
        );
        // On force_decide while streaming pure noise (< 1.0s, prob < 0.40), keep waiting.
        assert_eq!(
            decide_speech_language("en", 0.15, 0.10, 4_000, None, Some("ru"), true, false),
            SpeechLidOutcome::WaitingMoreSpeech
        );
        // On force_decide with >= 1.0s speech and fallback_lang=None, still decides instead of stalling.
        assert_eq!(
            decide_speech_language("en", 0.25, 0.15, 16_000, None, None, true, false),
            SpeechLidOutcome::Detected("en".to_string(), 0.25)
        );
    }

    #[test]
    fn should_switch_active_lang_requires_confidence_or_streak() {
        let none: Option<String> = None;
        // Single moderate blip ignored.
        assert_eq!(
            should_switch_active_lang("ru", "en", 0.70, 0.20, 32_000, (&none, 0)),
            (false, None, 0)
        );
        // Instant switch on very high confidence and >= 2.0s speech.
        assert_eq!(
            should_switch_active_lang("ru", "en", 0.94, 0.04, 32_000, (&none, 0)),
            (true, None, 0)
        );
        // Strong switch (>= 0.82, >= 1.5s) requires 2 consecutive checks.
        let first = should_switch_active_lang("ru", "en", 0.85, 0.10, 24_000, (&none, 0));
        assert_eq!(first, (false, Some("en".to_string()), 1));
        let second = should_switch_active_lang("ru", "en", 0.85, 0.10, 24_000, (&first.1, first.2));
        assert_eq!(second, (true, None, 0));
    }

    #[test]
    fn parse_locale_lang_and_initial_stream_lang_priority() {
        assert_eq!(parse_locale_lang("ru_RU.UTF-8"), Some("ru".to_string()));
        assert_eq!(parse_locale_lang("en-US"), Some("en".to_string()));
        assert_eq!(parse_locale_lang("C.UTF-8"), None);
        assert_eq!(parse_locale_lang("POSIX"), None);

        let all = vec!["en".to_string(), "ru".to_string(), "uk".to_string()];
        assert_eq!(initial_stream_lang("ru", None, Some("en"), &all), "ru");
        assert_eq!(initial_stream_lang("RU", Some("en"), Some("uk"), &all), "ru");
        assert_eq!(initial_stream_lang("auto", Some("ru"), Some("en"), &all), "ru");
        assert_eq!(initial_stream_lang("auto", None, Some("ru"), &all), "ru");
        assert_eq!(initial_stream_lang("auto", None, None, &all), "en");

        let no_ru = vec!["en".to_string(), "uk".to_string()];
        assert_eq!(initial_stream_lang("ru", Some("ru"), Some("ru"), &no_ru), "en");
        assert_eq!(initial_stream_lang("uk", None, None, &no_ru), "uk");
    }
}
