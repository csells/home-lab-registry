use std::{
    borrow::Cow,
    collections::{BTreeMap, BTreeSet},
    net::Ipv4Addr,
    sync::Arc,
};

use reqwest::Method;
use serde_json::{Value, json};

use crate::{
    ProviderKind, Rejected, Slot,
    capacity::{Capacity, Commitment, GuestRanges, Observation, Pool},
    custom_images::IMAGE_RECIPE,
    protocol::{APPLE, LINUX, public_key},
    provider::unavailable,
    proxmox::{
        ControllerVm, CudaDevice, GuestPin, Proxmox, TaskKind, api_id, config_text, escape,
        task_matches, uuid_field,
    },
    proxmox_dynamic::{CustomImages, DynamicScope, Shape, legacy_json},
    request::canonical_requirements,
    tart::{Contract, Tart, operation as tart_operation},
    tokens::hex,
};

pub(crate) struct NativeProvider {
    slots: BTreeMap<String, ProviderSlot>,
    controller: ControllerBinding,
    dependencies: Value,
}

enum ControllerBinding {
    Primary(String),
    Independent(ControllerVm),
}

struct ProviderSlot {
    descriptor: Slot,
    worker: Worker,
}

enum Worker {
    Linux(Box<Linux>),
    Tart(Tart),
}

struct Linux {
    api: Proxmox,
    capacity: Capacity,
    mode: LinuxMode,
    cuda: Option<CudaDevice>,
}

enum LinuxMode {
    Fixed {
        pin: GuestPin,
        snapshot: String,
        initial_rollback: Option<String>,
    },
    Dynamic(DynamicScope),
}

fn invalid() -> Rejected {
    Rejected::new(
        "provider_configuration_invalid",
        "Check the exact enrolled provider, controller and slot bindings.",
        503,
    )
}

fn unknown_action() -> Rejected {
    Rejected::new(
        "provider_operation_unknown",
        "Unknown provider operation.",
        400,
    )
}

fn unknown_outcome() -> Rejected {
    Rejected::new(
        "operation_outcome_unknown",
        "The recorded provider task cannot be attributed. The slot remains held.",
        409,
    )
}

fn missing_identity() -> Rejected {
    Rejected::new(
        "dynamic_outcome_unknown",
        "The clone has not established a verifiable identity.",
        409,
    )
}

fn different_generation() -> Rejected {
    Rejected::new(
        "slot_reconciliation_required",
        "Provider generation differs from the recorded lease. Hold for reconciliation.",
        409,
    )
}

fn guest_in(id: &str, pool: Option<(&String, &Arc<GuestRanges>)>) -> bool {
    pool.is_some_and(|(_, guests)| guests.contains(id))
}

fn guest_name(id: &str) -> String {
    format!("lease-{id}")
}

fn lease(request: &Value) -> Result<&str, Rejected> {
    request["lease"]
        .as_str()
        .filter(|id| hex(id, 32))
        .ok_or_else(|| Rejected::new("unknown_lease", "No lease has this identifier.", 404))
}

fn reservations(request: &Value) -> Result<[i64; 2], Rejected> {
    let values: [i64; 2] =
        serde_json::from_value(request["reservations"].clone()).map_err(|_| unavailable())?;
    if values.iter().any(|value| *value < 0) {
        return Err(unavailable());
    }
    Ok(values)
}

/// The recipe a host pool offers. Pools default to the Debian lease recipe.
/// A host pool serves either the maintained Debian lease image or images its
/// owners register; the platform keeps no other operating-system recipes.
pub(crate) fn pool_recipe(definition: &Value) -> Result<String, Rejected> {
    let custom = definition["dynamic"].get("custom_images").is_some();
    match (&definition["recipe"], custom) {
        (Value::Null, true) => Ok(IMAGE_RECIPE.to_owned()),
        (Value::Null, false) => Ok(LINUX.to_owned()),
        (Value::String(name), false) if name == LINUX => Ok(name.clone()),
        _ => Err(invalid()),
    }
}

/// The guest IDs of a host pool that hold leases: the whole range, less the
/// template IDs a custom-image pool keeps at its top.
pub(crate) fn pool_slots(definition: &Value) -> Result<std::ops::RangeInclusive<u64>, Rejected> {
    let range = &definition["guest_ids"];
    let (Some(first), Some(last)) = (range["first"].as_u64(), range["last"].as_u64()) else {
        return Err(invalid());
    };
    if first < 100 || last < first || last > 999_999_999 {
        return Err(invalid());
    }
    let custom = CustomImages::open(&definition["dynamic"]["custom_images"], first, last)?;
    Ok(first..=custom.map_or(last, |custom| custom.first - 1))
}

/// The guest IDs of every host pool on each Proxmox node. Pools on one node
/// share its capacity, so they must agree on its capacity settings, keep
/// their guest ranges apart and keep every template outside all of them.
pub(crate) fn host_groups(
    pools: &serde_json::Map<String, Value>,
) -> Result<BTreeMap<String, GuestRanges>, Rejected> {
    let mut groups: BTreeMap<String, GuestRanges> = BTreeMap::new();
    let mut capacity: BTreeMap<String, Value> = BTreeMap::new();
    let mut templates: BTreeMap<String, Vec<String>> = BTreeMap::new();
    for (name, definition) in pools {
        let valid_name = (1..=20).contains(&name.len())
            && name.as_bytes()[0].is_ascii_lowercase()
            && name.bytes().all(|b| b.is_ascii_lowercase() || b.is_ascii_digit());
        let range = &definition["guest_ids"];
        let (Some(first), Some(last)) = (range["first"].as_u64(), range["last"].as_u64()) else {
            return Err(invalid());
        };
        if !valid_name || first < 100 || last < first || last > 999_999_999 {
            return Err(invalid());
        }
        let node = definition["proxmox"]["node"].as_str().ok_or_else(invalid)?;
        let mut settings = definition["capacity"].clone();
        let fields = settings.as_object_mut().ok_or_else(invalid)?;
        for legacy in [
            "minimum_storage_mib",
            "minimum_storage_percent",
            "minimum_memory_mib",
            "other_reserved_memory_mib",
            "vcpu_commit_percent",
        ] {
            fields.remove(legacy);
        }
        if capacity
            .insert(node.to_owned(), settings.clone())
            .is_some_and(|old| old != settings)
        {
            return Err(invalid());
        }
        let guests = groups.entry(node.to_owned()).or_default();
        if !guests.insert(first, last) {
            return Err(invalid());
        }
        if let Some(template) = api_id(&definition["dynamic"]["template_id"]) {
            templates.entry(node.to_owned()).or_default().push(template);
        }
    }
    for (node, ids) in &templates {
        if ids.iter().any(|id| groups[node].contains(id)) {
            return Err(invalid());
        }
    }
    Ok(groups)
}

/// What a pool lease commits: its requirements over its own pool's default,
/// which the provider attaches for leases of a sibling pool on the node.
pub(crate) fn lease_shape(default: Shape, row: &Value) -> Shape {
    row.get("default_shape")
        .and_then(|value| serde_json::from_value(value.clone()).ok())
        .unwrap_or(default)
}

pub(crate) fn verify_requirements(
    requirements: &Value,
    offers: &Value,
    dependencies: &Value,
) -> Result<(), Rejected> {
    canonical_requirements(requirements)?;
    if offers["gpu"] == "cuda" && requirements["gpu"] != "cuda" {
        return Err(Rejected::new(
            "accelerator_reserved",
            "This dedicated slot requires an explicit CUDA request.",
            422,
        ));
    }
    for (key, wanted) in requirements.as_object().expect("validated requirements") {
        if key == "dependencies" {
            let absent: Vec<_> = wanted
                .as_array()
                .expect("validated dependency list")
                .iter()
                .filter_map(Value::as_str)
                .filter(|name| dependencies.get(*name).is_none())
                .collect();
            if !absent.is_empty() {
                return Err(Rejected::new(
                    "dependency_unavailable",
                    format!("Unavailable shared dependencies: {}", absent.join(", ")),
                    422,
                ));
            }
            continue;
        }
        let actual = &offers[key];
        let supported = if let Some(wanted) = wanted.as_u64() {
            actual.as_u64().is_some_and(|actual| actual >= wanted)
        } else {
            actual == wanted
        };
        if !supported {
            let wanted = wanted
                .as_str()
                .map_or_else(|| wanted.to_string(), str::to_owned);
            let actual = actual
                .as_str()
                .map_or_else(|| actual.to_string(), str::to_owned);
            return Err(Rejected::new(
                "unsupported_capability",
                format!("Requested {key}={wanted}; the qualified slot provides {actual}."),
                422,
            ));
        }
    }
    Ok(())
}

/// Each slot must retain its own immutable provider and witnessed binding.
/// Check the actual controller memory before materializing a range, including
/// both copies of its descriptor. Recheck as variable-size pins are loaded.
fn bindings_fit(count: u64, identity_len: usize) -> Result<(), Rejected> {
    let bytes =
        (size_of::<ProviderSlot>() + size_of::<Linux>() + size_of::<Slot>() + 2 * identity_len)
            as u64;
    #[cfg(target_os = "linux")]
    let available = std::fs::read_to_string("/proc/meminfo")
        .ok()
        .and_then(|s| {
            s.lines().find_map(|line| {
                line.strip_prefix("MemAvailable:")?
                    .trim()
                    .strip_suffix(" kB")?
                    .parse::<u64>()
                    .ok()
            })
        })
        .and_then(|n| n.checked_mul(1024))
        .ok_or_else(unavailable)?;
    #[cfg(not(target_os = "linux"))]
    let available = {
        let pages = unsafe { libc::sysconf(libc::_SC_PHYS_PAGES) };
        let size = unsafe { libc::sysconf(libc::_SC_PAGESIZE) };
        u64::try_from(pages)
            .ok()
            .and_then(|n| n.checked_mul(u64::try_from(size).ok()?))
            .ok_or_else(unavailable)?
    };
    if count > available / bytes {
        return Err(Rejected::new(
            "controller_memory",
            "The configured guest bindings exceed controller memory.",
            503,
        ));
    }
    Ok(())
}

// One physical Apple worker has one identity in both protocols. The same
// tunnel cannot be enrolled a second time under a different identity either.
fn unique_workers<'a>(definitions: impl Iterator<Item = &'a Value>) -> Result<(), Rejected> {
    let mut workers = BTreeSet::new();
    let mut tunnels = BTreeSet::new();
    for tart in definitions.filter_map(|slot| slot.get("tart")) {
        if !workers.insert(config_text(tart, "identity")?)
            || !tunnels.insert(crate::tart::tunnel(config_text(tart, "url")?)?)
        {
            return Err(invalid());
        }
    }
    Ok(())
}

impl NativeProvider {
    pub fn open(config: &Value) -> Result<Self, Rejected> {
        // A pool-only allocator has no fixed primary slot; an independent
        // controller VM then fences its ledger.
        let pool_only = config.get("proxmox").is_none()
            && config.get("tart").is_none()
            && config.get("host_pools").is_some()
            && config.get("controller_vm").is_some();
        let mut definitions = BTreeMap::new();
        if !pool_only {
            definitions.insert("primary".to_owned(), config);
        }
        if let Some(extra) = config.get("additional_slots") {
            let extra = extra.as_object().ok_or_else(invalid)?;
            for (id, value) in extra {
                if id == "primary"
                    || id.len() > 32
                    || !id.as_bytes().first().is_some_and(u8::is_ascii_lowercase)
                    || !id
                        .bytes()
                        .all(|b| b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'-')
                {
                    return Err(invalid());
                }
                definitions.insert(id.clone(), value);
            }
        }
        unique_workers(definitions.values().copied())?;
        let mut slots = BTreeMap::new();
        let mut nodes = BTreeSet::new();
        let mut claimed = BTreeSet::new();
        for (id, definition) in definitions {
            let slot = ProviderSlot::open(definition, None)?;
            if !nodes.insert(slot.descriptor.node.clone())
                || !claimed.insert((slot.descriptor.node.clone(), slot.descriptor.guest_id.clone()))
            {
                return Err(invalid());
            }
            slots.insert(id, slot);
        }
        if let Some(pools) = config.get("host_pools") {
            let pools = pools.as_object().ok_or_else(invalid)?;
            let groups: BTreeMap<_, _> = host_groups(pools)?
                .into_iter()
                .map(|(node, ids)| (node, Arc::new(ids)))
                .collect();
            for (name, definition) in pools {
                let recipe = pool_recipe(definition)?;
                let node = definition["proxmox"]["node"].as_str().ok_or_else(invalid)?;
                let shared = &groups[node];
                let range = pool_slots(definition)?;
                let last = *range.end();
                for vmid in range {
                    let guest = vmid.to_string();
                    let mut expanded = definition.clone();
                    expanded["proxmox"]["guest_id"] = json!(guest);
                    let slot = ProviderSlot::open(&expanded, Some((name, shared, &recipe)))?;
                    bindings_fit(last - vmid + 1, slot.descriptor.identity.len())?;
                    if slot.descriptor.node != node || nodes.contains(node) {
                        return Err(invalid());
                    }
                    let id = format!("{name}-{guest}");
                    if slots.contains_key(&id)
                        || !claimed.insert((slot.descriptor.node.clone(), guest.clone()))
                    {
                        return Err(invalid());
                    }
                    slots.insert(id, slot);
                }
            }
        }
        if !pool_only && !matches!(slots["primary"].worker, Worker::Linux(_)) {
            return Err(invalid());
        }
        let controller = match (
            config.get("controller_vm"),
            config.get("controller_guest_id"),
        ) {
            (Some(vm), None) => ControllerBinding::Independent(ControllerVm::open(vm)?),
            (None, Some(id)) => ControllerBinding::Primary(api_id(id).ok_or_else(invalid)?),
            _ => return Err(invalid()),
        };
        Ok(Self {
            slots,
            controller,
            dependencies: config
                .get("dependency_bindings")
                .cloned()
                .unwrap_or_else(|| json!({})),
        })
    }

    pub fn call(&self, mut request: Value) -> Result<Value, Rejected> {
        self.attach_lease_shapes(&mut request);
        let action = request["action"].as_str().ok_or_else(unknown_action)?;
        match action {
            "controller-generation" => {
                let config = match &self.controller {
                    ControllerBinding::Independent(vm) => vm.config()?,
                    ControllerBinding::Primary(guest) => {
                        let Some(Worker::Linux(host)) = self.slots.get("primary").map(|slot| &slot.worker) else {
                            return Err(invalid());
                        };
                        host.api
                            .audit(&format!("/nodes/{}/qemu/{guest}/config", host.api.node))?
                    }
                };
                Ok(json!(
                    uuid_field(&config["vmgenid"]).ok_or_else(different_generation)?
                ))
            }
            "slots" => Ok(json!(
                self.slots
                    .iter()
                    .map(|(name, slot)| (name, &slot.descriptor))
                    .collect::<BTreeMap<_, _>>()
            )),
            _ => {
                let slot = request["slot_id"]
                    .as_str()
                    .and_then(|id| self.slots.get(id))
                    .ok_or_else(|| {
                        Rejected::new(
                            "slot_unavailable",
                            "This lease has no configured slot binding.",
                            409,
                        )
                    })?;
                slot.call(action, &request, &self.dependencies)
            }
        }
    }
}

impl NativeProvider {
    /// Pools on one node share capacity, so the controller passes the leases
    /// of every pool there. Each is committed at its own pool's default shape.
    fn attach_lease_shapes(&self, request: &mut Value) {
        let Some(rows) = request.get_mut("host_leases").and_then(Value::as_object_mut) else {
            return;
        };
        for row in rows.values_mut() {
            let scope = row["slot_id"]
                .as_str()
                .and_then(|id| self.slots.get(id))
                .and_then(|slot| match &slot.worker {
                    Worker::Linux(host) => match &host.mode {
                        LinuxMode::Dynamic(scope) => Some(scope.default),
                        LinuxMode::Fixed { .. } => None,
                    },
                    Worker::Tart(_) => None,
                });
            if let Some(mut shape) = scope {
                // An image lease starts from its image's disk.
                if let Some(disk) = row["image_template"]["disk_mib"].as_i64() {
                    shape.disk_mib = disk;
                }
                row["default_shape"] = json!(shape);
            }
        }
    }
}

impl ProviderSlot {
    fn open(
        definition: &Value,
        pool: Option<(&String, &Arc<GuestRanges>, &String)>,
    ) -> Result<Self, Rejected> {
        let recipe = pool
            .map_or(LINUX, |(_, _, recipe)| recipe.as_str())
            .to_owned();
        let pool = pool.map(|(name, guests, _)| (name, guests));
        let user = config_text(definition, "guest_user")?.to_owned();
        let (mut identity, descriptor, worker) = if let Some(config) = definition.get("tart") {
            let worker = Tart::open(config)?;
            (
                worker.identity(),
                Slot {
                    identity: String::new(),
                    recipe: APPLE.to_owned(),
                    user: user.clone(),
                    host_key: None,
                    name: None,
                    node: worker.node.clone(),
                    guest_id: "apple-workspace".to_owned(),
                    kind: ProviderKind::Tart,
                    pool: None,
                },
                Worker::Tart(worker),
            )
        } else {
            let config = &definition["proxmox"];
            let api = Proxmox::open(config, &definition["capacity"])?;
            let mut capacity = Capacity::open(&definition["capacity"], &api.guest_id)?;
            capacity.node = api.node.clone();
            let cuda = config.get("cuda").map(CudaDevice::open).transpose()?;
            if cuda.is_some() && definition.get("dynamic").is_some() {
                return Err(invalid());
            }
            if let Some((_, guests)) = pool {
                if cuda.is_some() || definition.get("dynamic").is_none() {
                    return Err(invalid());
                }
                capacity.enable_pool(guests.clone())?;
            }
            let (mut identity, mode, kind, host_key, name) = if let Some(settings) =
                definition.get("dynamic")
            {
                let mut scope = DynamicScope::open(settings, &api, &capacity.storage)?;
                scope.shared_pool = pool.is_some();
                if pool.is_some() {
                    let range = &definition["guest_ids"];
                    scope.custom = CustomImages::open(
                        &settings["custom_images"],
                        range["first"].as_u64().ok_or_else(invalid)?,
                        range["last"].as_u64().ok_or_else(invalid)?,
                    )?;
                } else if settings.get("custom_images").is_some() {
                    return Err(invalid());
                }
                if let Some(console) = &mut scope.console {
                    console.ca_pem = std::fs::read_to_string(config_text(config, "ca_file")?)
                        .map_err(|_| invalid())?;
                }
                if pool.is_some() && (scope.pool.is_none() || guest_in(&scope.template_id, pool)) {
                    return Err(invalid());
                }
                (
                    scope.identity(&api),
                    LinuxMode::Dynamic(scope),
                    ProviderKind::Dynamic,
                    None,
                    None,
                )
            } else {
                let pin = GuestPin::new(
                    config_text(config, "guest_name")?,
                    config_text(config, "guest_uuid")?,
                    config_text(config, "guest_volume")?,
                );
                let snapshot = config_text(config, "snapshot")?.to_owned();
                let initial_rollback = config["initial_rollback"].as_str().map(str::to_owned);
                let key = public_key(&definition["guest_host_key"])?;
                let identity = vec![
                    json!(api.base()),
                    json!(api.node),
                    json!(api.guest_id),
                    json!(pin.uuid),
                    json!(pin.volume),
                    json!(pin.name),
                    json!(snapshot),
                    json!(api.identity),
                    json!(capacity.storage),
                ];
                let name = Some(pin.name.clone());
                (
                    identity,
                    LinuxMode::Fixed {
                        pin,
                        snapshot,
                        initial_rollback,
                    },
                    ProviderKind::Fixed,
                    Some(key),
                    name,
                )
            };
            if let Some(device) = &cuda {
                identity.push(json!(device));
            }
            // A slot's binding includes a recipe other than the default, so
            // re-enrolling a pool under another recipe cannot adopt its leases.
            if recipe != LINUX {
                identity.push(json!({"recipe":recipe}));
            }
            let descriptor = Slot {
                identity: String::new(),
                recipe,
                user: user.clone(),
                host_key,
                name,
                node: api.node.clone(),
                guest_id: api.guest_id.clone(),
                kind,
                pool: pool.map(|(name, _)| name.clone()),
            };
            (
                identity,
                descriptor,
                Worker::Linux(Box::new(Linux {
                    api,
                    capacity,
                    mode,
                    cuda,
                })),
            )
        };
        identity.push(json!(user));
        if descriptor.kind == ProviderKind::Fixed {
            identity.push(json!(descriptor.host_key));
        }
        Ok(Self {
            descriptor: Slot {
                identity: legacy_json(&json!(identity), true),
                ..descriptor
            },
            worker,
        })
    }

    fn offers(&self, shape: Shape) -> Value {
        let mut value = json!(shape);
        if let Worker::Tart(tart) = &self.worker {
            if tart.contract == Contract::Physical {
                value["disk_scope"] = json!("workspace");
            }
            value["os"] = json!("macos");
            value["architecture"] = json!("arm64");
            value["distribution"] = json!("macos");
            value["gpu"] = json!(tart.gpu());
        } else if let Worker::Linux(host) = &self.worker {
            value["os"] = json!("linux");
            value["architecture"] = json!("amd64");
            value["distribution"] = json!("debian13");
            if self.descriptor.recipe == IMAGE_RECIPE {
                // A registered image names its own operating system.
                value["distribution"] = json!("custom");
                value["custom_images"] = json!(true);
            }
            value["gpu"] = json!(if host.cuda.is_some() { "cuda" } else { "none" });
            if let LinuxMode::Dynamic(DynamicScope { console: Some(_), .. }) = &host.mode {
                value["console"] = json!(true);
            }
        }
        value
    }

    fn observe(
        &self,
        require: bool,
        allow_running: bool,
        shape: Option<Shape>,
        reserved: Option<[i64; 2]>,
        request: &Value,
    ) -> Result<Observation, Rejected> {
        match &self.worker {
            Worker::Tart(tart) => {
                let held = match tart.contract {
                    Contract::Fixed => reserved.unwrap_or_default(),
                    Contract::Physical => reservations(request)?,
                };
                tart.capacity(
                    &request["requirements"],
                    allow_running,
                    reserved.is_none(),
                    require && !allow_running,
                    held,
                )
            }
            Worker::Linux(host) => {
                let result = if host.capacity.pool.is_some() {
                    let LinuxMode::Dynamic(scope) = &host.mode else {
                        return Err(unavailable());
                    };
                    let leases = commitments(scope.default, request)?;
                    let result = host
                        .capacity
                        .observe_pool(&host.api, scope, shape, &leases)?;
                    if let Some(reservations) = reserved {
                        host.capacity.admit_request(
                            &result,
                            shape.unwrap_or_default(),
                            reservations,
                        )?;
                    }
                    return Ok(result);
                } else {
                    let leases = match &host.mode {
                        LinuxMode::Dynamic(scope) => commitments(scope.default, request)?,
                        LinuxMode::Fixed { .. } => BTreeMap::new(),
                    };
                    host.capacity.observe(
                        &host.api,
                        host.pool(),
                        require,
                        allow_running,
                        shape,
                        &leases,
                    )?
                };
                if let Some(reservations) = reserved {
                    let demand = if require && !allow_running {
                        shape.unwrap_or(result.shape)
                    } else {
                        Shape::default()
                    };
                    host.capacity.admit_request(&result, demand, reservations)?;
                }
                Ok(result)
            }
        }
    }

    fn call(&self, action: &str, request: &Value, dependencies: &Value) -> Result<Value, Rejected> {
        match action {
            "capabilities" | "image-budget" => {
                if let Worker::Linux(host) = &self.worker {
                    host.verify_recipe()?
                }
                let mut result = self.observe(false, true, None, None, request)?;
                if let Worker::Linux(host) = &self.worker
                    && matches!(host.mode, LinuxMode::Dynamic(_))
                {
                    host.capacity
                        .remaining(&mut result, reservations(request)?)?;
                }
                if action == "image-budget" {
                    let held = reservations(request)?[1]
                        .checked_mul(crate::capacity::MIB)
                        .and_then(|bytes| bytes.checked_add(result.pending_bytes))
                        .ok_or_else(unavailable)?;
                    return Ok(json!({"disk_mib":result.shape.disk_mib, "held_bytes":held}));
                }
                Ok(self.offers(result.shape))
            }
            "held-capacity" => match &self.worker {
                Worker::Linux(host) if host.capacity.pool.is_some() => {
                    host.capacity.observe_held(&host.api, host.scope()?)
                }
                _ => Err(unknown_action()),
            },
            "enrollment-check" => {
                match &self.worker {
                    Worker::Linux(host) => host.idle(None, request)?,
                    Worker::Tart(tart) => tart.idle()?,
                }
                Ok(json!(true))
            }
            "reservation-capacity" => {
                let active = request["active"] == true;
                if active
                    && matches!(&self.worker, Worker::Tart(tart) if tart.contract == Contract::Physical)
                {
                    // This exclusive workspace cannot measure the active
                    // lease's remaining writes or startup demand separately.
                    return Err(Rejected::new(
                        "apple_slot_occupied",
                        "An active lease holds this Apple workspace. Its remaining commitments cannot be measured.",
                        409,
                    ));
                }
                self.observe(active, active, None, Some(reservations(request)?), request)?;
                Ok(json!(true))
            }
            "prepare" => {
                let shape = match &self.worker {
                    Worker::Linux(host) => host.request_shape(request)?,
                    Worker::Tart(_) => None,
                };
                let measured =
                    self.observe(true, false, shape, Some(reservations(request)?), request)?;
                verify_requirements(
                    &request["requirements"],
                    &self.offers(measured.shape),
                    dependencies,
                )?;
                let (phase, generation, tasks) = match &self.worker {
                    Worker::Linux(host) => host.prepare(request["clean_rollback"].as_str(), request)?,
                    Worker::Tart(tart) => {
                        tart.idle()?;
                        ("cloning", None, tart.tasks("cloning", None)?)
                    }
                };
                Ok(
                    json!({"phase":phase,"generation":generation,"prior_tasks":tasks,
                    "memory":measured.memory,"storage":measured.storage}),
                )
            }
            "custom-install" | "custom-remove" | "custom-list" | "custom-fence" => {
                let Worker::Linux(host) = &self.worker else {
                    return Err(unknown_action());
                };
                host.custom_image(action, request)
            }
            "task-history"
            | "task-state"
            | "clone"
            | "describe-clone"
            | "verify-after-cleanup"
            | "dispatch"
            | "guest-observation"
            | "install-key"
            | "shape"
            | "verify-shape"
            | "prepare-active-grow"
            | "finish-active-grow"
            | "console-grant"
            | "console-token"
            | "console-revoke" => {
                let lease = lease(request)?;
                match &self.worker {
                    Worker::Linux(host) => {
                        let result = host.operation(action, lease, request)?;
                        if action == "install-key" && self.descriptor.kind == ProviderKind::Fixed {
                            return self
                                .descriptor
                                .host_key
                                .as_ref()
                                .map(|key| json!(key))
                                .ok_or_else(unavailable);
                        }
                        Ok(result)
                    }
                    Worker::Tart(tart) => apple(tart, action, lease, request),
                }
            }
            _ => Err(unknown_action()),
        }
    }
}

/// Account for every sibling before measuring the host, including growth
/// already dispatched but not yet confirmed by the guest.
pub(crate) fn commitments(
    default: Shape,
    request: &Value,
) -> Result<BTreeMap<String, Commitment>, Rejected> {
    let mut leases = BTreeMap::new();
    let Some(rows) = request["host_leases"].as_object() else {
        return Ok(leases);
    };
    for (guest, row) in rows {
        let shape = lease_shape(default, row).recorded(row)?;
        let disk = shape
            .disk_mib
            .max(row["allocated_disk_mib"].as_i64().unwrap_or_default());
        let pending_growth_mib = match &row["pending_disk_mib"] {
            Value::Null if row["phase"] != "resizing-active" => 0,
            target => {
                target
                    .as_i64()
                    .filter(|size| *size >= disk)
                    .ok_or_else(unavailable)?
                    - disk
            }
        };
        // A released lease never starts again. Until its disk is deleted it
        // holds only storage; a guest still shutting down is counted from
        // what the host reports.
        let winding_down = matches!(
            row["phase"].as_str(),
            Some("stopping" | "export-stopping" | "awaiting-export" | "resetting" | "deleting")
        );
        let memory_mib = if winding_down { 0 } else { shape.memory_mib };
        leases.insert(
            guest.clone(),
            Commitment {
                memory_mib,
                disk_mib: disk,
                pending_growth_mib,
            },
        );
    }
    Ok(leases)
}

pub(crate) fn admit_growth(
    capacity: &Capacity,
    default: Shape,
    request: &Value,
    delta: i64,
    observe: impl FnOnce(Shape, &BTreeMap<String, Commitment>) -> Result<Observation, Rejected>,
) -> Result<(), Rejected> {
    let leases = commitments(default, request)?;
    let grow = Shape {
        disk_mib: delta,
        ..Default::default()
    };
    let [_, storage] = reservations(request)?;
    let measured = observe(grow, &leases)?;
    capacity.admit_request(&measured, grow, [0, storage])
}

/// Each SSH reply stays within the transport frame. Only a strictly
/// advancing cursor in the enrolled range can request another page.
fn template_pages(
    mut start: u64,
    last: u64,
    mut read: impl FnMut(u64) -> Result<Value, Rejected>,
) -> Result<Value, Rejected> {
    let mut held = Vec::new();
    loop {
        let page = read(start)?;
        let next = page["next"].as_u64().ok_or_else(unavailable)?;
        if next != 0 && (next <= start || next > last) {
            return Err(unavailable());
        }
        let end = if next == 0 { last } else { next - 1 };
        let rows = page["templates"].as_array().ok_or_else(unavailable)?;
        if next != 0 && rows.is_empty() { return Err(unavailable()); }
        for mut pin in rows.iter().cloned() {
            pin["readiness"] = json!("ssh");
            let verified = crate::custom_images::template_pin(&pin, (start, end))?;
            start = verified["template_id"].as_str().and_then(|s| s.parse::<u64>().ok())
                .ok_or_else(unavailable)? + 1;
            held.push(verified);
        }
        if next == 0 { return Ok(Value::Array(held)); }
        start = next;
    }
}

impl Linux {
    fn pool(&self) -> Pool<'_> {
        match &self.mode {
            LinuxMode::Fixed { pin, .. } => Pool::Fixed(pin),
            LinuxMode::Dynamic(scope) => Pool::Dynamic(scope),
        }
    }

    fn verify_recipe(&self) -> Result<(), Rejected> {
        match &self.mode {
            LinuxMode::Fixed { pin, .. } => {
                let config = self.api.verify_config(pin)?;
                if let Some(device) = &self.cuda {
                    self.api.verify_cuda_device(&config, device)?;
                }
                Ok(())
            }
            // A custom-image pool's templates are checked per lease.
            LinuxMode::Dynamic(scope) if scope.custom.is_some() => Ok(()),
            LinuxMode::Dynamic(scope) => scope.template_config(&self.api).map(|_| ()),
        }
    }

    fn idle(&self, prior: Option<&str>, request: &Value) -> Result<(), Rejected> {
        match &self.mode {
            LinuxMode::Fixed {
                pin,
                initial_rollback,
                ..
            } => {
                if self.api.status(pin)? != "stopped" {
                    return Err(Rejected::new(
                        "slot_unavailable",
                        "The slot is running outside the controller.",
                        409,
                    ));
                }
                self.api
                    .clean_rollback(prior.or(initial_rollback.as_deref()).unwrap_or_default())
            }
            LinuxMode::Dynamic(scope) if scope.custom.is_some() && request["image_template"].is_null() => {
                scope.verify_absent(&self.api)
            }
            LinuxMode::Dynamic(_) => {
                let scope = self.dynamic(request)?;
                scope.template_config(&self.api)?;
                scope.verify_absent(&self.api)
            }
        }
    }

    fn request_shape(&self, request: &Value) -> Result<Option<Shape>, Rejected> {
        let requirements = &request["requirements"];
        match &self.mode {
            LinuxMode::Fixed { .. } => Ok(None),
            LinuxMode::Dynamic(_) => {
                let scope = self.dynamic(request)?;
                if scope.pool.is_none() {
                    return Err(Rejected::new(
                        "dynamic_scope_unverified",
                        "The slot needs its dedicated allocation pool.",
                        409,
                    ));
                }
                Ok(Some(scope.default.for_request(requirements)?))
            }
        }
    }

    fn prepare(
        &self,
        prior: Option<&str>,
        request: &Value,
    ) -> Result<(&'static str, Option<String>, BTreeSet<String>), Rejected> {
        if self.cuda.is_some() {
            self.verify_recipe()?;
        }
        self.idle(prior, request)?;
        match &self.mode {
            LinuxMode::Fixed { pin, .. } => {
                let config = self.api.verify_config(pin)?;
                let generation = pin.generation(&config)?.to_owned();
                Ok((
                    "starting",
                    Some(generation),
                    self.api.recent_tasks(&self.api.guest_id, TaskKind::Start)?,
                ))
            }
            LinuxMode::Dynamic(_) => Ok((
                "cloning",
                None,
                self.dynamic(request)?.recent_clone_tasks(&self.api)?,
            )),
        }
    }

    /// Builds, removes or lists a custom-image pool's per-digest templates
    /// through its host helper. Templates are immutable: one digest, one
    /// template, reused until garbage collection removes it.
    fn custom_image(&self, action: &str, request: &Value) -> Result<Value, Rejected> {
        let scope = self.scope()?;
        let custom = scope.custom.ok_or_else(|| {
            Rejected::new("image_unsupported", "This pool serves only its own image.", 422)
        })?;
        let digest = request["sha256"]
            .as_str()
            .filter(|digest| crate::custom_images::sha256(digest));
        let fenced = |digest: &str| {
            let reply =
                scope.image_helper(&["custom-fence", digest], None, std::time::Duration::from_secs(60))?;
            let ticket = uuid_field(&reply["ticket"])
                .ok_or_else(unavailable)?
                .to_owned();
            let held = reply["templates"]
                .as_array()
                .ok_or_else(unavailable)?
                .clone();
            if held.len() > 1 || held.iter().any(|pin| pin["sha256"] != digest) {
                return Err(unavailable());
            }
            for mut pin in held.iter().cloned() {
                pin["readiness"] = json!("ssh");
                // Confirm visibility through the actual clone principal too.
                scope.for_image(&pin)?.template_config(&self.api)?;
            }
            Ok::<_, Rejected>((ticket, Value::Array(held)))
        };
        match (action, digest) {
            ("custom-fence", Some(digest)) => Ok(fenced(digest)?.1),
            ("custom-install", Some(digest)) => {
                let display = request["display"]
                    .as_str()
                    .filter(|display| matches!(*display, "serial0" | "std" | "virtio"))
                    .ok_or_else(invalid)?;
                // A template already built for this digest is reused without
                // sending the image again.
                let (ticket, held) = fenced(digest)?;
                let reply = match held.as_array().and_then(|templates| {
                    templates
                        .iter()
                        .find(|template| template["sha256"] == digest)
                }) {
                    Some(template) => template.clone(),
                    None => {
                        let file =
                            std::fs::File::open(request["path"].as_str().ok_or_else(invalid)?)
                                .map_err(|_| unavailable())?;
                        let budget = request["budget"]
                            .as_i64()
                            .filter(|size| *size > 0)
                            .ok_or_else(|| {
                                Rejected::new(
                                    "host_storage_headroom",
                                    "No space for an image template.",
                                    409,
                                )
                            })?;
                        let held = request["held"]
                            .as_i64()
                            .filter(|n| *n >= 0)
                            .ok_or_else(unavailable)?;
                        scope.image_helper(
                            &[
                                "custom-install",
                                digest,
                                display,
                                &budget.to_string(),
                                &held.to_string(),
                                &ticket,
                            ],
                            Some(&file),
                            std::time::Duration::from_secs(3600),
                        )?
                    }
                };
                if reply["sha256"] != digest { return Err(unavailable()); }
                let mut pin = reply;
                pin["readiness"] = json!("ssh");
                scope.for_image(&pin)?.template_config(&self.api)?;
                Ok(
                    json!({"template_id":pin["template_id"],"template_name":pin["template_name"],
                    "template_uuid":pin["template_uuid"],"disk_mib":pin["disk_mib"]}),
                )
            }
            ("custom-remove", Some(digest)) => {
                let reply = scope.image_helper(
                    &["custom-remove", digest],
                    None,
                    std::time::Duration::from_secs(300),
                )?;
                if reply != json!({"removed":true}) {
                    return Err(unavailable());
                }
                Ok(json!(true))
            }
            ("custom-list", None) => {
                template_pages(custom.first, custom.last, |first| {
                    scope.image_helper(&["custom-page", &first.to_string()], None, std::time::Duration::from_secs(60))
                })
            }
            _ => Err(invalid()),
        }
    }

    /// The pool's own scope, for helper work that needs no template.
    fn scope(&self) -> Result<&DynamicScope, Rejected> {
        match &self.mode {
            LinuxMode::Dynamic(scope) => Ok(scope),
            _ => Err(unknown_action()),
        }
    }

    /// The scope a lease operation uses: the pool's own, or for a
    /// custom-image pool the scope bound to the lease's image template.
    fn dynamic(&self, request: &Value) -> Result<Cow<'_, DynamicScope>, Rejected> {
        let scope = self.scope()?;
        match (&scope.custom, request.get("image_template").filter(|pin| !pin.is_null())) {
            (None, None) => Ok(Cow::Borrowed(scope)),
            (Some(_), Some(pin)) => Ok(Cow::Owned(scope.for_image(pin)?)),
            (Some(_), None) => Err(crate::proxmox_dynamic::image_required()),
            (None, Some(_)) => Err(Rejected::new(
                "image_unsupported",
                "This pool serves only its own image.",
                422,
            )),
        }
    }

    fn pin(&self, lease: &str, request: &Value) -> Result<GuestPin, Rejected> {
        if let LinuxMode::Fixed { pin, .. } = &self.mode {
            return Ok(pin.clone());
        }
        let pins = &request["pins"];
        let uuid = uuid_field(&pins["uuid"]).ok_or_else(missing_identity)?;
        let volume = pins["volume"]
            .as_str()
            .filter(|name| !name.is_empty())
            .ok_or_else(missing_identity)?;
        Ok(GuestPin::new(guest_name(lease), uuid, volume))
    }

    fn active_growth(
        &self,
        id: &str,
        pin: &GuestPin,
        request: &Value,
    ) -> Result<(Cow<'_, DynamicScope>, Shape, Shape), Rejected> {
        const ONLINE: &str = "/run/lab-lease-grow/online";
        let unsupported = || {
            Rejected::new(
                "online_resize_unsupported",
                "This lease has no qualified live disk growth recipe.",
                422,
            )
        };
        let scope = self.dynamic(request).map_err(|_| unsupported())?;
        if !scope.online_disk_growth {
            return Err(unsupported());
        }
        if self.api.status(pin)? != "running"
            || self.api.guest_file(ONLINE)?.as_deref().map(str::trim) != Some("1")
        {
            return Err(Rejected::new(
                "online_resize_unverified",
                "The running guest has no verified live filesystem growth helper.",
                409,
            ));
        }
        let current = scope.default.recorded(request)?;
        let requested = request["target_disk_mib"]
            .as_i64()
            .filter(|size| *size >= current.disk_mib && size % 1024 == 0)
            .ok_or_else(|| {
                Rejected::new(
                    "invalid_resize",
                    "Specify a whole GiB target at least as large as the current disk.",
                    422,
                )
            })?;
        let next = Shape {
            disk_mib: requested,
            ..current
        };
        // Keep the same pinned hardware generation and backing volume throughout growth.
        if scope.describe(&self.api, id)? != request["pins"] {
            return Err(different_generation());
        }
        Ok((scope, current, next))
    }

    fn operation(&self, action: &str, id: &str, request: &Value) -> Result<Value, Rejected> {
        let api = &self.api;
        let phase = request["phase"].as_str().ok_or_else(unknown_action)?;
        let kind = TaskKind::phase(phase);
        let task = request["task"].as_str().unwrap_or_default();
        let pin = || self.pin(id, request);
        match action {
            "clone" => {
                let scope = self.dynamic(request)?;
                let task = DynamicScope::clone(&scope, api, id)?;
                if !task.as_str().is_some_and(|task| {
                    task_matches(
                        task,
                        &api.node,
                        &scope.template_id,
                        &api.identity,
                        TaskKind::Clone,
                    )
                }) {
                    return Err(unknown_outcome());
                }
                return Ok(task);
            }
            "describe-clone" => return self.dynamic(request)?.describe(api, id),
            "task-history" => {
                let kind = kind.ok_or_else(unknown_action)?;
                let tasks = if phase == "cloning" {
                    self.dynamic(request)?.guest_clone_tasks(api)?
                } else {
                    api.recent_tasks(&api.guest_id, kind)?
                };
                return Ok(json!(tasks));
            }
            "task-state" => {
                let kind = kind.ok_or_else(unknown_action)?;
                let scope = self.dynamic(request)?;
                let guest = if phase == "cloning" {
                    &scope.template_id
                } else {
                    &api.guest_id
                };
                if !task_matches(task, &api.node, guest, &api.identity, kind) {
                    return Err(unknown_outcome());
                }
                return Ok(json!(api.task(task)?));
            }
            "console-revoke" => {
                // The guest may already be gone; revocation needs only the
                // lease and the slot's guest ID, which the helper binds.
                let reply = self.scope()?.helper_reply(&["console-revoke", id, &api.guest_id])?;
                return if reply == json!({"revoked":true}) {
                    Ok(json!(true))
                } else {
                    Err(crate::proxmox_dynamic::console_failed())
                };
            }
            "verify-after-cleanup" if phase == "deleting" => {
                self.scope()?.verify_absent(api)?;
                return Ok(json!(true));
            }
            "verify-after-cleanup" if phase == "resetting" => {
                let pin = pin()?;
                if api.status(&pin)? != "stopped" {
                    return Err(unexpected_stop());
                }
                api.clean_rollback(task)?;
                let current = api.verify_config(&pin)?;
                if request["generation"] == pin.generation(&current)? {
                    return Err(Rejected::new(
                        "slot_reconciliation_required",
                        "Rollback has not advanced the slot generation.",
                        409,
                    ));
                }
                return Ok(json!(true));
            }
            _ => {}
        }
        let pin = pin()?;
        let current = api.verify_config(&pin)?;
        if request["generation"] != pin.generation(&current)? {
            return Err(different_generation());
        }
        let route = api.guest_route();
        match action {
            "dispatch" => {
                let task = match phase {
                    "starting" => {
                        if let Some(device) = &self.cuda {
                            api.verify_cuda_device(&current, device)?;
                        }
                        api.modify(Method::POST, &format!("{route}/status/start"), Some(&[]))?
                    }
                    "stopping" | "export-stopping" => api.modify(
                        Method::POST,
                        &format!("{route}/status/shutdown"),
                        Some(crate::proxmox::shutdown_parameters(phase == "stopping")),
                    )?,
                    "resetting" => {
                        let LinuxMode::Fixed { snapshot, .. } = &self.mode else {
                            return Err(unknown_action());
                        };
                        api.modify(
                            Method::POST,
                            &format!("{route}/snapshot/{}/rollback", escape(snapshot)),
                            Some(&[("start", "0")]),
                        )?
                    }
                    "deleting" => {
                        if self.dynamic(request)?.describe(api, id)? != request["pins"] {
                            return Err(Rejected::new(
                                "dynamic_identity_changed",
                                "Guest or disk identity changed before deletion.",
                                409,
                            ));
                        }
                        if api.status(&pin)? != "stopped" {
                            return Err(unexpected_stop());
                        }
                        api.modify(Method::DELETE, &route, None)?
                    }
                    "resizing-active" => {
                        let (scope, current, next) = self.active_growth(id, &pin, request)?;
                        scope.verify_shape(api, id, &request["pins"], current)?;
                        scope.resize(api, id, &request["pins"], next)?
                    }
                    "resizing" => {
                        let scope = self.dynamic(request)?;
                        scope.resize(api, id, &request["pins"], scope.default.recorded(request)?)?
                    }
                    _ => return Err(unknown_action()),
                };
                let kind = kind.ok_or_else(unknown_action)?;
                if !task.as_str().is_some_and(|task| {
                    task_matches(task, &api.node, &api.guest_id, &api.identity, kind)
                }) {
                    return Err(unknown_outcome());
                }
                Ok(task)
            }
            "guest-observation" => {
                let status = api.status(&pin)?;
                let address = if status == "running" && request["include_address"] != false {
                    api.ipv4()?
                } else {
                    None
                };
                Ok(json!({"status":status,"address":address,"name":pin.name}))
            }
            "install-key" => {
                let key = match self.mode {
                    LinuxMode::Fixed { .. } => None,
                    LinuxMode::Dynamic(_) => {
                        let Some(key) = api.host_key()? else {
                            return Ok(Value::Null);
                        };
                        Some(key)
                    }
                };
                api.install_key(&pin, &request["ssh_key"], id)?;
                Ok(key.map_or_else(|| json!(true), |key| json!(key)))
            }
            "shape" | "verify-shape" => {
                let scope = self.dynamic(request)?;
                let shape = scope.default.recorded(request)?;
                if action == "verify-shape" {
                    scope.verify_shape(api, id, &request["pins"], shape)?;
                    Ok(json!(true))
                } else {
                    let actual = scope.apply_shape(api, id, &request["pins"], shape)?;
                    Ok(json!({"current_disk_mib":actual,"disk_mib":shape.disk_mib}))
                }
            }
            "console-grant" | "console-token" => {
                let scope = self.dynamic(request)?;
                let console = scope.console.as_ref().ok_or_else(console_unavailable)?;
                if scope.describe(api, id)? != request["pins"] {
                    return Err(different_generation());
                }
                if action == "console-grant" {
                    let reply = scope.helper_reply(&["console-grant", id, &api.guest_id])?;
                    return if reply == json!({"granted":true}) {
                        Ok(json!(true))
                    } else {
                        Err(crate::proxmox_dynamic::console_failed())
                    };
                }
                let expires = request["console_expires"]
                    .as_u64()
                    .ok_or_else(console_unavailable)?;
                let reply = scope.helper_reply(&[
                    "console-token",
                    id,
                    &api.guest_id,
                    &expires.to_string(),
                ])?;
                console_reply(&reply, id, api, console, expires)
            }
            "prepare-active-grow" => {
                let (scope, current, next) = self.active_growth(id, &pin, request)?;
                scope.verify_shape(api, id, &request["pins"], current)?;
                let delta = next.disk_mib - current.disk_mib;
                if delta > 0 && self.capacity.pool.is_some() {
                    // This target is not in the ledger until preflight succeeds.
                    // Charge the new delta as a request, not a replacement disk.
                    admit_growth(
                        &self.capacity,
                        scope.default,
                        request,
                        delta,
                        |grow, leases| self.capacity.observe_pool(api, &scope, Some(grow), leases),
                    )?;
                } else if delta > 0 {
                    let [_, storage] = reservations(request)?;
                    let storage = storage.checked_add(delta).ok_or_else(unavailable)?;
                    let measured = self.capacity.observe(
                        api,
                        self.pool(),
                        false,
                        true,
                        None,
                        &BTreeMap::new(),
                    )?;
                    self.capacity
                        .admit_request(&measured, Shape::default(), [0, storage])?;
                }
                Ok(json!({"current_disk_mib":current.disk_mib,
                          "prior_tasks":api.recent_tasks(&api.guest_id, TaskKind::Resize)?}))
            }
            "finish-active-grow" => {
                const REQUEST: &str = "/run/lab-lease-grow/request";
                const RECEIPT: &str = "/run/lab-lease-grow/receipt";
                let (scope, _, next) = self.active_growth(id, &pin, request)?;
                scope.verify_shape(api, id, &request["pins"], next)?;
                let size = next.disk_mib.to_string();
                if api.guest_file(RECEIPT)?.as_deref().map(str::trim) == Some(size.as_str()) {
                    return Ok(json!(true));
                }
                if api.guest_file(REQUEST)?.as_deref().map(str::trim) != Some(size.as_str()) {
                    api.write_guest_file(REQUEST, &format!("{size}\n"))?;
                }
                Ok(json!(false))
            }
            _ => Err(unknown_action()),
        }
    }
}

fn console_unavailable() -> Rejected {
    Rejected::new(
        "console_unavailable",
        "This lease's pool offers no console.",
        409,
    )
}

/// What the owner receives: a token for exactly this guest and how to reach
/// the Proxmox API that honours it.
pub(crate) fn console_reply(
    reply: &Value,
    lease: &str,
    api: &Proxmox,
    console: &crate::proxmox_dynamic::ConsoleScope,
    expires: u64,
) -> Result<Value, Rejected> {
    let token_id = format!("leaseconsole-{lease}@pve!console");
    let secret = uuid_field(&reply["secret"]).ok_or_else(crate::proxmox_dynamic::console_failed)?;
    if reply["token_id"] != token_id || reply.as_object().is_none_or(|map| map.len() != 2) {
        return Err(crate::proxmox_dynamic::console_failed());
    }
    Ok(json!({
        "api": api.base(),
        "node": api.node,
        "vmid": api.guest_id.parse::<u64>().map_err(|_| unavailable())?,
        "token_id": token_id,
        "secret": secret,
        "authorization": format!("PVEAPIToken={token_id}={secret}"),
        "ca_pem": console.ca_pem,
        "iso_storage": console.iso_storage,
        "expires_at": expires,
        "privileges": ["VM.Console", "VM.PowerMgmt", "VM.Config.CDROM"],
    }))
}

fn unexpected_stop() -> Rejected {
    Rejected::new(
        "unexpected_guest_state",
        "The stopped state required for cleanup is unverified.",
        409,
    )
}

fn apple(tart: &Tart, action: &str, id: &str, request: &Value) -> Result<Value, Rejected> {
    let phase = request["phase"].as_str().ok_or_else(unknown_action)?;
    let task = request["task"].as_str().unwrap_or_default();
    match action {
        "clone" => {
            tart.idle()?;
            let task = tart.clone_task(id, &request["requirements"])?;
            if !task
                .as_str()
                .is_some_and(|task| tart.task_matches(task, "cloning", id))
            {
                return Err(unknown_outcome());
            }
            return Ok(task);
        }
        "describe-clone" => return tart.describe(id),
        "task-history" => return Ok(json!(tart.tasks(phase, Some(id))?)),
        "task-state" => {
            if !tart.task_matches(task, phase, id) {
                return Err(unknown_outcome());
            }
            return Ok(json!(tart.task(task)?));
        }
        "verify-after-cleanup" if phase == "deleting" => {
            tart.idle()?;
            return Ok(json!(true));
        }
        _ => {}
    }
    let generation = request["generation"]
        .as_str()
        .ok_or_else(missing_identity)?;
    let pinned = request["pins"]["generation"]
        .as_str()
        .ok_or_else(missing_identity)?;
    if generation != pinned
        || tart.guest("describe", id, generation, json!({}))?["generation"] != generation
    {
        return Err(different_generation());
    }
    match action {
        "dispatch" => {
            let operation = tart_operation(phase)?;
            let mut payload = json!({"operation":operation});
            if operation == "delete" {
                if tart.describe(id)? != request["pins"] {
                    return Err(Rejected::new(
                        "dynamic_identity_changed",
                        "Guest or workspace identity changed before deletion.",
                        409,
                    ));
                }
                payload["discard"] = json!(request["discard"] == true);
            }
            let task = tart.guest("dispatch", id, generation, payload)?;
            if !task
                .as_str()
                .is_some_and(|task| tart.task_matches(task, phase, id))
            {
                return Err(unknown_outcome());
            }
            Ok(task)
        }
        "guest-observation" => {
            let status = tart.guest("status", id, generation, json!({}))?;
            let address = if status == "running" && request["include_address"] != false {
                let value = tart.guest("address", id, generation, json!({}))?;
                if value.is_null() {
                    None
                } else {
                    Some(
                        value
                            .as_str()
                            .and_then(|address| address.parse::<Ipv4Addr>().ok())
                            .ok_or_else(unavailable)?
                            .to_string(),
                    )
                }
            } else {
                None
            };
            Ok(json!({"status":status,"address":address,"name":guest_name(id)}))
        }
        "install-key" => {
            let Some(host_key) = tart.host_key(id, generation)? else {
                return Ok(Value::Null);
            };
            let key = public_key(&request["ssh_key"])?;
            tart.guest("guest-key", id, generation, json!({"key":key}))?;
            Ok(json!(host_key))
        }
        _ => Err(unknown_action()),
    }
}

#[cfg(test)]
mod tests {
    use super::{host_groups, lease_shape, pool_recipe, pool_slots};
    use crate::proxmox_dynamic::Shape;
    use serde_json::json;

    fn pool(node: &str, first: u64, last: u64, template: u64) -> serde_json::Value {
        json!({"guest_ids":{"first":first,"last":last},
            "proxmox":{"node":node},
            "capacity":{"storage":"local-lvm","minimum_storage_mib":20480},
            "dynamic":{"template_id":template}})
    }

    #[test]
    fn a_pool_serves_the_debian_image_or_registered_images() {
        assert_eq!(pool_recipe(&json!({})).unwrap(), "debian13-amd64");
        assert_eq!(pool_recipe(&json!({"recipe":"debian13-amd64"})).unwrap(), "debian13-amd64");
        assert_eq!(
            pool_recipe(&json!({"dynamic":{"custom_images":{"templates":2,"max_disk_mib":40960}}})).unwrap(),
            "custom-image"
        );
        for bad in [json!("macos-xcode-arm64"), json!("cachyos-desktop-amd64"), json!("custom-image"), json!(3)] {
            assert!(pool_recipe(&json!({"recipe":bad})).is_err(), "{bad}");
        }
        assert!(pool_recipe(&json!({"recipe":"debian13-amd64","dynamic":{"custom_images":{}}})).is_err());
    }

    #[test]
    fn template_inventory_can_span_multiple_transport_frames() {
        let page = |first: u64| {
            let rows = (first..first+100).map(|id| {
                let digest = format!("{id:064x}");
                json!({"template_id":id.to_string(),"template_name":crate::custom_images::template_name(&digest),
                       "template_uuid":uuid::Uuid::new_v4().to_string(),"disk_mib":1024,"sha256":digest})
            }).collect::<Vec<_>>();
            let reply = json!({"templates":rows,"next":if first == 1400 {0} else {first+100}});
            assert!(reply.to_string().len() < 64*1024);
            Ok(reply)
        };
        let all = super::template_pages(1000,1499,page).unwrap();
        assert_eq!(all.as_array().unwrap().len(),500);
        assert!(all.to_string().len() > 64*1024);
        for next in [999,1000,1500] {
            assert!(super::template_pages(1000,1499,|_| Ok(json!({"templates":[],"next":next}))).is_err());
        }
    }

    #[test]
    fn a_custom_image_pool_keeps_its_top_ids_for_templates() {
        let pool = json!({"guest_ids":{"first":3572,"last":3575},
            "dynamic":{"custom_images":{"templates":2,"max_disk_mib":40960}}});
        assert_eq!(pool_slots(&pool).unwrap(), 3572..=3573);
        assert_eq!(
            pool_slots(&json!({"guest_ids":{"first":3570,"last":3571}})).unwrap(),
            3570..=3571
        );
        for templates in [0, 4] {
            let mut full = pool.clone();
            full["dynamic"]["custom_images"]["templates"] = json!(templates);
            assert!(pool_slots(&full).is_err(), "{templates}");
        }
    }

    #[test]
    fn changing_slot_or_protocol_does_not_create_a_second_apple_host() {
        let old = json!({"tart":{"identity":"a".repeat(32),"url":"http://127.0.0.1:8081"}});
        let mut new = old.clone();
        new["tart"]["capacity_version"] = json!(2);
        new["tart"]["url"] = json!("http://127.0.0.1:8082");
        assert!(super::unique_workers([&old, &new].into_iter()).is_err());
        new["tart"]["identity"] = json!("b".repeat(32));
        assert!(super::unique_workers([&old, &new].into_iter()).is_ok());
        new["tart"]["url"] = old["tart"]["url"].clone();
        assert!(super::unique_workers([&old, &new].into_iter()).is_err());
    }

    #[test]
    fn large_ranges_are_compact_before_provider_binding() {
        let range = pool("a", 1000, 999_999_999, 999);
        assert_eq!(pool_slots(&range).unwrap(), 1000..=999_999_999);
        let pools = json!({"large": range});
        let groups = host_groups(pools.as_object().unwrap()).unwrap();
        assert!(groups["a"].contains("999999999") && !groups["a"].contains("999"));
        assert!(super::bindings_fit(u64::MAX, 0).is_err());
        assert!(super::bindings_fit(65, 0).is_ok());
    }

    #[test]
    fn pools_on_one_node_share_one_guest_set() {
        let pools = json!({"debian":pool("a",3500,3531,3499),"cachy":pool("a",3532,3563,3498),
            "other":pool("b",3200,3201,3199)});
        let groups = host_groups(pools.as_object().unwrap()).unwrap();
        assert_eq!(groups["a"].len(), 64);
        assert!(groups["a"].contains("3500") && groups["a"].contains("3563"));
        assert_eq!(groups["b"].len(), 2);
    }

    #[test]
    fn pools_on_one_node_must_agree_on_capacity_and_keep_templates_outside_every_range() {
        let mut differing = pool("a", 3532, 3563, 3498);
        differing["capacity"]["minimum_storage_mib"] = json!(51200);
        let pools = json!({"debian":pool("a",3500,3531,3499),"cachy":differing});
        assert!(host_groups(pools.as_object().unwrap()).is_ok());
        let mut different = pools.clone();
        different["cachy"]["capacity"]["storage"] = json!("other");
        assert!(host_groups(different.as_object().unwrap()).is_err());
        let inside = json!({"debian":pool("a",3500,3531,3499),"cachy":pool("a",3532,3563,3510)});
        assert!(host_groups(inside.as_object().unwrap()).is_err());
        let overlapping =
            json!({"debian":pool("a",3500,3531,3499),"cachy":pool("a",3531,3563,3498)});
        assert!(host_groups(overlapping.as_object().unwrap()).is_err());
    }

    #[test]
    fn a_lease_is_committed_at_its_own_pool_default() {
        let here = Shape { vcpus: 1, memory_mib: 512, disk_mib: 8192 };
        let sibling = json!({"vcpus":4,"memory_mib":8192,"disk_mib":24576});
        assert_eq!(lease_shape(here, &json!({})), here);
        assert_eq!(
            lease_shape(here, &json!({"default_shape":sibling})),
            Shape { vcpus: 4, memory_mib: 8192, disk_mib: 24576 }
        );
    }
}
