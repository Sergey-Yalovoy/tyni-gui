use std::convert::Infallible;
use std::net::SocketAddr;
use std::sync::Arc;
use std::time::Duration;

use anyhow::Result;
use axum::body::Bytes;
use axum::extract::ws::{Message, WebSocket, WebSocketUpgrade};
use axum::extract::{DefaultBodyLimit, Multipart, Request, State};
use axum::http::{HeaderMap, StatusCode, header};
use axum::middleware::{self, Next};
use axum::response::sse::{Event, KeepAlive, Sse};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{Json, Router};
use clap::Parser;
use futures_util::{SinkExt, StreamExt, stream};
use serde::{Deserialize, Serialize};
use serde_json::json;
use tokio::sync::mpsc;
use tyni_core::audio_decode::{bytes_to_f32_le, decode_bytes_to_f32};
use tyni_core::{
    AsrEngine, Config, StreamEvent, StreamInput, TranscribeOptions, render_transcription,
};

#[derive(Parser, Debug)]
#[command(name = "tynid", version, about = "tinyasr local daemon (OpenAI HTTP + WebSocket streaming)")]
struct Args {
    #[arg(long)]
    host: Option<String>,
    #[arg(long)]
    port: Option<u16>,
    #[arg(long, default_value_t = false)]
    no_auto_download: bool,
}

#[derive(Clone)]
struct AppState {
    engine: Arc<AsrEngine>,
    api_key: Option<String>,
    auto_download: bool,
}

#[derive(Debug, Deserialize)]
#[serde(tag = "type", rename_all = "snake_case")]
enum WsClientMessage {
    Start {
        #[serde(default)]
        lang: Option<String>,
        #[serde(default)]
        beam: Option<usize>,
        #[serde(default)]
        low_cpu: Option<bool>,
        #[serde(default)]
        exclude_langs: Option<Vec<String>>,
        #[serde(default)]
        prompt: Option<String>,
    },
    Finish,
}

#[derive(Debug, Serialize)]
struct HealthResponse {
    status: &'static str,
    version: &'static str,
    loaded: bool,
    loading: bool,
    langs: Vec<String>,
    error: Option<String>,
}

fn check_bearer_auth(headers: &HeaderMap, expected: Option<&str>) -> bool {
    let Some(secret) = expected else {
        return true;
    };
    let Some(val) = headers.get(header::AUTHORIZATION) else {
        return false;
    };
    let Ok(text) = val.to_str() else {
        return false;
    };
    text.strip_prefix("Bearer ")
        .map(|tok| tok.trim() == secret)
        .unwrap_or(false)
}

async fn auth_middleware(
    State(state): State<AppState>,
    req: Request,
    next: Next,
) -> Response {
    if check_bearer_auth(req.headers(), state.api_key.as_deref()) {
        next.run(req).await
    } else {
        (
            StatusCode::UNAUTHORIZED,
            Json(json!({"error": {"message": "Unauthorized", "type": "auth_error"}})),
        )
            .into_response()
    }
}

async fn health_handler(State(state): State<AppState>) -> Json<HealthResponse> {
    let h = state.engine.health();
    Json(HealthResponse {
        status: "ok",
        version: env!("CARGO_PKG_VERSION"),
        loaded: h.loaded,
        loading: h.loading,
        langs: h.langs,
        error: h.error,
    })
}

async fn models_handler(State(state): State<AppState>) -> Json<serde_json::Value> {
    let pack = state.engine.config().models.default_pack.clone();
    let h = state.engine.health();
    let data = vec![
        json!({
            "id": format!("tinyasr-{pack}"),
            "object": "model",
            "created": 0,
            "owned_by": "tinyasr",
            "loaded": h.loaded,
            "languages": h.langs,
        }),
        json!({
            "id": "whisper-1",
            "object": "model",
            "created": 0,
            "owned_by": "tinyasr-compat",
            "alias_for": format!("tinyasr-{pack}"),
        }),
    ];
    Json(json!({ "object": "list", "data": data }))
}

fn parse_exclude_langs(raw: &str) -> Vec<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return Vec::new();
    }
    let items: Vec<String> = if trimmed.starts_with('[') {
        serde_json::from_str::<Vec<String>>(trimmed).unwrap_or_default()
    } else {
        trimmed
            .split(|c: char| c == ',' || c == ';' || c.is_whitespace())
            .map(|s| s.to_string())
            .collect()
    };
    let mut out = Vec::new();
    for item in items {
        let norm = item.trim().to_lowercase();
        if !norm.is_empty() && !out.contains(&norm) {
            out.push(norm);
        }
    }
    out
}

struct TranscriptionUpload {
    bytes: Bytes,
    filename: Option<String>,
    language: Option<String>,
    prompt: Option<String>,
    exclude_langs: Option<Vec<String>>,
    response_format: String,
}

async fn parse_transcription_multipart(mut multipart: Multipart) -> Result<TranscriptionUpload, Response> {
    let mut audio_bytes: Option<Bytes> = None;
    let mut filename: Option<String> = None;
    let mut language: Option<String> = None;
    let mut prompt: Option<String> = None;
    let mut exclude_langs: Option<Vec<String>> = None;
    let mut response_format = "json".to_string();

    loop {
        let field = match multipart.next_field().await {
            Ok(Some(f)) => f,
            Ok(None) => break,
            Err(e) => {
                return Err((
                    e.status(),
                    Json(json!({"error": {"message": format!("multipart upload error: {e}")}})),
                )
                    .into_response());
            }
        };
        let name = field.name().unwrap_or_default().to_string();
        match name.as_str() {
            "file" => {
                filename = field.file_name().map(|s| s.to_string());
                match field.bytes().await {
                    Ok(b) => audio_bytes = Some(b),
                    Err(e) => {
                        return Err((
                            e.status(),
                            Json(json!({"error": {"message": format!("failed to read file field: {e}")}})),
                        )
                            .into_response());
                    }
                }
            }
            "language" => {
                if let Ok(t) = field.text().await {
                    let trimmed = t.trim().to_string();
                    if !trimmed.is_empty() {
                        language = Some(trimmed);
                    }
                }
            }
            "prompt" => {
                if let Ok(t) = field.text().await {
                    let trimmed = t.trim().to_string();
                    if !trimmed.is_empty() {
                        prompt = Some(trimmed);
                    }
                }
            }
            "exclude_langs" => {
                if let Ok(t) = field.text().await {
                    exclude_langs = Some(parse_exclude_langs(&t));
                }
            }
            "response_format" => {
                if let Ok(t) = field.text().await {
                    let trimmed = t.trim().to_lowercase();
                    if !trimmed.is_empty() {
                        response_format = trimmed;
                    }
                }
            }
            _ => {
                // Ignore extra OpenAI parameters (model, temperature, etc.) for compatibility.
            }
        }
    }

    let Some(bytes) = audio_bytes else {
        return Err((
            StatusCode::BAD_REQUEST,
            Json(json!({"error": {"message": "missing required multipart field 'file'"}})),
        )
            .into_response());
    };

    Ok(TranscriptionUpload {
        bytes,
        filename,
        language,
        prompt,
        exclude_langs,
        response_format,
    })
}

async fn transcriptions_handler(
    State(state): State<AppState>,
    multipart: Multipart,
) -> Response {
    let TranscriptionUpload {
        bytes,
        filename,
        language,
        prompt,
        exclude_langs,
        response_format,
    } = match parse_transcription_multipart(multipart).await {
        Ok(u) => u,
        Err(resp) => return resp,
    };

    let engine = Arc::clone(&state.engine);
    let resp_fmt = response_format.clone();
    let result = tokio::task::spawn_blocking(move || {
        let pcm = decode_bytes_to_f32(&bytes, filename.as_deref())?;
        drop(bytes);
        engine.transcribe_pcm_with_progress(
            &pcm,
            TranscribeOptions {
                lang: language.as_deref(),
                beam: None,
                prompt: prompt.as_deref(),
                exclude_langs: exclude_langs.as_deref(),
            },
            |_| true,
        )
    })
    .await;

    let tx = match result {
        Ok(Ok(r)) => r,
        Ok(Err(e)) => {
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({"error": {"message": e.to_string()}})),
            )
                .into_response();
        }
        Err(e) => {
            return (
                StatusCode::INTERNAL_SERVER_ERROR,
                Json(json!({"error": {"message": format!("transcription task panicked: {e}")}})),
            )
                .into_response();
        }
    };

    let (content_type, body) = render_transcription(&tx, &resp_fmt);
    (StatusCode::OK, [(header::CONTENT_TYPE, content_type)], body).into_response()
}

async fn transcriptions_stream_handler(
    State(state): State<AppState>,
    multipart: Multipart,
) -> Response {
    let TranscriptionUpload {
        bytes,
        filename,
        language,
        prompt,
        exclude_langs,
        response_format,
    } = match parse_transcription_multipart(multipart).await {
        Ok(u) => u,
        Err(resp) => return resp,
    };

    let (ev_tx, ev_rx) = mpsc::channel::<Result<Event, Infallible>>(64);
    let engine = Arc::clone(&state.engine);

    tokio::task::spawn_blocking(move || {
        let send_json = |payload: serde_json::Value| -> bool {
            ev_tx
                .blocking_send(Ok(Event::default().data(payload.to_string())))
                .is_ok()
        };

        if !send_json(json!({"type": "decoding"})) {
            return;
        }

        let pcm = match decode_bytes_to_f32(&bytes, filename.as_deref()) {
            Ok(p) => p,
            Err(e) => {
                let _ = send_json(json!({"type": "error", "message": e.to_string()}));
                return;
            }
        };
        drop(bytes);

        let opts = TranscribeOptions {
            lang: language.as_deref(),
            beam: None,
            prompt: prompt.as_deref(),
            exclude_langs: exclude_langs.as_deref(),
        };

        let res = engine.transcribe_pcm_with_progress(&pcm, opts, |p| {
            send_json(json!({
                "type": "progress",
                "position": p.position,
                "duration": p.duration,
                "fraction": p.fraction,
                "lang": p.lang,
            }))
        });

        match res {
            Ok(tx) => {
                let (_, content) = render_transcription(&tx, &response_format);
                let _ = send_json(json!({
                    "type": "result",
                    "lang": tx.lang,
                    "duration": tx.duration,
                    "format": response_format,
                    "content": content,
                    "text": tx.text,
                }));
            }
            Err(e) => {
                let _ = send_json(json!({"type": "error", "message": e.to_string()}));
            }
        }
    });

    let event_stream = stream::unfold(ev_rx, |mut rx| async move {
        rx.recv().await.map(|item| (item, rx))
    });

    let mut resp = Sse::new(event_stream)
        .keep_alive(KeepAlive::new().interval(Duration::from_secs(10)).text("ping"))
        .into_response();
    resp.headers_mut().insert(
        header::CONTENT_TYPE,
        header::HeaderValue::from_static("text/event-stream; charset=utf-8"),
    );
    resp
}

async fn ws_stream_handler(
    ws: WebSocketUpgrade,
    State(state): State<AppState>,
) -> impl IntoResponse {
    ws.on_upgrade(move |socket| handle_ws_socket(socket, state))
}

async fn handle_ws_socket(socket: WebSocket, state: AppState) {
    let (mut ws_tx, mut ws_rx) = socket.split();

    let (out_async_tx, mut out_async_rx) = mpsc::channel::<StreamEvent>(128);
    let writer_task = tokio::spawn(async move {
        while let Some(ev) = out_async_rx.recv().await {
            if let Ok(payload) = serde_json::to_string(&ev)
                && ws_tx.send(Message::Text(payload.into())).await.is_err()
            {
                break;
            }
        }
    });

    let mut session_in_tx: Option<std::sync::mpsc::Sender<StreamInput>> = None;
    let mut forward_task: Option<tokio::task::JoinHandle<()>> = None;

    let ensure_session = |lang: Option<String>,
                          beam: Option<usize>,
                          low_cpu: Option<bool>,
                          exclude_langs: Option<Vec<String>>,
                          prompt: Option<String>,
                          state: &AppState,
                          out_async_tx: &mpsc::Sender<StreamEvent>| {
        match state.engine.spawn_stream_session(lang, beam, low_cpu, exclude_langs, prompt) {
            Ok((in_tx, ev_rx)) => {
                let out_clone = out_async_tx.clone();
                let handle = tokio::task::spawn_blocking(move || {
                    while let Ok(ev) = ev_rx.recv() {
                        if out_clone.blocking_send(ev).is_err() {
                            break;
                        }
                    }
                });
                Ok((in_tx, handle))
            }
            Err(err) => Err(err),
        }
    };

    while let Some(Ok(msg)) = ws_rx.next().await {
        match msg {
            Message::Text(text) => {
                match serde_json::from_str::<WsClientMessage>(&text) {
                    Ok(WsClientMessage::Start {
                        lang,
                        beam,
                        low_cpu,
                        exclude_langs,
                        prompt,
                    }) => {
                        if session_in_tx.is_some() {
                            continue;
                        }
                        match ensure_session(lang, beam, low_cpu, exclude_langs, prompt, &state, &out_async_tx) {
                            Ok((tx, handle)) => {
                                session_in_tx = Some(tx);
                                forward_task = Some(handle);
                            }
                            Err(err) => {
                                let _ = out_async_tx
                                    .send(StreamEvent::Error {
                                        message: err.to_string(),
                                    })
                                    .await;
                                break;
                            }
                        }
                    }
                    Ok(WsClientMessage::Finish) => {
                        if let Some(tx) = session_in_tx.take() {
                            let _ = tx.send(StreamInput::Finish);
                        }
                        break;
                    }
                    Err(e) => {
                        let _ = out_async_tx
                            .send(StreamEvent::Error {
                                message: format!("invalid JSON control message: {e}"),
                            })
                            .await;
                    }
                }
            }
            Message::Binary(bytes) => {
                if session_in_tx.is_none() {
                    match ensure_session(None, None, None, None, None, &state, &out_async_tx) {
                        Ok((tx, handle)) => {
                            session_in_tx = Some(tx);
                            forward_task = Some(handle);
                        }
                        Err(err) => {
                            let _ = out_async_tx
                                .send(StreamEvent::Error {
                                    message: err.to_string(),
                                })
                                .await;
                            break;
                        }
                    }
                }
                if let Some(tx) = session_in_tx.as_ref() {
                    let samples = bytes_to_f32_le(&bytes);
                    if !samples.is_empty() && tx.send(StreamInput::Audio(samples)).is_err() {
                        break;
                    }
                }
            }
            Message::Close(_) => {
                break;
            }
            Message::Ping(_) | Message::Pong(_) => {}
        }
    }

    if let Some(tx) = session_in_tx.take() {
        let _ = tx.send(StreamInput::Finish);
    }
    if let Some(handle) = forward_task {
        let _ = handle.await;
    }
    drop(out_async_tx);
    let _ = writer_task.await;
}

fn build_router(state: AppState) -> Router {
    let protected = Router::new()
        .route("/v1/models", get(models_handler))
        .route(
            "/v1/audio/transcriptions",
            post(transcriptions_handler).layer(DefaultBodyLimit::max(256 * 1024 * 1024)),
        )
        .route(
            "/v1/audio/transcriptions/stream",
            post(transcriptions_stream_handler).layer(DefaultBodyLimit::max(256 * 1024 * 1024)),
        )
        .route("/ws/stream", get(ws_stream_handler))
        .layer(middleware::from_fn_with_state(state.clone(), auth_middleware));

    Router::new()
        .route("/health", get(health_handler))
        .merge(protected)
        .with_state(state)
}

#[tokio::main]
async fn main() -> Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "tynid=info,tyni_core=info".into()),
        )
        .init();

    let args = Args::parse();
    let mut cfg = Config::load()?;
    if let Some(h) = args.host {
        cfg.server.host = h;
    }
    if let Some(p) = args.port {
        cfg.server.port = p;
    }

    let api_key = cfg.normalized_api_key().map(|s| s.to_string());
    let addr: SocketAddr = format!("{}:{}", cfg.server.host, cfg.server.port).parse()?;
    let auto_download = !args.no_auto_download;
    let engine = Arc::new(AsrEngine::with_auto_download(cfg, auto_download));

    let state = AppState {
        engine: Arc::clone(&engine),
        api_key,
        auto_download,
    };

    // Warm up models in the background so /health responds immediately.
    {
        let warm_engine = Arc::clone(&engine);
        let auto_dl = state.auto_download;
        tokio::task::spawn_blocking(move || {
            if let Err(err) = warm_engine.ensure_loaded(auto_dl) {
                tracing::error!(error = %err, "failed to warm up tinyasr models");
            }
        });
    }

    // Optional idle unload watcher.
    {
        let idle_engine = Arc::clone(&engine);
        tokio::spawn(async move {
            let mut interval = tokio::time::interval(Duration::from_secs(30));
            loop {
                interval.tick().await;
                idle_engine.unload_if_idle();
            }
        });
    }

    let app = build_router(state);
    let listener = tokio::net::TcpListener::bind(addr).await?;
    tracing::info!(%addr, "tynid listening");
    axum::serve(listener, app).await?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::http::HeaderValue;
    use tyni_core::{TranscriptionResult, WordDto};

    #[test]
    fn bearer_auth_checks() {
        let mut headers = HeaderMap::new();
        assert!(check_bearer_auth(&headers, None));
        assert!(!check_bearer_auth(&headers, Some("tok")));
        headers.insert(header::AUTHORIZATION, HeaderValue::from_static("Bearer wrong"));
        assert!(!check_bearer_auth(&headers, Some("tok")));
        headers.insert(header::AUTHORIZATION, HeaderValue::from_static("Bearer tok"));
        assert!(check_bearer_auth(&headers, Some("tok")));
    }

    #[test]
    fn render_transcription_all_formats() {
        let tx = TranscriptionResult {
            lang: "en".to_string(),
            duration: 2.0,
            text: "Hello world.".to_string(),
            words: vec![
                WordDto {
                    text: "Hello".to_string(),
                    start: 0.1,
                    end: 0.5,
                    join: false,
                },
                WordDto {
                    text: "world.".to_string(),
                    start: 0.6,
                    end: 1.2,
                    join: false,
                },
            ],
        };

        let (ct_json, body_json) = render_transcription(&tx, "json");
        assert_eq!(ct_json, "application/json");
        let val_json: serde_json::Value = serde_json::from_str(&body_json).unwrap();
        assert_eq!(val_json["text"], "Hello world.");

        let (ct_text, body_text) = render_transcription(&tx, "text");
        assert_eq!(ct_text, "text/plain; charset=utf-8");
        assert_eq!(body_text, "Hello world.");

        let (ct_srt, body_srt) = render_transcription(&tx, "srt");
        assert_eq!(ct_srt, "application/x-subrip; charset=utf-8");
        assert!(body_srt.contains("00:00:00,100 --> 00:00:01,200\nHello world.\n"));

        let (ct_vtt, body_vtt) = render_transcription(&tx, "vtt");
        assert_eq!(ct_vtt, "text/vtt; charset=utf-8");
        assert!(body_vtt.starts_with("WEBVTT\n\n"));
        assert!(body_vtt.contains("00:00:00.100 --> 00:00:01.200\nHello world.\n"));

        let (ct_vj, body_vj) = render_transcription(&tx, "verbose_json");
        assert_eq!(ct_vj, "application/json");
        let val_vj: serde_json::Value = serde_json::from_str(&body_vj).unwrap();
        assert_eq!(val_vj["task"], "transcribe");
        assert_eq!(val_vj["language"], "en");
        assert_eq!(val_vj["duration"], 2.0);
        assert_eq!(val_vj["text"], "Hello world.");
        assert_eq!(val_vj["words"].as_array().unwrap().len(), 2);
        assert_eq!(val_vj["words"][0]["word"], "Hello");
        assert_eq!(val_vj["words"][0]["join"], false);
    }

    #[tokio::test]
    async fn malformed_multipart_returns_real_error_not_missing_file() {
        let state = AppState {
            engine: Arc::new(AsrEngine::with_auto_download(Config::default(), false)),
            api_key: None,
            auto_download: false,
        };
        let app = build_router(state);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });

        let body = "--bnd\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.wav\"\r\n\r\nabc";
        let mut stream = tokio::net::TcpStream::connect(addr).await.unwrap();
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let req = format!(
            "POST /v1/audio/transcriptions HTTP/1.1\r\nHost: {addr}\r\nContent-Type: multipart/form-data; boundary=bnd\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        );
        stream.write_all(req.as_bytes()).await.unwrap();
        let mut resp = String::new();
        stream.read_to_string(&mut resp).await.unwrap();
        assert!(resp.contains("multipart upload error") || resp.contains("failed to read file field"), "unexpected response: {resp}");
        assert!(!resp.contains("missing required multipart field"), "swallowed error: {resp}");

        server.abort();
    }

    #[test]
    fn parse_exclude_langs_formats() {
        assert!(parse_exclude_langs("   ").is_empty());
        assert_eq!(parse_exclude_langs("uk, EN; uk"), vec!["uk", "en"]);
        assert_eq!(parse_exclude_langs(r#"["uk", " EN ", "uk"]"#), vec!["uk", "en"]);
    }

    #[tokio::test]
    async fn stream_endpoint_requires_bearer_auth_when_configured() {
        let state = AppState {
            engine: Arc::new(AsrEngine::new(Config::default())),
            api_key: Some("secret-token".to_string()),
            auto_download: false,
        };
        let app = build_router(state);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let _ = axum::serve(listener, app).await;
        });

        let mut stream = tokio::net::TcpStream::connect(addr).await.unwrap();
        use tokio::io::{AsyncReadExt, AsyncWriteExt};
        let req = format!(
            "POST /v1/audio/transcriptions/stream HTTP/1.1\r\nHost: {addr}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        );
        stream.write_all(req.as_bytes()).await.unwrap();
        let mut resp = String::new();
        stream.read_to_string(&mut resp).await.unwrap();
        assert!(resp.starts_with("HTTP/1.1 401"), "unexpected response: {resp}");

        server.abort();
    }
}
