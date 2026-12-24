//! Attaches registry owners to the allocator's held-capacity report, so a
//! guest outside the pools shows who recorded it. Observation only.

use std::collections::HashMap;

use serde_json::{Value, json};

/// `nodes` maps each provider node to its registry machine ID; `records` are
/// the projected machine and service records with their `guest_of`,
/// `guest_id` and `owner`. A record binds a guest through its host's machine
/// ID or through `machine-<host name>`.
pub(crate) fn annotate(report: &mut Value, records: &[Value], nodes: &HashMap<String, String>) {
    let Some(outside) = report["outside"].as_array_mut() else {
        return;
    };
    for guest in outside {
        let Some(machine) = guest["node"].as_str().and_then(|node| nodes.get(node)) else {
            guest["owner"] = Value::Null;
            guest["record"] = Value::Null;
            continue;
        };
        let by_host = records
            .iter()
            .find(|record| record["id"].as_str() == Some(machine.as_str()))
            .and_then(|record| record["host"].as_str())
            .map(|host| format!("machine-{host}"));
        let record = records.iter().find(|record| {
            record["guest_id"] == guest["id"]
                && record["guest_of"]
                    .as_str()
                    .is_some_and(|parent| parent == machine || by_host.as_deref() == Some(parent))
        });
        guest["record"] = record.map_or(Value::Null, |record| record["id"].clone());
        guest["owner"] = record.map_or(Value::Null, |record| record["owner"].clone());
    }
    report["owners_from"] = json!("registry");
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_recorded_guest_shows_its_registry_owner_and_an_unrecorded_one_none() {
        let mut report = json!({"outside":[
            {"node":"node-a","id":"4130"},{"node":"node-a","id":"4131"},{"node":"node-b","id":"4130"},
            {"node":"node-a","id":"3812"}]});
        // Some hosts: the machine record's ID differs from its host
        // name, and service records bind guests through `machine-<host>`.
        let records = vec![
            json!({"id":"machine-a","host":"alpha","owner":"operator"}),
            json!({"id":"test-4130","guest_of":"machine-a","guest_id":"4130","owner":"agent-x"}),
            json!({"id":"store","guest_of":"machine-alpha","guest_id":"3812","owner":"Chris"}),
            json!({"id":"other","guest_of":"machine-c","guest_id":"4131","owner":"agent-y"}),
        ];
        let nodes = HashMap::from([("node-a".to_owned(), "machine-a".to_owned())]);
        annotate(&mut report, &records, &nodes);
        assert_eq!(report["outside"][0]["owner"], "agent-x");
        assert_eq!(report["outside"][0]["record"], "test-4130");
        assert_eq!(report["outside"][1]["owner"], Value::Null);
        assert_eq!(report["outside"][2]["owner"], Value::Null);
        assert_eq!(report["outside"][3]["owner"], "Chris");
        assert_eq!(report["outside"][3]["record"], "store");
    }
}
