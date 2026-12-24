use std::{
    collections::{BTreeMap, BTreeSet, HashMap, HashSet},
    path::Path,
    time::{SystemTime, UNIX_EPOCH},
};

use rusqlite::{Connection, OptionalExtension, params};
use serde::Deserialize;
use serde_json::{Value, json};

use crate::{
    AcquireRequest, GuestScope, LeasePhase, Ledger, Lifecycle, Provider, ProviderKind,
    ReclaimAction, Rejected, Slot, TaskCredentials, lease_inventory,
    custom_images::ImageRef,
    lifecycle::ConsoleState,
    protocol::LINUX,
    provider::unavailable,
    rows::{invalid_data, lease, phase, sqlite_json, stored, text},
};

type Generation = Box<dyn FnMut() -> Result<String, Rejected> + Send>;

mod image_registry;
pub(crate) use image_registry::Partial;
pub use image_registry::run_image_job;

pub struct Controller {
    ledger: Ledger<Generation>,
    images: Option<image_registry::ImageStore>,
    provider: Provider,
    slots: BTreeMap<String, Slot>,
    dependencies: Value,
    pub(crate) grace: f64,
    pub(crate) task_ttl: u64,
    pub(crate) principals: BTreeSet<String>,
}

#[derive(Deserialize)]
struct Prepared {
    phase: String,
    generation: Option<String>,
    prior_tasks: Vec<String>,
    memory: i64,
    storage: i64,
}

pub(crate) fn now() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .expect("system clock since epoch")
        .as_secs_f64()
}

/// The slot and every slot of its host pool.
pub(crate) fn same_pool(slots: &BTreeMap<String, Slot>, slot: &str) -> Vec<String> {
    match slots.get(slot).and_then(|bound| bound.pool.as_ref()) {
        Some(pool) => slots
            .iter()
            .filter(|(_, other)| other.pool.as_ref() == Some(pool))
            .map(|(id, _)| id.clone())
            .collect(),
        None => vec![slot.to_owned()],
    }
}

/// The slot and, for a pool slot, every pool slot on the same node.
pub(crate) fn same_host(slots: &BTreeMap<String, Slot>, slot: &str) -> Vec<String> {
    match slots.get(slot).filter(|bound| bound.pool.is_some()) {
        Some(bound) => slots
            .iter()
            .filter(|(_, other)| other.pool.is_some() && other.node == bound.node)
            .map(|(id, _)| id.clone())
            .collect(),
        None => vec![slot.to_owned()],
    }
}

fn conflict() -> Rejected {
    Rejected::new(
        "request_key_conflict",
        "This request key is already bound to different inputs.",
        409,
    )
}

fn replay_matches(request: &AcquireRequest, row: &Value) -> Result<(), Rejected> {
    // A key that once resumed a predecessor identifies that recovery, not this request.
    if !row["resume_point"].is_null()
        || request
            .recipe
            .as_deref()
            .is_some_and(|recipe| row["recipe"] != recipe)
        || stored(&row["requirements"])? != request.requirements
        || row["image"].as_str()
            != request.image.as_ref().map(|image| match image {
                ImageRef::Name(name) => name.clone(),
                ImageRef::Digest(digest) => format!("sha256:{digest}"),
            }).as_deref()
        || row["task"] != request.task
        || row["initial_seconds"] != request.seconds
        || row["ssh_key"] != request.ssh_key
        || (request.reclaim_explicit && enrolled(row) != request.reclaim)
    {
        return Err(conflict());
    }
    Ok(())
}

fn enrolled(row: &Value) -> bool {
    row["reclaim_on_expiry"]
        .as_i64()
        .is_some_and(|value| value != 0)
}

/// Whether the lease's image is reached only through its console.
fn console_ready(row: &Value) -> Result<bool, Rejected> {
    Ok(stored(&row["image_template"])?["readiness"] == "console")
}

fn rollback_needed() -> Rejected {
    Rejected::new(
        "slot_reconciliation_required",
        "The enrolled allocation slot must match the ledger.",
        409,
    )
}

fn allocation_requirements(row: &Value) -> Result<Value, Rejected> {
    let mut requirements = stored(&row["requirements"])?;
    if let Some(size) = row["allocated_disk_mib"].as_i64() {
        requirements["disk_mib"] = json!(size);
    }
    Ok(requirements)
}

pub(crate) fn provider_shape(row: &Value, action: &str) -> Result<Value, Rejected> {
    Ok(
        json!({"action":action,"slot_id":text(row,"slot_id")?,"lease":text(row,"id")?,
        "phase":text(row,"phase")?,"request_sized":row["request_sized"],"pins":stored(&row["dynamic_guest"])?,"generation":row["generation"],
        "task":row["upstream"],"requirements":allocation_requirements(row)?,
        "target_disk_mib":row["pending_disk_mib"],"image_template":stored(&row["image_template"])?}),
    )
}

impl Controller {
    pub fn open(private: &Value, provider: Provider) -> Result<Self, Rejected> {
        let path = |key: &str| {
            private[key]
                .as_str()
                .filter(|path| !path.is_empty())
                .map(Path::new)
                .ok_or_else(|| {
                    Rejected::new(
                        "configuration_invalid",
                        "Missing allocator ledger configuration.",
                        503,
                    )
                })
        };
        let database = path("database")?;
        let witness = path("ledger_witness")?;
        let policy = &private["reclamation"];
        let grace = policy
            .get("grace_seconds")
            .map_or(Some(7200), Value::as_u64)
            .filter(|seconds| *seconds > 0)
            .ok_or_else(|| {
                Rejected::new(
                    "configuration_invalid",
                    "Grace must be a positive duration.",
                    503,
                )
            })?;
        let task_ttl = private
            .get("task_credential_max_seconds")
            .map_or(Some(crate::lifecycle::MAX_SECONDS), Value::as_u64)
            .filter(|seconds| *seconds > 0)
            .ok_or_else(|| {
                Rejected::new(
                    "configuration_invalid",
                    "Task credential lifetime is invalid.",
                    503,
                )
            })?;
        let principals = private["client_tokens"]
            .as_object()
            .map_or_else(BTreeSet::new, |map| map.keys().cloned().collect());
        let dependencies = private
            .get("dependency_bindings")
            .cloned()
            .unwrap_or_else(|| json!({}));
        validate_dependencies(&dependencies)?;
        let images = image_registry::ImageStore::open(private)?;
        let verify = provider.clone();
        let generation: Generation = Box::new(move || verify.generation());
        let mut ledger = Ledger::open(database, witness, generation)?;
        ledger.migrate()?;
        let slots = provider.slots()?;
        let unbound = collect_unbound(ledger.connection(), &slots)?;
        for (id, slot) in unbound {
            // A host pool checks each guest ID is free before every clone and
            // skips an occupied one, so a guest someone else placed in its
            // range must not stop the allocator from starting.
            if (id != "primary" || slot.kind != ProviderKind::Fixed) && slot.pool.is_none() {
                provider.call(json!({"action":"enrollment-check","slot_id":id}))?;
            }
            ledger.mutate(|tx| {
                tx.execute(
                    "INSERT INTO slot_binding VALUES (?,?)",
                    params![id, slot.identity],
                )?;
                Ok(())
            })?;
        }
        let mut controller = Self {
            ledger,
            images,
            provider,
            slots,
            grace: grace as f64,
            task_ttl,
            principals,
            dependencies,
        };
        controller.recover_transfers()?;
        Ok(controller)
    }

    pub(crate) fn database(&self) -> &Connection {
        self.ledger.connection()
    }

    pub fn review(&self, before: Option<&str>, scope: &str) -> Result<Value, Rejected> {
        if scope == "held" {
            if before.is_some() {
                return Err(Rejected::new(
                    "invalid_cursor",
                    "Held capacity cannot be paginated.",
                    400,
                ));
            }
            return self.held_capacity();
        }
        if scope == "inventory" {
            if before.is_some() {
                return Err(Rejected::new(
                    "invalid_cursor",
                    "Inventory cannot be paginated.",
                    400,
                ));
            }
            let dynamic = self
                .slots
                .iter()
                .filter(|(_, slot)| slot.kind == ProviderKind::Dynamic)
                .map(|(id, slot)| {
                    (
                        id.clone(),
                        GuestScope {
                            node: slot.node.clone(),
                            guest_id: slot.guest_id.clone(),
                        },
                    )
                })
                .collect::<HashMap<_, _>>();
            return lease_inventory(self.database(), &dynamic);
        }
        // A read transaction keeps paging, counts and receipt metadata consistent.
        let read = self.database().unchecked_transaction()?;
        let result = crate::review::review_snapshot(&read, before, scope, now())?;
        read.commit()?;
        Ok(result)
    }

    /// Capacity held on the pool hosts by overdue leases, guests outside
    /// the pools and leases far larger than their use. Observation only.
    fn held_capacity(&self) -> Result<Value, Rejected> {
        let mut leases = Vec::new();
        {
            let mut query = self.database().prepare(
                "SELECT id,task,owner,phase,deadline,hold_mode,hold_reason,reviewer_hold,
                        reviewer_reason,slot_id,requirements,allocated_disk_mib
                 FROM lease WHERE phase!='released' ORDER BY rowid",
            )?;
            let mut rows = query.query([])?;
            while let Some(row) = rows.next()? {
                let slot_id: String = row.get(9)?;
                let Some(slot) = self.slots.get(&slot_id) else {
                    continue;
                };
                let requirements: Value =
                    serde_json::from_str(&row.get::<_, String>(10)?).unwrap_or_default();
                let disk = requirements["disk_mib"]
                    .as_i64()
                    .max(row.get::<_, Option<i64>>(11)?);
                leases.push(json!({"id":row.get::<_, String>(0)?,"task":row.get::<_, String>(1)?,
                    "owner":row.get::<_, String>(2)?,"phase":row.get::<_, String>(3)?,
                    "deadline":row.get::<_, f64>(4)?,"hold_mode":row.get::<_, Option<String>>(5)?,
                    "hold_reason":row.get::<_, Option<String>>(6)?,
                    "reviewer_hold":row.get::<_, Option<String>>(7)?,
                    "reviewer_reason":row.get::<_, Option<String>>(8)?,
                    "pool":slot.pool.as_deref().unwrap_or(&slot_id),"node":slot.node,"guest":slot.guest_id,
                    "vcpus":requirements["vcpus"],"memory_mib":requirements["memory_mib"],"disk_mib":disk}));
            }
        }
        let mut hosts = Vec::new();
        let mut nodes = BTreeSet::new();
        for (id, slot) in &self.slots {
            if slot.pool.is_none() || slot.kind != ProviderKind::Dynamic || !nodes.insert(slot.node.clone()) {
                continue;
            }
            let pools = self
                .slots
                .values()
                .filter(|other| other.node == slot.node)
                .filter_map(|other| other.pool.clone())
                .collect::<BTreeSet<_>>();
            hosts.push(
                match self.provider.call(json!({"action":"held-capacity","slot_id":id})) {
                    Ok(mut host) => {
                        host["pools"] = json!(pools);
                        host
                    }
                    Err(error) => json!({"node":slot.node,"pools":pools,"error":error.reason()}),
                },
            );
        }
        Ok(crate::held::report(&leases, &hosts, now()))
    }

    pub(crate) fn slot(&self, row: &Value) -> Result<&Slot, Rejected> {
        self.slots.get(text(row, "slot_id")?).ok_or_else(|| {
            Rejected::new(
                "slot_unavailable",
                "This lease has no configured slot binding.",
                409,
            )
        })
    }

    pub fn task_token(&self, secret: &str) -> Result<Option<String>, Rejected> {
        crate::credentials::task_owner(self.database(), secret, now())
    }

    pub fn issue(&mut self, issuer: &str, data: &Value) -> Result<Value, Rejected> {
        TaskCredentials::new(&mut self.ledger, self.task_ttl)?.issue(issuer, data, now())
    }

    pub fn capabilities(&self) -> Result<Value, Rejected> {
        let names = self
            .dependencies
            .as_object()
            .expect("validated dependency bindings")
            .keys()
            .collect::<Vec<_>>();
        let busy = self.busy()?;
        let mut slots = Vec::new();
        let mut pools = BTreeSet::new();
        for (id, slot) in &self.slots {
            if let Some(pool) = &slot.pool {
                // A host pool reports once, measured through its first idle guest ID.
                if busy.contains(id) || pools.contains(pool) {
                    continue;
                }
                pools.insert(pool.clone());
                let leased = same_pool(&self.slots, id)
                    .iter()
                    .filter(|other| busy.contains(*other))
                    .count();
                if self.check_import(id).is_err() {
                    slots.push(json!({"id":pool,"admission":"image_import_in_progress"}));
                    continue;
                }
                let observation = self.provider.call(
                    json!({"action":"capabilities","slot_id":id,"reservations":self.totals(id)?,
                    "host_leases":self.host_leases(id)?}),
                );
                match observation {
                    Ok(mut value) if value.is_object() => {
                        value["dependencies"] = json!(names);
                        slots.push(json!({"id":pool,"recipe":slot.recipe,"capabilities":value,
                            "active_leases":leased,"admission":"assess_at_acquire"}));
                    }
                    Ok(_) | Err(_) => slots.push(json!({"id":pool,"admission":"unverified"})),
                }
                continue;
            }
            let observation = self
                .provider
                .call(json!({"action":"capabilities","slot_id":id,"reservations":self.totals(id)?,"host_leases":self.host_leases(id)?}));

            match observation {
                Ok(mut value) if value.is_object() => {
                    value["dependencies"] = json!(names);
                    slots.push(json!({"id":id,"recipe":slot.recipe,"capabilities":value,
                        "admission":if busy.contains(id){"reserved"}else{"assess_at_acquire"}}));
                }
                Ok(_) | Err(_) => slots.push(json!({"id":id,"admission":"unverified"})),
            }
        }
        // A pool with every guest ID leased still reports, as full.
        for (id, slot) in &self.slots {
            if let Some(pool) = &slot.pool
                && pools.insert(pool.clone())
            {
                let leased = same_pool(&self.slots, id).len();
                slots.push(json!({"id":pool,"recipe":slot.recipe,"active_leases":leased,
                    "admission":"full"}));
            }
        }
        let recipes = self
            .slots
            .values()
            .map(|slot| &slot.recipe)
            .collect::<BTreeSet<_>>();
        let mut response = json!({"api_version":1,"recipe":LINUX,"recipes":recipes,"observed_at":now(),"slots":slots});
        if slots.len() == 1 {
            if slots[0]["admission"] == "unverified" {
                return Err(Rejected::new(
                    "capacity_unverified",
                    "The slot could not be verified.",
                    503,
                ));
            }
            response["capabilities"] = slots[0]["capabilities"].clone();
        }
        Ok(response)
    }

    fn busy(&self) -> Result<HashSet<String>, Rejected> {
        let mut query = self
            .database()
            .prepare("SELECT slot_id FROM lease WHERE phase!='released'")?;
        Ok(query
            .query_map([], |row| row.get::<_, String>(0))?
            .collect::<Result<_, _>>()?)
    }

    pub(crate) fn check_import(&self, slot: &str) -> Result<(), Rejected> {
        let node = &self.slots.get(slot).ok_or_else(unavailable)?.node;
        if self.database().query_row(
            "SELECT EXISTS(SELECT 1 FROM image_import WHERE node=?)",
            [node],
            |row| row.get::<_, bool>(0),
        )? {
            return Err(Rejected::new(
                "image_import_in_progress",
                "A template import is writing to this pool. Retry when its size is verified.",
                409,
            ));
        }
        Ok(())
    }

    pub(crate) fn totals(&self, slot: &str) -> Result<(i64, i64), Rejected> {
        let (mut memory, mut storage) = (0_i64, 0_i64);
        for id in self.host_slots(slot) {
            let (m, s): (i64, i64) = self.database().query_row(
                "SELECT coalesce(sum(memory_mib),0),coalesce(sum(storage_mib),0)
                FROM capacity_reservation WHERE slot_id=? AND released_at IS NULL",
                [&id],
                |row| Ok((row.get(0)?, row.get(1)?)),
            )?;
            memory = memory.checked_add(m).ok_or_else(invalid_data)?;
            storage = storage.checked_add(s).ok_or_else(invalid_data)?;
        }
        Ok((memory, storage))
    }

    /// The configured slot a reservation names. A host pool's name stands for
    /// the pool, whose reservations are summed across its slots, so it maps to
    /// the pool's first slot.
    pub(crate) fn reservation_slot(&self, name: &str) -> String {
        if self.slots.contains_key(name) {
            return name.to_owned();
        }
        self.slots
            .iter()
            .find(|(_, slot)| slot.pool.as_deref() == Some(name))
            .map_or_else(|| name.to_owned(), |(id, _)| id.clone())
    }

    /// The slot itself and, for a host pool, every pool slot on its node:
    /// pools on one node share its capacity.
    fn host_slots(&self, slot: &str) -> Vec<String> {
        same_host(&self.slots, slot)
    }

    /// Active leases of every pool on the slot's node, keyed by their guest ID,
    /// so the provider can count what each holds before the host shows it.
    pub(crate) fn host_leases(&self, slot: &str) -> Result<Value, Rejected> {
        let mut leases = serde_json::Map::new();
        if self
            .slots
            .get(slot)
            .is_none_or(|bound| bound.kind != ProviderKind::Dynamic)
        {
            return Ok(Value::Object(leases));
        }
        for id in self.host_slots(slot) {
            let row: Option<Value> = self
                .database()
                .query_row(
                    "SELECT requirements,allocated_disk_mib,pending_disk_mib,phase,image_template,request_sized FROM lease
                    WHERE slot_id=? AND phase!='released'",
                    [&id],
                    |row| {
                        Ok(json!({"slot_id":id,"requirements":row.get::<_, String>(0)?,
                            "allocated_disk_mib":row.get::<_, Option<i64>>(1)?,
                            "pending_disk_mib":row.get::<_, Option<i64>>(2)?,
                            "phase":row.get::<_, String>(3)?,
                            "request_sized":row.get::<_,i64>(5)?, "image_template":row.get::<_, Option<String>>(4)?}))
                    },
                )
                .optional()?;
            if let Some(mut row) = row {
                row["requirements"] = serde_json::from_str(row["requirements"].as_str().unwrap_or("{}"))
                    .map_err(|_| invalid_data())?;
                row["image_template"] = stored(&row["image_template"])?;
                leases.insert(self.slots[&id].guest_id.clone(), row);
            }
        }
        Ok(Value::Object(leases))
    }

    fn select(
        &self,
        recipe: &str,
        requirements: &Value,
        templates: Option<&BTreeMap<String, Value>>,
    ) -> Result<(String, Prepared), Rejected> {
        let busy = self.busy()?;
        let mut choices = Vec::new();
        let mut reasons = BTreeMap::new();
        // One measurement answers for a whole host pool; its other guest IDs
        // are tried only when a slot-specific problem refused the first.
        let mut decided = BTreeSet::new();
        for (id, slot) in &self.slots {
            if recipe != slot.recipe {
                continue;
            }
            let key = slot.pool.clone().unwrap_or_else(|| id.clone());
            if decided.contains(&key) {
                continue;
            }
            if let Err(error) = self.check_import(id) {
                reasons.insert(key.clone(), error);
                decided.insert(key);
                continue;
            }
            // An image lease goes only to pools that hold its template.
            let template = match templates {
                None => Value::Null,
                Some(templates) => match slot.pool.as_ref().and_then(|pool| templates.get(pool)) {
                    Some(pin) => pin.clone(),
                    None => {
                        reasons.entry(key).or_insert_with(|| {
                            Rejected::new("image_not_ready", "This pool has no template for the image yet.", 409)
                        });
                        continue;
                    }
                },
            };
            if busy.contains(id) {
                if slot.pool.is_none() {
                    reasons.insert(
                        key,
                        Rejected::new(
                            "capacity_exhausted",
                            "The slot already has an active lease.",
                            409,
                        ),
                    );
                } else {
                    reasons.entry(key).or_insert_with(|| {
                        Rejected::new(
                            "pool_guest_ids_exhausted",
                            "Every guest ID enrolled for this host pool is leased.",
                            409,
                        )
                    });
                }
                continue;
            }
            let previous: Option<String> = self
                .database()
                .query_row(
                    "SELECT clean_rollback FROM lease WHERE slot_id=?
                AND clean_rollback IS NOT NULL ORDER BY rowid DESC LIMIT 1",
                    [id],
                    |row| row.get(0),
                )
                .optional()?;
            let result = self
                .provider
                .call(
                    json!({"action":"prepare","slot_id":id,"requirements":requirements,
                "clean_rollback":previous,"reservations":self.totals(id)?,
                "host_leases":self.host_leases(id)?,"image_template":template}),
                )
                .and_then(|prepared| {
                    serde_json::from_value::<Prepared>(prepared).map_err(|_| unavailable())
                });
            match result {
                Ok(choice) => {
                    decided.insert(key.clone());
                    reasons.remove(&key);
                    choices.push((id.clone(), choice));
                }
                Err(error) => {
                    let guest_specific = matches!(
                        error.code(),
                        "dynamic_scope_occupied" | "slot_unavailable" | "dynamic_storage_unverified"
                    );
                    if slot.pool.is_none() || !guest_specific {
                        decided.insert(key.clone());
                    }
                    reasons.insert(key, error);
                }
            }
        }
        if let Some(best) = choices
            .into_iter()
            .min_by_key(|(id, p)| (p.memory, p.storage, id.clone()))
        {
            return Ok(best);
        }
        if reasons.is_empty() {
            return Err(Rejected::new(
                "unsupported_recipe",
                "The requested recipe has no enrolled provider.",
                422,
            ));
        }
        if reasons.len() == 1 {
            return Err(reasons.into_values().next().expect("a refused slot"));
        }
        let details = reasons
            .into_iter()
            .map(|(id, reason)| {
                format!("{id}: {} — {}", reason.code(), reason.reason().trim_end_matches('.'))
            })
            .collect::<Vec<_>>()
            .join("; ");
        Err(Rejected::new(
            "capacity_exhausted",
            format!("No eligible slot ({details})."),
            409,
        ))
    }

    pub fn acquire(&mut self, data: &Value, owner: &str) -> Result<Value, Rejected> {
        let request = AcquireRequest::parse(data, true)?;
        let key = request.key(owner);
        let existed = self
            .database()
            .query_row(
                "SELECT * FROM lease WHERE request_key=?",
                [&key],
                sqlite_json,
            )
            .optional()?;
        if let Some(row) = existed {
            replay_matches(&request, &row)?;
            return self.inspect(text(&row, "id")?, owner);
        }
        request.validate_new()?;
        let required = &request.requirements;
        let recipe = request.preferred_recipe();
        self.ledger.verify()?;
        let image = match &request.image {
            Some(reference) => Some(self.resolve_image(owner, reference, required["console"] == true)?),
            None => None,
        };
        let (slot, prepared) = self.select(recipe, required, image.as_ref().map(|(_, templates)| templates))?;
        let pool = self.slots.get(&slot).and_then(|bound| bound.pool.clone());
        let image_template = image
            .as_ref()
            .and_then(|(_, templates)| pool.and_then(|pool| templates.get(&pool)))
            .map(Value::to_string);
        let image_name = request.image.as_ref().map(|reference| match reference {
            ImageRef::Name(name) => name.clone(),
            ImageRef::Digest(digest) => format!("sha256:{digest}"),
        });
        let assigned = uuid::Uuid::new_v4().simple().to_string();
        let requested_at = now();
        let prior = serde_json::to_string(&prepared.prior_tasks).map_err(|_| invalid_data())?;
        self.ledger.mutate(|tx|{
            tx.execute("INSERT INTO lease (id,request_key,task,initial_seconds,phase,deadline,prior_tasks,owner,ssh_key,
                reclaim_on_expiry,requirements,generation,slot_id,recipe,image,image_template,request_sized) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1)",
                params![assigned,key,request.task,request.seconds as i64,prepared.phase,requested_at+request.seconds as f64,
                    prior,owner,request.ssh_key,1,required.to_string(),prepared.generation,slot,recipe,image_name,image_template])?;
            Ok(())
        })?;
        let row = lease(self.database(), &assigned, Some(owner))?;
        let row = self.dispatch_recorded(&row)?;
        self.public(&row, None)
    }

    pub(crate) fn provider_call(&self, query: Value) -> Result<Value, Rejected> {
        self.provider.call(query)
    }

    pub(crate) fn call(&self, row: &Value, action: &str) -> Result<Value, Rejected> {
        self.provider.call(provider_shape(row, action)?)
    }

    pub(crate) fn ledger(&mut self) -> &mut Ledger<Generation> {
        &mut self.ledger
    }

    pub(crate) fn dispatch_recorded(&mut self, row: &Value) -> Result<Value, Rejected> {
        self.ledger.verify()?;
        let action = if phase(row)? == LeasePhase::Cloning {
            "clone"
        } else {
            "dispatch"
        };
        let mut input = provider_shape(row, action)?;
        // Every removal discards the guest; an Apple worker deletes only on this word.
        input["discard"] = json!(true);
        let result = self.provider.call(input)?;
        let task = result
            .as_str()
            .filter(|value| !value.is_empty())
            .ok_or_else(unavailable)?;
        self.save_task(row, task)
    }

    fn save_task(&mut self, row: &Value, task: &str) -> Result<Value, Rejected> {
        let id = text(row, "id")?;
        let name = text(row, "phase")?;
        self.ledger.mutate(|tx| {
            let updated = tx.execute(
                "UPDATE lease SET upstream=? WHERE id=? AND phase=? AND upstream IS NULL",
                params![task, id, name],
            )?;
            if updated != 1 {
                return Err(rollback_needed());
            }
            lease(tx, id, None)
        })
    }

    pub(crate) fn dispatch(&mut self, row: &Value, next: &str) -> Result<Value, Rejected> {
        self.ledger.verify()?;
        let mut history = provider_shape(row, "task-history")?;
        history["phase"] = json!(next);
        let known = self.provider.call(history)?;
        if !known.is_array() {
            return Err(unavailable());
        }
        let id = text(row, "id")?;
        let before = text(row, "phase")?;
        let advanced=self.ledger.mutate(|tx|{
            let updated=tx.execute("UPDATE lease SET phase=?,upstream=NULL,address=NULL,prior_tasks=? WHERE id=? AND phase=?",
                params![next,known.to_string(),id,before])?;
            if updated!=1{return Err(rollback_needed());}
            lease(tx,id,None)
        })?;
        self.dispatch_recorded(&advanced)
    }

    fn recover_provider_task(&mut self, row: &Value) -> Result<Option<Value>, Rejected> {
        let prior = stored(&row["prior_tasks"])?;
        let Some(prior) = prior.as_array() else {
            return Ok(None);
        };
        let seen = self.call(row, "task-history")?;
        let seen = seen.as_array().ok_or_else(unavailable)?;
        let next = seen
            .iter()
            .filter_map(Value::as_str)
            .filter(|task| !prior.iter().any(|before| before == task))
            .collect::<BTreeSet<_>>();
        if next.len() != 1 {
            return Ok(None);
        }
        let task = next.into_iter().next().expect("one distinct task");
        Ok(Some(self.save_task(row, task)?))
    }

    pub fn inspect(&mut self, id: &str, owner: &str) -> Result<Value, Rejected> {
        let mut row = lease(self.database(), id, Some(owner))?;
        let begin = phase(&row)?;
        if begin == LeasePhase::Released {
            return self.public(&row, None);
        }
        if matches!(
            begin,
            LeasePhase::Cloning
                | LeasePhase::Resizing
                | LeasePhase::ResizingActive
                | LeasePhase::Starting
                | LeasePhase::Stopping
                | LeasePhase::ExportStopping
                | LeasePhase::Resetting
                | LeasePhase::Deleting
        ) {
            if row["upstream"].is_null() {
                let Some(recovered) = self.recover_provider_task(&row)? else {
                    return self.public(&row, Some("outcome-unknown"));
                };
                row = recovered;
            }
            match self.call(&row, "task-state") {
                Ok(value) if value == true => {}
                Ok(_) => return self.public(&row, None),
                Err(error)
                    if begin == LeasePhase::ResizingActive
                        && error.code() == "provider_task_failed" =>
                {
                    self.ledger.verify()?;
                    let mut verify = provider_shape(&row, "verify-shape")?;
                    verify["target_disk_mib"] = Value::Null;
                    self.provider.call(verify)?;
                    row = self.ledger.mutate(|tx| {
                        tx.execute("UPDATE lease SET phase='ready',pending_disk_mib=NULL,
                            upstream=NULL,prior_tasks=NULL,resize_result='provider-failed' WHERE id=?", [id])?;
                        lease(tx, id, Some(owner))
                    })?;
                    return self.public(&row, Some("resize-failed"));
                }
                Err(error)
                    if matches!(begin, LeasePhase::Stopping | LeasePhase::ExportStopping)
                        && error.code() == "provider_task_failed" =>
                {
                    // A shutdown that outlives its timeout fails the task even
                    // when the guest stops moments later. Decide from the guest.
                    let mut observe = provider_shape(&row, "guest-observation")?;
                    observe["include_address"] = json!(false);
                    let stopped = self.provider.call(observe)?["status"] == "stopped";
                    match begin.after_failed_stop(stopped) {
                        crate::lifecycle::FailedStop::Continue => {}
                        crate::lifecycle::FailedStop::StopAgain => {
                            row = self.dispatch(&row, "stopping")?;
                            return self.public(&row, None);
                        }
                        crate::lifecycle::FailedStop::Preserve => return Err(error),
                    }
                }
                Err(error) => return Err(error),
            }
        }
        match begin {
            LeasePhase::Cloning => {
                let pins = self.call(&row, "describe-clone")?;
                let generation = text(&pins, "generation")?;
                let previous = stored(&row["dynamic_guest"])?;
                if !previous.is_null() && previous != pins {
                    return Err(Rejected::new(
                        "dynamic_identity_changed",
                        "Provisioned guest identity changed after the clone.",
                        409,
                    ));
                }
                if previous.is_null() {
                    row = self.ledger.mutate(|tx| {
                        tx.execute(
                            "UPDATE lease SET dynamic_guest=?,generation=? WHERE id=?",
                            params![pins.to_string(), generation, id],
                        )?;
                        lease(tx, id, Some(owner))
                    })?;
                }
                self.ledger.verify()?;
                let next = if self.slot(&row)?.kind == ProviderKind::Tart {
                    "starting"
                } else {
                    let shape = self.call(&row, "shape")?;
                    let (actual, desired) = shape["current_disk_mib"]
                        .as_i64()
                        .zip(shape["disk_mib"].as_i64())
                        .ok_or_else(unavailable)?;
                    if actual > desired {
                        return Err(Rejected::new(
                            "dynamic_shape_unverified",
                            "Clone exceeds the admitted disk size.",
                            409,
                        ));
                    }
                    if actual < desired {
                        "resizing"
                    } else {
                        "starting"
                    }
                };
                row = self.dispatch(&row, next)?;
            }
            LeasePhase::Resizing => {
                self.call(&row, "verify-shape")?;
                row = self.dispatch(&row, "starting")?;
            }
            LeasePhase::ResizingActive => {
                self.ledger.verify()?;
                if self.call(&row, "finish-active-grow")? != true {
                    return self.public(&row, Some("waiting-for-guest-filesystem"));
                }
                row = self.ledger.mutate(|tx| {
                    tx.execute(
                        "UPDATE lease SET phase='ready',allocated_disk_mib=pending_disk_mib,
                        pending_disk_mib=NULL,upstream=NULL,prior_tasks=NULL,resize_result='verified' WHERE id=?",
                        [id],
                    )?;
                    lease(tx, id, Some(owner))
                })?;
            }
            LeasePhase::Starting => {
                let observation = self.call(&row, "guest-observation")?;
                if observation["status"] != "running" {
                    return Err(Rejected::new(
                        "unexpected_guest_state",
                        "The provider completed start but the guest is not running.",
                        409,
                    ));
                }
                let (address, host_key) = if console_ready(&row)? {
                    // An image outside the SSH contract is ready once it runs;
                    // its owner drives it through the console.
                    (observation["address"].as_str().map(str::to_owned), None)
                } else {
                    let Some(address) = observation["address"].as_str() else {
                        return self.public(&row, Some("waiting-for-guest-ip"));
                    };
                    let mut input = provider_shape(&row, "install-key")?;
                    input["ssh_key"] = json!(row["ssh_key"].as_str().ok_or_else(|| Rejected::new(
                        "missing_lease_key",
                        "The lease has no task SSH key.",
                        409
                    ))?);
                    self.ledger.verify()?;
                    let installed = self.provider.call(input)?;
                    let Some(host_key) = installed.as_str() else {
                        return self.public(&row, Some("waiting-for-guest-ip"));
                    };
                    (Some(address.to_owned()), Some(host_key.to_owned()))
                };
                let requested = stored(&row["requirements"])?["console"] == true;
                if let Some(next) = ConsoleState::open(row["console_state"].as_str())?.before_ready(requested) {
                    // Record the grant first, so release and expiry delete
                    // whatever the helper creates even if this call is cut off.
                    row = self.ledger.mutate(|tx| {
                        tx.execute("UPDATE lease SET console_state=? WHERE id=?", params![next.as_str(), id])?;
                        lease(tx, id, Some(owner))
                    })?;
                    self.ledger.verify()?;
                    if self.call(&row, "console-grant")? != true {
                        return Err(unavailable());
                    }
                }
                row=self.ledger.mutate(|tx|{
                    tx.execute("UPDATE lease SET phase='ready',upstream=NULL,prior_tasks=NULL,address=?,dynamic_host_key=?,
                        console_state=CASE WHEN console_state='granting' THEN 'granted' ELSE console_state END WHERE id=?",
                        params![address,host_key,id])?;
                    lease(tx,id,Some(owner))
                })?;
            }
            LeasePhase::Stopping | LeasePhase::ExportStopping => {
                self.stopped(&row)?;
                let next = self.cleanup_phase(&row)?;
                row = self.dispatch(&row, next)?;
            }
            LeasePhase::Resetting | LeasePhase::Deleting => {
                self.call(&row, "verify-after-cleanup")?;
                let rollback = if begin == LeasePhase::Resetting {
                    row["upstream"].as_str()
                } else {
                    None
                };
                row = self.finish_release(&row, rollback)?;
            }
            LeasePhase::Ready => {
                let observation = self.call(&row, "guest-observation")?;
                if observation["address"] != row["address"] {
                    row = self.ledger.mutate(|tx| {
                        tx.execute(
                            "UPDATE lease SET address=?,upstream=NULL,prior_tasks=NULL WHERE id=?",
                            params![observation["address"].as_str(), id],
                        )?;
                        lease(tx, id, Some(owner))
                    })?;
                }
                if observation["address"].is_null() && !(console_ready(&row)? && observation["status"] == "running") {
                    return self.public(
                        &row,
                        Some(if observation["status"] == "running" {
                            "waiting-for-guest-ip"
                        } else {
                            "guest-stopped"
                        }),
                    );
                }
            }
            LeasePhase::AwaitingExport => {
                let mut input = provider_shape(&row, "guest-observation")?;
                input["include_address"] = json!(false);
                self.provider.call(input)?;
            }
            LeasePhase::Released => {}
        }
        let status = if phase(&row)? == LeasePhase::Ready
            && row["deadline"].as_f64().is_some_and(|until| now() >= until)
        {
            Some("overdue")
        } else {
            None
        };
        self.public(&row, status)
    }

    pub fn grow_disk(&mut self, id: &str, owner: &str, command: &Value) -> Result<Value, Rejected> {
        let target = command["disk_mib"]
            .as_i64()
            .filter(|size| *size >= 1 && *size as u64 <= crate::request::MAX_MIB / 1024 * 1024)
            // Disks grow in whole GiB, so an in-between size gets the next one.
            .map(|size| (size + 1023) / 1024 * 1024)
            .filter(|_| command.as_object().is_some_and(|fields| fields.len() == 1))
            .ok_or_else(|| {
                Rejected::new(
                    "invalid_resize",
                    "Specify a positive disk_mib.",
                    400,
                )
            })?;
        let row = lease(self.database(), id, Some(owner))?;
        if phase(&row)? == LeasePhase::ResizingActive && row["pending_disk_mib"] == target {
            return self.inspect(id, owner);
        }
        if phase(&row)? != LeasePhase::Ready
            || !row["address"].is_string()
        {
            return Err(Rejected::new(
                "resize_unavailable",
                "Resize requires a ready lease with an address.",
                409,
            ));
        }
        if row["allocated_disk_mib"] == target {
            return self.public(&row, None);
        }
        self.ledger.verify()?;
        self.check_import(text(&row, "slot_id")?)?;
        let mut preflight = provider_shape(&row, "prepare-active-grow")?;
        preflight["target_disk_mib"] = json!(target);
        preflight["reservations"] = json!(self.totals(text(&row, "slot_id")?)?);
        preflight["host_leases"] = self.host_leases(text(&row, "slot_id")?)?;
        let observed = self.provider.call(preflight)?;
        if observed["current_disk_mib"] == target {
            return self.public(&row, None);
        }
        let tasks = observed["prior_tasks"].as_array().ok_or_else(unavailable)?;
        let row = self.ledger.mutate(|tx| {
            tx.execute("UPDATE lease SET phase='resizing-active',upstream=NULL,resize_result=NULL,prior_tasks=?,pending_disk_mib=?
                WHERE id=? AND phase='ready'", params![json!(tasks).to_string(),target,id])?;
            lease(tx, id, Some(owner))
        })?;
        let row = self.dispatch_recorded(&row)?;
        self.public(&row, None)
    }

    fn stopped(&self, row: &Value) -> Result<(), Rejected> {
        let mut input = provider_shape(row, "guest-observation")?;
        input["include_address"] = json!(false);
        if self.provider.call(input)?["status"] != "stopped" {
            return Err(Rejected::new(
                "unexpected_guest_state",
                "The guest did not stop. Preserve its disk.",
                409,
            ));
        }
        Ok(())
    }


    fn finish_release(&mut self, row: &Value, rollback: Option<&str>) -> Result<Value, Rejected> {
        // No lease is released while its console user may remain.
        let row = &self.revoke_console(row)?;
        let id = text(row, "id")?;
        self.ledger.mutate(|tx|{
            tx.execute("UPDATE lease SET phase='released',clean_rollback=?,upstream=NULL,address=NULL,prior_tasks=NULL,
                released_at=? WHERE id=?",params![rollback,now(),id])?;
            lease(tx,id,None)
        })
    }

    pub fn authorize_dependency(
        &self,
        id: &str,
        owner: &str,
        name: &str,
    ) -> Result<Value, Rejected> {
        let unavailable_grant = || {
            Rejected::new(
                "dependency_grant_unavailable",
                "No active grant for this lease and dependency.",
                403,
            )
        };
        let row = match lease(self.database(), id, Some(owner)) {
            Err(error) if error.code() == "unknown_lease" => return Err(unavailable_grant()),
            record => record?,
        };
        let requirements = stored(&row["requirements"])?;
        let admitted = requirements["dependencies"]
            .as_array()
            .is_some_and(|names| names.iter().any(|requested| requested == name));
        let ready = matches!(phase(&row)?, LeasePhase::Ready | LeasePhase::ResizingActive)
            && row["address"].is_string()
            && row["deadline"]
                .as_f64()
                .is_some_and(|expires| expires > now());
        self.dependencies
            .get(name)
            .filter(|_| admitted && ready)
            .cloned()
            .ok_or_else(unavailable_grant)
    }

    pub fn list(&self, owner: &str) -> Result<Value, Rejected> {
        let mut statement = self.database().prepare(
            "SELECT id,task,phase,deadline,recipe,released_at
            FROM lease WHERE owner=? ORDER BY phase='released',rowid DESC LIMIT 50",
        )?;
        let output = statement
            .query_map([owner], sqlite_json)?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(json!({"leases":output}))
    }

    pub(crate) fn public(&mut self, row: &Value, status: Option<&str>) -> Result<Value, Rejected> {
        let mut result = row.as_object().ok_or_else(invalid_data)?.clone();
        for key in [
            "prior_tasks",
            "ssh_key",
            "request_key",
            // Columns of the retired checkpoint and export design; older rows hold them.
            "resume_point",
            "restore_completed_at",
            "export_challenge",
            "storage_challenge",
            "export_start_tasks",
            "export_requested_at",
            "export_last_attempt_at",
            "export_failed_at",
            "export_error",
            "export_disposition",
            "export_reconciliation",
            "checkpoint",
            "dynamic_guest",
            "dynamic_host_key",
            "request_sized",
            "image_template",
        ] {
            result.remove(key);
        }
        if let Some(pin) = stored(&row["image_template"])?.as_object() {
            result.insert(
                "image_digest".into(),
                pin.get("sha256").cloned().unwrap_or_default(),
            );
            result.insert(
                "image_readiness".into(),
                pin.get("readiness").cloned().unwrap_or_default(),
            );
        }
        let mut result = Value::Object(result);
        let status = status.unwrap_or(text(row, "phase")?);
        let requirements = stored(&row["requirements"])?;
        if let Some(keys) = requirements["dependencies"]
            .as_array()
            .filter(|keys| !keys.is_empty() && status != "released")
        {
            let mut selected = BTreeMap::new();
            let mut missing = Vec::new();
            for key in keys.iter().filter_map(Value::as_str) {
                if let Some(dependency) = self.dependencies.get(key) {
                    selected.insert(key, dependency);
                } else {
                    missing.push(key);
                }
            }
            result["dependencies"] = json!(selected);
            if !missing.is_empty() {
                result["dependencies_unavailable"] = json!(missing);
            }
        }
        result["requirements"] = requirements;
        result["status"] = json!(status);
        let id = text(row, "id")?;
        if let Some(address) = row["address"].as_str().filter(|_| status != "released") {
            let slot = self.slot(row)?;
            let alias = slot.name.clone().unwrap_or_else(|| format!("lease-{id}"));
            let host_key = if slot.kind == ProviderKind::Fixed {
                slot.host_key.as_deref()
            } else {
                row["dynamic_host_key"].as_str()
            };
            // A console-only image has no verified host key and no SSH.
            if slot.kind == ProviderKind::Fixed || host_key.is_some() {
                result["ssh"] =
                    json!({"host":address,"user":slot.user,"host_key_alias":alias,"host_key":host_key});
            }
            if slot.kind == ProviderKind::Tart {
                result["workspace"] = json!("/Volumes/My Shared Files/workspace/project");
            }
        }
        Ok(result)
    }

    pub fn renew(&mut self, id: &str, owner: &str, request: &Value) -> Result<Value, Rejected> {
        let row = lease(self.database(), id, Some(owner))?;
        let next = life(&row)?.renew(request["seconds"].as_u64().unwrap_or(0), now())?;
        self.ledger.mutate(|tx| {
            tx.execute("UPDATE lease SET deadline=? WHERE id=?", params![next, id])?;
            Ok(())
        })?;
        self.inspect(id, owner)
    }

    pub fn release(&mut self, id: &str, owner: &str, data: &Value) -> Result<Value, Rejected> {
        let row = lease(self.database(), id, Some(owner))?;
        let lifecycle = life(&row)?;
        if lifecycle.phase == LeasePhase::Starting
            && lifecycle.reclaim_on_expiry
            && self.slot(&row)?.kind == ProviderKind::Tart
            && row["upstream"].is_string()
            && self.call(&row, "task-state")? == true
        {
            let mut query = provider_shape(&row, "guest-observation")?;
            query["include_address"] = json!(false);
            if self.provider.call(query)?["status"] == "stopped" {
                // A proven terminal start may exit before the task ever receives SSH.
                // Keep the usual hold policy while removing that exact clone.
                let policy = Lifecycle {
                    phase: LeasePhase::Ready,
                    ..lifecycle
                };
                policy.release(data)?;
                let updated = self.discard(&row)?;
                return self.public(&updated, None);
            }
        }
        let action = lifecycle.release(data)?;
        if action == ReclaimAction::Inspect {
            return self.inspect(id, owner);
        }
        if action == ReclaimAction::WhenReady {
            // Ending the deadline and its grace lets the ordinary expiry sweep
            // remove the guest once the provider work in flight finishes.
            let ended = now() - self.grace;
            let updated = self.ledger.mutate(|tx| {
                tx.execute(
                    "UPDATE lease SET deadline=min(deadline,?),reclaim_on_expiry=1 WHERE id=?",
                    params![ended, id],
                )?;
                lease(tx, id, Some(owner))
            })?;
            return self.public(&updated, Some("release-scheduled"));
        }
        let updated = self.discard(&row)?;
        self.public(&updated, None)
    }

    /// How a stopped guest is removed: a fixed slot rolls back to its clean
    /// snapshot; a dynamic or Apple guest is deleted.
    fn cleanup_phase(&self, row: &Value) -> Result<&'static str, Rejected> {
        Ok(if self.slot(row)?.kind == ProviderKind::Fixed {
            "resetting"
        } else {
            "deleting"
        })
    }

    /// Removes a lease's guest without capturing it. Leases are disposable
    /// staging guests; their work belongs in Git or the task's own outputs.
    fn discard(&mut self, row: &Value) -> Result<Value, Rejected> {
        let id = text(row, "id")?;
        // The recorded decision lets a rolled-back release finish the same removal.
        if row["export_disposition"].is_null() {
            let decision = json!({"mode":"discard","reason":"Leases are released without a capture.","at":now()}).to_string();
            self.ledger.mutate(|tx| {
                tx.execute("UPDATE lease SET export_disposition=? WHERE id=?", params![decision, id])?;
                Ok(())
            })?;
        }
        let row = lease(self.database(), id, None)?;
        // The owner's console can start the guest, so it goes before the stop.
        let row = self.revoke_console(&row)?;
        let mut input = provider_shape(&row, "guest-observation")?;
        input["include_address"] = json!(false);
        if self.provider.call(input)?["status"] == "stopped" {
            let next = self.cleanup_phase(&row)?;
            self.dispatch(&row, next)
        } else {
            self.dispatch(&row, "stopping")
        }
    }

    /// Deletes a lease's console user, recording the revocation first so an
    /// interrupted call is retried by the next release, expiry or inspection.
    fn revoke_console(&mut self, row: &Value) -> Result<Value, Rejected> {
        if !ConsoleState::open(row["console_state"].as_str())?.needs_revoke() {
            return Ok(row.clone());
        }
        let id = text(row, "id")?;
        let row = self.ledger.mutate(|tx| {
            tx.execute("UPDATE lease SET console_state='revoking' WHERE id=?", [id])?;
            lease(tx, id, None)
        })?;
        self.ledger.verify()?;
        if self.call(&row, "console-revoke")? != true {
            return Err(unavailable());
        }
        self.ledger.mutate(|tx| {
            tx.execute("UPDATE lease SET console_state='revoked' WHERE id=?", [id])?;
            lease(tx, id, None)
        })
    }

    /// Issues a fresh console token for the owner's ready lease. Asking again
    /// replaces the previous token; the allocator keeps no secret.
    pub fn console(&mut self, id: &str, owner: &str) -> Result<Value, Rejected> {
        let row = lease(self.database(), id, Some(owner))?;
        let deadline = row["deadline"].as_f64().ok_or_else(invalid_data)?;
        ConsoleState::open(row["console_state"].as_str())?.token_available(phase(&row)?, deadline, now())?;
        self.ledger.verify()?;
        let mut input = provider_shape(&row, "console-token")?;
        input["console_expires"] = json!((deadline + self.grace).ceil() as u64);
        let mut reply = self.provider.call(input)?;
        reply["lease"] = json!(id);
        Ok(reply)
    }

    pub fn advance(&mut self) -> Result<(), Rejected> {
        let records = {
            let mut query = self
                .database()
                .prepare("SELECT * FROM lease WHERE phase!='released'")?;
            query
                .query_map([], sqlite_json)?
                .collect::<Result<Vec<_>, _>>()?
        };
        let mut failed = None;
        for row in records {
            if let Err(error) = self.advance_one(&row) {
                failed.get_or_insert(error);
            }
        }
        if let Some(error) = failed {
            Err(error)
        } else {
            Ok(())
        }
    }

    fn advance_one(&mut self, row: &Value) -> Result<(), Rejected> {
        let id = text(row, "id")?;
        match life(row)?.advance(now(), self.grace) {
            ReclaimAction::Inspect => {
                self.inspect(id, text(row, "owner")?)?;
            }
            ReclaimAction::Discard => {
                self.discard(row)?;
            }
            ReclaimAction::Wait | ReclaimAction::WhenReady => {}
        }
        Ok(())
    }
}

fn life(row: &Value) -> Result<Lifecycle<'_>, Rejected> {
    Ok(Lifecycle {
        phase: phase(row)?,
        reclaim_on_expiry: enrolled(row),
        deadline: row["deadline"].as_f64().ok_or_else(invalid_data)?,
        owner_hold: row["hold_mode"].as_str(),
        reviewer_hold: row["reviewer_hold"].as_str(),
    })
}

fn collect_unbound<'a>(
    db: &Connection,
    slots: &'a BTreeMap<String, Slot>,
) -> Result<Vec<(&'a String, &'a Slot)>, Rejected> {
    let mut active = db.prepare(
        "SELECT slot_id FROM lease WHERE phase!='released' UNION
                              SELECT slot_id FROM capacity_reservation WHERE released_at IS NULL",
    )?;
    for id in active.query_map([], |row| row.get::<_, String>(0))? {
        if !slots.contains_key(&id?) {
            return Err(rollback_needed());
        }
    }
    let mut missing = Vec::new();
    for (id, slot) in slots {
        let pin: Option<String> = db
            .query_row(
                "SELECT identity FROM slot_binding WHERE id=?",
                [id],
                |row| row.get(0),
            )
            .optional()?;
        match pin.as_deref() {
            Some(pin) if pin != slot.identity => return Err(rollback_needed()),
            Some(_) => {}
            None => missing.push((id, slot)),
        }
    }
    Ok(missing)
}

fn validate_dependencies(value: &Value) -> Result<(), Rejected> {
    value
        .as_object()
        .filter(|items| {
            items.len() <= 32
                && items.iter().all(|(key, value)| {
                    let valid = crate::request::dependency(key)
                        && value.as_object().is_some_and(|item| item.len() == 2)
                        && value["service_id"]
                            .as_str()
                            .is_some_and(crate::request::dependency);
                    let url = value["endpoint"]
                        .as_str()
                        .filter(|url| {
                            url.is_ascii()
                                && !url
                                    .bytes()
                                    .any(|b| b.is_ascii_whitespace() || b.is_ascii_control())
                        })
                        .and_then(|url| url::Url::parse(url).ok());
                    valid
                        && url.is_some_and(|url| {
                            url.scheme() == "https"
                                && url.host().is_some()
                                && url.username().is_empty()
                                && url.password().is_none()
                                && url.query().is_none()
                                && url.fragment().is_none()
                        })
                })
        })
        .map(|_| ())
        .ok_or_else(|| {
            Rejected::new(
                "configuration_invalid",
                "Invalid shared dependency bindings.",
                503,
            )
        })
}

#[cfg(test)]
mod tests {
    use super::{replay_matches, same_host, same_pool};
    use crate::{AcquireRequest, ProviderKind, Slot, protocol::LINUX};
    use serde_json::json;
    use std::collections::BTreeMap;

    fn slot(node: &str, pool: Option<&str>, guest: &str) -> Slot {
        Slot {
            identity: String::new(),
            recipe: LINUX.into(),
            user: "lease-task".into(),
            host_key: None,
            name: None,
            node: node.into(),
            guest_id: guest.into(),
            kind: ProviderKind::Dynamic,
            pool: pool.map(str::to_owned),
        }
    }

    #[test]
    fn apple_mode_changes_require_an_idle_host_and_a_fresh_slot_binding() {
        let db = rusqlite::Connection::open_in_memory().unwrap();
        db.execute_batch(
            "CREATE TABLE slot_binding(id,identity);
            CREATE TABLE lease(slot_id,phase,hold_mode);
            CREATE TABLE capacity_reservation(slot_id,released_at);
            INSERT INTO slot_binding VALUES ('old','fixed');",
        )
        .unwrap();
        let mut apple = slot("a", None, "apple-workspace");
        apple.kind = ProviderKind::Tart;
        apple.identity = "physical".into();
        let rebound = BTreeMap::from([("old".into(), apple.clone())]);
        let moved = BTreeMap::from([("new".into(), apple)]);
        assert!(super::collect_unbound(&db, &rebound).is_err());
        for phase in ["ready", "stopping", "deleting", "cloning"] {
            db.execute("INSERT INTO lease VALUES ('old',?,'running')", [phase])
                .unwrap();
            assert!(super::collect_unbound(&db, &moved).is_err());
            db.execute("UPDATE lease SET phase='released',hold_mode=NULL", [])
                .unwrap();
        }
        db.execute("INSERT INTO capacity_reservation VALUES ('old',NULL)", [])
            .unwrap();
        assert!(super::collect_unbound(&db, &moved).is_err());
        db.execute("UPDATE capacity_reservation SET released_at=1", [])
            .unwrap();
        assert_eq!(super::collect_unbound(&db, &moved).unwrap().len(), 1);
    }

    #[test]
    fn pools_on_one_node_share_capacity_but_count_their_own_leases() {
        let slots = BTreeMap::from([
            ("deb-1".to_owned(), slot("a", Some("deb"), "1")),
            ("deb-2".to_owned(), slot("a", Some("deb"), "2")),
            ("cachy-3".to_owned(), slot("a", Some("cachy"), "3")),
            ("far-4".to_owned(), slot("b", Some("far"), "4")),
            ("apple".to_owned(), slot("a", None, "apple-workspace")),
        ]);
        assert_eq!(same_host(&slots, "deb-1"), ["cachy-3", "deb-1", "deb-2"]);
        assert_eq!(same_pool(&slots, "deb-1"), ["deb-1", "deb-2"]);
        assert_eq!(same_host(&slots, "far-4"), ["far-4"]);
        assert_eq!(same_host(&slots, "apple"), ["apple"]);
    }

    #[test]
    fn retries_are_bound_to_exact_task_inputs() {
        let mut request = AcquireRequest {
            task: "same".into(),
            request_key: "key".into(),
            seconds: 900,
            ssh_key: "public".into(),
            requirements: json!({"memory_mib":8192}),
            requirements_explicit: true,
            recipe: None,
            image: None,
            reclaim: true,
            reclaim_explicit: false,
        };
        let row = json!({"recipe":LINUX,"task":"same","initial_seconds":900,"ssh_key":"public",
            "requirements":"{\"memory_mib\":8192}","reclaim_on_expiry":1});
        assert!(replay_matches(&request, &row).is_ok());
        request.seconds = 901;
        assert_eq!(
            replay_matches(&request, &row).unwrap_err().code(),
            "request_key_conflict"
        );
        request.seconds = 900;
        let mut resumed = row.clone();
        resumed["resume_point"] = json!("{}");
        assert_eq!(
            replay_matches(&request, &resumed).unwrap_err().code(),
            "request_key_conflict"
        );
    }
}

pub fn enroll(config: &Path) -> Result<(), Rejected> {
    administer_ledger(config, LedgerAdministration::Enroll)
}

pub fn handoff(config: &Path, authorization: &Path) -> Result<(), Rejected> {
    administer_ledger(config, LedgerAdministration::Handoff(authorization))
}

pub fn enroll_handoff_authority(config: &Path) -> Result<(), Rejected> {
    administer_ledger(config, LedgerAdministration::EnrollAuthority)
}

enum LedgerAdministration<'a> {
    Enroll,
    EnrollAuthority,
    Handoff(&'a Path),
}

fn administer_ledger(config: &Path, operation: LedgerAdministration<'_>) -> Result<(), Rejected> {
    let invalid = || {
        Rejected::new(
            "configuration_invalid",
            "Missing allocator ledger configuration.",
            503,
        )
    };
    let settings = std::fs::read(config)
        .ok()
        .and_then(|body| serde_json::from_slice::<Value>(&body).ok())
        .ok_or_else(invalid)?;
    let database = settings["database"]
        .as_str()
        .filter(|path| !path.is_empty())
        .map(Path::new)
        .ok_or_else(invalid)?;
    let witness = settings["ledger_witness"]
        .as_str()
        .filter(|path| !path.is_empty())
        .map(Path::new)
        .ok_or_else(invalid)?;
    let provider = Provider::native(&settings)?;
    let slots = provider.slots()?;
    let bindings = slots
        .iter()
        .map(|(id, slot)| (id.as_str(), slot.identity.as_str()))
        .collect::<Vec<_>>();
    let key = || {
        settings
            .get("ledger_handoff_public_key")
            .map(|value| value.as_str().ok_or_else(invalid))
            .transpose()
    };
    match operation {
        LedgerAdministration::Handoff(path) => {
            let proof = std::fs::read(path)
                .ok()
                .and_then(|body| serde_json::from_slice::<Value>(&body).ok())
                .ok_or_else(invalid)?;
            Ledger::handoff(
                database,
                witness,
                || provider.generation(),
                &bindings,
                &proof,
            )?;
        }
        LedgerAdministration::EnrollAuthority => {
            let key = key()?.ok_or_else(invalid)?;
            let mut ledger = Ledger::open(database, witness, || provider.generation())?;
            ledger.enroll_handoff_authority(key, &bindings)?;
        }
        LedgerAdministration::Enroll => {
            let key = key()?;
            for (id, slot) in &slots {
                if slot.pool.is_none() {
                    provider.call(json!({"action":"enrollment-check","slot_id":id}))?;
                }
            }
            Ledger::enroll_for_handoff(
                database,
                witness,
                || provider.generation(),
                &bindings,
                key,
            )?;
        }
    }
    Ok(())
}
