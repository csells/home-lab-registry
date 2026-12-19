use std::{collections::BTreeSet, fs, io::Read, time::Duration};

use reqwest::{blocking::Client, header, redirect, retry};
use serde_json::{Value, json};
use url::Url;

use crate::{
    Rejected,
    capacity::{MIB, Observation},
    proxmox::config_text,
    proxmox_dynamic::Shape,
    protocol::public_key,
    tokens::{hex, valid_token},
};

fn unreachable_worker() -> Rejected {
    Rejected::new(
        "apple_worker_unreachable",
        "The enrolled Tart worker did not respond.",
        503,
    )
}

fn invalid() -> Rejected {
    Rejected::new(
        "provider_configuration_invalid",
        "Configure the exact loopback Tart worker identity, token and recipe.",
        503,
    )
}

pub(crate) fn tunnel(raw: &str) -> Result<Url, Rejected> {
    let url = Url::parse(raw).map_err(|_| invalid())?;
    if url.scheme() != "http"
        || url.host_str() != Some("127.0.0.1")
        || url.port().is_none_or(|port| port == 0)
        || url.path() != "/"
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
    {
        return Err(invalid());
    }
    Ok(url)
}

fn worker_reply(identity: &str, mut response: Value) -> Result<Value, Rejected> {
    if response["worker"] != identity {
        return Err(Rejected::new(
            "apple_worker_identity",
            "The response did not match the enrolled Tart worker.",
            409,
        ));
    }
    response
        .as_object_mut()
        .and_then(|body| body.remove("value"))
        .ok_or_else(unreachable_worker)
}

fn invalid_task() -> Rejected {
    Rejected::new(
        "apple_operation_identity",
        "Invalid Tart operation reference.",
        409,
    )
}

fn task_identity(task: &str) -> Option<(&str, &str)> {
    let (operation, lease) = task.split_once(':')?;
    (matches!(operation, "clone" | "start" | "stop" | "delete") && hex(lease, 32))
        .then_some((operation, lease))
}

pub(crate) fn operation(phase: &str) -> Result<&'static str, Rejected> {
    match phase {
        "cloning" => Ok("clone"),
        "starting" => Ok("start"),
        "stopping" | "export-stopping" => Ok("stop"),
        "deleting" => Ok("delete"),
        _ => Err(invalid_task()),
    }
}

/// Unversioned enrollment pins the original worker protocol. A missing
/// or malformed response never changes the selected protocol.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub(crate) enum Contract {
    #[default]
    Fixed,
    Physical,
}

impl Contract {
    pub fn enrolled(config: &Value) -> Result<Self, Rejected> {
        match config.get("capacity_version") {
            None => Ok(Self::Fixed),
            Some(version) if version == 2 => Ok(Self::Physical),
            _ => Err(invalid()),
        }
    }

    fn action(self, name: &str) -> String {
        match self {
            Self::Fixed => name.to_owned(),
            Self::Physical => format!("v2-{name}"),
        }
    }

    pub fn operation(self, action: &str) -> Result<&str, Rejected> {
        match self {
            Self::Fixed if !action.starts_with("v2-") => Ok(action),
            Self::Physical => action.strip_prefix("v2-").ok_or_else(invalid),
            _ => Err(invalid()),
        }
    }

    fn query(self, allow_running: bool, requirements: &Value) -> Value {
        match self {
            Self::Fixed => json!({"allow_running":allow_running}),
            Self::Physical => json!({"requirements":requirements}),
        }
    }

    fn binding(self, node: &str, shape: Shape) -> Vec<Value> {
        let mut pin = vec![json!("tart"), json!(node), json!(shape)];
        if self == Self::Physical {
            pin.push(json!({"capacity_version":2}));
        }
        pin
    }
}

pub(crate) struct Tart {
    pub contract: Contract,
    url: Url,
    pub node: String,
    auth: header::HeaderValue,
    client: Client,
    shape: Shape,
    metal_qualified: bool,
}

impl Tart {
    pub fn open(config: &Value) -> Result<Self, Rejected> {
        let url = tunnel(config_text(config, "url")?)?;
        let node = config_text(config, "identity")?;
        let secret =
            fs::read_to_string(config_text(config, "token_file")?).map_err(|_| invalid())?;
        let secret = secret.trim();
        let shape: Shape =
            serde_json::from_value(config["shape"].clone()).map_err(|_| invalid())?;
        let metal_qualified = config
            .get("metal_qualified")
            .map_or(Some(false), Value::as_bool)
            .ok_or_else(invalid)?;
        if !hex(node, 32)
            || !valid_token(secret, 43, 128)
            || shape.memory_mib < 1
            || shape.disk_mib < 1
            || shape.vcpus < 1
        {
            return Err(invalid());
        }
        let mut auth =
            header::HeaderValue::from_str(&format!("Bearer {secret}")).map_err(|_| invalid())?;
        auth.set_sensitive(true);
        let client = Client::builder()
            .no_proxy()
            .redirect(redirect::Policy::none())
            .retry(retry::never())
            .timeout(Duration::from_secs(8))
            .build()
            .map_err(|_| unreachable_worker())?;
        Ok(Self {
            contract: Contract::enrolled(config)?,
            url,
            node: node.to_owned(),
            auth,
            client,
            shape,
            metal_qualified,
        })
    }

    pub fn gpu(&self) -> &'static str {
        if self.metal_qualified { "metal" } else { "none" }
    }

    pub fn identity(&self) -> Vec<Value> {
        self.contract.binding(&self.node, self.shape)
    }

    pub fn call(&self, action: &str, mut fields: Value) -> Result<Value, Rejected> {
        fields["action"] = json!(self.contract.action(action));
        let response = self
            .client
            .post(self.url.clone())
            .header(header::AUTHORIZATION, &self.auth)
            .header(header::CONTENT_TYPE, "application/json")
            .body(fields.to_string())
            .send()
            .map_err(|_| unreachable_worker())?;
        let status = response.status();
        let max = if status.is_success() { 65536 } else { 4096 };
        let mut bytes = Vec::new();
        response
            .take(max + 1)
            .read_to_end(&mut bytes)
            .map_err(|_| unreachable_worker())?;
        if bytes.len() as u64 > max {
            return Err(unreachable_worker());
        }
        let reply: Value = serde_json::from_slice(&bytes).map_err(|_| unreachable_worker())?;
        if !status.is_success() {
            let code = reply["code"].as_str().ok_or_else(unreachable_worker)?;
            let reason = reply["reason"].as_str().ok_or_else(unreachable_worker)?;
            return Err(Rejected::new(code, reason, status.as_u16()));
        }
        worker_reply(&self.node, reply)
    }

    pub fn idle(&self) -> Result<(), Rejected> {
        if self.call("idle", json!({}))? != true {
            return Err(unreachable_worker());
        }
        Ok(())
    }

    pub fn capacity(
        &self,
        requirements: &Value,
        allow_running: bool,
        offer: bool,
        allocate: bool,
        reservations: [i64; 2],
    ) -> Result<Observation, Rejected> {
        let reply = self.call("capacity", self.contract.query(allow_running, requirements))?;
        capacity_reply(
            self.contract,
            self.shape,
            &reply,
            offer,
            allocate,
            reservations,
        )
    }

    pub fn clone_task(&self, id: &str, requirements: &Value) -> Result<Value, Rejected> {
        let mut payload = json!({"lease":id,"operation":"clone"});
        if self.contract == Contract::Physical {
            payload["requirements"] = requirements.clone();
        }
        self.call("dispatch", payload)
    }

    pub fn task_matches(&self, task: &str, phase: &str, lease: &str) -> bool {
        task_identity(task).is_some_and(|(actual, id)| {
            id == lease && operation(phase).is_ok_and(|phase| phase == actual)
        })
    }

    pub fn tasks(&self, phase: &str, lease: Option<&str>) -> Result<BTreeSet<String>, Rejected> {
        let operation = operation(phase)?;
        let result = self.call("tasks", json!({"operation":operation,"lease":lease}))?;
        result
            .as_array()
            .ok_or_else(unreachable_worker)?
            .iter()
            .map(|task| {
                let task = task.as_str().ok_or_else(invalid_task)?;
                let (kind, id) = task_identity(task).ok_or_else(invalid_task)?;
                if kind != operation || lease.is_some_and(|lease| lease != id) {
                    return Err(invalid_task());
                }
                Ok(task.to_owned())
            })
            .collect()
    }

    pub fn task(&self, id: &str) -> Result<bool, Rejected> {
        task_identity(id).ok_or_else(invalid_task)?;
        self.call("task", json!({"ref":id}))?
            .as_bool()
            .ok_or_else(unreachable_worker)
    }

    pub fn describe(&self, lease: &str) -> Result<Value, Rejected> {
        self.call("describe", json!({"lease":lease}))
    }

    pub fn guest(
        &self,
        action: &str,
        lease: &str,
        generation: &str,
        mut fields: Value,
    ) -> Result<Value, Rejected> {
        if !hex(lease, 32) || !hex(generation, 64) {
            return Err(Rejected::new(
                "apple_identity_changed",
                "The Tart guest or workspace identity differs from the enrolled lease.",
                409,
            ));
        }
        fields["generation"] = json!(generation);
        fields["lease"] = json!(lease);
        self.call(action, fields)
    }

    pub fn host_key(&self, lease: &str, generation: &str) -> Result<Option<String>, Rejected> {
        let key = self.guest("host-key", lease, generation, json!({}))?;
        if key.is_null() {
            Ok(None)
        } else {
            public_key(&key).map(Some)
        }
    }
}

fn capacity_reply(
    contract: Contract,
    shape: Shape,
    reply: &Value,
    offer: bool,
    allocate: bool,
    reservations: [i64; 2],
) -> Result<Observation, Rejected> {
    if reservations.iter().any(|n| *n < 0) {
        return Err(unreachable_worker());
    }
    if reply["shape"] != json!(shape) {
        return Err(Rejected::new(
            "apple_recipe_changed",
            "The worker recipe differs from the enrolled shape.",
            409,
        ));
    }
    if contract == Contract::Fixed {
        if reply.get("capacity_version").is_some()
            || reply.get("allocation").is_some()
            || reply.get("threads").is_some()
        {
            return Err(unreachable_worker());
        }
        let available = |field: &str, amount: i64, code: &str| -> Result<i64, Rejected> {
            let floor = reply[format!("floor_{field}")]
                .as_i64()
                .filter(|floor| *floor >= 0)
                .ok_or_else(unreachable_worker)?;
            let value = reply[field]
                .as_i64()
                .and_then(|value| value.checked_sub(amount.checked_mul(MIB)?))
                .ok_or_else(unreachable_worker)?;
            if value < floor {
                return Err(Rejected::new(
                    code,
                    "Apple host cannot preserve its configured headroom.",
                    409,
                ));
            }
            Ok(value)
        };
        return Ok(Observation {
            shape,
            pending_bytes: 0,
            memory: available(
                "memory_after_start",
                reservations[0],
                "host_memory_headroom",
            )?,
            storage: available(
                "storage_after_writes",
                reservations[1],
                "host_storage_headroom",
            )?,
        });
    }

    if reply["capacity_version"] != 2
        || reply.get("floor_memory_after_start").is_some()
        || reply.get("floor_storage_after_writes").is_some()
    {
        return Err(unreachable_worker());
    }
    let allocation: Shape =
        serde_json::from_value(reply["allocation"].clone()).map_err(|_| unreachable_worker())?;
    let threads = reply["threads"]
        .as_i64()
        .filter(|n| *n >= allocation.vcpus)
        .ok_or_else(unreachable_worker)?;
    if allocation.vcpus < 1 || allocation.memory_mib < 1 || allocation.disk_mib < 1 {
        return Err(unreachable_worker());
    }
    let balance = |field: &str, amount: i64, reserved: i64, code: &str| -> Result<i64, Rejected> {
        let available = reply[field]
            .as_i64()
            .and_then(|after| after.checked_add(amount.checked_mul(MIB)?))
            .filter(|before| *before >= 0)
            .ok_or_else(unreachable_worker)?;
        let free = available - reserved.checked_mul(MIB).ok_or_else(unreachable_worker)?;
        let need = if allocate { amount } else { 0 };
        if !offer && free < need * MIB {
            return Err(Rejected::new(
                code,
                format!(
                    "Apple host has {} MiB available. Reservations hold {reserved} MiB. The request needs {need} MiB.",
                    available / MIB
                ),
                409,
            ));
        }
        Ok(free - need * MIB)
    };
    let memory = balance(
        "memory_after_start",
        allocation.memory_mib,
        reservations[0],
        "host_memory_headroom",
    )?;
    let storage = balance(
        "storage_after_writes",
        allocation.disk_mib,
        reservations[1],
        "host_storage_headroom",
    )?;
    let shape = if offer {
        Shape {
            vcpus: threads,
            memory_mib: memory.max(0) / MIB,
            disk_mib: storage.max(0) / MIB,
        }
    } else {
        allocation
    };
    Ok(Observation {
        shape,
        memory,
        storage,
        pending_bytes: 0,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn versioned_apple_protocol_never_downgrades_or_rebinds() {
        use Contract::*;
        assert_eq!(Contract::enrolled(&json!({})).unwrap(), Fixed);
        assert_eq!(
            Contract::enrolled(&json!({"capacity_version":2})).unwrap(),
            Physical
        );
        for bad in [json!(null), json!("2"), json!(3)] {
            assert!(Contract::enrolled(&json!({"capacity_version":bad})).is_err());
        }
        let shape = Shape {
            vcpus: 4,
            memory_mib: 4096,
            disk_mib: 8192,
        };
        assert_eq!(
            json!(Fixed.binding("host", shape)),
            json!(["tart", "host", shape])
        );
        assert_ne!(
            Fixed.binding("host", shape),
            Physical.binding("host", shape)
        );
        for action in [
            "capacity", "idle", "tasks", "dispatch", "address", "delete", "status",
        ] {
            for sender in [Fixed, Physical] {
                let verb = sender.action(action);
                assert_eq!(sender.operation(&verb).unwrap(), action);
                let other = if sender == Fixed { Physical } else { Fixed };
                assert!(other.operation(&verb).is_err());
            }
        }
        let req = json!({"vcpus":8});
        for running in [false, true] {
            assert_eq!(Fixed.query(running, &req), json!({"allow_running":running}));
            assert_eq!(Physical.query(running, &req), json!({"requirements":req}));
        }
        let v1 = json!({"shape":shape,"memory_after_start":3*MIB,"storage_after_writes":7*MIB,
            "floor_memory_after_start":MIB,"floor_storage_after_writes":2*MIB});
        let v2 = json!({"shape":shape,"capacity_version":2,"threads":12,
            "allocation":{"vcpus":8,"memory_mib":4096,"disk_mib":8192},
            "memory_after_start":3*MIB,"storage_after_writes":7*MIB});
        let check = |contract, reply: &Value, held| {
            capacity_reply(contract, shape, reply, false, true, held)
        };
        assert_eq!(check(Fixed, &v1, [2, 5]).unwrap().shape, shape);
        assert_eq!(
            check(Fixed, &v1, [3, 5]).unwrap_err().code(),
            "host_memory_headroom"
        );
        assert_eq!(
            check(Fixed, &v1, [2, 6]).unwrap_err().code(),
            "host_storage_headroom"
        );
        assert_eq!(check(Physical, &v2, [3, 7]).unwrap().shape.vcpus, 8);
        assert_eq!(
            check(Physical, &v2, [3, 8]).unwrap_err().code(),
            "host_storage_headroom"
        );
        assert_eq!(
            capacity_reply(Physical, shape, &v2, true, false, [1, 1])
                .unwrap()
                .shape,
            Shape {
                vcpus: 12,
                memory_mib: 4098,
                disk_mib: 8198
            }
        );
        assert!(check(Fixed, &v2, [0, 0]).is_err());
        assert!(check(Physical, &v1, [0, 0]).is_err());
        for (contract, reply) in [(Fixed, v1), (Physical, v2)] {
            for key in reply.as_object().unwrap().keys() {
                let mut broken = reply.clone();
                broken[key] = Value::Null;
                assert!(check(contract, &broken, [0, 0]).is_err(), "{key}");
            }
        }
    }

    #[test]
    fn tart_control_requires_the_exact_enrolled_loopback_tunnel() {
        assert!(tunnel("http://127.0.0.1:19874").is_ok());
        for denied in [
            "http://localhost:19874",
            "http://127.0.0.1:19874/?query",
            "http://172.16.2.3:19874",
            "http://operator@127.0.0.1:19874",
            "https://127.0.0.1:19874",
        ] {
            assert!(tunnel(denied).is_err(), "{denied}");
        }
    }

    #[test]
    fn independent_worker_identity_and_generation_are_required() {
        let worker = "1".repeat(32);
        assert_eq!(
            worker_reply(&worker, json!({"worker":worker,"value":true})).unwrap(),
            true
        );
        assert_eq!(
            worker_reply(&worker, json!({"worker":"different","value":true}))
                .unwrap_err()
                .code(),
            "apple_worker_identity"
        );
        assert!(task_identity("start:bad").is_none());
        let task = format!("clone:{worker}");
        assert_eq!(task_identity(&task), Some(("clone", worker.as_str())));
    }
}
