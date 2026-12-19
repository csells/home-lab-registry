use std::{
    collections::{BTreeMap, BTreeSet},
    error::Error,
    net::{IpAddr, SocketAddr},
    path::PathBuf,
    sync::Arc,
    time::Duration,
};

use axum::{
    Json, Router,
    body::{Body, to_bytes},
    extract::State,
    http::{Method, Request, StatusCode, header},
    response::{IntoResponse, Response},
    routing::any,
};
use axum_server::{Handle, tls_rustls::RustlsConfig};
use rustls::pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject};
use serde_json::{Value, json};
use subtle::ConstantTimeEq;
use tokio::sync::Mutex;

use crate::{
    Controller, Provider, Rejected,
    tokens::{hash, valid_token},
};

#[derive(Clone, Copy, Debug, Eq, Ord, PartialEq, PartialOrd)]
pub enum RouteRole {
    Task,
    Review,
    Reservation,
    Issuer,
    Delegation,
}

impl RouteRole {
    pub fn for_path(parts: &[&str]) -> Self {
        match parts {
            ["v1", "lease-review"] => Self::Review,
            ["v1", "capacity-reservations", ..] => Self::Reservation,
            ["v1", "task-credentials"] => Self::Issuer,
            ["v1", "delegated-renewal", _] => Self::Delegation,
            _ => Self::Task,
        }
    }
}

#[derive(Clone)]
pub struct Credentials(BTreeMap<RouteRole, Vec<(String, String)>>);

fn invalid_configuration() -> Rejected {
    Rejected::new(
        "configuration_invalid",
        "Check allocator listener and dedicated credential configuration.",
        503,
    )
}

impl Credentials {
    pub fn read(settings: &Value) -> Result<Self, Rejected> {
        let mut credentials: BTreeMap<_, Vec<_>> = BTreeMap::new();
        let mut unique = BTreeSet::new();
        let mut register = |role, principal: &str, path: &Value| {
            if !valid_token(principal, 1, 64) {
                return Err(invalid_configuration());
            }
            let path = path.as_str().ok_or_else(invalid_configuration)?;
            let token = std::fs::read_to_string(path).map_err(|_| invalid_configuration())?;
            if !valid_token(token.trim(), 32, 128) {
                return Err(invalid_configuration());
            }
            let digest = hash(token.trim());
            if !unique.insert(digest.clone()) {
                return Err(invalid_configuration());
            }
            credentials
                .entry(role)
                .or_default()
                .push((principal.to_owned(), digest));
            Ok(())
        };
        for (role, key) in [
            (RouteRole::Task, "client_tokens"),
            (RouteRole::Reservation, "reservation_tokens"),
            (RouteRole::Issuer, "task_issuer_tokens"),
        ] {
            if let Some(map) = settings.get(key) {
                for (owner, token) in map.as_object().ok_or_else(invalid_configuration)? {
                    register(role, owner, token)?;
                }
            }
        }
        let review = &settings["review_token_file"];
        if !review.is_null() {
            register(RouteRole::Review, "worker", review)?;
        }
        if !credentials.contains_key(&RouteRole::Task) {
            return Err(invalid_configuration());
        }
        Ok(Self(credentials))
    }

    fn authorize(&self, role: RouteRole, secret: &str) -> Option<String> {
        let digest = hash(secret);
        let mut authorized = None;
        for (principal, expected) in self.0.get(&role)? {
            if bool::from(digest.as_bytes().ct_eq(expected.as_bytes())) {
                authorized = Some(principal.clone());
            }
        }
        authorized
    }
}

pub fn task_contract() -> Value {
    let text = json!({"type":"string","minLength":1});
    let short = json!({"type":"string","minLength":1,"maxLength":128});
    let positive = json!({"type":"integer","minimum":1});
    let duration = json!({"type":"integer","minimum":1,"maximum":31536000});
    json!({
        "api_version":1,
        "schema_dialect":"https://json-schema.org/draft/2020-12/schema",
        "capabilities":"/v1/capabilities",
        "operations":{
            "acquire":{"method":"POST","path":"/v1/leases","body_schema":"acquire"},
            "list":{"method":"GET","path":"/v1/leases"},
            "inspect":{"method":"GET","path":"/v1/leases/{id}"},
            "authorize_dependency":{"method":"GET","path":"/v1/leases/{id}/dependencies/{name}"},
            "renew":{"method":"POST","path":"/v1/leases/{id}/renew","body_schema":"renew"},
            "grow_disk":{"method":"POST","path":"/v1/leases/{id}/resize","body_schema":"grow_disk"},
            "release":{"method":"POST","path":"/v1/leases/{id}/release","body_schema":"release"},
            "console":{"method":"POST","path":"/v1/leases/{id}/console"},
            "register_image":{"method":"POST","path":"/v1/images","body_schema":"register_image"},
            "upload_image":{"method":"PUT","path":"/v1/images/{name}/content",
                "content_type":"application/octet-stream"},
            "list_images":{"method":"GET","path":"/v1/images"},
            "inspect_image":{"method":"GET","path":"/v1/images/{name}"},
            "retire_image":{"method":"POST","path":"/v1/images/{name}/retire"}
        },
        "schemas":{
            "acquire":{"type":"object","required":["task","request_key","seconds","ssh_public_key"],
                "properties":{"task":short,"request_key":short,"seconds":duration,"ssh_public_key":text,
                    "recipe":text,"reclaim_on_expiry":{"const":true},
                    "image":{"type":"string","pattern":"^([a-z0-9][a-z0-9.-]{0,63}|sha256:[0-9a-f]{64})$"},
                    "requirements":{"type":"object","additionalProperties":false,"properties":{
                        "memory_mib":positive,"disk_mib":positive,"vcpus":positive,
                        "gpu":text,"os":text,"architecture":text,"distribution":text,
                        "console":{"const":true},
                        "dependencies":{"type":"array","uniqueItems":true,"maxItems":16,
                            "items":{"type":"string","pattern":"^[a-z][a-z0-9-]{0,63}$"}}
                    }}
                }
            },
            "renew":{"type":"object","required":["seconds"],"properties":{"seconds":duration}},
            "grow_disk":{"type":"object","required":["disk_mib"],"additionalProperties":false,
                "properties":{"disk_mib":{"type":"integer","minimum":1024,"multipleOf":1024}}},
            "release":{"type":"object"},
            "register_image":{"type":"object","required":["name","sha256","readiness"],
                "additionalProperties":false,"properties":{
                    "name":{"type":"string","pattern":"^[a-z0-9][a-z0-9.-]{0,63}$"},
                    "sha256":{"type":"string","pattern":"^[0-9a-f]{64}$"},
                    "readiness":{"enum":["ssh","console"]},
                    "display":{"enum":["serial0","std","virtio"]},
                    "url":{"type":"string","pattern":"^https://"},
                    "provenance":{"type":"object"}}}
        }
    })
}

#[derive(Clone)]
struct HttpState {
    credentials: Arc<Credentials>,
    controller: Option<Arc<Mutex<Controller>>>,
}

pub fn router(credentials: Credentials, controller: Option<Arc<Mutex<Controller>>>) -> Router {
    Router::new().fallback(any(handler)).with_state(HttpState {
        credentials: Arc::new(credentials),
        controller,
    })
}

fn answer(status: StatusCode, data: Value) -> Response {
    (status, [(header::CACHE_CONTROL, "no-store")], Json(data)).into_response()
}

fn reject(error: Rejected) -> Response {
    let status = StatusCode::from_u16(error.status()).unwrap_or(StatusCode::INTERNAL_SERVER_ERROR);
    answer(status, json!({"code":error.code(),"reason":error.reason()}))
}

fn invalid_body() -> Rejected {
    Rejected::new(
        "invalid_body",
        "Provide a JSON object up to 4096 bytes.",
        400,
    )
}

fn unavailable() -> Response {
    answer(
        StatusCode::SERVICE_UNAVAILABLE,
        json!({"code":"ledger_unavailable"}),
    )
}

fn unauthorized() -> Response {
    answer(StatusCode::UNAUTHORIZED, json!({"code":"unauthorized"}))
}

fn method_not_allowed() -> Response {
    answer(
        StatusCode::METHOD_NOT_ALLOWED,
        json!({"code":"method_not_allowed"}),
    )
}

async fn body(request: Request<Body>) -> Result<Value, Rejected> {
    const MAX: usize = 4096;
    let length = request
        .headers()
        .get(header::CONTENT_LENGTH)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.parse::<usize>().ok())
        .filter(|length| (1..=MAX).contains(length))
        .ok_or_else(invalid_body)?;
    let bytes = tokio::time::timeout(Duration::from_secs(4), to_bytes(request.into_body(), MAX))
        .await
        .map_err(|_| invalid_body())?
        .map_err(|_| invalid_body())?;
    if bytes.len() != length {
        return Err(invalid_body());
    }
    let value = serde_json::from_slice::<Value>(&bytes)
        .map_err(|_| Rejected::new("invalid_body", "Provide valid JSON.", 400))?;
    if !value.is_object() {
        return Err(Rejected::new("invalid_body", "Provide a JSON object.", 400));
    }
    Ok(value)
}

fn review_query(query: &str) -> Option<(Option<String>, String)> {
    let mut before = None;
    let mut scope = None;
    for (key, value) in form_urlencoded::parse(query.as_bytes()) {
        match key.as_ref() {
            "before" if before.is_none() => before = Some(value.into_owned()),
            "scope" if scope.is_none() => scope = Some(value.into_owned()),
            _ => return None,
        }
    }
    let scope = scope.unwrap_or_else(|| "all".to_owned());
    if scope == "inventory" && before.is_some() {
        return None;
    }
    Some((before, scope))
}

async fn handler(State(state): State<HttpState>, request: Request<Body>) -> Response {
    let method = request.method().clone();
    let path = request.uri().path().to_owned();
    let parts: Vec<_> = path.trim_matches('/').split('/').collect();
    let query = request.uri().query().unwrap_or("").to_owned();
    let role = RouteRole::for_path(&parts);
    let mut headers = request.headers().get_all(header::AUTHORIZATION).iter();
    let secret = headers
        .next()
        .and_then(|header| header.to_str().ok())
        .and_then(|header| header.strip_prefix("Bearer "))
        .unwrap_or("")
        .to_owned();
    if headers.next().is_some() {
        return unauthorized();
    }
    let owner = state.credentials.authorize(role, &secret);
    let mut temporary = false;
    let access = match (role, owner) {
        (RouteRole::Delegation, _) if method == Method::POST => secret.clone(),
        (_, Some(owner)) => owner,
        (RouteRole::Task, None) if valid_token(&secret, 43, 43) => {
            let Some(controller) = &state.controller else {
                return unauthorized();
            };
            match controller.lock().await.task_token(&secret) {
                Ok(Some(owner)) => {
                    temporary = true;
                    owner
                }
                Ok(None) => return unauthorized(),
                Err(error) => return reject(error),
            }
        }
        _ => return unauthorized(),
    };
    if method == Method::PUT
        && role == RouteRole::Task
        && let ["v1", "images", name, "content"] = parts.as_slice()
    {
        let Some(controller) = state.controller else {
            return unavailable();
        };
        let name = (*name).to_owned();
        return match upload(controller, temporary.then_some(secret), access, name, request).await {
            Ok(value) => answer(StatusCode::OK, value),
            Err(error) => reject(error),
        };
    }
    if !matches!(method, Method::GET | Method::POST)
        || role == RouteRole::Review && method != Method::GET
    {
        return method_not_allowed();
    }
    if method == Method::GET && parts == ["v1", "contract"] {
        return answer(StatusCode::OK, task_contract());
    }
    let data = if method == Method::POST {
        match body(request).await {
            Ok(data) => data,
            Err(error) => return reject(error),
        }
    } else {
        json!({})
    };
    let Some(controller) = state.controller else {
        return unavailable();
    };
    let mut controller = controller.lock_owned().await;
    tokio::task::spawn_blocking(move || {
        if temporary {
            match controller.task_token(&secret) {
                Ok(Some(owner)) if owner == access => {}
                Ok(_) => return unauthorized(),
                Err(error) => return reject(error),
            }
        }
        let parts: Vec<_> = path.trim_matches('/').split('/').collect();
        dispatch(&mut controller, method, &parts, &query, &access, &data)
    })
    .await
    .unwrap_or_else(|_| unavailable())
}

/// Streams an image upload into the store without holding the controller,
/// hashing as it goes; the registration's SHA-256 decides whether it stays.
async fn upload(
    controller: Arc<Mutex<Controller>>,
    temporary: Option<String>,
    owner: String,
    name: String,
    request: Request<Body>,
) -> Result<Value, Rejected> {
    use http_body_util::BodyExt;

    let reauthorize = |controller: &mut Controller| -> Result<(), Rejected> {
        if let Some(secret) = &temporary
            && controller.task_token(secret)?.as_deref() != Some(owner.as_str())
        {
            return Err(Rejected::new("unauthorized", "The task credential is no longer valid.", 401));
        }
        Ok(())
    };
    let (part, limit, _) = {
        let mut held = controller.lock().await;
        reauthorize(&mut held)?;
        tokio::task::block_in_place(|| held.begin_upload(&owner, &name))?
    };
    let too_large = || {
        Rejected::new(
            "image_storage_exhausted",
            format!("The image is larger than the {limit} bytes available in the image store."),
            413,
        )
    };
    if request
        .headers()
        .get(header::CONTENT_LENGTH)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.parse::<u64>().ok())
        .is_some_and(|length| length > limit)
    {
        return Err(too_large());
    }
    let failed = || Rejected::new("image_store_failed", "The image could not be stored.", 503);
    let mut file = std::fs::File::create(&part).map_err(|_| failed())?;
    let mut context = ring::digest::Context::new(&ring::digest::SHA256);
    let mut size = 0u64;
    let mut body = request.into_body();
    let outcome = loop {
        let frame = match tokio::time::timeout(Duration::from_secs(120), body.frame()).await {
            Err(_) | Ok(Some(Err(_))) => {
                break Err(Rejected::new("image_upload_incomplete", "The upload stopped before it finished.", 400));
            }
            Ok(None) => break Ok(()),
            Ok(Some(Ok(frame))) => frame,
        };
        let Ok(data) = frame.into_data() else { continue };
        size += data.len() as u64;
        if size > limit {
            break Err(too_large());
        }
        context.update(&data);
        if let Err(error) = tokio::task::block_in_place(|| crate::capacity::write_image_chunk(&mut file, &part, &data)) {
            break Err(error);
        }
    };
    let outcome = outcome.and_then(|()| tokio::task::block_in_place(|| file.sync_all()).map_err(|_| failed()));
    drop(file);
    if let Err(error) = outcome {
        let _ = std::fs::remove_file(&part);
        return Err(error);
    }
    let digest: String = context.finish().as_ref().iter().map(|byte| format!("{byte:02x}")).collect();
    let mut held = controller.lock().await;
    let result = reauthorize(&mut held)
        .and_then(|()| tokio::task::block_in_place(|| held.finish_upload(&owner, &name, &part, size, &digest)));
    if result.is_err() {
        let _ = std::fs::remove_file(&part);
    }
    result
}

fn dispatch(
    controller: &mut Controller,
    method: Method,
    parts: &[&str],
    query: &str,
    owner: &str,
    data: &Value,
) -> Response {
    let mut status = StatusCode::OK;
    let result = match (method, parts) {
        (Method::GET, ["v1", "lease-review"]) => {
            let Some((before, scope)) = review_query(query) else {
                return answer(StatusCode::BAD_REQUEST, json!({"code":"invalid_query"}));
            };
            return match controller.review(before.as_deref(), &scope) {
                Ok(value) => answer(StatusCode::OK, value),
                Err(error) if error.status() == 400 => {
                    answer(StatusCode::BAD_REQUEST, json!({"code":error.code()}))
                }
                Err(error) => reject(error),
            };
        }
        (Method::GET, ["v1", "capabilities"]) => controller.capabilities(),
        (Method::GET, ["v1", "leases"]) => controller.list(owner),
        (Method::GET, ["v1", "leases", id]) => controller.inspect(id, owner),
        (Method::GET, ["v1", "leases", id, "dependencies", name]) => {
            controller.authorize_dependency(id, owner, name)
        }
        (Method::GET, ["v1", "capacity-reservations"]) => controller.reservations(owner),
        (Method::POST, ["v1", "task-credentials"]) => controller.issue(owner, data),
        (Method::POST, ["v1", "capacity-reservations"]) => controller.reserve(owner, data),
        (Method::POST, ["v1", "capacity-reservations", id, "release"]) => {
            controller.cancel_reservation(owner, id)
        }
        (Method::POST, ["v1", "delegated-renewal", id]) => controller.delegated_renew(id, owner),
        (Method::POST, ["v1", "leases"]) => {
            status = StatusCode::ACCEPTED;
            controller.acquire(data, owner)
        }
        (Method::POST, ["v1", "leases", id, "resize"]) => {
            status = StatusCode::ACCEPTED;
            controller.grow_disk(id, owner, data)
        }
        (Method::POST, ["v1", "leases", id, "release"]) => {
            status = StatusCode::ACCEPTED;
            controller.release(id, owner, data)
        }
        (Method::POST, ["v1", "leases", id, "delegate-renewal"]) => {
            controller.delegate(id, owner, data)
        }
        (Method::POST, ["v1", "leases", id, "renew"]) => controller.renew(id, owner, data),
        (Method::POST, ["v1", "leases", id, "console"]) => controller.console(id, owner),
        (Method::GET, ["v1", "images"]) => controller.images(owner),
        (Method::GET, ["v1", "images", name]) => controller.image(owner, name),
        (Method::POST, ["v1", "images"]) => controller.register_image(owner, data),
        (Method::POST, ["v1", "images", name, "retire"]) => controller.retire_image(owner, name),
        (Method::POST, ["v1", "leases", id, "reviewer"]) => controller.reviewer(id, owner, data),
        (Method::POST, ["v1", "leases", id, "reviewer-hold"]) => {
            controller.hold(id, owner, data, true)
        }
        (Method::POST, ["v1", "leases", id, "override-reviewer"]) => {
            controller.override_reviewer(id, owner, data)
        }
        (Method::POST, ["v1", "leases", id, "hold"]) => controller.hold(id, owner, data, false),
        _ => return answer(StatusCode::NOT_FOUND, json!({"code":"unknown_route"})),
    };
    match result {
        Ok(value) => answer(status, value),
        Err(error) => reject(error),
    }
}

pub(crate) fn tls(settings: &Value) -> Result<Option<RustlsConfig>, Box<dyn Error>> {
    if settings.is_null() {
        return Ok(None);
    }
    let cert = settings["cert_file"]
        .as_str()
        .ok_or_else(invalid_configuration)?;
    let key = settings["key_file"]
        .as_str()
        .ok_or_else(invalid_configuration)?;
    let certs = CertificateDer::pem_file_iter(cert)?.collect::<Result<_, _>>()?;
    let key = PrivateKeyDer::from_pem_file(key)?;
    let crypto = Arc::new(rustls::crypto::ring::default_provider());
    let config = rustls::ServerConfig::builder_with_provider(crypto)
        .with_protocol_versions(&[&rustls::version::TLS13])?
        .with_no_client_auth()
        .with_single_cert(certs, key)?;
    Ok(Some(RustlsConfig::from_config(Arc::new(config))))
}

/// Fetches, installs and collects custom images one job at a time. Each job
/// is chosen and recorded under the controller lock and runs without it.
async fn image_worker(controller: Arc<Mutex<Controller>>, mut stopped: tokio::sync::watch::Receiver<bool>) {
    let mut timer = tokio::time::interval(Duration::from_secs(5));
    timer.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
    let mut last_warning = None;
    loop {
        tokio::select! {
            biased;
            _ = stopped.changed() => break,
            _ = timer.tick() => {}
        }
        loop {
            let held = controller.clone();
            let next = tokio::task::spawn_blocking(move || {
                let mut held = held.blocking_lock();
                held.next_image_job().map(|job| job.map(|job| (job, held.provider_handle(), held.fetch_ca())))
            })
            .await;
            let (job, provider, ca) = match next {
                Ok(Ok(Some(work))) => work,
                Ok(Ok(None)) => break,
                Ok(Err(error)) => {
                    if last_warning.as_deref() != Some(error.code()) {
                        tracing::warn!(code = error.code(), "Image work held");
                        last_warning = Some(error.code().to_owned());
                    }
                    break;
                }
                Err(_) => return,
            };
            let held = controller.clone();
            let finished = tokio::task::spawn_blocking(move || {
                let outcome = crate::controller::run_image_job(&job, &provider, ca.as_deref());
                held.blocking_lock().finish_image_job(job, outcome)
            })
            .await;
            match finished {
                Ok(Ok(())) => last_warning = None,
                Ok(Err(error)) => {
                    if last_warning.as_deref() != Some(error.code()) {
                        tracing::warn!(code = error.code(), "Image work failed");
                        last_warning = Some(error.code().to_owned());
                    }
                    break;
                }
                Err(_) => return,
            }
        }
    }
}

pub async fn serve(config: PathBuf) -> Result<(), Box<dyn Error>> {
    let settings: Value = serde_json::from_slice(&std::fs::read(&config)?)?;
    let credentials = Credentials::read(&settings)?;
    let tls = tls(&settings["tls"])?;
    let address = settings
        .get("listen")
        .map_or(Some("127.0.0.1"), Value::as_str)
        .ok_or_else(invalid_configuration)?
        .parse::<IpAddr>()?;
    let port = settings
        .get("port")
        .map_or(Some(8093), Value::as_u64)
        .and_then(|value| u16::try_from(value).ok())
        .ok_or_else(invalid_configuration)?;
    if tls.is_none() && address.to_string() != "127.0.0.1" {
        return Err(invalid_configuration().into());
    }
    let listener = std::net::TcpListener::bind(SocketAddr::new(address, port))?;
    let controller = tokio::task::spawn_blocking(move || {
        let provider = Provider::native(&settings)?;
        Controller::open(&settings, provider)
    })
    .await??;
    let controller = Arc::new(Mutex::new(controller));
    let app = router(credentials, Some(controller.clone()));
    let handle = Handle::new();

    let shutdown = handle.clone();
    let mut terminate = tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())?;
    let (stop, mut stopped) = tokio::sync::watch::channel(false);
    let signals = tokio::spawn(async move {
        tokio::select! {
            _ = terminate.recv() => {}
            _ = tokio::signal::ctrl_c() => {}
        }
        let _ = stop.send(true);
        shutdown.graceful_shutdown(Some(Duration::from_secs(15)));
    });
    let image_controller = controller.clone();
    let image_stopped = stopped.clone();
    let checks = tokio::spawn(async move {
        let mut last_warning = None;
        let mut timer = tokio::time::interval(Duration::from_secs(2));
        timer.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Skip);
        loop {
            tokio::select! {
                biased;
                _ = stopped.changed() => break,
                _ = timer.tick() => {
                    let Ok(mut controller) = controller.clone().try_lock_owned() else { continue };
                    match tokio::task::spawn_blocking(move || controller.advance()).await {
                        Ok(Ok(())) => last_warning = None,
                        Ok(Err(error)) if last_warning.as_deref() != Some(error.code()) => {
                            tracing::warn!(code=error.code(), "Reclamation held for review");
                            last_warning = Some(error.code().to_owned());
                        }
                        Ok(Err(_)) => {}
                        Err(_) => {
                            tracing::error!("Reclamation worker stopped unexpectedly");
                            break;
                        }
                    }
                }
            }
        }
    });
    let images = tokio::spawn(image_worker(image_controller, image_stopped));
    tracing::info!(tls = tls.is_some(), "Lease allocator listening");
    let result = match tls {
        Some(tls) => {
            axum_server::from_tcp_rustls(listener, tls)?
                .handle(handle)
                .serve(app.into_make_service())
                .await
        }
        None => {
            axum_server::from_tcp(listener)?
                .handle(handle)
                .serve(app.into_make_service())
                .await
        }
    };
    signals.abort();
    checks.abort();
    images.abort();
    result?;
    Ok(())
}
