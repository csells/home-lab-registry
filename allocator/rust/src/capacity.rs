use std::collections::{BTreeMap, BTreeSet};

use serde_json::{Value, json};

use crate::{
    Rejected,
    proxmox::{GuestPin, Proxmox, api_id, as_list, config_text, escape, identifier, truthy},
    proxmox_dynamic::{DynamicScope, Shape},
    tokens::hex,
};

pub(crate) const MIB: i64 = 1024 * 1024;

pub(crate) struct Capacity {
    pub storage: String,
    memory_floor: i64,
    storage_floor: i64,
    /// Share of a host pool's thin storage kept physically free, in percent.
    /// The larger of this and `storage_floor` applies, so the reserve grows
    /// with the pool and admission stops before thin storage runs out.
    storage_percent: i64,
    other_memory: i64,
    protected: BTreeSet<String>,
    pub node: String,
    pub pool: Option<HostPool>,
}

/// Admission settings for a host that runs several on-demand leases at once.
pub(crate) struct HostPool {
    /// Every guest ID the pool may assign. Their resources are counted from
    /// the ledger and the live host, whichever is larger.
    pub guests: BTreeSet<String>,
    /// Total vCPUs the host may commit, as a percentage of its hardware threads.
    vcpu_percent: i64,
}

/// Resources a lease holds on its host, from the ledger.
#[derive(Clone, Copy, Debug, Default, Eq, PartialEq)]
pub(crate) struct Commitment {
    pub vcpus: i64,
    pub memory_mib: i64,
    pub disk_mib: i64,
    pub pending_growth_mib: i64,
}

#[derive(Debug)]
pub(crate) struct Observation {
    pub shape: Shape,
    pub memory: i64,
    pub storage: i64,
    /// Physical free space the host keeps on its thin storage.
    pub storage_floor: i64,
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

fn bytes(value: &Value) -> Option<i64> {
    value.as_i64().filter(|value| *value >= 0)?.checked_mul(MIB)
}

fn positive(value: &Value) -> Result<i64, Rejected> {
    value
        .as_i64()
        .filter(|value| *value > 0)
        .ok_or_else(unverified)
}

impl Capacity {
    pub fn open(config: &Value, guest: &str) -> Result<Self, Rejected> {
        let invalid = || {
            Rejected::new(
                "provider_configuration_invalid",
                "Configure the pinned storage, capacity floors and protected guest IDs.",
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
            memory_floor: bytes(&config["minimum_memory_mib"]).ok_or_else(invalid)?,
            storage_floor: bytes(&config["minimum_storage_mib"]).ok_or_else(invalid)?,
            storage_percent: config
                .get("minimum_storage_percent")
                .map_or(Some(10), Value::as_i64)
                .filter(|percent| (0..=50).contains(percent))
                .ok_or_else(invalid)?,
            other_memory: bytes(&config["other_reserved_memory_mib"]).ok_or_else(invalid)?,
            protected,
            node: String::new(),
            pool: None,
        })
    }

    /// Enables multi-lease admission for the guest IDs of one host pool.
    pub fn enable_pool(&mut self, config: &Value, guests: BTreeSet<String>) -> Result<(), Rejected> {
        let invalid = || {
            Rejected::new(
                "provider_configuration_invalid",
                "Configure the host pool's vCPU commitment.",
                503,
            )
        };
        let vcpu_percent = config["vcpu_commit_percent"]
            .as_i64()
            .filter(|value| (100..=1600).contains(value))
            .ok_or_else(invalid)?;
        if guests.is_empty() || guests.iter().any(|id| self.protected.contains(id)) {
            return Err(invalid());
        }
        self.pool = Some(HostPool {
            guests,
            vcpu_percent,
        });
        Ok(())
    }

    fn calculate(
        &self,
        total: i64,
        free: i64,
        committed: i64,
        storage: i64,
        slot_memory: i64,
        slot_disk: i64,
    ) -> Result<(i64, i64), Rejected> {
        let allowed = free
            .min(total.checked_sub(committed).ok_or_else(unverified)?)
            .checked_sub(self.other_memory)
            .and_then(|value| value.checked_sub(slot_memory))
            .ok_or_else(unverified)?;
        Ok((
            allowed,
            storage.checked_sub(slot_disk).ok_or_else(unverified)?,
        ))
    }

    pub fn admit(
        &self,
        observed: (i64, i64),
        reservations: [i64; 2],
    ) -> Result<(i64, i64), Rejected> {
        let total = |available: i64, reserved: i64| {
            reserved
                .checked_mul(MIB)
                .and_then(|value| available.checked_sub(value))
                .ok_or_else(unverified)
        };
        let memory = total(observed.0, reservations[0])?;
        let storage = total(observed.1, reservations[1])?;
        for (available, minimum, label, code) in [
            (memory, self.memory_floor, "memory", "host_memory_headroom"),
            (
                storage,
                self.storage_floor,
                "storage",
                "host_storage_headroom",
            ),
        ] {
            if available < minimum {
                return Err(Rejected::new(
                    code,
                    format!(
                        "This request would leave {} MiB of {label} headroom on {}; the host keeps {} MiB in reserve.",
                        available.max(0) / MIB,
                        if self.node.is_empty() { "the host" } else { &self.node },
                        minimum / MIB
                    ),
                    409,
                ));
            }
        }
        Ok((memory, storage))
    }

    /// Applies reservations and the host reserve to a host-pool measurement,
    /// naming what is free and what the request needs when it does not fit.
    pub fn admit_request(
        &self,
        seen: &Observation,
        request: Shape,
        reservations: [i64; 2],
    ) -> Result<(), Rejected> {
        let reserved = |mib: i64| mib.checked_mul(MIB).ok_or_else(unverified);
        for (after, reserve, floor, needed, label, code) in [
            (seen.memory, reserved(reservations[0])?, self.memory_floor, request.memory_mib, "memory", "host_memory_headroom"),
            (seen.storage, reserved(reservations[1])?, seen.storage_floor, request.disk_mib, "disk", "host_storage_headroom"),
        ] {
            // A dimension neither requested nor reserved is not checked, so a
            // disk grow cannot be refused for memory.
            if (needed > 0 || reserve > 0) && after - reserve < floor {
                let node = &self.node;
                let floor_mib = floor / MIB;
                let reason = if needed > 0 {
                    let free = (after + needed * MIB - reserve - floor).max(0) / MIB;
                    let held = if reserve > 0 {
                        format!(", after {} MiB of capacity reservations", reserve / MIB)
                    } else {
                        String::new()
                    };
                    format!(
                        "{node} has {free} MiB of {label} free for leases{held}, keeping {floor_mib} MiB in reserve; the request needs {needed} MiB."
                    )
                } else {
                    let free = (after - floor).max(0) / MIB;
                    format!(
                        "{node} has {free} MiB of {label} free for leases, keeping {floor_mib} MiB in reserve; capacity reservations would hold {} MiB.",
                        reserve / MIB
                    )
                };
                return Err(Rejected::new(code, reason, 409));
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
    ) -> Result<Observation, Rejected> {
        let node = format!("/nodes/{}", api.node);
        let facts = api
            .audit(&format!("{node}/status"))
            .map_err(|_| unverified())?;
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
        let (offered, admission) = match kind {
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
                (scope.maximum.unwrap_or(admission), admission)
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
                (shape, shape)
            }
        };
        let mut committed = 0_i64;
        for (id, guest) in guests.iter() {
            if guest["status"] == "running" || self.protected.contains(id) {
                committed = committed
                    .checked_add(positive(&guest["maxmem"])?)
                    .ok_or_else(unverified)?;
            }
        }
        let total = positive(&facts["memory"]["total"])?;
        let free = positive(&facts["memory"]["available"])?;
        if free > total
            || !truthy(&store["active"])
            || !truthy(&store["enabled"])
            || store.get("shared").is_none_or(truthy)
        {
            return Err(unverified());
        }
        let available = positive(&store["avail"])?;
        let (memory, storage) = self.calculate(
            total,
            free,
            committed,
            available,
            if require_slot && slot.is_none_or(|row| row["status"] == "stopped") {
                admission
                    .memory_mib
                    .checked_mul(MIB)
                    .ok_or_else(unverified)?
            } else {
                0
            },
            if require_slot {
                admission.disk_mib.checked_mul(MIB).ok_or_else(unverified)?
            } else {
                0
            },
        )?;
        Ok(Observation {
            shape: offered,
            memory,
            storage,
            storage_floor: self.storage_floor,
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
                        unverified_because(format!("guest {id} on {node} has disk size {size:?} in an unknown unit"))
                    })
                })
                .transpose()?
                .unwrap_or(0);
            volumes.push(json!({"volid":volume,"vmid":id,"size":size,"created":created,"device":key}));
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
        requested: Option<Shape>,
        leases: &BTreeMap<String, Commitment>,
    ) -> Result<Observation, Rejected> {
        let node = format!("/nodes/{}", api.node);
        let facts = api
            .audit(&format!("{node}/status"))
            .map_err(|_| unverified_because(format!("{} did not report its status", api.node)))?;
        let rows = as_list(
            api.audit("/cluster/resources?type=vm")
                .map_err(|_| unverified_because("the guest inventory could not be read"))?,
        )
        .map_err(|_| unverified_because("the guest inventory was not a list"))?;
        let store = api
            .audit(&format!("{node}/storage/{}/status", escape(&self.storage)))
            .map_err(|_| {
                unverified_because(format!("{} did not report storage {}", api.node, self.storage))
            })?;
        let volumes = configured_volumes(|route| api.audit(route), &api.node, &rows, &self.storage)?;
        self.measure_pool(&api.node, &facts, rows, &store, &volumes, requested, leases)
    }

    /// Reads what each unprotected guest on a pool host holds, for the
    /// held-capacity review. Observation only.
    pub fn observe_held(&self, api: &Proxmox) -> Result<Value, Rejected> {
        let rows = as_list(
            api.audit("/cluster/resources?type=vm")
                .map_err(|_| unverified_because("the guest inventory could not be read"))?,
        )
        .map_err(|_| unverified_because("the guest inventory was not a list"))?;
        let store = api
            .audit(&format!("/nodes/{}/storage/{}/status", api.node, escape(&self.storage)))
            .map_err(|_| {
                unverified_because(format!("{} did not report storage {}", api.node, self.storage))
            })?;
        let volumes = configured_volumes(|route| api.audit(route), &api.node, &rows, &self.storage)?;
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
        let free = fact(&store["avail"], "free storage")?;
        let floor = self.storage_floor.max(total / 100 * self.storage_percent);
        let mut guests = Vec::new();
        for row in rows.iter().filter(|row| row["node"] == node) {
            let Some(id) = api_id(&row["vmid"]) else {
                return Err(unverified_because(format!("{node} lists a guest without a valid ID")));
            };
            if self.protected.contains(&id) || truthy(&row["template"]) {
                continue;
            }
            let mine = volumes.iter().filter(|volume| api_id(&volume["vmid"]).as_ref() == Some(&id));
            let disk: i64 = mine.clone().filter_map(|volume| volume["size"].as_i64()).sum();
            let created = mine.filter_map(|volume| volume["created"].as_i64()).min();
            let running = row["status"] == "running";
            guests.push(json!({"id":id,"name":row["name"],"type":row["type"],"status":row["status"],
                "pool":pool.guests.contains(&id),"vcpus":row["maxcpu"],
                "memory_mib":row["maxmem"].as_i64().map(|bytes| bytes / MIB),
                "used_memory_mib":row["mem"].as_i64().filter(|_| running).map(|bytes| bytes / MIB),
                "disk_mib":disk / MIB,"created":created}));
        }
        Ok(json!({"node":node,"storage":{"total_mib":total / MIB,"free_mib":free / MIB,"floor_mib":floor / MIB},
            "guests":guests}))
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
            let id = api_id(&row["vmid"])
                .ok_or_else(|| unverified_because(format!("{node} lists a guest without a valid ID")))?;
            // Proxmox reports a guest it is still cloning as "unknown" with a
            // clone lock. A pool guest is counted from its ledger commitment
            // until then; any other unknown guest leaves capacity unverified.
            let cloning = pool.guests.contains(&id)
                && row["status"] == "unknown"
                && row["lock"] == "clone";
            if !(matches!(row["status"].as_str(), Some("running" | "stopped")) || cloning) {
                let lock = row["lock"].as_str().map(|lock| format!(" with lock {lock}")).unwrap_or_default();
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
        let free = fact(&facts["memory"]["available"], "available memory")?;
        let pool_size = fact(&store["total"], "storage size")?;
        let pool_free = fact(&store["avail"], "free storage")?;
        if free > total || pool_free > pool_size {
            return Err(unverified_because(format!(
                "{node} reported more free than total memory or storage"
            )));
        }

        let mut vcpus = 0_i64;
        let mut memory = 0_i64;
        for (id, guest) in &guests {
            let counted = guest["status"] == "running" || self.protected.contains(id);
            let leased = leases.get(id).copied().unwrap_or_default();
            let size = |name: &str| {
                guest[name]
                    .as_i64()
                    .filter(|value| *value > 0)
                    .ok_or_else(|| unverified_because(format!("guest {id} on {node} reported no positive {name}")))
            };
            if pool.guests.contains(id) {
                let (cpu, mem) = if guest["status"] == "running" {
                    (size("maxcpu")?, size("maxmem")?)
                } else {
                    (0, 0)
                };
                vcpus += cpu.max(leased.vcpus);
                memory += mem.max(leased.memory_mib * MIB);
            } else if counted {
                vcpus += size("maxcpu")?;
                // A container's memory limit is a cap, not an allocation, so a
                // running container counts at its use. A VM can claim its whole
                // maximum, and a stopped guest's later use is unknown.
                memory += if guest["type"] == "lxc" && guest["status"] == "running" {
                    guest["mem"]
                        .as_i64()
                        .filter(|used| *used >= 0)
                        .ok_or_else(|| unverified_because(format!("container {id} on {node} reported no memory use")))?
                } else {
                    size("maxmem")?
                };
            }
        }
        for (id, leased) in leases {
            if !guests.contains_key(id) {
                vcpus += leased.vcpus;
                memory += leased.memory_mib * MIB;
            }
        }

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
                && boot.insert(owner, positive(&volume["size"])?).is_some()
            {
                return Err(unverified());
            }
        }
        let mut pending = 0_i64;
        for (id, lease) in leases {
            let bytes = lease.disk_mib.checked_mul(MIB).ok_or_else(unverified)?;
            let missing = (bytes - boot.get(id).copied().unwrap_or(0)).max(0);
            let growth = lease.pending_growth_mib.checked_mul(MIB).ok_or_else(unverified)?;
            pending = pending.checked_add(missing)
                .and_then(|size| size.checked_add(growth)).ok_or_else(unverified)?;
        }
        let storage_floor = self.storage_floor.max(pool_size / 100 * self.storage_percent);

        let cpu_limit = threads * pool.vcpu_percent / 100;
        // A disk grow asks for no vCPUs, so CPU commitment cannot refuse it.
        if request.vcpus > threads {
            return Err(Rejected::new(
                "host_cpu",
                format!(
                    "{node} has {threads} hardware threads; the request asks for {} vCPUs.",
                    request.vcpus
                ),
                409,
            ));
        }
        if request.vcpus > 0 && vcpus + request.vcpus > cpu_limit {
            return Err(Rejected::new(
                "host_cpu_headroom",
                format!(
                    "{node} has {} of {cpu_limit} committable vCPUs free; the request asks for {}.",
                    (cpu_limit - vcpus).max(0),
                    request.vcpus
                ),
                409,
            ));
        }
        let memory_headroom = free.min(total - memory) - self.other_memory - request.memory_mib * MIB;
        let storage_headroom = request.disk_mib.checked_mul(MIB)
            .and_then(|size| (pool_free - pending).checked_sub(size)).ok_or_else(unverified)?;
        let shape = match requested {
            Some(shape) => shape,
            None => Shape {
                vcpus: threads.min(cpu_limit - vcpus).max(0),
                memory_mib: ((memory_headroom - self.memory_floor) / MIB).max(0),
                disk_mib: ((storage_headroom - storage_floor) / MIB / 1024 * 1024).max(0),
            },
        };
        Ok(Observation {
            shape,
            memory: memory_headroom,
            storage: storage_headroom,
            storage_floor,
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

    #[test]
    fn projected_memory_preserves_stopped_protected_guests_and_applies_reservations() {
        let pool = Capacity {
            storage: "scoped".into(),
            memory_floor: 100 * MIB,
            storage_floor: 50 * MIB,
            storage_percent: 10,
            other_memory: 50 * MIB,
            protected: BTreeSet::new(),
            node: String::new(),
            pool: None,
        };
        let available = pool
            .calculate(
                1000 * MIB,
                800 * MIB,
                400 * MIB,
                450 * MIB,
                200 * MIB,
                300 * MIB,
            )
            .unwrap();
        assert_eq!(available, (350 * MIB, 150 * MIB));
        assert!(pool.admit(available, [250, 90]).is_ok());
        assert_eq!(
            pool.admit(available, [251, 90]).unwrap_err().code(),
            "host_memory_headroom"
        );
        assert_eq!(
            pool.admit(available, [250, 101]).unwrap_err().code(),
            "host_storage_headroom"
        );
    }

    const GIB: i64 = 1024 * MIB;

    fn pool_host() -> Capacity {
        let mut pool = Capacity {
            storage: "local-lvm".into(),
            memory_floor: 4 * GIB,
            storage_floor: 20 * GIB,
            storage_percent: 10,
            other_memory: 0,
            protected: BTreeSet::from(["1942".to_owned()]),
            node: "node-a".into(),
            pool: None,
        };
        pool.enable_pool(
            &json!({"vcpu_commit_percent":200}),
            (3100..3104).map(|id| id.to_string()).collect(),
        )
        .unwrap();
        pool
    }

    fn host() -> (Value, Vec<Value>, Value, Vec<Value>) {
        let facts = json!({"cpuinfo":{"cpus":16},"memory":{"total":62 * GIB,"available":48 * GIB}});
        let rows = vec![
            json!({"node":"node-a","vmid":1942,"status":"running","maxcpu":2,"maxmem":4 * GIB}),
            json!({"node":"node-a","vmid":102,"status":"running","maxcpu":4,"maxmem":4 * GIB}),
            json!({"node":"node-a","vmid":9000,"status":"stopped","maxcpu":2,"maxmem":2 * GIB}),
            json!({"node":"other","vmid":1,"status":"running","maxcpu":64,"maxmem":512 * GIB}),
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
        let error = pool.admit_request(&seen, shape(8, 16, 60), [30 * 1024, 0]).unwrap_err();
        assert_eq!(error.code(), "host_memory_headroom");
        assert_eq!(
            error.reason(),
            "node-a has 14336 MiB of memory free for leases, after 30720 MiB of capacity reservations, keeping 4096 MiB in reserve; the request needs 16384 MiB."
        );
    }

    #[test]
    fn ledger_commitments_count_even_before_the_host_reports_the_guest() {
        let pool = pool_host();
        let (facts, rows, store, volumes) = host();
        let leases = BTreeMap::from([(
            "3100".to_owned(),
            Commitment { pending_growth_mib: 0, vcpus: 8, memory_mib: 40 * 1024, disk_mib: 200 * 1024 },
        )]);
        let seen = pool
            .measure_pool("node-a", &facts, rows, &store, &volumes, Some(shape(8, 16, 60)), &leases)
            .unwrap();
        // 62 GiB less 4 + 4 + 40 committed leaves 14, short of the 16 requested.
        assert_eq!(seen.memory, -2 * GIB);
        let error = pool.admit_request(&seen, shape(8, 16, 60), [0, 0]).unwrap_err();
        assert_eq!(error.code(), "host_memory_headroom");
        assert!(error.reason().starts_with("node-a has 10240 MiB of memory free"), "{}", error.reason());
        // The lease has no volume yet, so its whole disk is still to be written.
        assert_eq!(seen.storage, (379 - 200 - 60) * GIB);
    }

    #[test]
    fn a_running_pool_guest_counts_once_at_its_larger_size() {
        let pool = pool_host();
        let (facts, mut rows, store, mut volumes) = host();
        rows.push(json!({"node":"node-a","vmid":3101,"status":"running","maxcpu":4,"maxmem":8 * GIB}));
        volumes.push(json!({"volid":"local-lvm:vm-3101-disk-0","vmid":"3101","device":"scsi0","size":40 * GIB}));
        let leases = BTreeMap::from([(
            "3101".to_owned(),
            Commitment { pending_growth_mib: 0, vcpus: 4, memory_mib: 8 * 1024, disk_mib: 32 * 1024 },
        )]);
        let seen = pool
            .measure_pool("node-a", &facts, rows, &store, &volumes, Some(shape(1, 1, 8)), &leases)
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
            Commitment { pending_growth_mib: 0, vcpus: 4, memory_mib: 8 * 1024, disk_mib: 16 * 1024 },
        )]);
        let seen = pool
            .measure_pool("node-a", &facts, rows.clone(), &store, &volumes, Some(shape(1, 1, 8)), &leases)
            .unwrap();
        assert_eq!(seen.memory, (62 - 16 - 1) * GIB);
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
            Commitment { pending_growth_mib: 0, vcpus: 16, memory_mib: 1024, disk_mib: 8192 },
        )]);
        let error = pool
            .measure_pool("node-a", &facts, rows, &store, &volumes, Some(shape(16, 1, 8)), &leases)
            .unwrap_err();
        // 32 committable = 16 threads at 200%; 2 + 4 + 16 are committed.
        assert_eq!(error.code(), "host_cpu_headroom");
        assert!(error.reason().contains("10 of 32"));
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
            .measure_pool("node-a", &facts, rows, &store, &volumes, None, &BTreeMap::new())
            .unwrap();
        assert_eq!(seen.shape.vcpus, 16);
        assert_eq!(seen.shape.memory_mib, (48 - 4) * 1024);
        // 379 GiB free less the 10% floor of a 389 GiB pool, in whole GiB.
        assert_eq!(seen.shape.disk_mib, 340 * 1024);
    }
    #[test]
    fn thin_storage_admits_against_physical_use_not_provisioned_size() {
        let pool = pool_host();
        let (facts, mut rows, mut store, mut volumes) = host();
        // Guests provisioned at 600 GiB on a 389 GiB pool that has 200 GiB free.
        rows.push(json!({"node":"node-a","vmid":3101,"status":"running","maxcpu":2,"maxmem":4 * GIB}));
        volumes.push(json!({"volid":"local-lvm:vm-3101-disk-0","vmid":"3101","device":"scsi0","size":576 * GIB}));
        store["avail"] = json!(200 * GIB);
        let leases = BTreeMap::from([(
            "3101".to_owned(),
            Commitment { pending_growth_mib: 0, vcpus: 2, memory_mib: 4 * 1024, disk_mib: 576 * 1024 },
        )]);
        let seen = pool
            .measure_pool("node-a", &facts, rows, &store, &volumes, Some(shape(2, 4, 60)), &leases)
            .unwrap();
        assert_eq!(seen.storage, 140 * GIB);
        assert!(pool.admit_request(&seen, shape(2, 4, 60), [0, 0]).is_ok());
    }

    #[test]
    fn the_storage_floor_grows_with_the_pool_so_thin_storage_cannot_run_out() {
        let mut pool = pool_host();
        let (facts, rows, mut store, volumes) = host();
        store["avail"] = json!(90 * GIB);
        let seen = pool
            .measure_pool("node-a", &facts, rows.clone(), &store, &volumes, Some(shape(1, 1, 60)), &BTreeMap::new())
            .unwrap();
        // 30 GiB would remain, under the floor of 10% of 389 GiB.
        assert_eq!(seen.storage, 30 * GIB);
        let error = pool.admit_request(&seen, shape(1, 1, 60), [0, 0]).unwrap_err();
        assert_eq!(error.code(), "host_storage_headroom");
        assert_eq!(
            error.reason(),
            "node-a has 52326 MiB of disk free for leases, keeping 39833 MiB in reserve; the request needs 61440 MiB."
        );
        // A pool with no proportional floor keeps only the fixed reserve.
        pool.storage_percent = 0;
        let seen = pool
            .measure_pool("node-a", &facts, rows, &store, &volumes, Some(shape(1, 1, 60)), &BTreeMap::new())
            .unwrap();
        assert!(pool.admit_request(&seen, shape(1, 1, 60), [0, 0]).is_ok());
    }

    #[test]
    fn the_proportional_storage_floor_defaults_to_ten_percent() {
        let config = json!({"storage":"local-lvm","minimum_memory_mib":4096,"minimum_storage_mib":20480,
            "other_reserved_memory_mib":0,"protected_guest_ids":[1942]});
        assert_eq!(Capacity::open(&config, "3100").unwrap().storage_percent, 10);
        let mut set = config.clone();
        set["minimum_storage_percent"] = json!(25);
        assert_eq!(Capacity::open(&set, "3100").unwrap().storage_percent, 25);
        for bad in [json!(51), json!(-1), json!("10")] {
            set["minimum_storage_percent"] = bad.clone();
            assert!(Capacity::open(&set, "3100").is_err(), "{bad}");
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
        rows.push(json!({"node":"node-a","vmid":3101,"type":"qemu","status":"running","maxcpu":4,
            "maxmem":16 * GIB,"mem":2 * GIB}));
        rows.push(json!({"node":"node-a","vmid":4130,"type":"qemu","status":"stopped","maxcpu":2,
            "maxmem":6 * GIB,"mem":0}));
        volumes.push(json!({"volid":"local-lvm:vm-3101-disk-0","vmid":"3101","device":"scsi0","size":64 * GIB,"created":1000}));
        volumes.push(json!({"volid":"local-lvm:vm-4130-disk-0","vmid":"4130","size":4 * MIB,"created":900}));
        volumes.push(json!({"volid":"local-lvm:vm-4130-disk-1","vmid":"4130","size":38 * GIB,"created":900}));
        let held = pool.held_guests("node-a", &rows, &store, &volumes).unwrap();
        assert_eq!(held["storage"], json!({"total_mib":389 * 1024,"free_mib":379 * 1024,"floor_mib":39833}));
        // The protected guest and the template are not listed.
        assert_eq!(
            held["guests"],
            json!([
                {"id":"102","name":null,"type":null,"status":"running","pool":false,"vcpus":4,
                 "memory_mib":4096,"used_memory_mib":null,"disk_mib":0,"created":null},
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
            rows.push(json!({"node":"node-a","vmid":id,"status":"running","maxcpu":1,"maxmem":GIB,"mem":GIB}));
            volumes.push(json!({"device":"scsi0","vmid":id,"size":8 * GIB}));
            request["host_leases"][id.to_string()] = json!({"phase":"ready","requirements":{}});
        }
        let sibling = &mut request["host_leases"]["3101"];
        sibling["phase"] = json!("resizing-active");
        sibling["default_shape"] = json!(shape(1, 1, 4));
        sibling["allocated_disk_mib"] = json!(8 * 1024);
        sibling["pending_disk_mib"] = json!(18 * 1024);
        let check = |delta| crate::native_provider::admit_growth(&pool, shape(1, 1, 8), &request,
            delta * 1024, |grow, leases| {
                assert_eq!(grow, shape(0, 0, delta));
                assert_eq!(leases["3101"].pending_growth_mib, 10 * 1024);
                pool.measure_pool("node-a", &facts, rows.clone(), &store, &volumes, Some(grow), leases)
            });
        check(35).unwrap();
        // 90 - 10 pending - 5 explicitly reserved - 37 < 38.9 GiB floor.
        assert_eq!(check(37).unwrap_err().code(), "host_storage_headroom");
        assert_eq!(check(100).unwrap_err().code(), "host_storage_headroom");
    }

    #[test]
    fn placed_growth_and_a_sibling_racing_it_each_count_once() {
        let pool = pool_host();
        let (facts, mut rows, mut store, mut volumes) = host();
        store["avail"] = json!(90 * GIB);
        rows.push(json!({"node":"node-a","vmid":3100,"status":"running","maxcpu":1,"maxmem":GIB,"mem":GIB}));
        volumes.push(json!({"device":"scsi0","vmid":"3100","size":8 * GIB}));
        let mut leases = BTreeMap::from([("3100".to_owned(), Commitment {
            memory_mib: 1024, disk_mib: 8192, ..Default::default()
        })]);
        for delta in [400, 100, 10] {
            let grow = shape(0, 0, delta);
            let seen = pool.measure_pool("node-a", &facts, rows.clone(), &store, &volumes, Some(grow), &leases).unwrap();
            assert_eq!(seen.storage, (90 - delta) * GIB);
            if delta > 90 {
                assert_eq!(pool.admit_request(&seen, grow, [0, 0]).unwrap_err().code(), "host_storage_headroom");
            } else {
                pool.admit_request(&seen, grow, [0, 0]).unwrap();
            }
        }
        leases.get_mut("3100").unwrap().pending_growth_mib = 10 * 1024;
        for size in [8, 18] {
            volumes.last_mut().unwrap()["size"] = json!(size * GIB);
            let sibling = shape(1, 1, 81);
            let seen = pool.measure_pool("node-a", &facts, rows.clone(), &store, &volumes, Some(sibling), &leases).unwrap();
            assert_eq!(seen.storage, -GIB);
            assert_eq!(pool.admit_request(&seen, sibling, [0, 0]).unwrap_err().code(), "host_storage_headroom");
        }
        volumes.last_mut().unwrap()["device"] = json!("ide2");
        let seen = pool.measure_pool("node-a", &facts, rows, &store, &volumes, None, &leases).unwrap();
        assert_eq!(seen.storage, 72 * GIB);
    }

    #[test]
    fn a_disk_grow_is_checked_only_against_disk() {
        let pool = pool_host();
        let (facts, rows, store, volumes) = host();
        // The lease already over-commits CPU and memory; neither can refuse a disk grow.
        let leases = BTreeMap::from([(
            "3100".to_owned(),
            Commitment { pending_growth_mib: 0, vcpus: 40, memory_mib: 56 * 1024, disk_mib: 100 * 1024 },
        )]);
        let seen = pool
            .measure_pool("node-a", &facts, rows, &store, &volumes, None, &leases)
            .unwrap();
        let grow = |gib: i64| Shape { vcpus: 0, memory_mib: 0, disk_mib: gib * 1024 };
        assert!(pool.admit_request(&seen, grow(20), [0, 0]).is_ok());
        let error = pool.admit_request(&seen, grow(300), [0, 300 * 1024]).unwrap_err();
        assert_eq!(error.code(), "host_storage_headroom");
        assert!(error.reason().ends_with("the request needs 307200 MiB."), "{}", error.reason());
    }

    #[test]
    fn a_reservation_alone_is_checked_against_the_host() {
        let pool = pool_host();
        let (facts, rows, store, volumes) = host();
        let seen = pool
            .measure_pool("node-a", &facts, rows, &store, &volumes, None, &BTreeMap::new())
            .unwrap();
        // min(48, 62 - 8) = 48 GiB available, 44 GiB above the 4 GiB reserve.
        assert!(pool.admit_request(&seen, Shape::default(), [40 * 1024, 0]).is_ok());
        let error = pool
            .admit_request(&seen, Shape::default(), [1024 * 1024, 0])
            .unwrap_err();
        assert_eq!(error.code(), "host_memory_headroom");
        assert_eq!(
            error.reason(),
            "node-a has 45056 MiB of memory free for leases, keeping 4096 MiB in reserve; capacity reservations would hold 1048576 MiB."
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
