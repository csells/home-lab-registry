use std::{path::Path, process::Stdio, time::Duration};

use axum::{
    body::{Body, to_bytes},
    extract::Request,
    http::{StatusCode, header},
    response::{IntoResponse, Response},
};
use tokio::{
    io::{AsyncReadExt, AsyncSeekExt, AsyncWriteExt},
    process::Command,
    sync::Semaphore,
    time::timeout,
};

use crate::{standard_headers, upstream::read_json};

static READERS: Semaphore = Semaphore::const_new(1);
static DOWNLOADS: Semaphore = Semaphore::const_new(1);
const RESPONSE_LIMIT: u64 = 16 * 1024 * 1024;

pub(crate) async fn respond(private: &Path, request: Request) -> Response {
    let mut response = match browse(private, request).await {
        Ok(response) => response,
        Err(status) => status.into_response(),
    };
    standard_headers(&mut response);
    response
}

async fn browse(private: &Path, request: Request) -> Result<Response, StatusCode> {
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
    let download = request.uri().path() == "/api/backups/session";
    let body = to_bytes(request.into_body(), 16 * 1024)
        .await
        .map_err(|_| StatusCode::PAYLOAD_TOO_LARGE)?;
    let mut object: serde_json::Value =
        serde_json::from_slice(&body).map_err(|_| StatusCode::BAD_REQUEST)?;
    if !object.is_object() {
        return Err(StatusCode::BAD_REQUEST);
    }
    let pin = if download {
        let pin = object["pin"]
            .as_str()
            .ok_or(StatusCode::BAD_REQUEST)?
            .to_owned();
        if pin.len() != 64
            || !pin
                .bytes()
                .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase())
            || object["path"].as_str().is_none_or(|v| !v.starts_with('/'))
            || object["collection"].as_str().is_none_or(str::is_empty)
        {
            return Err(StatusCode::BAD_REQUEST);
        }
        object = serde_json::json!({"op":"collection-read","path":object["path"],"collection":object["collection"],"pin":pin});
        Some(pin)
    } else {
        if matches!(
            object["op"].as_str(),
            Some("collection-read" | "read-session-member")
        ) {
            return Err(StatusCode::BAD_REQUEST);
        }
        None
    };
    let permit = (if download { &DOWNLOADS } else { &READERS })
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
        if let Some(pin) = pin {
            // A client receives bytes only after the complete helper output matches the pin.
            let mut file = tokio::fs::File::from_std(
                tempfile::tempfile().map_err(|_| StatusCode::INSUFFICIENT_STORAGE)?,
            );
            let mut stdout = child.stdout.take().ok_or(StatusCode::BAD_GATEWAY)?;
            let mut digest = ring::digest::Context::new(&ring::digest::SHA256);
            let mut buf = vec![0; 64 * 1024];
            let mut size = 0u64;
            loop {
                let n = stdout
                    .read(&mut buf)
                    .await
                    .map_err(|_| StatusCode::BAD_GATEWAY)?;
                if n == 0 {
                    break;
                }
                digest.update(&buf[..n]);
                file.write_all(&buf[..n])
                    .await
                    .map_err(|_| StatusCode::INSUFFICIENT_STORAGE)?;
                size += n as u64;
            }
            let actual: String = digest
                .finish()
                .as_ref()
                .iter()
                .map(|b| format!("{b:02x}"))
                .collect();
            if !child.wait().await.is_ok_and(|s| s.success()) || actual != pin {
                return Err(StatusCode::BAD_GATEWAY);
            }
            file.rewind()
                .await
                .map_err(|_| StatusCode::INTERNAL_SERVER_ERROR)?;
            let stream = async_stream::stream! {
                let _permit = permit;
                loop {
                    match file.read(&mut buf).await {
                        Ok(0) => break,
                        Ok(n) => yield Ok(buf[..n].to_vec()),
                        Err(e) => { yield Err(e); break }
                    }
                }
            };
            return Response::builder()
                .header(header::CONTENT_TYPE, "application/octet-stream")
                .header(header::CONTENT_DISPOSITION, "attachment")
                .header(header::CACHE_CONTROL, "no-store")
                .header(header::CONTENT_LENGTH, size)
                .body(Body::from_stream(stream))
                .map_err(|_| StatusCode::INTERNAL_SERVER_ERROR);
        }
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
        let mut response = ([(header::CONTENT_TYPE, "application/json")], data).into_response();
        if object["op"] == "collection-search" {
            response
                .headers_mut()
                .insert("x-session-read", "1".parse().unwrap());
        }
        Ok(response)
    })
    .await
    .map_err(|_| StatusCode::GATEWAY_TIMEOUT)?
}
