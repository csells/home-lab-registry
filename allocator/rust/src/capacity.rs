use std::collections::{BTreeMap, BTreeSet};

use serde_json::{Value, json};

use crate::{
    Rejected,
    proxmox::{GuestPin, Proxmox, api_id, as_list, config_text, escape, identifier, truthy},
    proxmox_dynamic::{DynamicScope, Shape},
    tokens::hex,
};

pub(crate) const MIB: i64 = 1024 * 1024;

/// Each write rechecks the same filesystem as the partial file. Uploaded
/// and fetched images share a writer lock, so concurrent streams cannot both
/// spend a stale free-space sample. f_bavail excludes filesystem reserves.
pub(crate) fn image_room(path: &std::path::Path) -> Result<u64, Rejected> {
    let available = crate::tart_worker::available_bytes(path).map_err(|_| unverified())?;
    if available <= 0 {
        return Err(Rejected::new(
            "image_storage_exhausted",
            "The image store is full.",
            409,
        ));
    }
    Ok(available as u64)
}

pub(crate) fn write_image_chunk(
    file: &mut std::fs::File,
    path: &std::path::Path,
    data: &[u8],
) -> Result<(), Rejected> {
    use std::io::Write;
    static WRITER: std::sync::Mutex<()> = std::sync::Mutex::new(());
    let _writer = WRITER.lock().map_err(|_| unverified())?;
    if data.len() as u64 > image_room(path)? {
        return Err(Rejected::new(
            "image_storage_exhausted",
            "Insufficient free space for the image.",
            413,
        ));
    }
    file.write_all(data)
        .map_err(|_| Rejected::new("image_store_failed", "The image could not be stored.", 503))
}

pub(crate) struct Capacity {
    pub storage: String,
    protected: BTreeSet<String>,
    pub node: String,
    pub pool: Option<HostPool>,
}

/// Admission settings for a host that runs several on-demand leases at once.
pub(crate) struct HostPool {
    /// Every guest ID the pool may assign. Their resources are counted from
    /// the ledger and the live host, whichever is larger.
    pub guests: std::sync::Arc<GuestRanges>,
}

/// Inclusive ranges shared by all slots on a node. Validating a mistyped
/// endpoint must not allocate a set with one entry per guest.
#[derive(Default)]
pub(crate) struct GuestRanges(BTreeMap<u64, u64>);

impl GuestRanges {
    pub fn insert(&mut self, first: u64, last: u64) -> bool {
        if self
            .0
            .range(..=last)
            .next_back()
            .is_some_and(|(_, end)| *end >= first)
        {
            return false;
        }
        self.0.insert(first, last);
        true
    }

    pub fn contains(&self, id: &str) -> bool {
        id.parse::<u64>().is_ok_and(|id| {
            self.0
                .range(..=id)
                .next_back()
                .is_some_and(|(_, end)| *end >= id)
        })
    }

    #[cfg(test)]
    pub fn len(&self) -> u64 {
        self.0.iter().map(|(first, last)| last - first + 1).sum()
    }
}

/// Resources a lease holds on its host, from the ledger.
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub(crate) struct Commitment {
    pub memory_mib: i64,
    pub disk_mib: i64,
    pub pending_growth_mib: i64,
}

#[derive(Debug)]
pub(crate) struct Observation {
    pub shape: Shape,
    pub memory: i64,
    pub storage: i64,
    pub pending_bytes: i64,
}

fn unverified() -> Rejected {
    Rejected::new(
        "capacity_unverified",
        "Fresh host capacity could not be verified. Try again later.",
        503,
    )
}

/// Names why a host's capacity could not be measured, so the refusal says
/// which guest, storage or host fact to look at.
fn unverified_because(cause: impl std::fmt::Display) -> Rejected {
    Rejected::new(
        "capacity_unverified",
        format!("Host capacity could not be verified: {cause}. Try again later."),
        503,
    )
}

fn nonnegative(value: &Value) -> Result<i64, Rejected> {
    value
        .as_i64()
        .filter(|value| *value >= 0)
        .ok_or_else(unverified)
}

fn bytes(mib: i64) -> Result<i64, Rejected> {
    mib.checked_mul(MIB)
        .filter(|value| *value >= 0)
        .ok_or_else(unverified)
}

/// Available already excludes resident pages. Count only the portion a VM
/// can still claim. Containers have no guaranteed allocation above current
/// usage. Also cap against total less commitments if samples disagree.
fn memory_available(
    total: i64,
    free: i64,
    guests: &BTreeMap<String, Value>,
    protected: &BTreeSet<String>,
    leases: &BTreeMap<String, Commitment>,
) -> Result<i64, Rejected> {
    if free > total {
        return Err(unverified());
    }
    let mut committed = 0_i64;
    let mut outstanding = 0_i64;
    let mut charge = |pending: i64, used: i64| {
        committed = committed
            .checked_add(used)
            .and_then(|sum| sum.checked_add(pending))
            .ok_or_else(unverified)?;
        outstanding = outstanding.checked_add(pending).ok_or_else(unverified)?;
        Ok::<(), Rejected>(())
    };
    for (id, guest) in guests {
        let held = bytes(leases.get(id).map_or(0, |lease| lease.memory_mib))?;
        if guest["status"] != "running" {
            // A protected guest has an explicit restart obligation. It may
            // claim its configured memory even while stopped for maintenance.
            let restart = if protected.contains(id) && !truthy(&guest["template"]) {
                positive(&guest["maxmem"])?
            } else {
                0
            };
            charge(held.max(restart), 0)?;
            continue;
        }
        let used = nonnegative(&guest["mem"])?;
        if used > total {
            return Err(unverified());
        }
        let pending = match guest["type"].as_str() {
            Some("lxc") if held == 0 => 0,
            Some("qemu") => {
                // Proxmox can report more host usage than configured guest
                // RAM. Keep all usage in the total-memory bound. Only guest
                // RAM can satisfy a larger, still pending lease commitment.
                let configured = positive(&guest["maxmem"])?;
                configured.max(held) - used.min(configured)
            }
            _ => return Err(unverified()),
        };
        charge(pending, used)?;
    }
    for (id, lease) in leases {
        if !guests.contains_key(id) {
            charge(bytes(lease.memory_mib)?, 0)?;
        }
    }
    Ok((free - outstanding).min(total - committed))
}

fn check_cpu(node: &str, threads: i64, request: Shape) -> Result<(), Rejected> {
    if request.vcpus > threads {
        return Err(Rejected::new(
            "host_cpu",
            format!(
                "{node} has {threads} hardware threads. The request asks for {} vCPUs.",
                request.vcpus
            ),
            409,
        ));
    }
    Ok(())
}

fn positive(value: &Value) -> Result<i64, Rejected> {
    value
        .as_i64()
        .filter(|value| *value > 0)
        .ok_or_else(unverified)
}

/// For thin storage, Proxmox's data usage alone cannot establish that
/// metadata is writable. Read the pinned helper on every admission.
fn storage_available(scope: &DynamicScope, node: &str, store: &Value) -> Result<i64, Rejected> {
    let available = nonnegative(&store["avail"])?;
    if available > positive(&store["total"])? || store["type"] != scope.storage_type {
        return Err(unverified());
    }
    if store["type"] == "dir" {
        return Ok(available);
    }
    let report = scope
        .helper_reply(&["inventory", "capacity"])
        .map_err(|_| {
            unverified_because(format!(
                "{node} could not verify writable pool data and metadata"
            ))
        })?;
    verified_capacity(node, &scope.storage, store, &report)
}

fn verified_capacity(
    node: &str,
    storage: &str,
    store: &Value,
    report: &Value,
) -> Result<i64, Rejected> {
    if report["node"] != node || report["storage"] != storage || report["type"] != store["type"] {
        return Err(unverified());
    }
    if store["type"] == "lvmthin"
        && nonnegative(&report["metadata_free"])? <= nonnegative(&report["metadata_low"])?
    {
        return Err(unverified_because(
            "thin metadata reached the kernel low watermark",
        ));
    }
    let observed = nonnegative(&report["available"])?;
    if observed > positive(&report["total"])? {
        return Err(unverified());
    }
    Ok(nonnegative(&store["avail"])?.min(observed))
}

impl Capacity {
    pub fn open(config: &Value, guest: &str) -> Result<Self, Rejected> {
        let invalid = || {
            Rejected::new(
                "provider_configuration_invalid",
                "Configure the pinned storage and protected guest IDs.",
                503,
            )
        };
        let storage = config_text(config, "storage")?;
        let protected = config["protected_guest_ids"]
            .as_array()
            .ok_or_else(invalid)?
            .iter()
            .map(|id| api_id(id).ok_or_else(invalid))
            .collect::<Result<BTreeSet<_>, _>>()?;
        if !identifier(storage) || protected.is_empty() || protected.contains(guest) {
            return Err(invalid());
        }
        Ok(Self {
            storage: storage.to_owned(),
            protected,
            node: String::new(),
            pool: None,
        })
    }

    /// Enables multi-lease admission for the guest IDs of one host pool.
    pub fn enable_pool(&mut self, guests: std::sync::Arc<GuestRanges>) -> Result<(), Rejected> {
        let invalid = || {
            Rejected::new(
                "provider_configuration_invalid",
                "Configure disjoint pool and protected guest IDs.",
                503,
            )
        };
        if guests.0.is_empty() || self.protected.iter().any(|id| guests.contains(id)) {
            return Err(invalid());
        }
        self.pool = Some(HostPool { guests });
        Ok(())
    }

    pub fn remaining(
        &self,
        seen: &mut Observation,
        reservations: [i64; 2],
    ) -> Result<(), Rejected> {
        seen.memory = seen
            .memory
            .checked_sub(bytes(reservations[0])?)
            .ok_or_else(unverified)?;
        seen.storage = seen
            .storage
            .checked_sub(bytes(reservations[1])?)
            .ok_or_else(unverified)?;
        seen.shape.memory_mib = seen.memory.max(0) / MIB;
        seen.shape.disk_mib = seen.storage.max(0) / MIB / 1024 * 1024;
        Ok(())
    }

    /// Admission and capabilities both start with the physical balance,
    /// after every in-flight operation. Only check dimensions being used.
    pub fn admit_request(
        &self,
        seen: &Observation,
        request: Shape,
        reservations: [i64; 2],
    ) -> Result<(), Rejected> {
        for (after, reserve, needed, label, code) in [
            (
                seen.memory,
                reservations[0],
                request.memory_mib,
                "memory",
                "host_memory_headroom",
            ),
            (
                seen.storage,
                reservations[1],
                request.disk_mib,
                "disk",
                "host_storage_headroom",
            ),
        ] {
            if (needed > 0 || reserve > 0) && after < bytes(reserve)? {
                let before = after
                    .checked_add(bytes(needed)?)
                    .ok_or_else(unverified)?
                    .max(0)
                    / MIB;
                let node = &self.node;
                return Err(Rejected::new(
                    code,
                    format!(
                        "{node} has {before} MiB of {label} free. Reservations hold {reserve} MiB. The request needs {needed} MiB."
                    ),
                    409,
                ));
            }
        }
        Ok(())
    }

    pub fn observe(
        &self,
        api: &Proxmox,
        kind: Pool<'_>,
        require_slot: bool,
        allow_running: bool,
        requested: Option<Shape>,
        leases: &BTreeMap<String, Commitment>,
    ) -> Result<Observation, Rejected> {
        let node = format!("/nodes/{}", api.node);
        let rows = as_list(
            api.audit("/cluster/resources?type=vm")
                .map_err(|_| unverified())?,
        )
        .map_err(|_| unverified())?;
        let store = api
            .audit(&format!("{node}/storage/{}/status", escape(&self.storage)))
            .map_err(|_| unverified())?;
        let mut guests = BTreeMap::new();
        for row in rows {
            if row["node"] != api.node {
                continue;
            }
            let id = api_id(&row["vmid"]).ok_or_else(unverified)?;
            if !matches!(row["status"].as_str(), Some("running" | "stopped"))
                || guests.insert(id, row).is_some()
            {
                return Err(unverified());
            }
        }
        if !self.protected.iter().all(|id| guests.contains_key(id)) {
            return Err(unverified());
        }
        let slot = guests.get(&api.guest_id);
        let (dynamic, admission, available) = match kind {
            Pool::Dynamic(scope) => {
                if let Some(slot) = slot {
                    let named = slot["name"]
                        .as_str()
                        .and_then(|name| name.strip_prefix("lease-"))
                        .is_some_and(|name| hex(name, 32));
                    if !allow_running || truthy(&slot["template"]) || !named {
                        return Err(unverified());
                    }
                }
                scope.preflight_storage(&store)?;
                let admission = requested.unwrap_or(scope.default);
                (
                    true,
                    admission,
                    storage_available(scope, &api.node, &store)?,
                )
            }
            Pool::Fixed(pin) => {
                let slot = slot.ok_or_else(unverified)?;
                if slot["name"] != pin.name
                    || truthy(&slot["template"])
                    || (slot["status"] != "stopped" && !allow_running)
                {
                    return Err(unverified());
                }
                let shape = Shape {
                    memory_mib: positive(&slot["maxmem"])? / MIB,
                    disk_mib: positive(&slot["maxdisk"])? / MIB,
                    vcpus: positive(&slot["maxcpu"])?,
                };
                (false, shape, nonnegative(&store["avail"])?)
            }
        };
        let facts = api
            .audit(&format!("{node}/status"))
            .map_err(|_| unverified())?;
        let threads = positive(&facts["cpuinfo"]["cpus"])?;
        let total = positive(&facts["memory"]["total"])?;
        let free = nonnegative(&facts["memory"]["available"])?;
        if free > total
            || !truthy(&store["active"])
            || !truthy(&store["enabled"])
            || store.get("shared").is_none_or(truthy)
        {
            return Err(unverified());
        }
        if available > positive(&store["total"])? {
            return Err(unverified());
        }
        let memory = memory_available(total, free, &guests, &self.protected, leases)?;
        let active = leases.get(&api.guest_id);
        if require_slot && active.is_none() {
            check_cpu(&api.node, threads, admission)?;
        }
        let disk = if let Some(lease) = active {
            let placed = if let Some(guest) = slot {
                if guest["lock"] == "clone" {
                    0
                } else {
                    let config = api.audit(&format!("{node}/qemu/{}/config", api.guest_id))?;
                    crate::proxmox_dynamic::disk_mib(&config)?
                }
            } else {
                0
            };
            bytes(
                (lease.disk_mib - placed)
                    .max(0)
                    .checked_add(lease.pending_growth_mib)
                    .ok_or_else(unverified)?,
            )?
        } else if require_slot {
            bytes(admission.disk_mib)?
        } else {
            0
        };
        let shape = if dynamic && requested.is_none() {
            Shape {
                vcpus: threads,
                memory_mib: memory.max(0) / MIB,
                disk_mib: available / MIB / 1024 * 1024,
            }
        } else {
            admission
        };
        let starting =
            require_slot && active.is_none() && slot.is_none_or(|row| row["status"] == "stopped");
        Ok(Observation {
            shape,
            memory: memory
                .checked_sub(if starting {
                    bytes(admission.memory_mib)?
                } else {
                    0
                })
                .ok_or_else(unverified)?,
            pending_bytes: 0,
            storage: available - disk,
        })
    }
}

/// Size in bytes of a Proxmox disk `size=` option such as `8G` or `4M`.
fn disk_size(text: &str) -> Option<i64> {
    let (number, unit) = text.split_at(text.find(|c: char| !c.is_ascii_digit())?);
    let scale: i64 = match unit {
        "K" => 1 << 10,
        "M" => 1 << 20,
        "G" => 1 << 30,
        "T" => 1 << 40,
        _ => return None,
    };
    number.parse::<i64>().ok()?.checked_mul(scale)
}

/// When a VM came to exist on its host, from its `meta` option: the creation
/// time, or the later moment Proxmox gave a clone or restore its own identity
/// (`rtime`, in milliseconds), since a clone keeps its template's ctime.
fn created(meta: &str) -> Option<i64> {
    let field = |name: &str| {
        meta.split(',')
            .find_map(|part| part.strip_prefix(name)?.parse::<i64>().ok())
    };
    match (field("ctime="), field("rtime=").map(|ms| ms / 1000)) {
        (Some(ctime), Some(rtime)) => Some(ctime.max(rtime)),
        (ctime, rtime) => ctime.or(rtime),
    }
}

/// Every disk volume configured on `storage` by the node's guests, as
/// `{volid, vmid, size}`. Proxmox omits guest volumes from a storage content
/// listing unless the caller may reconfigure the guest's disks, so a
/// read-only auditor derives provisioned sizes from the guest configurations.
pub(crate) fn configured_volumes(
    get: impl Fn(&str) -> Result<Value, Rejected>,
    node: &str,
    rows: &[Value],
    storage: &str,
) -> Result<Vec<Value>, Rejected> {
    let prefix = format!("{storage}:");
    let mut volumes = Vec::new();
    for row in rows.iter().filter(|row| row["node"] == node) {
        let kind = match row["type"].as_str() {
            Some(kind @ ("qemu" | "lxc")) => kind,
            _ => return Err(unverified_because(format!("{node} lists a guest of unknown type {}", row["type"]))),
        };
        let id = api_id(&row["vmid"])
            .ok_or_else(|| unverified_because(format!("{node} lists a guest without a valid ID")))?;
        // A guest Proxmox is still cloning has no settled configuration yet.
        if row["status"] == "unknown" {
            continue;
        }
        let unreadable = || unverified_because(format!("the configuration of guest {id} on {node} could not be read"));
        let config = get(&format!("/nodes/{node}/{kind}/{id}/config")).map_err(|_| unreadable())?;
        // A VM records its creation time in `meta`; a container does not.
        let created = config["meta"].as_str().and_then(created);
        for (key, value) in config.as_object().ok_or_else(unreadable)? {
            let disk = ["scsi", "virtio", "sata", "ide", "efidisk", "tpmstate", "rootfs", "mp", "unused"]
                .iter()
                .any(|name| key.strip_prefix(name).is_some_and(|tail| tail.bytes().all(|b| b.is_ascii_digit())));
            let Some(text) = value.as_str().filter(|_| disk) else {
                continue;
            };
            let volume = text.split(',').next().unwrap_or_default();
            if !volume.starts_with(&prefix) {
                continue;
            }
            let size = text
                .split(',')
                .find_map(|part| part.strip_prefix("size="))
                .map(|size| {
                    disk_size(size).ok_or_else(|| {
                        unverified_because(format!(
                            "guest {id} on {node} has disk size {size:?} in an unknown unit"
                        ))
                    })
                })
                .transpose()?
                .unwrap_or(0);
            volumes
                .push(json!({"volid":volume,"vmid":id,"size":size,"created":created,"device":key}));
        }
    }
    Ok(volumes)
}

impl Capacity {
    /// Measures a multi-lease host. Pool guests count as the larger of what the
    /// host reports and what the ledger has committed to their leases, so a
    /// lease that is still cloning or stopped keeps its share.
    pub fn observe_pool(
        &self,
        api: &Proxmox,
        scope: &DynamicScope,
        requested: Option<Shape>,
        leases: &BTreeMap<String, Commitment>,
    ) -> Result<Observation, Rejected> {
        let node = format!("/nodes/{}", api.node);
        let rows = as_list(
            api.audit("/cluster/resources?type=vm")
                .map_err(|_| unverified_because("the guest inventory could not be read"))?,
        )
        .map_err(|_| unverified_because("the guest inventory was not a list"))?;
        let mut store = api
            .audit(&format!("{node}/storage/{}/status", escape(&self.storage)))
            .map_err(|_| {
                unverified_because(format!(
                    "{} did not report storage {}",
                    api.node, self.storage
                ))
            })?;
        let volumes =
            configured_volumes(|route| api.audit(route), &api.node, &rows, &self.storage)?;
        store["avail"] = json!(storage_available(scope, &api.node, &store)?);
        let facts = api
            .audit(&format!("{node}/status"))
            .map_err(|_| unverified_because(format!("{} did not report its status", api.node)))?;
        self.measure_pool(&api.node, &facts, rows, &store, &volumes, requested, leases)
    }

    /// Reads what each unprotected guest on a pool host holds, for the
    /// held-capacity review. Observation only.
    pub fn observe_held(&self, api: &Proxmox, scope: &DynamicScope) -> Result<Value, Rejected> {
        let rows = as_list(
            api.audit("/cluster/resources?type=vm")
                .map_err(|_| unverified_because("the guest inventory could not be read"))?,
        )
        .map_err(|_| unverified_because("the guest inventory was not a list"))?;
        let mut store = api
            .audit(&format!(
                "/nodes/{}/storage/{}/status",
                api.node,
                escape(&self.storage)
            ))
            .map_err(|_| {
                unverified_because(format!(
                    "{} did not report storage {}",
                    api.node, self.storage
                ))
            })?;
        let volumes =
            configured_volumes(|route| api.audit(route), &api.node, &rows, &self.storage)?;
        store["avail"] = json!(storage_available(scope, &api.node, &store)?);
        self.held_guests(&api.node, &rows, &store, &volumes)
    }

    fn held_guests(
        &self,
        node: &str,
        rows: &[Value],
        store: &Value,
        volumes: &[Value],
    ) -> Result<Value, Rejected> {
        let pool = self.pool.as_ref().ok_or_else(unverified)?;
        let fact = |value: &Value, name: &str| {
            value
                .as_i64()
                .filter(|value| *value > 0)
                .ok_or_else(|| unverified_because(format!("{node} reported no positive {name}")))
        };
        let total = fact(&store["total"], "storage size")?;
        let free = nonnegative(&store["avail"])?;
        if free > total {
            return Err(unverified());
        }
        let mut guests = Vec::new();
        for row in rows.iter().filter(|row| row["node"] == node) {
            let Some(id) = api_id(&row["vmid"]) else {
                return Err(unverified_because(format!(
                    "{node} lists a guest without a valid ID"
                )));
            };
            if self.protected.contains(&id) || truthy(&row["template"]) {
                continue;
            }
            let mine = volumes
                .iter()
                .filter(|volume| api_id(&volume["vmid"]).as_ref() == Some(&id));
            let disk: i64 = mine
                .clone()
                .filter_map(|volume| volume["size"].as_i64())
                .sum();
            let created = mine.filter_map(|volume| volume["created"].as_i64()).min();
            let running = row["status"] == "running";
            guests.push(
                json!({"id":id,"name":row["name"],"type":row["type"],"status":row["status"],
                "pool":pool.guests.contains(&id),"vcpus":row["maxcpu"],
                "memory_mib":row["maxmem"].as_i64().map(|bytes| bytes / MIB),
                "used_memory_mib":row["mem"].as_i64().filter(|_| running).map(|bytes| bytes / MIB),
                "disk_mib":disk / MIB,"created":created}),
            );
        }
        Ok(
            json!({"node":node,"storage":{"total_mib":total / MIB,"free_mib":free / MIB},
            "guests":guests}),
        )
    }

    #[allow(clippy::too_many_arguments)]
    fn measure_pool(
        &self,
        node: &str,
        facts: &Value,
        rows: Vec<Value>,
        store: &Value,
        volumes: &[Value],
        requested: Option<Shape>,
        leases: &BTreeMap<String, Commitment>,
    ) -> Result<Observation, Rejected> {
        let pool = self.pool.as_ref().ok_or_else(unverified)?;
        let mut guests = BTreeMap::new();
        for row in rows {
            if row["node"] != node {
                continue;
            }
            let id = api_id(&row["vmid"]).ok_or_else(|| {
                unverified_because(format!("{node} lists a guest without a valid ID"))
            })?;
            // Proxmox reports a guest it is still cloning as "unknown" with a
            // clone lock. A pool guest is counted from its ledger commitment
            // until then; any other unknown guest leaves capacity unverified.
            let cloning =
                leases.contains_key(&id) && row["status"] == "unknown" && row["lock"] == "clone";
            if !(matches!(row["status"].as_str(), Some("running" | "stopped")) || cloning) {
                let lock = row["lock"]
                    .as_str()
                    .map(|lock| format!(" with lock {lock}"))
                    .unwrap_or_default();
                return Err(unverified_because(format!(
                    "guest {id} on {node} reports status {}{lock}",
                    row["status"]
                )));
            }
            if guests.insert(id.clone(), row).is_some() {
                return Err(unverified_because(format!("{node} lists guest {id} twice")));
            }
        }
        if let Some(missing) = self.protected.iter().find(|id| !guests.contains_key(*id)) {
            return Err(unverified_because(format!("protected guest {missing} is missing from {node}")));
        }
        if let Some(stray) = leases.keys().find(|id| !pool.guests.contains(*id)) {
            return Err(unverified_because(format!("lease guest {stray} is outside the host pool")));
        }
        if !matches!(store["type"].as_str(), Some("lvmthin" | "zfspool"))
            || !truthy(&store["active"])
            || !truthy(&store["enabled"])
            || store.get("shared").is_none_or(truthy)
        {
            return Err(unverified_because(format!(
                "storage {} on {node} is not an active, enabled local thin or ZFS pool",
                self.storage
            )));
        }
        let fact = |value: &Value, name: &str| {
            value
                .as_i64()
                .filter(|value| *value > 0)
                .ok_or_else(|| unverified_because(format!("{node} reported no positive {name}")))
        };
        let threads = fact(&facts["cpuinfo"]["cpus"], "CPU thread count")?;
        let total = fact(&facts["memory"]["total"], "total memory")?;
        let free = nonnegative(&facts["memory"]["available"])?;
        let pool_size = fact(&store["total"], "storage size")?;
        let pool_free = nonnegative(&store["avail"])?;
        if free > total || pool_free > pool_size {
            return Err(unverified_because(format!(
                "{node} reported more free than total memory or storage"
            )));
        }

        let memory = memory_available(total, free, &guests, &self.protected, leases)?;
        let request = requested.unwrap_or_default();
        // Thin storage is counted at what it physically holds: the pool's free
        // space already reflects every guest's use. A lease whose guest has no
        // volume on the pool yet (still cloning) is counted at its whole disk.
        // Only a boot disk settles the initial allocation. A cloud-init
        // volume can appear before the boot disk. A live grow remains
        // outstanding until the guest confirms filesystem growth, even when
        // Proxmox already shows the larger virtual disk.
        let mut boot = BTreeMap::new();
        for volume in volumes {
            if volume["device"] != "scsi0" {
                continue;
            }
            let owner = api_id(&volume["vmid"]).ok_or_else(unverified)?;
            if leases.contains_key(&owner)
                && !guests
                    .get(&owner)
                    .is_some_and(|guest| guest["lock"] == "clone")
                && boot.insert(owner, positive(&volume["size"])?).is_some()
            {
                return Err(unverified());
            }
        }
        let mut pending = 0_i64;
        for (id, lease) in leases {
            let bytes = lease.disk_mib.checked_mul(MIB).ok_or_else(unverified)?;
            let missing = (bytes - boot.get(id).copied().unwrap_or(0)).max(0);
            let growth = lease
                .pending_growth_mib
                .checked_mul(MIB)
                .ok_or_else(unverified)?;
            pending = pending
                .checked_add(missing)
                .and_then(|size| size.checked_add(growth))
                .ok_or_else(unverified)?;
        }
        check_cpu(node, threads, request)?;
        let memory_headroom = memory
            .checked_sub(bytes(request.memory_mib)?)
            .ok_or_else(unverified)?;
        let storage_headroom = request
            .disk_mib
            .checked_mul(MIB)
            .and_then(|size| (pool_free - pending).checked_sub(size))
            .ok_or_else(unverified)?;
        let shape = match requested {
            Some(shape) => shape,
            None => Shape {
                vcpus: threads,
                memory_mib: memory_headroom.max(0) / MIB,
                disk_mib: storage_headroom.max(0) / MIB / 1024 * 1024,
            },
        };
        Ok(Observation {
            shape,
            memory: memory_headroom,
            storage: storage_headroom,
            pending_bytes: pending,
        })
    }
}

pub(crate) enum Pool<'a> {
    Fixed(&'a GuestPin),
    Dynamic(&'a DynamicScope),
}

#[cfg(test)]
mod tests {
    use super::*;

    const GIB: i64 = 1024 * MIB;

    fn pool_host() -> Capacity {
        let mut pool = Capacity {
            storage: "local-lvm".into(),
            protected: BTreeSet::from(["1942".to_owned()]),
            node: "node-a".into(),
            pool: None,
        };
        pool.enable_pool(std::sync::Arc::new(GuestRanges(BTreeMap::from([(
            3100, 3103,
        )]))))
        .unwrap();
        pool
    }

    fn host() -> (Value, Vec<Value>, Value, Vec<Value>) {
        let facts = json!({"cpuinfo":{"cpus":16},"memory":{"total":62 * GIB,"available":48 * GIB}});
        let rows = vec![
            json!({"node":"node-a","vmid":1942,"status":"running","type":"qemu","maxcpu":2,"maxmem":4 * GIB,"mem":4 * GIB}),
            json!({"node":"node-a","vmid":102,"status":"running","type":"qemu","maxcpu":4,"maxmem":4 * GIB,"mem":4 * GIB}),
            json!({"node":"node-a","vmid":9000,"status":"stopped","maxcpu":2,"maxmem":2 * GIB,"mem":2 * GIB}),
            json!({"node":"other","vmid":1,"status":"running","type":"qemu","maxcpu":64,"maxmem":512 * GIB,"mem":512 * GIB}),
        ];
        let store = json!({"type":"lvmthin","active":1,"enabled":1,"shared":0,
            "total":389 * GIB,"avail":379 * GIB});
        let volumes = vec![
            json!({"volid":"local-lvm:vm-1942-disk-0","vmid":"1942","size":24 * GIB}),
            json!({"volid":"local-lvm:base-9000-disk-0","vmid":"9000","size":24 * GIB}),
        ];
        (facts, rows, store, volumes)
    }

    fn shape(vcpus: i64, memory_gib: i64, disk_gib: i64) -> Shape {
        Shape {
            vcpus,
            memory_mib: memory_gib * 1024,
            disk_mib: disk_gib * 1024,
        }
    }

    #[test]
    fn a_host_pool_admits_a_large_lease_from_live_headroom() {
        let pool = pool_host();
        let (facts, rows, store, volumes) = host();
        let seen = pool
            .measure_pool("node-a", &facts, rows, &store, &volumes, Some(shape(8, 16, 60)), &BTreeMap::new())
            .unwrap();
        // Memory: min(48, 62 - 8 committed) - 16 = 32 GiB; storage: 379 physically free - 60.
        assert_eq!(seen.memory, 32 * GIB);
        assert_eq!(seen.storage, 319 * GIB);
        assert!(pool.admit_request(&seen, shape(8, 16, 60), [0, 0]).is_ok());
        let error = pool
            .admit_request(&seen, shape(8, 16, 60), [33 * 1024, 0])
            .unwrap_err();
        assert_eq!(error.code(), "host_memory_headroom");
        assert_eq!(
            error.reason(),
            "node-a has 49152 MiB of memory free. Reservations hold 33792 MiB. The request needs 16384 MiB."
        );
    }

    #[test]
    fn ledger_commitments_count_even_before_the_host_reports_the_guest() {
        let pool = pool_host();
        let (facts, rows, store, volumes) = host();
        let leases = BTreeMap::from([(
            "3100".to_owned(),
            Commitment {
                pending_growth_mib: 0,
                memory_mib: 40 * 1024,
                disk_mib: 200 * 1024,
            },
        )]);
        let seen = pool
            .measure_pool(
                "node-a",
                &facts,
                rows,
                &store,
                &volumes,
                Some(shape(8, 16, 60)),
                &leases,
            )
            .unwrap();
        // 48 GiB available less the unseen 40 GiB leaves 8.
        assert_eq!(seen.memory, -8 * GIB);
        let error = pool
            .admit_request(&seen, shape(8, 16, 60), [0, 0])
            .unwrap_err();
        assert_eq!(error.code(), "host_memory_headroom");
        assert!(
            error
                .reason()
                .starts_with("node-a has 8192 MiB of memory free"),
            "{}",
            error.reason()
        );
        // The lease has no volume yet, so its whole disk is still to be written.
        assert_eq!(seen.storage, (379 - 200 - 60) * GIB);
    }

    #[test]
    fn a_running_pool_guest_counts_once_at_its_larger_size() {
        let pool = pool_host();
        let (facts, mut rows, store, mut volumes) = host();
        rows.push(json!({"node":"node-a","vmid":3101,"status":"running","type":"qemu","maxcpu":4,"maxmem":8 * GIB,"mem":8 * GIB}));
        volumes.push(json!({"volid":"local-lvm:vm-3101-disk-0","vmid":"3101","device":"scsi0","size":40 * GIB}));
        let leases = BTreeMap::from([(
            "3101".to_owned(),
            Commitment {
                pending_growth_mib: 0,
                memory_mib: 8 * 1024,
                disk_mib: 32 * 1024,
            },
        )]);
        let seen = pool
            .measure_pool(
                "node-a",
                &facts,
                rows,
                &store,
                &volumes,
                Some(shape(1, 1, 8)),
                &leases,
            )
            .unwrap();
        // 62 GiB less 4 + 4 + 8 committed leaves 46; the request takes 1.
        assert_eq!(seen.memory, 45 * GIB);
        // The guest's disk already occupies what it uses of the free space.
        assert_eq!(seen.storage, (379 - 8) * GIB);
    }

    #[test]
    fn a_pool_guest_being_cloned_counts_from_the_ledger() {
        let pool = pool_host();
        let (facts, mut rows, store, volumes) = host();
        rows.push(json!({"node":"node-a","vmid":3102,"status":"unknown","lock":"clone"}));
        let leases = BTreeMap::from([(
            "3102".to_owned(),
            Commitment {
                pending_growth_mib: 0,
                memory_mib: 8 * 1024,
                disk_mib: 16 * 1024,
            },
        )]);
        let seen = pool
            .measure_pool(
                "node-a",
                &facts,
                rows.clone(),
                &store,
                &volumes,
                Some(shape(1, 1, 8)),
                &leases,
            )
            .unwrap();
        assert_eq!(seen.memory, (48 - 8 - 1) * GIB);
        rows.push(json!({"node":"node-a","vmid":555,"status":"unknown","lock":"clone"}));
        assert_eq!(
            pool.measure_pool("node-a", &facts, rows, &store, &volumes, None, &leases)
                .unwrap_err()
                .code(),
            "capacity_unverified"
        );
    }

    #[test]
    fn cpu_refusals_name_the_hardware_limit() {
        let pool = pool_host();
        let (facts, rows, store, volumes) = host();
        let error = pool
            .measure_pool("node-a", &facts, rows.clone(), &store, &volumes, Some(shape(20, 1, 8)), &BTreeMap::new())
            .unwrap_err();
        assert_eq!(error.code(), "host_cpu");
        assert!(error.reason().contains("16 hardware threads"));
        let leases = BTreeMap::from([(
            "3100".to_owned(),
            Commitment {
                pending_growth_mib: 0,
                memory_mib: 1024,
                disk_mib: 8192,
            },
        )]);
        pool.measure_pool(
            "node-a",
            &facts,
            rows,
            &store,
            &volumes,
            Some(shape(16, 1, 8)),
            &leases,
        )
        .unwrap();
    }

    #[test]
    fn provisioned_sizes_come_from_every_guest_configuration_on_the_storage() {
        let rows = vec![
            json!({"node":"node-a","vmid":110,"type":"qemu","status":"running"}),
            json!({"node":"node-a","vmid":113,"type":"lxc","status":"running"}),
            json!({"node":"node-a","vmid":3101,"type":"qemu","status":"unknown","lock":"clone"}),
            json!({"node":"node-b","vmid":7,"type":"qemu","status":"running"}),
        ];
        let get = |route: &str| -> Result<Value, Rejected> {
            Ok(match route {
                "/nodes/node-a/qemu/110/config" => json!({
                    "scsi0":"local-lvm:vm-110-disk-0,discard=on,size=8G",
                    "scsi1":"local-lvm:vm-110-disk-1,discard=on,serial=X,size=384G",
                    "ide2":"local-lvm:vm-110-cloudinit,media=cdrom,size=4M",
                    "ide0":"other:iso/x.iso,media=cdrom",
                    "net0":"virtio=AA:BB,bridge=vmbr0","memory":"2048"}),
                "/nodes/node-a/lxc/113/config" => json!({"rootfs":"local-lvm:vm-113-disk-0,size=24G"}),
                _ => panic!("unexpected {route}"),
            })
        };
        let volumes = configured_volumes(get, "node-a", &rows, "local-lvm").unwrap();
        let total: i64 = volumes.iter().map(|v| v["size"].as_i64().unwrap()).sum();
        assert_eq!(volumes.len(), 4);
        assert_eq!(total, (8 + 384 + 24) * GIB + 4 * MIB);
        assert_eq!(disk_size("1T"), Some(1024 * GIB));
        assert_eq!(disk_size("8"), None);
    }

    #[test]
    fn a_running_container_counts_at_its_use_and_a_vm_at_its_maximum() {
        let pool = pool_host();
        let (mut facts, mut rows, store, volumes) = host();
        facts["memory"]["available"] = json!(60 * GIB);
        rows.push(json!({"node":"node-a","vmid":224,"type":"lxc","status":"running","maxcpu":8,"maxmem":16 * GIB,"mem":3 * GIB}));
        let seen = pool
            .measure_pool("node-a", &facts, rows.clone(), &store, &volumes, Some(shape(1, 1, 8)), &BTreeMap::new())
            .unwrap();
        // 62 GiB less 4 + 4 (VMs at maximum) + 3 (container in use) leaves 51.
        assert_eq!(seen.memory, 51 * GIB - GIB);
        rows.last_mut().unwrap()["status"] = json!("stopped");
        let seen = pool
            .measure_pool("node-a", &facts, rows, &store, &volumes, Some(shape(1, 1, 8)), &BTreeMap::new())
            .unwrap();
        // A stopped container that is not protected holds nothing.
        assert_eq!(seen.memory, 54 * GIB - GIB);
    }

    #[test]
    fn a_zfs_pool_is_measured_like_a_thin_pool_and_other_storage_is_refused() {
        let pool = pool_host();
        let (facts, rows, mut store, volumes) = host();
        store["type"] = json!("zfspool");
        let seen = pool
            .measure_pool("node-a", &facts, rows.clone(), &store, &volumes, Some(shape(8, 16, 60)), &BTreeMap::new())
            .unwrap();
        assert_eq!(seen.storage, 319 * GIB);
        store["type"] = json!("dir");
        assert_eq!(
            pool.measure_pool("node-a", &facts, rows, &store, &volumes, None, &BTreeMap::new())
                .unwrap_err()
                .code(),
            "capacity_unverified"
        );
    }

    #[test]
    fn capabilities_report_the_live_shape_instead_of_a_fixed_cap() {
        let pool = pool_host();
        let (facts, rows, store, volumes) = host();
        let seen = pool
            .measure_pool(
                "node-a",
                &facts,
                rows,
                &store,
                &volumes,
                None,
                &BTreeMap::new(),
            )
            .unwrap();
        assert_eq!(seen.shape.vcpus, 16);
        assert_eq!(seen.shape.memory_mib, 48 * 1024);
        assert_eq!(seen.shape.disk_mib, 379 * 1024);
    }
    #[test]
    fn thin_storage_admits_against_physical_use_not_provisioned_size() {
        let pool = pool_host();
        let (facts, mut rows, mut store, mut volumes) = host();
        // Guests provisioned at 600 GiB on a 389 GiB pool that has 200 GiB free.
        rows.push(json!({"node":"node-a","vmid":3101,"status":"running","type":"qemu","maxcpu":2,"maxmem":4 * GIB,"mem":4 * GIB}));
        volumes.push(json!({"volid":"local-lvm:vm-3101-disk-0","vmid":"3101","device":"scsi0","size":576 * GIB}));
        store["avail"] = json!(200 * GIB);
        let leases = BTreeMap::from([(
            "3101".to_owned(),
            Commitment {
                pending_growth_mib: 0,
                memory_mib: 4 * 1024,
                disk_mib: 576 * 1024,
            },
        )]);
        let seen = pool
            .measure_pool(
                "node-a",
                &facts,
                rows,
                &store,
                &volumes,
                Some(shape(2, 4, 60)),
                &leases,
            )
            .unwrap();
        assert_eq!(seen.storage, 140 * GIB);
        assert!(pool.admit_request(&seen, shape(2, 4, 60), [0, 0]).is_ok());
    }

    #[test]
    fn writable_pool_requires_matching_identity_and_live_metadata() {
        let store = json!({"type":"lvmthin","avail":8 * GIB});
        let report = json!({"node":"a","storage":"s","type":"lvmthin","available":7 * GIB,
            "total":10 * GIB,"metadata_free":11,"metadata_low":10});
        let check = |r: &Value| verified_capacity("a", "s", &store, r);
        assert_eq!(check(&report).unwrap(), 7 * GIB);
        for (field, value) in [
            ("node", json!("b")),
            ("storage", json!("other")),
            ("type", json!("zfspool")),
            ("metadata_free", json!(10)),
            ("metadata_low", Value::Null),
            ("available", json!(-1)),
            ("available", json!(11 * GIB)),
        ] {
            let mut invalid = report.clone();
            invalid[field] = value;
            assert_eq!(check(&invalid).unwrap_err().code(), "capacity_unverified");
        }
    }

    #[test]
    fn no_legacy_floor_and_one_byte_short_is_refused() {
        let pool = pool_host();
        let (mut facts, rows, mut store, volumes) = host();
        let request = shape(16, 1, 8);
        facts["memory"]["available"] = json!(GIB);
        for gap in [0, 1] {
            store["avail"] = json!(8 * GIB - gap);
            let seen = pool
                .measure_pool(
                    "node-a",
                    &facts,
                    rows.clone(),
                    &store,
                    &volumes,
                    Some(request),
                    &BTreeMap::new(),
                )
                .unwrap();
            assert_eq!(pool.admit_request(&seen, request, [0, 0]).is_ok(), gap == 0);
            assert_eq!(
                pool.admit_request(&seen, request, [1, 0])
                    .unwrap_err()
                    .code(),
                "host_memory_headroom"
            );
        }
    }

    #[test]
    fn protected_restart_demand_is_distinct_from_an_idle_guest() {
        let pool = pool_host();
        let (facts, mut rows, store, volumes) = host();
        for row in &mut rows[..2] {
            row["status"] = json!("stopped");
        }
        let seen = pool
            .measure_pool(
                "node-a",
                &facts,
                rows,
                &store,
                &volumes,
                None,
                &BTreeMap::new(),
            )
            .unwrap();
        assert_eq!(seen.memory, 44 * GIB);
    }

    #[test]
    fn capabilities_deduct_held_demand_once_and_round_only_disk() {
        let pool = pool_host();
        let (facts, rows, store, volumes) = host();
        let mut seen = pool
            .measure_pool(
                "node-a",
                &facts,
                rows,
                &store,
                &volumes,
                None,
                &BTreeMap::new(),
            )
            .unwrap();
        pool.remaining(&mut seen, [1, 1]).unwrap();
        assert_eq!(seen.shape.memory_mib, 48 * 1024 - 1);
        assert_eq!(seen.shape.disk_mib, 378 * 1024);
    }

    #[test]
    fn a_vm_only_holds_its_remaining_demand() {
        let pool = pool_host();
        let (facts, mut rows, store, volumes) = host();
        rows[0]["mem"] = json!(GIB);
        let seen = pool
            .measure_pool(
                "node-a",
                &facts,
                rows.clone(),
                &store,
                &volumes,
                None,
                &BTreeMap::new(),
            )
            .unwrap();
        assert_eq!(seen.memory, 45 * GIB);
        for invalid in [Value::Null, json!(-1), json!(62 * GIB + 1)] {
            rows[0]["mem"] = invalid;
            assert!(
                pool.measure_pool(
                    "node-a",
                    &facts,
                    rows.clone(),
                    &store,
                    &volumes,
                    None,
                    &BTreeMap::new()
                )
                .is_err()
            );
        }
    }

    #[test]
    fn qemu_host_usage_above_guest_ram_neither_creates_credit_nor_blocks_the_pool() {
        let pool = pool_host();
        let (mut facts, mut rows, store, volumes) = host();
        // Two observations from different hosts, replayed together.
        let (first, second) = (8_632_844_288_i64, 6_479_548_416_i64);
        rows[0]["maxmem"] = json!(8 * GIB);
        rows[0]["mem"] = json!(first);
        rows[1]["maxmem"] = json!(6 * GIB);
        rows[1]["mem"] = json!(second);
        let request = shape(1, 16, 8);
        for free in [16 * GIB - 1, 16 * GIB, 60 * GIB] {
            facts["memory"]["available"] = json!(free);
            let seen = pool
                .measure_pool(
                    "node-a",
                    &facts,
                    rows.clone(),
                    &store,
                    &volumes,
                    Some(request),
                    &BTreeMap::new(),
                )
                .unwrap();
            assert_eq!(seen.memory, free.min(62 * GIB - first - second) - 16 * GIB);
            assert_eq!(
                pool.admit_request(&seen, request, [0, 0]).is_ok(),
                free >= 16 * GIB
            );
        }
    }

    #[test]
    fn qemu_overhead_cannot_settle_a_larger_lease() {
        let guests = BTreeMap::from([(
            "3100".to_owned(),
            json!({"type":"qemu", "status":"running", "maxmem":512 * MIB, "mem":562_245_632}),
        )]);
        let leases = BTreeMap::from([(
            "3100".to_owned(),
            Commitment {
                memory_mib: 1024,
                ..Default::default()
            },
        )]);
        let check = |free| memory_available(2 * GIB, free, &guests, &BTreeSet::new(), &leases).unwrap();
        assert_eq!(check(GIB), 512 * MIB);
        assert_eq!(check(2 * GIB), 2 * GIB - 562_245_632 - 512 * MIB);
    }

    #[test]
    fn qemu_overhead_still_requires_valid_limits_and_checked_totals() {
        for limit in [Value::Null, json!(0), json!(-1), json!(i64::MAX)] {
            let guests = BTreeMap::from([
                ("1".into(), json!({"type":"qemu","status":"running","mem":2,"maxmem":1})),
                ("2".into(), json!({"type":"qemu","status":"running","mem":1,"maxmem":limit})),
            ]);
            let err = memory_available(GIB, GIB, &guests, &BTreeSet::new(), &BTreeMap::new())
                .unwrap_err();
            assert_eq!(err.code(), "capacity_unverified");
        }
    }

    #[test]
    fn a_clone_is_as_old_as_its_clone_not_its_template() {
        // A clone keeps its template's ctime; Proxmox stamps rtime (ms) when it
        // gives the clone its own identity.
        assert_eq!(created("creation-qemu=11.0.3,ctime=1796593782,rtime=1797185675835,uid=x"), Some(1797185675));
        assert_eq!(created("creation-qemu=11.0.3,ctime=1796593782"), Some(1796593782));
        assert_eq!(created("creation-qemu=11.0.3"), None);
    }

    #[test]
    fn held_capacity_lists_every_unprotected_guest_with_its_size_use_and_age() {
        let pool = pool_host();
        let (_, mut rows, store, mut volumes) = host();
        rows[2]["template"] = json!(1);
        rows.push(
            json!({"node":"node-a","vmid":3101,"type":"qemu","status":"running","maxcpu":4,
            "maxmem":16 * GIB,"mem":2 * GIB}),
        );
        rows.push(
            json!({"node":"node-a","vmid":4130,"type":"qemu","status":"stopped","maxcpu":2,
            "maxmem":6 * GIB,"mem":0}),
        );
        volumes.push(json!({"volid":"local-lvm:vm-3101-disk-0","vmid":"3101","device":"scsi0","size":64 * GIB,"created":1000}));
        volumes.push(
            json!({"volid":"local-lvm:vm-4130-disk-0","vmid":"4130","size":4 * MIB,"created":900}),
        );
        volumes.push(
            json!({"volid":"local-lvm:vm-4130-disk-1","vmid":"4130","size":38 * GIB,"created":900}),
        );
        let held = pool.held_guests("node-a", &rows, &store, &volumes).unwrap();
        assert_eq!(
            held["storage"],
            json!({"total_mib":389 * 1024,"free_mib":379 * 1024})
        );
        // The protected guest and the template are not listed.
        assert_eq!(
            held["guests"],
            json!([
                {"id":"102","name":null,"type":"qemu","status":"running","pool":false,"vcpus":4,
                 "memory_mib":4096,"used_memory_mib":4096,"disk_mib":0,"created":null},
                {"id":"3101","name":null,"type":"qemu","status":"running","pool":true,"vcpus":4,
                 "memory_mib":16384,"used_memory_mib":2048,"disk_mib":65536,"created":1000},
                {"id":"4130","name":null,"type":"qemu","status":"stopped","pool":false,"vcpus":2,
                 "memory_mib":6144,"used_memory_mib":null,"disk_mib":38916,"created":900}
            ])
        );
    }

    #[test]
    fn provider_preflight_counts_sibling_pending_growth_and_explicit_reservations() {
        let pool = pool_host();
        let (facts, mut rows, mut store, mut volumes) = host();
        store["avail"] = json!(90 * GIB);
        let mut request = json!({"reservations":[100000, 5 * 1024], "host_leases":{}});
        for id in [3100, 3101] {
            rows.push(json!({"node":"node-a","vmid":id,"status":"running","type":"qemu","maxcpu":1,"maxmem":GIB,"mem":GIB}));
            volumes.push(json!({"device":"scsi0","vmid":id,"size":8 * GIB}));
            request["host_leases"][id.to_string()] = json!({"phase":"ready","requirements":{}});
        }
        let mut baseline = request.clone();
        baseline["reservations"] = json!([0, 0]);
        for delta in [100_i64, 400, 90, 91] {
            let result = crate::native_provider::admit_growth(
                &pool,
                shape(1, 1, 8),
                &baseline,
                delta * 1024,
                |grow, leases| {
                    pool.measure_pool(
                        "node-a",
                        &facts,
                        rows.clone(),
                        &store,
                        &volumes,
                        Some(grow),
                        leases,
                    )
                },
            );
            println!("90 GiB free, placed 8 GiB, +{delta} GiB: {result:?}");
            assert_eq!(result.is_ok(), delta <= 90);
            if let Err(error) = result {
                assert_eq!(error.code(), "host_storage_headroom");
            }
        }
        let sibling = &mut request["host_leases"]["3101"];
        sibling["phase"] = json!("resizing-active");
        sibling["default_shape"] = json!(shape(1, 1, 4));
        sibling["allocated_disk_mib"] = json!(8 * 1024);
        sibling["pending_disk_mib"] = json!(18 * 1024);
        let check = |delta| {
            crate::native_provider::admit_growth(
                &pool,
                shape(1, 1, 8),
                &request,
                delta * 1024,
                |grow, leases| {
                    assert_eq!(grow, shape(0, 0, delta));
                    assert_eq!(leases["3101"].pending_growth_mib, 10 * 1024);
                    pool.measure_pool(
                        "node-a",
                        &facts,
                        rows.clone(),
                        &store,
                        &volumes,
                        Some(grow),
                        leases,
                    )
                },
            )
        };
        let fit = check(75);
        let over = check(76);
        println!("90 GiB free, 10 pending, 5 reserved, +75 GiB {fit:?}, +76 GiB {over:?}");
        fit.unwrap();
        // 90 - 10 pending - 5 explicitly reserved leaves 75 GiB.
        assert_eq!(over.unwrap_err().code(), "host_storage_headroom");
        assert_eq!(check(100).unwrap_err().code(), "host_storage_headroom");
    }

    #[test]
    fn placed_growth_and_a_sibling_racing_it_each_count_once() {
        let pool = pool_host();
        let (facts, mut rows, mut store, mut volumes) = host();
        store["avail"] = json!(90 * GIB);
        rows.push(json!({"node":"node-a","vmid":3100,"status":"running","type":"qemu","maxcpu":1,"maxmem":GIB,"mem":GIB}));
        volumes.push(json!({"device":"scsi0","vmid":"3100","size":8 * GIB}));
        let mut leases = BTreeMap::from([(
            "3100".to_owned(),
            Commitment {
                memory_mib: 1024,
                disk_mib: 8192,
                ..Default::default()
            },
        )]);
        for delta in [400, 100, 10] {
            let grow = shape(0, 0, delta);
            let seen = pool
                .measure_pool(
                    "node-a",
                    &facts,
                    rows.clone(),
                    &store,
                    &volumes,
                    Some(grow),
                    &leases,
                )
                .unwrap();
            assert_eq!(seen.storage, (90 - delta) * GIB);
            if delta > 90 {
                assert_eq!(
                    pool.admit_request(&seen, grow, [0, 0]).unwrap_err().code(),
                    "host_storage_headroom"
                );
            } else {
                pool.admit_request(&seen, grow, [0, 0]).unwrap();
            }
        }
        leases.get_mut("3100").unwrap().pending_growth_mib = 10 * 1024;
        for size in [8, 18] {
            volumes.last_mut().unwrap()["size"] = json!(size * GIB);
            let sibling = shape(1, 1, 81);
            let seen = pool
                .measure_pool(
                    "node-a",
                    &facts,
                    rows.clone(),
                    &store,
                    &volumes,
                    Some(sibling),
                    &leases,
                )
                .unwrap();
            assert_eq!(seen.storage, -GIB);
            assert_eq!(
                pool.admit_request(&seen, sibling, [0, 0])
                    .unwrap_err()
                    .code(),
                "host_storage_headroom"
            );
        }
        volumes.last_mut().unwrap()["device"] = json!("ide2");
        let seen = pool
            .measure_pool("node-a", &facts, rows, &store, &volumes, None, &leases)
            .unwrap();
        assert_eq!(seen.storage, 72 * GIB);
    }

    #[test]
    fn a_disk_grow_is_checked_only_against_disk() {
        let pool = pool_host();
        let (facts, rows, store, volumes) = host();
        // The lease already over-commits CPU and memory; neither can refuse a disk grow.
        let leases = BTreeMap::from([(
            "3100".to_owned(),
            Commitment {
                pending_growth_mib: 0,
                memory_mib: 56 * 1024,
                disk_mib: 100 * 1024,
            },
        )]);
        let seen = pool
            .measure_pool("node-a", &facts, rows, &store, &volumes, None, &leases)
            .unwrap();
        let grow = |gib: i64| Shape {
            vcpus: 0,
            memory_mib: 0,
            disk_mib: gib * 1024,
        };
        assert!(pool.admit_request(&seen, grow(20), [0, 0]).is_ok());
        let error = pool
            .admit_request(&seen, grow(300), [0, 300 * 1024])
            .unwrap_err();
        assert_eq!(error.code(), "host_storage_headroom");
        assert!(
            error.reason().ends_with("The request needs 307200 MiB."),
            "{}",
            error.reason()
        );
    }

    #[test]
    fn a_reservation_alone_is_checked_against_the_host() {
        let pool = pool_host();
        let (facts, rows, store, volumes) = host();
        let seen = pool
            .measure_pool(
                "node-a",
                &facts,
                rows,
                &store,
                &volumes,
                None,
                &BTreeMap::new(),
            )
            .unwrap();
        // min(48, 62 - 8) = 48 GiB available.
        assert!(
            pool.admit_request(&seen, Shape::default(), [40 * 1024, 0])
                .is_ok()
        );
        let error = pool
            .admit_request(&seen, Shape::default(), [1024 * 1024, 0])
            .unwrap_err();
        assert_eq!(error.code(), "host_memory_headroom");
        assert_eq!(
            error.reason(),
            "node-a has 49152 MiB of memory free. Reservations hold 1048576 MiB. The request needs 0 MiB."
        );
    }

    #[test]
    fn an_unverified_measurement_names_its_cause() {
        let pool = pool_host();
        let (facts, mut rows, store, volumes) = host();
        rows.push(json!({"node":"node-a","vmid":555,"status":"unknown","lock":"backup"}));
        let error = pool
            .measure_pool("node-a", &facts, rows, &store, &volumes, Some(shape(1, 1, 8)), &BTreeMap::new())
            .unwrap_err();
        assert_eq!(error.code(), "capacity_unverified");
        assert!(
            error.reason().contains("guest 555 on node-a reports status \"unknown\" with lock backup"),
            "{}",
            error.reason()
        );
        let (facts, mut rows, store, volumes) = host();
        rows.retain(|row| row["vmid"] != 1942);
        let error = pool
            .measure_pool("node-a", &facts, rows, &store, &volumes, Some(shape(1, 1, 8)), &BTreeMap::new())
            .unwrap_err();
        assert!(error.reason().contains("protected guest 1942 is missing from node-a"));
    }
}
