use std::{
    collections::BTreeSet,
    io::Read,
    process::{Command, Stdio},
    time::Duration,
};

use reqwest::Method;
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use wait_timeout::ChildExt;

use crate::{
    Rejected,
    provider::unavailable,
    proxmox::{
        Proxmox, TaskKind, api_id, as_list, config_text, escape, first_property, identifier,
        truthy, uuid_field,
    },
    tokens::{hash, hex},
};

#[derive(Clone, Copy, Debug, Default, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Shape {
    pub vcpus: i64,
    pub memory_mib: i64,
    pub disk_mib: i64,
}

impl Shape {
    pub fn recorded(self, row: &Value) -> Result<Self, Rejected> {
        let mut shape = self.for_request(&row["requirements"])?;
        if row["request_sized"] != 1 {
            // Earlier enrollments sized each lease at least as large as the
            // default. Preserve that calculation through recovery and grow.
            shape.vcpus = shape.vcpus.max(self.vcpus);
            shape.memory_mib = shape.memory_mib.max(self.memory_mib);
        }
        Ok(shape)
    }

    pub fn for_request(self, request: &Value) -> Result<Self, Rejected> {
        // PVE QemuServer::Memory memory_fmt.current.minimum is 16 MiB.
        // A bootable recipe may require more than this API minimum.
        let memory_mib = request["memory_mib"]
            .as_i64()
            .unwrap_or(self.memory_mib)
            .max(16);
        let disk = self
            .disk_mib
            .max(request["disk_mib"].as_i64().unwrap_or_default());
        let disk_mib = disk
            .checked_add(1023)
            .map(|value| value / 1024 * 1024)
            .ok_or_else(shape_unverified)?;
        Ok(Self {
            vcpus: request["vcpus"].as_i64().unwrap_or(self.vcpus),
            memory_mib,
            disk_mib,
        })
    }
}

#[derive(Clone, Debug, PartialEq)]
pub(crate) struct LeaseImage {
    pub version: String,
    pub sha256: String,
    pub file: std::path::PathBuf,
}

impl LeaseImage {
    fn open(value: &Value) -> Result<Option<Self>, Rejected> {
        if value.is_null() {
            return Ok(None);
        }
        let version = value["version"].as_str().filter(|v| identifier(v)).ok_or_else(invalid)?;
        let sha256 = value["sha256"].as_str().filter(|v| hex(v, 64)).ok_or_else(invalid)?;
        let file = value["file"]
            .as_str()
            .filter(|path| path.starts_with('/'))
            .ok_or_else(invalid)?;
        Ok(Some(Self {
            version: version.to_owned(),
            sha256: sha256.to_owned(),
            file: file.into(),
        }))
    }

    /// The marker an installed template carries in its description.
    pub fn marker(&self) -> String {
        format!("sha256={}", self.sha256)
    }
}

#[derive(Clone)]
pub(crate) struct DynamicScope {
    pub storage: String,
    pub pool: Option<String>,
    pub template_id: String,
    template_name: String,
    template_uuid: String,
    template_volume: String,
    pub default: Shape,
    /// Preserved solely for the enrolled legacy identity.
    pub maximum: Option<Shape>,
    /// Proxmox storage type of the lease disks: `dir`, or a block pool
    /// (`lvmthin`, `zfspool`) whose volumes are named `STORE:vm-ID-disk-N`.
    pub storage_type: &'static str,
    thin: bool,
    /// Several leases share the Proxmox pool; each owns only its guest ID.
    pub shared_pool: bool,
    inventory_command: Option<Vec<String>>,
    /// The versioned lease image the host's template must carry. The image is
    /// built once and installed on every host by `lab-allocator --install-images`.
    pub image: Option<LeaseImage>,
    qualification: Option<Value>,
    pub online_disk_growth: bool,
    /// Pools that offer each lease a console on its own guest.
    pub console: Option<ConsoleScope>,
    /// Pools that serve owner-registered images keep one template per image
    /// digest in the top of their guest range instead of one fixed template.
    pub custom: Option<CustomImages>,
}

/// A custom-image pool's template range and legacy binding field.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct CustomImages {
    pub first: u64,
    pub last: u64,
    pub max_disk_mib: Option<i64>,
}

impl CustomImages {
    /// The last `templates` IDs of the guest range hold templates; the rest
    /// are lease slots.
    pub fn open(value: &Value, first: u64, last: u64) -> Result<Option<Self>, Rejected> {
        if value.is_null() {
            return Ok(None);
        }
        let map = value.as_object().ok_or_else(invalid)?;
        let templates = value["templates"].as_u64().filter(|count| *count >= 1);
        let max_disk_mib = value
            .get("max_disk_mib")
            .map(|disk| disk.as_i64().ok_or_else(invalid))
            .transpose()?;
        let templates = templates.ok_or_else(invalid)?;
        if map.len() != 1 + usize::from(max_disk_mib.is_some())
            || last < first
            || templates > last - first
        {
            return Err(invalid());
        }
        Ok(Some(Self {
            first: last + 1 - templates,
            last,
            max_disk_mib,
        }))
    }
}

pub(crate) fn image_required() -> Rejected {
    Rejected::new(
        "image_required",
        "This pool serves registered images; name one with image.",
        422,
    )
}

/// A pool's own-VM console settings: optionally the ISO-only storage whose
/// content is the allowed ISO set.
#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ConsoleScope {
    pub iso_storage: Option<String>,
    /// The cluster CA the owner's client pins; read from the pool's
    /// `proxmox.ca_file` when the slot opens.
    pub ca_pem: String,
}

impl ConsoleScope {
    pub fn open(value: &Value) -> Result<Option<Self>, Rejected> {
        if value.is_null() {
            return Ok(None);
        }
        let map = value.as_object().ok_or_else(invalid)?;
        if map.keys().any(|key| key != "iso_storage") {
            return Err(invalid());
        }
        let iso_storage = match map.get("iso_storage") {
            None => None,
            Some(Value::String(name)) if identifier(name) => Some(name.clone()),
            Some(_) => return Err(invalid()),
        };
        Ok(Some(Self {
            iso_storage,
            ca_pem: String::new(),
        }))
    }
}

/// A CD-ROM holding an ISO from the pool's allowed ISO storage, which a console
/// owner may attach; it is not a volume the lease owns or must delete.
pub(crate) fn allowed_cdrom(value: &str, iso_storage: Option<&str>) -> bool {
    let mut properties = value.split(',');
    let volume = properties.next().unwrap_or_default();
    let Some(name) = iso_storage
        .and_then(|storage| volume.strip_prefix(storage))
        .and_then(|rest| rest.strip_prefix(":iso/"))
    else {
        return false;
    };
    !name.is_empty() && !name.contains('/') && !name.starts_with('.') && properties.any(|property| property == "media=cdrom")
}

pub(crate) fn console_failed() -> Rejected {
    Rejected::new(
        "console_provider_failed",
        "The host helper did not complete the console operation. Retry.",
        502,
    )
}

/// The pool helper's SSH command with `words` in place of its trailing
/// inventory verb.
pub(crate) fn helper_command(inventory: &[String], words: &[&str]) -> Option<Vec<String>> {
    let (last, head) = inventory.split_last()?;
    if last != "inventory" {
        return None;
    }
    Some(head.iter().cloned().chain(words.iter().map(|word| (*word).to_owned())).collect())
}

fn invalid() -> Rejected {
    Rejected::new(
        "provider_configuration_invalid",
        "Verify the enrolled Proxmox image, storage and capacity.",
        503,
    )
}

fn image_operation_failed() -> Rejected {
    // SSH and helper stderr may contain private data. The reason is persisted
    // in the image registry and returned to clients.
    Rejected::new(
        "image_install_failed",
        "The host helper did not complete the image operation.",
        502,
    )
}

fn image_command(
    inventory: &[String],
    words: &[&str],
    uploading: bool,
) -> Result<Vec<String>, Rejected> {
    match (words, uploading) {
        (["custom-install-v2", _, _, _, _], true)
        | (["custom-fence-v2" | "custom-page" | "custom-remove", _], false) => {
            helper_command(inventory, words).ok_or_else(image_operation_failed)
        }
        _ => Err(image_operation_failed()),
    }
}

fn image_stream(ticket: String, file: std::fs::File) -> impl Read + Send {
    // The fence reply has already passed uuid_field. Exactly 36 ASCII bytes
    // and LF precede the original compressed bytes, outside the digest.
    let mut prefix = ticket.into_bytes();
    prefix.push(b'\n');
    std::io::Cursor::new(prefix).chain(file)
}

fn image_reply(output: std::process::Output) -> Result<Value, Rejected> {
    if !output.status.success() {
        return Err(image_operation_failed());
    }
    serde_json::from_slice(&output.stdout).map_err(|_| image_operation_failed())
}

fn template_changed(reason: &str) -> Rejected {
    Rejected::new("template_identity_changed", reason, 409)
}

fn identity_changed(reason: &str) -> Rejected {
    Rejected::new("dynamic_identity_changed", reason, 409)
}

fn shape_unverified() -> Rejected {
    Rejected::new(
        "dynamic_shape_unverified",
        "The provider did not confirm the requested clone resources.",
        409,
    )
}

fn volume_unowned(reason: &str) -> Rejected {
    Rejected::new("unowned_volume", reason, 409)
}

fn storage_unverified() -> Rejected {
    Rejected::new(
        "dynamic_storage_unverified",
        "Owned physical volume inventory could not be verified.",
        409,
    )
}

/// The host's inventory helper could not run or answer. That is a host-wide
/// failure, so trying the pool's other guest IDs cannot succeed.
fn inventory_unavailable() -> Rejected {
    Rejected::new(
        "dynamic_inventory_unavailable",
        "The host's volume inventory helper did not answer.",
        503,
    )
}

fn lease_name(lease: &str) -> Result<String, Rejected> {
    hex(lease, 32)
        .then(|| format!("lease-{lease}"))
        .ok_or_else(|| Rejected::new("unknown_lease", "No lease has this identifier.", 404))
}

pub(crate) fn legacy_json(value: &Value, spaces: bool) -> String {
    let sep = if spaces { ", " } else { "," };
    let entry = if spaces { ": " } else { ":" };
    match value {
        Value::Array(items) => format!(
            "[{}]",
            items
                .iter()
                .map(|item| legacy_json(item, spaces))
                .collect::<Vec<_>>()
                .join(sep)
        ),
        Value::Object(items) => {
            let mut items: Vec<_> = items.iter().collect();
            items.sort_unstable_by_key(|(key, _)| *key);
            format!(
                "{{{}}}",
                items
                    .into_iter()
                    .map(|(key, value)| format!(
                        "{}{entry}{}",
                        legacy_json(&json!(key), spaces),
                        legacy_json(value, spaces)
                    ))
                    .collect::<Vec<_>>()
                    .join(sep)
            )
        }
        Value::String(_) => {
            use std::fmt::Write as _;
            let mut text = String::new();
            for character in value.to_string().chars() {
                if character < '\u{7f}' {
                    text.push(character);
                } else {
                    for unit in character.encode_utf16(&mut [0; 2]) {
                        write!(&mut text, "\\u{unit:04x}")
                            .expect("writing to a String cannot fail");
                    }
                }
            }
            text
        }
        _ => value.to_string(),
    }
}

pub(crate) fn disk_mib(config: &Value) -> Result<i64, Rejected> {
    let mut sizes = config["scsi0"]
        .as_str()
        .ok_or_else(shape_unverified)?
        .split(',')
        .filter_map(|part| part.strip_prefix("size="));
    let size = sizes
        .next()
        .and_then(|value| value.strip_suffix('G'))
        .filter(|value| !value.starts_with('0') && value.bytes().all(|b| b.is_ascii_digit()))
        .and_then(|value| value.parse::<i64>().ok())
        .and_then(|value| value.checked_mul(1024))
        .ok_or_else(shape_unverified)?;
    if sizes.next().is_some() {
        return Err(shape_unverified());
    }
    Ok(size)
}

fn numbered(key: &str, prefixes: &[&str]) -> bool {
    prefixes.iter().any(|prefix| {
        key.strip_prefix(prefix)
            .is_some_and(|tail| !tail.is_empty() && tail.bytes().all(|byte| byte.is_ascii_digit()))
    })
}

fn network(config: &Value) -> Result<Vec<&str>, Rejected> {
    let failed = || {
        Rejected::new(
            "recipe_network_unverified",
            "The recipe needs a single active DHCP interface.",
            409,
        )
    };
    let values = config.as_object().ok_or_else(failed)?;
    let net = values
        .keys()
        .filter(|name| numbered(name, &["net"]))
        .collect::<Vec<_>>();
    let ip = values
        .keys()
        .filter(|name| numbered(name, &["ipconfig"]))
        .collect::<Vec<_>>();
    if net != ["net0"] || ip != ["ipconfig0"] || config["ipconfig0"] != "ip=dhcp" {
        return Err(failed());
    }
    let mut parts = config["net0"].as_str().ok_or_else(failed)?.split(',');
    let mac = parts
        .next()
        .and_then(|value| value.strip_prefix("virtio="))
        .ok_or_else(failed)?;
    let groups: Vec<_> = mac.split(':').collect();
    if groups.len() != 6
        || !groups
            .iter()
            .all(|part| part.len() == 2 && part.bytes().all(|byte| byte.is_ascii_hexdigit()))
    {
        return Err(failed());
    }
    let mut options: Vec<_> = parts.collect();
    if options
        .iter()
        .filter(|item| item.starts_with("bridge="))
        .count()
        != 1
        || options.contains(&"link_down=1")
    {
        return Err(failed());
    }
    options.sort_unstable();
    Ok(options)
}

fn command_files(command: &[String]) -> Result<Vec<Value>, Rejected> {
    let (program, args) = command.split_first().ok_or_else(inventory_unavailable)?;
    let mut child = Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|_| inventory_unavailable())?;
    let stdout = child.stdout.take().expect("piped stdout");
    let read = std::thread::spawn(move || {
        let mut bytes = Vec::new();
        stdout
            .take(64 * 1024 + 1)
            .read_to_end(&mut bytes)
            .map(|_| bytes)
    });
    let result = child.wait_timeout(Duration::from_secs(8));
    if !matches!(&result, Ok(Some(_))) {
        child.kill().map_err(|_| inventory_unavailable())?;
        child.wait().map_err(|_| inventory_unavailable())?;
        return Err(inventory_unavailable());
    }
    let status = result
        .map_err(|_| inventory_unavailable())?
        .expect("completed command");
    let bytes = read
        .join()
        .map_err(|_| inventory_unavailable())?
        .map_err(|_| inventory_unavailable())?;
    if !status.success() || bytes.len() > 64 * 1024 {
        return Err(inventory_unavailable());
    }
    as_list(serde_json::from_slice(&bytes).map_err(|_| inventory_unavailable())?)
        .map_err(|_| inventory_unavailable())
}

impl DynamicScope {
    pub fn open(settings: &Value, api: &Proxmox, storage: &str) -> Result<Self, Rejected> {
        let optional_name = |key: &str| match &settings[key] {
            Value::Null => Ok(None),
            Value::String(name) if identifier(name) => Ok(Some(name.clone())),
            _ => Err(invalid()),
        };
        let custom = settings.get("custom_images").is_some();
        let (template_id, template_name, template_uuid, template_volume) = if custom {
            // Each lease brings its image's template; see `for_image`.
            if ["template_id", "template_name", "template_uuid", "template_volume", "image", "qualification"]
                .iter()
                .any(|key| settings.get(*key).is_some())
            {
                return Err(invalid());
            }
            Default::default()
        } else {
            (
                api_id(&settings["template_id"])
                    .filter(|value| *value != api.guest_id)
                    .ok_or_else(invalid)?,
                config_text(settings, "template_name")?.to_owned(),
                uuid_field(&settings["template_uuid"])
                    .ok_or_else(invalid)?
                    .to_owned(),
                config_text(settings, "template_volume")?.to_owned(),
            )
        };
        let default: Shape =
            serde_json::from_value(settings["default"].clone()).map_err(|_| invalid())?;
        let maximum: Option<Shape> = match &settings["maximum"] {
            Value::Null => None,
            value => Some(serde_json::from_value(value.clone()).map_err(|_| invalid())?),
        };
        let storage_type = match settings["storage_type"].as_str() {
            None if settings["storage_type"].is_null() => "dir",
            Some("dir") => "dir",
            Some("lvmthin") => "lvmthin",
            Some("zfspool") => "zfspool",
            _ => return Err(invalid()),
        };
        let thin = storage_type != "dir";
        let positive = default.vcpus > 0 && default.memory_mib > 0 && default.disk_mib > 0;
        if !identifier(storage)
            || (!custom && !identifier(&template_name))
            || (!custom && !template_volume.starts_with(&format!("{storage}:")))
            || !positive
            || default.disk_mib % 1024 != 0
        {
            return Err(invalid());
        }
        let inventory_command = if settings["inventory_command"].is_null() {
            None
        } else {
            let args: Vec<String> = serde_json::from_value(settings["inventory_command"].clone())
                .map_err(|_| invalid())?;
            if args.is_empty() || args.iter().any(String::is_empty) {
                return Err(invalid());
            }
            Some(args)
        };
        let qualification = if settings["qualification"].is_null() {
            None
        } else {
            let record = &settings["qualification"];
            let valid = record.as_object().is_some_and(|map| map.len() == 3)
                && ["image_sha256", "template_config_sha256"]
                    .into_iter()
                    .all(|key| record[key].as_str().is_some_and(|value| hex(value, 64)))
                && record["bootstrap_revision"]
                    .as_str()
                    .is_some_and(identifier);
            if !valid {
                return Err(invalid());
            }
            Some(record.clone())
        };
        Ok(Self {
            storage: storage.to_owned(),
            pool: optional_name("pool")?,
            template_id,
            template_name,
            template_uuid,
            template_volume,
            default,
            maximum,
            storage_type,
            thin,
            shared_pool: false,
            inventory_command,
            image: LeaseImage::open(&settings["image"])?,
            qualification,
            online_disk_growth: settings
                .get("online_disk_growth")
                .map(|value| value.as_bool().ok_or_else(invalid))
                .transpose()?
                .unwrap_or(false),
            console: ConsoleScope::open(&settings["console"])?,
            custom: None,
        })
    }

    pub fn identity(&self, api: &Proxmox) -> Vec<Value> {
        if let Some(custom) = &self.custom {
            return vec![
                json!(api.base()),
                json!(api.node),
                json!(api.guest_id),
                json!(api.identity),
                json!(self.storage),
                json!({"custom_images":{"first":custom.first,"last":custom.last,"max_disk_mib":custom.max_disk_mib}}),
                json!(self.default),
                json!({"storage_type":self.storage_type,"shared_pool":self.shared_pool}),
                json!(self.pool),
            ];
        }
        let mut binding = vec![
            json!(api.base()),
            json!(api.node),
            json!(api.guest_id),
            json!(api.identity),
            json!(self.storage),
            json!(self.template_id),
            json!(self.template_name),
            json!(self.template_uuid),
            json!(self.template_volume),
            json!(self.default),
        ];
        // Legacy single-guest scopes keep their recorded binding unchanged.
        match self.maximum {
            Some(maximum) => binding.push(json!(maximum)),
            None => binding.push(json!({"storage_type":self.storage_type,"shared_pool":self.shared_pool})),
        }
        if let Some(pool) = &self.pool {
            binding.push(json!(pool));
        }
        if let Some(qualification) = &self.qualification {
            binding.push(qualification.clone());
        }
        binding
    }

    fn volume_prefix(&self, guest: &str) -> String {
        if self.thin {
            format!("{}:vm-{guest}-disk-", self.storage)
        } else {
            format!("{}:{guest}/vm-{guest}-disk-", self.storage)
        }
    }

    fn cloud_init_volume(&self, guest: &str) -> String {
        if self.thin {
            format!("{}:vm-{guest}-cloudinit", self.storage)
        } else {
            format!("{}:{guest}/vm-{guest}-cloudinit.raw", self.storage)
        }
    }

    fn template_route(&self, api: &Proxmox) -> String {
        format!("/nodes/{}/qemu/{}", api.node, self.template_id)
    }

    pub fn template_config(&self, api: &Proxmox) -> Result<Value, Rejected> {
        let config = api.get(&format!("{}/config", self.template_route(api)))?;
        let uuid = format!("uuid={}", self.template_uuid);
        if config["name"] != self.template_name
            || config["template"] != 1
            || config["ipconfig0"] != "ip=dhcp"
            || truthy(&config["lock"])
            || first_property(&config["scsi0"]) != Some(&self.template_volume)
            || !config["smbios1"]
                .as_str()
                .is_some_and(|meta| meta.split(',').any(|item| item == uuid))
            || disk_mib(&config).ok() != Some(self.default.disk_mib)
        {
            return Err(template_changed(
                "The enrolled clean DHCP template could not be verified.",
            ));
        }
        if let Some(image) = &self.image {
            let installed = config["description"]
                .as_str()
                .is_some_and(|text| text.split_whitespace().any(|word| word == image.marker()));
            if !installed {
                return Err(template_changed(&format!(
                    "This host's lease template is not image {}; run lab-allocator --install-images.",
                    image.version
                )));
            }
        }
        if let Some(qualification) = &self.qualification {
            let mut clean = config.clone();
            let object = clean.as_object_mut().ok_or_else(unavailable)?;
            object.remove("digest");
            object.remove("lock");
            if qualification["template_config_sha256"] != hash(&legacy_json(&clean, false)) {
                return Err(template_changed(
                    "The versioned template configuration changed.",
                ));
            }
            network(&config)?;
        }
        Ok(config)
    }

    pub fn preflight_storage(&self, status: &Value) -> Result<(), Rejected> {
        if self.qualification.is_some()
            && (status["type"] != self.storage_type
                || !status["content"]
                    .as_str()
                    .is_some_and(|value| value.split(',').any(|item| item == "images")))
        {
            return Err(Rejected::new(
                "recipe_storage_unverified",
                "The qualified raw full-clone recipe requires directory storage with VM images enabled.",
                409,
            ));
        }
        Ok(())
    }

    /// This pool's scope bound to one lease's image template: clones,
    /// identity checks and sizing then use that template and its disk.
    pub fn for_image(&self, pin: &Value) -> Result<Self, Rejected> {
        let custom = self.custom.ok_or_else(|| {
            Rejected::new(
                "image_unsupported",
                "This pool serves only its own image.",
                422,
            )
        })?;
        let pin = crate::custom_images::template_pin(pin, (custom.first, custom.last))?;
        let text = |key: &str| pin[key].as_str().unwrap_or_default().to_owned();
        let digest = text("sha256");
        let template_id = text("template_id");
        Ok(Self {
            template_volume: format!("{}:base-{template_id}-disk-0", self.storage),
            template_id,
            template_name: text("template_name"),
            template_uuid: text("template_uuid"),
            default: Shape {
                disk_mib: pin["disk_mib"].as_i64().unwrap_or_default(),
                ..self.default
            },
            image: Some(LeaseImage {
                version: text("template_name"),
                sha256: digest,
                file: std::path::PathBuf::new(),
            }),
            ..Clone::clone(self)
        })
    }

    /// Only install accepts input. Keep the ticket out of both SSH and sudo argv.
    pub(crate) fn image_helper(
        &self,
        words: &[&str],
        upload: Option<(String, std::fs::File)>,
        timeout: Duration,
    ) -> Result<Value, Rejected> {
        let inventory = self
            .inventory_command
            .as_deref()
            .ok_or_else(image_operation_failed)?;
        let command = image_command(inventory, words, upload.is_some())?;
        let (program, args) = command.split_first().ok_or_else(image_operation_failed)?;
        let mut child = Command::new(program);
        child.args(args);
        let output = match upload {
            Some((ticket, file)) => crate::process::bounded_stream(
                &mut child,
                image_stream(ticket, file),
                timeout,
                64 * 1024,
            ),
            None => crate::process::bounded(&mut child, None, timeout, 64 * 1024),
        }
        .map_err(|_| image_operation_failed())?;
        image_reply(output)
    }

    /// Runs one console verb on the pool's host helper and returns its JSON
    /// reply. The reply may hold a token secret, so it is never logged.
    pub(crate) fn helper_reply(&self, words: &[&str]) -> Result<Value, Rejected> {
        let command = self
            .inventory_command
            .as_deref()
            .and_then(|inventory| helper_command(inventory, words))
            .ok_or_else(console_failed)?;
        let (program, args) = command.split_first().ok_or_else(console_failed)?;
        let output = crate::process::bounded(
            Command::new(program).args(args),
            None,
            Duration::from_secs(30),
            64 * 1024,
        )
        .map_err(|_| console_failed())?;
        if !output.status.success() {
            return Err(console_failed());
        }
        serde_json::from_slice(&output.stdout).map_err(|_| console_failed())
    }

    fn storage_files(&self, api: &Proxmox) -> Result<BTreeSet<String>, Rejected> {
        let mut command = self
            .inventory_command
            .clone()
            .ok_or_else(inventory_unavailable)?;
        if self.shared_pool {
            // The host helper accepts only the enrolled pool's guest IDs.
            command.push(api.guest_id.clone());
        }
        let files = command_files(&command)?;
        if files.len() > 8 {
            return Err(storage_unverified());
        }
        files
            .iter()
            .map(|entry| {
                if !entry.as_object().is_some_and(|object| object.len() == 1) {
                    return Err(storage_unverified());
                }
                entry["volid"]
                    .as_str()
                    .map(str::to_owned)
                    .ok_or_else(storage_unverified)
            })
            .collect()
    }

    pub fn verify_absent(&self, api: &Proxmox) -> Result<(), Rejected> {
        let held = || {
            Rejected::new(
                "dynamic_scope_occupied",
                "The enrolled guest ID or its scoped storage is occupied.",
                409,
            )
        };
        let inventory = as_list(api.audit("/cluster/resources?type=vm")?)?;
        if inventory
            .iter()
            .any(|row| api_id(&row["vmid"]).is_some_and(|id| id == api.guest_id))
            || !self.storage_files(api)?.is_empty()
        {
            return Err(held());
        }
        if let Some(pool) = &self.pool {
            let members = api.get(&format!("/pools/{}", escape(pool)))?["members"].clone();
            let occupied = if self.shared_pool {
                members
                    .as_array()
                    .ok_or_else(unavailable)?
                    .iter()
                    .any(|member| api_id(&member["vmid"]).is_some_and(|id| id == api.guest_id))
            } else {
                members != json!([])
            };
            if occupied {
                return Err(held());
            }
        }
        Ok(())
    }

    pub fn clone(&self, api: &Proxmox, lease: &str) -> Result<Value, Rejected> {
        let pool = self.pool.as_deref().ok_or_else(|| {
            Rejected::new(
                "dynamic_scope_unverified",
                "Enroll a dedicated pool before allocating new clones.",
                409,
            )
        })?;
        self.template_config(api)?;
        self.verify_absent(api)?;
        api.modify(
            Method::POST,
            &format!("{}/clone", self.template_route(api)),
            Some(&[
                ("newid", &api.guest_id),
                ("name", &lease_name(lease)?),
                ("full", "1"),
                ("format", "raw"),
                ("storage", &self.storage),
                ("pool", pool),
            ]),
        )
    }

    fn attached_volume(&self, api: &Proxmox, config: &Value) -> Result<String, Rejected> {
        let mut boot = Vec::new();
        let mut cloud_init = None;
        let owned_prefix = self.volume_prefix(&api.guest_id);
        let expected_cloud = self.cloud_init_volume(&api.guest_id);
        let suffix = if self.thin { "" } else { ".raw" };
        for (key, value) in config.as_object().ok_or_else(unavailable)? {
            if !numbered(
                key,
                &[
                    "scsi", "sata", "ide", "virtio", "unused", "efidisk", "tpmstate",
                ],
            ) {
                continue;
            }
            let volume = first_property(value).ok_or_else(unavailable)?;
            if volume == "none" {
                continue;
            }
            if key == "ide2" && volume == expected_cloud {
                cloud_init = Some(volume);
                continue;
            }
            if let Some(console) = &self.console
                && value.as_str().is_some_and(|text| allowed_cdrom(text, console.iso_storage.as_deref()))
            {
                continue;
            }
            let valid = volume
                .strip_prefix(&owned_prefix)
                .and_then(|tail| tail.strip_suffix(suffix))
                .is_some_and(|suffix| {
                    !suffix.is_empty() && suffix.bytes().all(|byte| byte.is_ascii_digit())
                });
            if !valid {
                return Err(volume_unowned(
                    "The guest contains a volume outside its enrolled staging scope.",
                ));
            }
            boot.push((key.as_str(), volume));
        }
        let [("scsi0", volume)] = boot.as_slice() else {
            return Err(volume_unowned(
                "The dynamic recipe requires one enrolled boot volume.",
            ));
        };
        let mut owned = self.storage_files(api)?;
        if let Some(cloud_init) = cloud_init {
            owned.remove(cloud_init);
        }
        if owned != BTreeSet::from([(*volume).to_owned()]) {
            return Err(volume_unowned(
                "Scoped storage does not match the guest’s attached boot volume.",
            ));
        }
        Ok((*volume).to_owned())
    }

    pub fn describe(&self, api: &Proxmox, lease: &str) -> Result<Value, Rejected> {
        if let Some(pool) = &self.pool {
            let reply = api.get(&format!("/pools/{}", escape(pool)))?;
            let owned = |member: &Value| {
                member["type"] == "qemu"
                    && member["node"] == api.node
                    && api_id(&member["vmid"]).is_some_and(|id| id == api.guest_id)
            };
            let exact = reply["members"].as_array().is_some_and(|members| {
                if self.shared_pool {
                    members
                        .iter()
                        .filter(|member| api_id(&member["vmid"]).is_some_and(|id| id == api.guest_id))
                        .count()
                        == 1
                        && members.iter().any(owned)
                } else {
                    members.len() == 1 && owned(&members[0])
                }
            });
            if !exact {
                return Err(identity_changed(
                    "The allocation pool does not contain exactly the owned clone.",
                ));
            }
        }
        let config = api.get(&format!("{}/config", api.guest_route()))?;
        if config["name"] != lease_name(lease)?
            || truthy(&config["template"])
            || truthy(&config["lock"])
            || config["ipconfig0"] != "ip=dhcp"
        {
            return Err(identity_changed(
                "The allocated clone failed exact identity or DHCP verification.",
            ));
        }
        if self.qualification.is_some()
            && network(&config)? != network(&self.template_config(api)?)?
        {
            return Err(Rejected::new(
                "recipe_network_unverified",
                "The clone network differs from the enrolled template.",
                409,
            ));
        }
        let mut found = config["smbios1"]
            .as_str()
            .ok_or_else(unavailable)?
            .split(',')
            .filter_map(|value| value.strip_prefix("uuid="));
        let hardware = found
            .next()
            .ok_or_else(|| identity_changed("The clone lacks an independent hardware identity."))?;
        if found.next().is_some()
            || hardware == self.template_uuid
            || uuid_field(&json!(hardware)).is_none()
        {
            return Err(identity_changed(
                "The clone lacks an independent hardware identity.",
            ));
        }
        let volume = self.attached_volume(api, &config)?;
        let generation = uuid_field(&config["vmgenid"])
            .ok_or_else(|| identity_changed("The clone lacks an independent VM generation."))?;
        Ok(json!({"uuid":hardware,"volume":volume,"generation":generation}))
    }

    pub(crate) fn config_matches(
        &self,
        api: &Proxmox,
        lease: &str,
        pins: &Value,
        shape: Shape,
        check_disk: bool,
    ) -> Result<i64, Rejected> {
        let current = api.get(&format!("{}/config", api.guest_route()))?;
        let disk = disk_mib(&current)?;
        let number = |key: &str| {
            current[key]
                .as_i64()
                .or_else(|| current[key].as_str()?.parse().ok())
        };
        if self.describe(api, lease)? != *pins
            || number("memory") != Some(shape.memory_mib)
            || number("cores") != Some(shape.vcpus)
            || truthy(&current["lock"])
            || (check_disk && disk != shape.disk_mib)
        {
            return Err(shape_unverified());
        }
        Ok(disk)
    }

    pub fn apply_shape(
        &self,
        api: &Proxmox,
        lease: &str,
        pins: &Value,
        shape: Shape,
    ) -> Result<i64, Rejected> {
        if self.describe(api, lease)? != *pins {
            return Err(identity_changed(
                "The clone identity changed before sizing.",
            ));
        }
        api.modify(
            Method::PUT,
            &format!("{}/config", api.guest_route()),
            Some(&[
                ("memory", &shape.memory_mib.to_string()),
                ("cores", &shape.vcpus.to_string()),
                ("sockets", "1"),
                ("balloon", "0"),
            ]),
        )?;
        self.config_matches(api, lease, pins, shape, false)
    }

    pub fn verify_shape(
        &self,
        api: &Proxmox,
        lease: &str,
        pins: &Value,
        shape: Shape,
    ) -> Result<(), Rejected> {
        self.config_matches(api, lease, pins, shape, true)
            .map(|_| ())
    }

    pub fn resize(
        &self,
        api: &Proxmox,
        lease: &str,
        pins: &Value,
        shape: Shape,
    ) -> Result<Value, Rejected> {
        let old = self.config_matches(api, lease, pins, shape, false)?;
        if old >= shape.disk_mib {
            return Err(shape_unverified());
        }
        api.modify(
            Method::PUT,
            &format!("{}/resize", api.guest_route()),
            Some(&[
                ("disk", "scsi0"),
                ("size", &format!("{}G", shape.disk_mib / 1024)),
            ]),
        )
    }

    pub fn recent_clone_tasks(&self, api: &Proxmox) -> Result<BTreeSet<String>, Rejected> {
        api.recent_tasks(&self.template_id, TaskKind::Clone)
    }

    /// Clone tasks that created this guest ID. A clone task is filed under the
    /// template, so when several pool guests clone at once only the task log's
    /// first line tells them apart.
    pub fn guest_clone_tasks(&self, api: &Proxmox) -> Result<BTreeSet<String>, Rejected> {
        let mut found = BTreeSet::new();
        for task in self.recent_clone_tasks(api)? {
            let log = api.get(&format!(
                "/nodes/{}/tasks/{}/log?limit=1",
                api.node,
                escape(&task)
            ))?;
            if clone_log_creates(&log, &self.template_id, &api.guest_id) {
                found.insert(task);
            }
        }
        Ok(found)
    }
}

fn clone_log_creates(log: &Value, template: &str, guest: &str) -> bool {
    let expected = format!("creating a clone of VM {template} with ID {guest}");
    log.as_array()
        .and_then(|lines| lines.first())
        .is_some_and(|line| line["t"] == expected.as_str())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn a_clone_task_is_matched_to_its_new_guest_by_its_log() {
        let log = json!([{"n":1,"t":"creating a clone of VM 3299 with ID 3301"}]);
        assert!(clone_log_creates(&log, "3299", "3301"));
        assert!(!clone_log_creates(&log, "3299", "3302"));
        assert!(!clone_log_creates(&log, "3399", "3301"));
        assert!(!clone_log_creates(&json!([]), "3299", "3301"));
        assert!(!clone_log_creates(&json!({"t":"x"}), "3299", "3301"));
    }

    #[test]
    fn admitted_disk_size_rounds_up_without_changing_other_requirements() {
        let default = Shape {
            vcpus: 1,
            memory_mib: 512,
            disk_mib: 8192,
        };
        assert_eq!(
            default
                .for_request(&json!({"vcpus":2,"disk_mib":8200}))
                .unwrap(),
            Shape {
                vcpus: 2,
                memory_mib: 512,
                disk_mib: 9216
            }
        );
        assert_eq!(
            disk_mib(&json!({"scsi0":"scope:vm-901.raw,size=9G"})).unwrap(),
            9216
        );
        assert!(disk_mib(&json!({"scsi0":"scope:vm-901.raw,size=9G,size=10G"})).is_err());
    }

    #[test]
    fn existing_leases_retain_their_original_shape() {
        let default = Shape {
            vcpus: 4,
            memory_mib: 4096,
            disk_mib: 8192,
        };
        let mut row = json!({"requirements":{"vcpus":1,"memory_mib":1024}});
        assert_eq!(default.recorded(&row).unwrap(), default);
        row["request_sized"] = json!(1);
        assert_eq!(
            default.recorded(&row).unwrap(),
            Shape {
                vcpus: 1,
                memory_mib: 1024,
                ..default
            }
        );
    }

    #[test]
    fn the_legacy_identity_and_configuration_digest_use_their_original_encoding() {
        let value = json!(["configuration", {"z":"x", "a":"λ😄"}]);
        assert_eq!(
            legacy_json(&value, true),
            "[\"configuration\", {\"a\": \"\\u03bb\\ud83d\\ude04\", \"z\": \"x\"}]"
        );
        assert_eq!(
            legacy_json(&value, false),
            "[\"configuration\",{\"a\":\"\\u03bb\\ud83d\\ude04\",\"z\":\"x\"}]"
        );
    }

    #[test]
    fn only_a_cdrom_from_the_allowed_iso_storage_is_not_a_foreign_volume() {
        let isos = Some("lease-isos");
        assert!(allowed_cdrom("lease-isos:iso/cachyos.iso,media=cdrom,size=3G", isos));
        assert!(!allowed_cdrom("lease-isos:iso/cachyos.iso,media=cdrom", None));
        assert!(!allowed_cdrom("lease-isos:iso/cachyos.iso,size=3G", isos));
        assert!(!allowed_cdrom("local:iso/other.iso,media=cdrom", isos));
        assert!(!allowed_cdrom("lease-isos:vm-1-disk-0,media=cdrom", isos));
        assert!(!allowed_cdrom("lease-isos:iso/,media=cdrom", isos));
        assert!(!allowed_cdrom("lease-isos:iso/../x.iso,media=cdrom", isos));
        assert!(!allowed_cdrom("/dev/sr0,media=cdrom", isos));
    }

    #[test]
    fn a_console_scope_names_at_most_an_iso_storage() {
        assert!(ConsoleScope::open(&json!(null)).unwrap().is_none());
        assert_eq!(ConsoleScope::open(&json!({})).unwrap().unwrap().iso_storage, None);
        assert_eq!(
            ConsoleScope::open(&json!({"iso_storage":"lease-isos"})).unwrap().unwrap().iso_storage.as_deref(),
            Some("lease-isos")
        );
        for bad in [json!({"iso_storage":""}), json!({"iso_storage":"a b"}), json!({"other":1}), json!(true)] {
            assert!(ConsoleScope::open(&bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn install_header_and_binary_body_use_only_the_input_pipe() {
        use std::io::{Seek, Write};

        let inventory = ["ssh", "pool@host", "inventory"].map(String::from);
        let words = ["custom-install-v2", "digest", "serial0", "1000", "0"];
        let command = image_command(&inventory, &words, true).unwrap();
        assert_eq!(command[2..], words);
        assert!(image_command(&inventory, &words, false).is_err());
        assert!(image_command(&inventory, &["custom-fence", "digest"], false).is_err());
        for verb in ["custom-install", "custom-install-v2"] {
            let extra = [verb, "digest", "serial0", "1000", "0", "extra"];
            assert!(image_command(&inventory, &extra, true).is_err());
        }
        let ticket = uuid::Uuid::new_v4().to_string();
        let body = [0x28, 0xb5, 0x2f, 0xfd, 0, b'\n', 0xff].repeat(32 * 1024);
        let mut file = tempfile::tempfile().unwrap();
        file.write_all(&body).unwrap();
        file.rewind().unwrap();
        let output = crate::process::bounded_stream(
            &mut Command::new("/bin/cat"),
            image_stream(ticket.clone(), file),
            Duration::from_secs(10),
            body.len() as u64 + 37,
        )
        .unwrap();
        assert!(output.status.success() && output.stderr.is_empty());
        assert!(output.stdout.starts_with(ticket.as_bytes()));
        assert_eq!(output.stdout[36], b'\n');
        assert!(output.stdout.get(37..) == Some(body.as_slice()));
    }

    #[test]
    fn helper_errors_and_malformed_replies_never_reach_the_image_record() {
        use std::os::unix::process::ExitStatusExt;

        for status in [0, 1 << 8] {
            let error = image_reply(std::process::Output {
                status: std::process::ExitStatus::from_raw(status),
                stdout: b"private malformed reply".to_vec(),
                stderr: b"private diagnostic".to_vec(),
            })
            .unwrap_err();
            assert_eq!(error.code(), "image_install_failed");
            assert_eq!(error.reason(), image_operation_failed().reason());
        }
    }

    #[test]
    fn an_unread_upload_cannot_block_the_command_deadline() {
        let error = crate::process::bounded_stream(
            Command::new("/bin/sleep").arg("10"),
            std::io::repeat(0),
            Duration::from_millis(100),
            1024,
        )
        .unwrap_err();
        assert_eq!(error.kind(), std::io::ErrorKind::TimedOut);
    }

    #[test]
    fn helper_verbs_replace_only_a_trailing_inventory_verb() {
        let inventory = ["ssh", "-i", "key", "pool@host", "inventory"].map(String::from);
        assert_eq!(
            helper_command(&inventory, &["console-revoke", "ab", "3572"]).unwrap(),
            ["ssh", "-i", "key", "pool@host", "console-revoke", "ab", "3572"]
        );
        assert!(helper_command(&["ssh".into(), "read-dynamic".into()], &["x"]).is_none());
    }
}
