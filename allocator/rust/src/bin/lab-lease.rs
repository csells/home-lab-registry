use std::{
    fs,
    path::{Path, PathBuf},
    process::ExitCode,
    time::{SystemTime, UNIX_EPOCH},
};

use clap::{ArgGroup, Parser, Subcommand, ValueEnum};
use lab_allocator::task_client::{
    TaskClient, TaskError, TaskSession, check_lease_id, discover, ensure_output_available,
    store_task_token,
};
use serde_json::{Value, json};

#[derive(Parser)]
#[command(about="Acquire and release a disposable home lab environment",
    group(ArgGroup::new("source").required(true).args(["endpoint","record","session"])))]
struct Args {
    #[arg(long)]
    endpoint: Option<String>,
    #[arg(long)]
    record: Option<String>,
    #[arg(long, conflicts_with_all=["ca","token_file","registry_client","registry_config"])]
    session: Option<PathBuf>,
    /// Launcher configuration that renews an expired task session. Defaults
    /// to the installed launcher, ~/.config/home-lab/lab-lease/launcher.json.
    #[arg(long, requires = "session")]
    launcher: Option<PathBuf>,
    #[arg(long)]
    registry_client: Option<PathBuf>,
    #[arg(long)]
    registry_config: Option<PathBuf>,
    #[arg(long)]
    ca: Option<PathBuf>,
    #[arg(long)]
    token_file: Option<PathBuf>,
    #[command(subcommand)]
    operation: Operation,
}

#[derive(Clone, ValueEnum)]
enum HoldMode {
    Running,
    Disk,
    Clear,
}

impl HoldMode {
    fn name(&self) -> &str {
        match self {
            Self::Running => "running",
            Self::Disk => "disk",
            Self::Clear => "clear",
        }
    }
}

fn parse_requirements(value: &str) -> Result<Value, serde_json::Error> {
    serde_json::from_str(value)
}

#[derive(Subcommand)]
enum ImageOperation {
    /// Register an image by its SHA-256. Upload it next, or give --url for
    /// the allocator to fetch over HTTPS.
    Register {
        name: String,
        #[arg(long)]
        sha256: String,
        /// "ssh" if the image meets the SSH contract, else "console".
        #[arg(long)]
        readiness: String,
        #[arg(long)]
        display: Option<String>,
        #[arg(long)]
        url: Option<String>,
        /// A JSON object of signature or provenance details you attest.
        #[arg(long,value_parser=parse_requirements)]
        provenance: Option<Value>,
    },
    /// Upload a registered image's .raw.zst file.
    Upload {
        name: String,
        file: PathBuf,
    },
    List,
    Show {
        name: String,
    },
    /// Stop new leases of the image; it is deleted once nothing uses it.
    Retire {
        name: String,
    },
}

fn image_route(name: &str, suffix: &str) -> Result<String, TaskError> {
    if name.is_empty()
        || !name
            .bytes()
            .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-' || b == b'.')
    {
        return Err(error("Invalid image name"));
    }
    Ok(format!("/v1/images/{name}{suffix}"))
}

#[derive(Subcommand)]
enum Operation {
    Capabilities,
    Contract,
    Leases,
    Acquire {
        #[arg(long)]
        task: String,
        #[arg(long)]
        request_key: String,
        #[arg(long)]
        seconds: u64,
        #[arg(long)]
        ssh_public_key: Option<PathBuf>,
        #[arg(long, conflicts_with = "image")]
        recipe: Option<String>,
        /// A custom image this task registered, by name or sha256:<digest>.
        #[arg(long)]
        image: Option<String>,
        #[arg(long,value_parser=parse_requirements)]
        requirements: Option<Value>,
        /// Ask for a console on the lease's own guest (VNC, power, CD-ROM).
        #[arg(long)]
        console: bool,
        #[arg(long, hide = true)]
        reclaim_on_expiry: bool,
    },
    Inspect {
        lease: String,
    },
    Renew {
        lease: String,
        #[arg(long)]
        seconds: u64,
    },
    /// Issue a fresh Proxmox API token for the lease's own guest console,
    /// replacing any earlier one. The reply holds the secret; keep it private.
    Console {
        lease: String,
    },
    /// Register, upload, list, inspect or retire this task's custom images.
    #[command(subcommand)]
    Image(ImageOperation),
    /// Stop and delete the lease's guest and disks. Nothing is kept.
    Release {
        lease: String,
    },
    AssignReviewer {
        lease: String,
        #[arg(long)]
        reviewer: String,
    },
    RemoveReviewer {
        lease: String,
    },
    OverrideReviewer {
        lease: String,
        #[arg(long)]
        confirm_reviewer: String,
        #[arg(long)]
        reason: String,
    },
    Hold {
        lease: String,
        #[arg(long, value_enum, default_value = "disk")]
        mode: HoldMode,
        #[arg(long)]
        reason: Option<String>,
    },
    ReviewerHold {
        lease: String,
        #[arg(long, value_enum, default_value = "disk")]
        mode: HoldMode,
        #[arg(long)]
        reason: Option<String>,
    },
    /// Grow the boot disk and mounted filesystem of an enrolled running lease.
    Resize {
        lease: String,
        #[arg(long)]
        disk_mib: u64,
    },
    DelegateRenewal {
        lease: String,
        #[arg(long)]
        duration_seconds: u64,
        #[arg(long)]
        extension_seconds: u64,
        #[arg(long)]
        write_token: PathBuf,
    },
    DelegatedRenew {
        lease: String,
    },
    RevokeRenewal {
        lease: String,
    },
    ReserveCapacity {
        #[arg(long)]
        request_key: String,
        #[arg(long)]
        purpose: String,
        #[arg(long, default_value = "primary")]
        slot: String,
        #[arg(long, default_value_t = 0)]
        memory_mib: i64,
        #[arg(long, default_value_t = 0)]
        storage_mib: i64,
    },
    ListReservations,
    ReleaseReservation {
        reservation: String,
    },
    IssueTaskCredential {
        #[arg(long)]
        task_ref: String,
        #[arg(long)]
        seconds: u64,
        #[arg(long)]
        write_token: PathBuf,
    },
    RevokeTaskCredential {
        #[arg(long)]
        task_ref: String,
    },
}

fn error(reason: &str) -> TaskError {
    TaskError::client(reason)
}

fn route(id: &str, suffix: &str) -> Result<String, TaskError> {
    Ok(format!("/v1/leases/{}{suffix}", check_lease_id(id)?))
}

fn send(client: &TaskClient, path: &str, body: Value) -> Result<Value, TaskError> {
    client.request(path, Some(&body))
}

fn scoped(client: &TaskClient, lease: &str, suffix: &str, body: Value) -> Result<Value, TaskError> {
    send(client, &route(lease, suffix)?, body)
}

fn private_grant(
    client: &TaskClient,
    path: &str,
    body: Value,
    output: &Path,
) -> Result<Value, TaskError> {
    ensure_output_available(output)?;
    let mut grant = send(client, path, body)?;
    store_task_token(&mut grant, output)?;
    Ok(grant)
}

fn resolve(args: &Args) -> Result<(TaskClient, Option<PathBuf>), TaskError> {
    if let Some(path) = &args.session {
        let now = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map_err(|_| error("System time is invalid"))?
            .as_secs_f64();
        let launcher = match &args.launcher {
            Some(launcher) => launcher.clone(),
            None => std::env::var_os("HOME")
                .map(PathBuf::from)
                .unwrap_or_default()
                .join(".config/home-lab/lab-lease/launcher.json"),
        };
        // The launcher is installed beside this client.
        let prepare = std::env::current_exe()?.with_file_name(format!(
            "lab-prepare-task{}",
            std::env::consts::EXE_SUFFIX,
        ));
        let session = TaskSession::refreshed(path, now, &launcher, &prepare)?;
        let client = TaskClient::new(&session.endpoint, session.ca, session.token)?;
        return Ok((client, Some(session.identity)));
    }
    let ca = args
        .ca
        .clone()
        .ok_or_else(|| error("Supply --ca and --token-file, or a task --session"))?;
    let token = args
        .token_file
        .clone()
        .ok_or_else(|| error("Supply --ca and --token-file, or a task --session"))?;
    let endpoint = match &args.endpoint {
        Some(url) => url.clone(),
        None => {
            let registry_client = match &args.registry_client {
                Some(client) => client.clone(),
                None => std::env::current_exe()?.with_file_name(format!(
                    "lab-registry-client{}",
                    std::env::consts::EXE_SUFFIX,
                )),
            };
            discover(
                &registry_client,
                args.registry_config.as_deref(),
                args.record
                    .as_deref()
                    .ok_or_else(|| error("Provide a lease discovery record"))?,
            )?
        }
    };
    Ok((TaskClient::new(&endpoint, ca, token)?, None))
}

fn execute(args: Args) -> Result<Value, TaskError> {
    let (client, session_key) = resolve(&args)?;
    let client = &client;
    match args.operation {
        Operation::Capabilities => client.request("/v1/capabilities", None),
        Operation::Contract => client.request("/v1/contract", None),
        Operation::Leases => client.request("/v1/leases", None),
        Operation::Acquire {
            task,
            request_key,
            seconds,
            ssh_public_key,
            recipe,
            image,
            requirements,
            console,
            reclaim_on_expiry,
        } => {
            let key = ssh_public_key
                .or(session_key)
                .ok_or_else(|| error("Provide a task SSH public key or launcher session"))?;
            let identity = fs::read_to_string(key)?;
            let mut body = json!({"task":task,"request_key":request_key,"seconds":seconds,
                "ssh_public_key":identity.split_whitespace().take(2).collect::<Vec<_>>().join(" ")});
            if let Some(recipe) = recipe {
                body["recipe"] = json!(recipe);
            }
            if let Some(image) = image {
                body["image"] = json!(image);
            }
            if let Some(requirements) = requirements {
                body["requirements"] = requirements;
            }
            if console {
                body["requirements"]["console"] = json!(true);
            }
            if reclaim_on_expiry {
                body["reclaim_on_expiry"] = json!(true);
            }
            send(client, "/v1/leases", body)
        }
        Operation::Inspect { lease } => client.request(&route(&lease, "")?, None),
        Operation::Renew { lease, seconds } => {
            scoped(client, &lease, "/renew", json!({"seconds":seconds}))
        }
        Operation::Console { lease } => scoped(client, &lease, "/console", json!({})),
        Operation::Image(operation) => match operation {
            ImageOperation::Register {
                name,
                sha256,
                readiness,
                display,
                url,
                provenance,
            } => {
                let mut body = json!({"name":name,"sha256":sha256,"readiness":readiness});
                for (key, value) in [("display", display), ("url", url)] {
                    if let Some(value) = value {
                        body[key] = json!(value);
                    }
                }
                if let Some(provenance) = provenance {
                    body["provenance"] = provenance;
                }
                send(client, "/v1/images", body)
            }
            ImageOperation::Upload { name, file } => {
                // Ask first: a refusal after the transfer starts reaches the
                // client only as a broken connection.
                let image = client.request(&image_route(&name, "")?, None)?;
                if image["state"] != "awaiting-upload" {
                    return Err(error(&format!(
                        "Image {name} is {}, not awaiting an upload",
                        image["state"].as_str().unwrap_or("unknown")
                    )));
                }
                let size = fs::metadata(&file)?.len();
                if let Some(limit) = image["upload_limit"].as_u64().filter(|limit| size > *limit) {
                    return Err(error(&format!(
                        "The file is {size} bytes. The image store has {limit} bytes free"
                    )));
                }
                client.upload(&image_route(&name, "/content")?, &file)
            }
            ImageOperation::List => client.request("/v1/images", None),
            ImageOperation::Show { name } => client.request(&image_route(&name, "")?, None),
            ImageOperation::Retire { name } => {
                send(client, &image_route(&name, "/retire")?, json!({}))
            }
        },
        Operation::Release { lease } => scoped(client, &lease, "/release", json!({})),
        Operation::AssignReviewer { lease, reviewer } => {
            scoped(client, &lease, "/reviewer", json!({"reviewer":reviewer}))
        }
        Operation::RemoveReviewer { lease } => {
            scoped(client, &lease, "/reviewer", json!({"reviewer":null}))
        }
        Operation::OverrideReviewer {
            lease,
            confirm_reviewer,
            reason,
        } => scoped(
            client,
            &lease,
            "/override-reviewer",
            json!({"confirm_reviewer":confirm_reviewer,"reason":reason}),
        ),
        Operation::Hold {
            lease,
            mode,
            reason,
        } => scoped(
            client,
            &lease,
            "/hold",
            json!({"mode":mode.name(),"reason":reason}),
        ),
        Operation::ReviewerHold {
            lease,
            mode,
            reason,
        } => scoped(
            client,
            &lease,
            "/reviewer-hold",
            json!({"mode":mode.name(),"reason":reason}),
        ),
        Operation::Resize { lease, disk_mib } => {
            scoped(client, &lease, "/resize", json!({"disk_mib":disk_mib}))
        }
        Operation::DelegateRenewal {
            lease,
            duration_seconds,
            extension_seconds,
            write_token,
        } => private_grant(
            client,
            &route(&lease, "/delegate-renewal")?,
            json!({"duration_seconds":duration_seconds,"extension_seconds":extension_seconds}),
            &write_token,
        ),
        Operation::DelegatedRenew { lease } => send(
            client,
            &format!("/v1/delegated-renewal/{}", check_lease_id(&lease)?),
            json!({}),
        ),
        Operation::RevokeRenewal { lease } => {
            scoped(client, &lease, "/delegate-renewal", json!({"revoke":true}))
        }
        Operation::ReserveCapacity {
            request_key,
            purpose,
            slot,
            memory_mib,
            storage_mib,
        } => send(
            client,
            "/v1/capacity-reservations",
            json!({"request_key":request_key,"purpose":purpose,"memory_mib":memory_mib,"storage_mib":storage_mib,"slot_id":slot}),
        ),
        Operation::ListReservations => client.request("/v1/capacity-reservations", None),
        Operation::ReleaseReservation { reservation } => send(
            client,
            &format!(
                "/v1/capacity-reservations/{}/release",
                check_lease_id(&reservation)?
            ),
            json!({}),
        ),
        Operation::IssueTaskCredential {
            task_ref,
            seconds,
            write_token,
        } => private_grant(
            client,
            "/v1/task-credentials",
            json!({"task_ref":task_ref,"seconds":seconds}),
            &write_token,
        ),
        Operation::RevokeTaskCredential { task_ref } => send(
            client,
            "/v1/task-credentials",
            json!({"task_ref":task_ref,"revoke":true}),
        ),
    }
}

fn main() -> ExitCode {
    match execute(Args::parse()) {
        Ok(document) => {
            println!("{document}");
            ExitCode::SUCCESS
        }
        Err(problem) => {
            eprintln!("{}", problem.response);
            ExitCode::from(problem.exit_code())
        }
    }
}
