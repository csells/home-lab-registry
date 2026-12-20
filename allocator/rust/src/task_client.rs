use std::{
    error::Error,
    fmt,
    fs::{self, File},
    io::{self, Read, Write},
    path::{Path, PathBuf},
    process::Command,
    time::{Duration, Instant},
};

use serde::Deserialize;
use serde_json::{Value, json};
use url::Url;

use crate::{
    process::bounded,
    tokens::{hex, valid_token},
};

#[derive(Debug)]
pub struct TaskError {
    pub response: Value,
    pub status: Option<u16>,
}

impl TaskError {
    pub fn client(reason: impl Into<String>) -> Self {
        Self {
            response: json!({"code":"client_error","reason":reason.into()}),
            status: None,
        }
    }

    pub fn exit_code(&self) -> u8 {
        if self
            .status
            .is_some_and(|status| (400..500).contains(&status))
        {
            2
        } else {
            1
        }
    }
}

impl fmt::Display for TaskError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(
            self.response["reason"]
                .as_str()
                .or_else(|| self.response["code"].as_str())
                .unwrap_or("Allocator request failed"),
        )
    }
}
impl Error for TaskError {}

impl From<io::Error> for TaskError {
    fn from(error: io::Error) -> Self {
        Self::client(error.to_string())
    }
}

impl From<serde_json::Error> for TaskError {
    fn from(_: serde_json::Error) -> Self {
        Self::client("The input or allocator response was not valid JSON")
    }
}

pub fn verified_origin(endpoint: &str) -> Result<String, TaskError> {
    let invalid =
        || TaskError::client("Use the registered HTTPS endpoint with an independently obtained CA");
    let url = Url::parse(endpoint).map_err(|_| invalid())?;
    if url.scheme() != "https"
        || url.host().is_none()
        || url.path() != "/"
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return Err(invalid());
    }
    Ok(url.as_str().trim_end_matches('/').to_owned())
}

pub fn endpoint_from_record(entry: &Value) -> Result<String, TaskError> {
    let spec = &entry["spec"];
    if spec["lifecycle"] != "active"
        || !spec["capabilities"]
            .as_array()
            .is_some_and(|caps| caps.iter().any(|cap| cap == "lease-pilot"))
    {
        return Err(TaskError::client(
            "Record does not describe an active lease pilot",
        ));
    }
    let endpoint = spec["endpoints"]["lease_api"]
        .as_str()
        .ok_or_else(|| TaskError::client("No registered lease API endpoint"))?;
    verified_origin(endpoint)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SessionManifest {
    version: u64,
    endpoint: String,
    expires_at: f64,
}

pub struct TaskSession {
    pub endpoint: String,
    pub ca: PathBuf,
    pub token: PathBuf,
    pub identity: PathBuf,
}

impl TaskSession {
    pub fn load(path: &Path, now: f64) -> Result<Self, TaskError> {
        let manifest: SessionManifest = serde_json::from_reader(File::open(path)?)?;
        if manifest.version != 1 || !manifest.expires_at.is_finite() {
            return Err(TaskError::client("Invalid launcher session manifest"));
        }
        if now >= manifest.expires_at {
            return Err(TaskError::client(EXPIRED));
        }
        let directory = path
            .parent()
            .ok_or_else(|| TaskError::client("Invalid session path"))?;
        Ok(Self {
            endpoint: verified_origin(&manifest.endpoint)?,
            ca: directory.join("ca.pem"),
            token: directory.join("task.token"),
            identity: directory.join("identity.pub"),
        })
    }

    /// Loads a launcher session, first renewing an expired or nearly expired
    /// task credential through the installed launcher. The launcher issues
    /// the same task's credential with its own scope and lifetime, so the
    /// agent keeps working without relaunching. It is asked only when its
    /// configuration manages exactly this session's directory.
    pub fn refreshed(
        path: &Path,
        now: f64,
        launcher: &Path,
        prepare: &Path,
    ) -> Result<Self, TaskError> {
        // Renew a little early so a request does not outlive its credential.
        const MARGIN: f64 = 60.0;
        match Self::load(path, now + MARGIN) {
            Err(error) if error.response["reason"] == EXPIRED => {}
            loaded => return loaded,
        }
        let expired = || TaskError::client(EXPIRED);
        let directory = path.parent().ok_or_else(expired)?;
        let task = directory
            .file_name()
            .and_then(|name| name.to_str())
            .ok_or_else(expired)?;
        #[derive(Deserialize)]
        struct Launcher {
            task_sessions: Option<PathBuf>,
        }
        let Ok(settings) = File::open(launcher)
            .map_err(TaskError::from)
            .and_then(|file| Ok(serde_json::from_reader::<_, Launcher>(file)?))
        else {
            return Self::load(path, now);
        };
        let manages = settings
            .task_sessions
            .and_then(|root| root.canonicalize().ok())
            .zip(directory.parent().and_then(|root| root.canonicalize().ok()))
            .is_some_and(|(managed, ours)| managed == ours);
        if !manages || path.file_name() != Some("session.json".as_ref()) {
            return Self::load(path, now);
        }
        let started = Instant::now();
        let output = bounded(
            Command::new(prepare).arg(launcher).arg(task).arg("--reuse"),
            None,
            Duration::from_secs(60),
            65_536,
        )?;
        if !output.status.success() {
            return Err(TaskError::client(
                "The launcher could not refresh the task credential. Reconnect through the launcher.",
            ));
        }
        // Account for launcher/lock/issuer time rather than accepting an already expired grant.
        Self::load(path, now + started.elapsed().as_secs_f64())
    }
}

const EXPIRED: &str = "Task credential expired. Reconnect through the launcher.";

struct Response {
    status: u16,
}

struct Outgoing {
    mime: &'static str,
    body: reqwest::blocking::Body,
    put: bool,
}

fn request_to(
    address: (&str, &str),
    ca: &Path,
    token: &str,
    input: Option<Outgoing>,
    budget: (u64, u64),
    output: &mut impl Write,
) -> Result<Response, TaskError> {
    use reqwest::{blocking::Client, header, redirect, retry};

    let (origin, path) = address;
    let (seconds, limit) = budget;
    if !path.starts_with("/v1/") || path.contains(['#', '\r', '\n', '\0']) {
        return Err(TaskError::client("Invalid allocator route"));
    }
    if !valid_token(token, 32, 128) {
        return Err(TaskError::client("Invalid task credential file"));
    }
    let transport = |_: reqwest::Error| TaskError::client("Allocator HTTPS transport failed");
    let tls = crate::task_tls::client_config(&fs::read(ca)?).map_err(TaskError::client)?;
    // Agent sandboxes exempt private ranges in NO_PROXY and then block the
    // direct connection, so a configured HTTPS proxy carries LAN traffic too;
    // only loopback stays direct.
    // TLS still ends at the allocator and is checked against the pinned lab CA.
    let mut builder = Client::builder().no_proxy();
    if let Some(proxy) = ["HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"]
        .iter()
        .find_map(|name| std::env::var(name).ok().filter(|value| !value.is_empty()))
    {
        let proxy = reqwest::Proxy::https(&proxy)
            .map_err(transport)?
            .no_proxy(reqwest::NoProxy::from_string("localhost,127.0.0.1,::1"));
        builder = builder.proxy(proxy);
    }
    let client = builder
        .http1_only()
        .https_only(true)
        .redirect(redirect::Policy::none())
        .retry(retry::never())
        .connect_timeout(Duration::from_secs(10))
        .timeout(Duration::from_secs(seconds))
        .use_preconfigured_tls(tls)
        .build()
        .map_err(transport)?;
    let target = format!("{origin}{path}");
    let request = match input {
        Some(request) if request.put => client
            .put(target)
            .header(header::CONTENT_TYPE, request.mime)
            .body(request.body),
        Some(request) => client
            .post(target)
            .header(header::CONTENT_TYPE, request.mime)
            .body(request.body),
        None => client.get(target),
    };
    let response = request.bearer_auth(token).send().map_err(transport)?;
    let status = response.status().as_u16();
    let header_size = response
        .headers()
        .iter()
        .map(|(name, value)| name.as_str().len() + value.as_bytes().len() + 4)
        .sum::<usize>();
    if header_size > 65_536
        || response
            .content_length()
            .is_some_and(|length| length > limit)
    {
        return Err(TaskError::client(
            "Allocator response exceeded its size limit",
        ));
    }
    if io::copy(&mut response.take(limit + 1), output)? > limit {
        return Err(TaskError::client(
            "Allocator response exceeded its size limit",
        ));
    }
    Ok(Response { status })
}

fn problem(body: &[u8], status: u16) -> TaskError {
    let response = serde_json::from_slice::<Value>(body)
        .ok()
        .filter(Value::is_object)
        .unwrap_or_else(|| json!({"code":"http_error","reason":format!("HTTP {status}")}));
    TaskError {
        response,
        status: Some(status),
    }
}

fn json_response(body: Vec<u8>, status: u16) -> Result<Value, TaskError> {
    if !(200..300).contains(&status) {
        return Err(problem(&body, status));
    }
    Ok(serde_json::from_slice(&body)?)
}

pub fn ensure_output_available(path: &Path) -> Result<(), TaskError> {
    match path.symlink_metadata() {
        Ok(_) => Err(TaskError::client("Output file already exists")),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(error) => Err(error.into()),
    }
}

fn output_directory(path: &Path) -> &Path {
    path.parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."))
}

pub fn store_task_token(grant: &mut Value, path: &Path) -> Result<(), TaskError> {
    ensure_output_available(path)?;
    let token = grant
        .as_object_mut()
        .and_then(|map| map.remove("token"))
        .and_then(|value| value.as_str().map(str::to_owned))
        .filter(|value| valid_token(value, 32, 128))
        .ok_or_else(|| TaskError::client("Issuer returned an invalid token"))?;
    let mut temporary = tempfile::NamedTempFile::new_in(output_directory(path))?;
    writeln!(temporary, "{token}")?;
    temporary.as_file().sync_all()?;
    temporary
        .persist_noclobber(path)
        .map_err(|problem| problem.error)?;
    Ok(())
}

pub struct TaskClient {
    pub endpoint: String,
    pub ca: PathBuf,
    pub token_file: PathBuf,
}

impl TaskClient {
    pub fn new(endpoint: &str, ca: PathBuf, token_file: PathBuf) -> Result<Self, TaskError> {
        Ok(Self {
            endpoint: verified_origin(endpoint)?,
            ca,
            token_file,
        })
    }

    pub fn request(&self, path: &str, payload: Option<&Value>) -> Result<Value, TaskError> {
        let token = fs::read_to_string(&self.token_file)?;
        let request = payload.map(|payload| Outgoing {
            mime: "application/json",
            body: payload.to_string().into(),
            put: false,
        });
        let mut response = Vec::new();
        let result = request_to(
            (&self.endpoint, path),
            &self.ca,
            token.trim(),
            request,
            (20, 8 * 1024 * 1024),
            &mut response,
        )?;
        json_response(response, result.status)
    }
}

impl TaskClient {
    /// Streams a file to the allocator with PUT, allowing an hour for large
    /// images.
    pub fn upload(&self, path: &str, file: &Path) -> Result<Value, TaskError> {
        let token = fs::read_to_string(&self.token_file)?;
        let input = fs::File::open(file)?;
        let length = input.metadata()?.len();
        let request = Outgoing {
            mime: "application/octet-stream",
            body: reqwest::blocking::Body::sized(input, length),
            put: true,
        };
        let mut response = Vec::new();
        let result = request_to(
            (&self.endpoint, path),
            &self.ca,
            token.trim(),
            Some(request),
            (3600, 8 * 1024 * 1024),
            &mut response,
        )?;
        json_response(response, result.status)
    }
}

/// Finds the allocator endpoint in a registry lease record through the registry client.
pub fn discover(client: &Path, config: Option<&Path>, record: &str) -> Result<String, TaskError> {
    let mut command = Command::new(client);
    if let Some(config) = config {
        command.arg("--config").arg(config);
    }
    command.args(["get", record]);
    let output = bounded(&mut command, None, Duration::from_secs(50), 2_097_152)?;
    if !output.status.success() {
        return Err(TaskError::client(
            "Registry discovery failed; verify access and the registered lease record",
        ));
    }
    let entry = serde_json::from_slice(&output.stdout)?;
    endpoint_from_record(&entry)
}

pub fn check_lease_id(value: &str) -> Result<&str, TaskError> {
    hex(value, 32)
        .then_some(value)
        .ok_or_else(|| TaskError::client("Invalid lease ID"))
}

#[cfg(test)]
mod transport_tests {
    use super::*;
    use rustls::{
        ServerConfig, ServerConnection, StreamOwned,
        pki_types::{CertificateDer, PrivateKeyDer, pem::PemObject},
    };
    use std::{
        io::{BufRead, BufReader},
        net::TcpListener,
        process::Command,
        sync::Arc,
        time::Duration,
    };

    #[test]
    fn private_ca_tls_and_bearer_auth_work_in_the_portable_client() {
        request_with_certificate(
            "basicConstraints=critical,CA:FALSE",
            "subjectAltName=IP:127.0.0.1",
            None,
            true,
        );
    }

    #[test]
    fn the_exact_legacy_self_signed_broker_certificate_still_works() {
        request_with_certificate(
            "basicConstraints=critical,CA:TRUE",
            "subjectAltName=IP:127.0.0.1",
            None,
            true,
        );
    }

    #[test]
    fn legacy_broker_certificate_cannot_send_credentials_for_the_wrong_name_or_purpose() {
        request_with_certificate(
            "basicConstraints=critical,CA:TRUE",
            "subjectAltName=IP:127.0.0.2",
            None,
            false,
        );
        request_with_certificate(
            "basicConstraints=critical,CA:TRUE",
            "subjectAltName=IP:127.0.0.1",
            Some("keyUsage=critical,keyCertSign,cRLSign"),
            false,
        );
        request_with_certificate(
            "basicConstraints=critical,CA:TRUE",
            "subjectAltName=IP:127.0.0.1",
            Some("extendedKeyUsage=anyExtendedKeyUsage"),
            false,
        );
    }

    fn request_with_certificate(
        constraints: &str,
        san: &str,
        key_usage: Option<&str>,
        accepted: bool,
    ) {
        let root = tempfile::tempdir().unwrap();
        let certificate = root.path().join("tls.pem");
        let key = root.path().join("key.pem");
        let mut provision = Command::new("openssl");
        provision
            .args(["req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout"])
            .arg(&key)
            .arg("-out")
            .arg(&certificate)
            .args([
                "-days",
                "1",
                "-subj",
                "/CN=fixture",
                "-addext",
                san,
                "-addext",
                constraints,
            ]);
        if let Some(usage) = key_usage {
            provision.args(["-addext", usage]);
        }
        let out = provision.output().unwrap();
        assert!(
            out.status.success(),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        let tls = Arc::new(
            ServerConfig::builder_with_provider(Arc::new(rustls::crypto::ring::default_provider()))
                .with_protocol_versions(&[&rustls::version::TLS13])
                .unwrap()
                .with_no_client_auth()
                .with_single_cert(
                    vec![CertificateDer::from_pem_file(&certificate).unwrap()],
                    PrivateKeyDer::from_pem_file(key).unwrap(),
                )
                .unwrap(),
        );
        let listener = TcpListener::bind(("127.0.0.1", 0)).unwrap();
        listener.set_nonblocking(true).unwrap();
        let endpoint = format!("https://{}", listener.local_addr().unwrap());
        let token = "task-fixture-token-0123456789abcdef";
        let task_token = root.path().join("token");
        fs::write(&task_token, token).unwrap();
        let server = std::thread::spawn(move || {
            let deadline = std::time::Instant::now() + Duration::from_secs(5);
            let (stream, _) = loop {
                match listener.accept() {
                    Ok(connection) => break connection,
                    Err(error)
                        if error.kind() == io::ErrorKind::WouldBlock
                            && std::time::Instant::now() < deadline =>
                    {
                        std::thread::sleep(Duration::from_millis(10));
                    }
                    Err(error) => panic!("TLS fixture received no connection: {error}"),
                }
            };
            stream.set_nonblocking(false).unwrap();
            stream
                .set_read_timeout(Some(Duration::from_secs(3)))
                .unwrap();
            let mut channel = BufReader::new(StreamOwned::new(
                ServerConnection::new(tls).unwrap(),
                stream,
            ));
            let mut lines = String::new();
            loop {
                let mut line = String::new();
                match channel.read_line(&mut line) {
                    Err(_) if !accepted => return false,
                    Err(error) => panic!("TLS fixture read failed: {error}"),
                    Ok(0) => break,
                    Ok(_) if line == "\r\n" => break,
                    Ok(_) => lines.push_str(&line),
                }
            }
            let request = lines.to_ascii_lowercase();
            assert!(request.starts_with("get /v1/capabilities http/1.1\r\n"));
            assert!(request.contains(&format!("authorization: bearer {token}\r\n")));
            let io = channel.get_mut();
            io.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 11\r\n\r\n{\"ok\":true}").unwrap();
            io.conn.send_close_notify();
            io.flush().unwrap();
            true
        });
        let client = TaskClient::new(&endpoint, certificate, task_token).unwrap();
        let result = client.request("/v1/capabilities", None);
        assert_eq!(
            server.join().unwrap(),
            accepted,
            "whether the server received the request"
        );
        if accepted {
            assert_eq!(result.unwrap(), json!({"ok":true}));
        } else {
            assert!(result.is_err());
        }
    }
}
