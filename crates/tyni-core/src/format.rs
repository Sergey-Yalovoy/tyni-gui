use serde::{Deserialize, Serialize};
use tinyasr::Word;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct WordDto {
    pub text: String,
    pub start: f32,
    pub end: f32,
    pub join: bool,
}

impl From<&Word> for WordDto {
    fn from(w: &Word) -> Self {
        Self {
            text: w.text.clone(),
            start: w.start,
            end: w.end,
            join: w.join,
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
pub enum StreamEvent {
    Ready {
        lang: String,
    },
    Lang {
        lang: String,
        prob: f32,
    },
    Partial {
        open_text: String,
        tail_text: String,
        text: String,
    },
    Commit {
        text: String,
        words: Vec<WordDto>,
    },
    Replace {
        text: String,
        words: Vec<WordDto>,
    },
    Eou {
        at: f32,
        p: f32,
    },
    Final {
        text: String,
    },
    Error {
        message: String,
    },
}

/// Join word tokens honoring `join` flags and embedded paragraph/line breaks.
fn join_word_tokens<'a>(iter: impl Iterator<Item = (&'a str, bool)>) -> String {
    let mut out = String::new();
    for (text, join) in iter {
        if text.is_empty() {
            continue;
        }
        let needs_space = !out.is_empty()
            && !join
            && !out.ends_with('\n')
            && !out.ends_with(' ')
            && !text.starts_with('\n');
        if needs_space {
            out.push(' ');
        }
        out.push_str(text);
    }
    out
}

/// Join words honoring `word.join` and embedded paragraph/line breaks.
pub fn words_to_text(words: &[Word]) -> String {
    join_word_tokens(words.iter().map(|w| (w.text.as_str(), w.join)))
}

pub fn word_dtos_to_text(words: &[WordDto]) -> String {
    join_word_tokens(words.iter().map(|w| (w.text.as_str(), w.join)))
}

#[derive(Debug, Clone, PartialEq)]
struct Cue {
    start: f32,
    end: f32,
    text: String,
}

fn group_cues(words: &[WordDto]) -> Vec<Cue> {
    const MAX_CUE_WORDS: usize = 8;
    const MAX_CUE_SECS: f32 = 4.0;

    let mut cues = Vec::new();
    let mut buf: Vec<WordDto> = Vec::new();

    let flush = |buf: &mut Vec<WordDto>, cues: &mut Vec<Cue>| {
        if buf.is_empty() {
            return;
        }
        let start = buf.first().map(|w| w.start).unwrap_or(0.0).max(0.0);
        let end = buf
            .last()
            .map(|w| w.end)
            .unwrap_or(start + 0.5)
            .max(start + 0.1);
        let text = word_dtos_to_text(buf).trim().to_string();
        if !text.is_empty() {
            cues.push(Cue { start, end, text });
        }
        buf.clear();
    };

    for w in words {
        if w.text.trim().is_empty() {
            continue;
        }
        if let Some(first) = buf.first()
            && (buf.len() >= MAX_CUE_WORDS || (w.end - first.start) > MAX_CUE_SECS)
        {
            flush(&mut buf, &mut cues);
        }
        let ends_sentence = w.text.ends_with('.')
            || w.text.ends_with('!')
            || w.text.ends_with('?')
            || w.text.ends_with('\n');
        buf.push(w.clone());
        if ends_sentence {
            flush(&mut buf, &mut cues);
        }
    }
    flush(&mut buf, &mut cues);
    cues
}

fn fmt_ts(secs: f32, sep: char) -> String {
    let total_ms = (secs.max(0.0) * 1000.0).round() as u64;
    let ms = total_ms % 1000;
    let total_s = total_ms / 1000;
    let s = total_s % 60;
    let total_m = total_s / 60;
    let m = total_m % 60;
    let h = total_m / 60;
    format!("{h:02}:{m:02}:{s:02}{sep}{ms:03}")
}

pub fn words_to_srt(words: &[WordDto]) -> String {
    let cues = group_cues(words);
    let mut out = String::new();
    for (idx, cue) in cues.iter().enumerate() {
        out.push_str(&format!(
            "{}\n{} --> {}\n{}\n\n",
            idx + 1,
            fmt_ts(cue.start, ','),
            fmt_ts(cue.end, ','),
            cue.text
        ));
    }
    out
}

pub fn words_to_vtt(words: &[WordDto]) -> String {
    let cues = group_cues(words);
    let mut out = String::from("WEBVTT\n\n");
    for cue in cues {
        out.push_str(&format!(
            "{} --> {}\n{}\n\n",
            fmt_ts(cue.start, '.'),
            fmt_ts(cue.end, '.'),
            cue.text
        ));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn w(text: &str, start: f32, end: f32, join: bool) -> WordDto {
        WordDto {
            text: text.to_string(),
            start,
            end,
            join,
        }
    }

    #[test]
    fn joins_respecting_join_flag_and_newlines() {
        let words = vec![
            w("Привет,", 0.0, 0.4, false),
            w("мир!", 0.4, 0.8, false),
            w("\n", 0.8, 0.8, true),
            w("Но", 1.0, 1.2, false),
            w("-то", 1.2, 1.4, true),
        ];
        assert_eq!(word_dtos_to_text(&words), "Привет, мир!\nНо-то");
    }

    #[test]
    fn formats_srt_and_vtt() {
        let words = vec![
            w("Hello", 0.1, 0.4, false),
            w("world.", 0.45, 0.9, false),
            w("Second", 1.2, 1.5, false),
            w("line.", 1.55, 2.0, false),
        ];
        let srt = words_to_srt(&words);
        assert!(srt.contains("1\n00:00:00,100 --> 00:00:00,900\nHello world.\n"));
        assert!(srt.contains("2\n00:00:01,200 --> 00:00:02,000\nSecond line.\n"));

        let vtt = words_to_vtt(&words);
        assert!(vtt.starts_with("WEBVTT\n\n"));
        assert!(vtt.contains("00:00:00.100 --> 00:00:00.900\nHello world.\n"));
    }
}
