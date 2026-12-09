use std::{path::Path, process::Stdio, time::Duration};

use axum::{
    body::to_bytes,
    extract::Request,
    http::{StatusCode, header},
    response::{IntoResponse, Response},
};
use tokio::{
    io::{AsyncReadExt, AsyncWriteExt},
    process::Command,
    sync::Semaphore,
    time::timeout,
};

use crate::{standard_headers, upstream::read_json};

static READERS: Semaphore = Semaphore::const_new(1);
const RESPONSE_LIMIT: u64 = 16 * 1024 * 1024;

pub(crate) async fn respond(private: &Path, request: Request) -> Response {
    let mut response = match browse(private, request).await {
        Ok(bytes) => ([(header::CONTENT_TYPE, "application/json")], bytes).into_response(),
        Err(status) => status.into_response(),
    };
    standard_headers(&mut response);
    response
}

async fn browse(private: &Path, request: Request) -> Result<Vec<u8>, StatusCode> {
    if request
        .headers()
        .get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        != Some("application/json")
    {
        return Err(StatusCode::UNSUPPORTED_MEDIA_TYPE);
    }
    let path = private.join("backup-browser-command.json");
    if !path.is_file() {
        return Err(StatusCode::NOT_FOUND);
    }
    let argv: Vec<String> = read_json(&path)
        .await
        .map_err(|_| StatusCode::SERVICE_UNAVAILABLE)?;
    let (program, args) = argv.split_first().ok_or(StatusCode::SERVICE_UNAVAILABLE)?;
    let body = to_bytes(request.into_body(), 16 * 1024)
        .await
        .map_err(|_| StatusCode::PAYLOAD_TOO_LARGE)?;
    let object: serde_json::Value =
        serde_json::from_slice(&body).map_err(|_| StatusCode::BAD_REQUEST)?;
    if !object.is_object() {
        return Err(StatusCode::BAD_REQUEST);
    }
    let _permit = READERS
        .try_acquire()
        .map_err(|_| StatusCode::TOO_MANY_REQUESTS)?;
    timeout(Duration::from_secs(110), async {
        let mut child = Command::new(program)
            .args(args)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .kill_on_drop(true)
            .spawn()
            .map_err(|_| StatusCode::BAD_GATEWAY)?;
        let mut input = child.stdin.take().ok_or(StatusCode::BAD_GATEWAY)?;
        input
            .write_all(object.to_string().as_bytes())
            .await
            .map_err(|_| StatusCode::BAD_GATEWAY)?;
        input
            .write_all(b"\n")
            .await
            .map_err(|_| StatusCode::BAD_GATEWAY)?;
        drop(input);
        let mut data = Vec::new();
        child
            .stdout
            .take()
            .ok_or(StatusCode::BAD_GATEWAY)?
            .take(RESPONSE_LIMIT + 1)
            .read_to_end(&mut data)
            .await
            .map_err(|_| StatusCode::BAD_GATEWAY)?;
        if data.len() as u64 > RESPONSE_LIMIT || !child.wait().await.is_ok_and(|s| s.success()) {
            return Err(StatusCode::BAD_GATEWAY);
        }
        Ok(data)
    })
    .await
    .map_err(|_| StatusCode::GATEWAY_TIMEOUT)?
}
