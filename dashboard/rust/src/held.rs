//! Attaches registry owners to the allocator's held-capacity report, so a
//! guest outside the pools shows who recorded it. Observation only.

use std::collections::HashMap;

use serde_json::{Value, json};

/// `nodes` maps each provider node to its registry machine ID; `machines` are
/// the projected machine records with their `guest_of`, `guest_id` and `owner`.
pub(crate) fn annotate(report: &mut Value, machines: &[Value], nodes: &HashMap<String, String>) {
    let Some(outside) = report["outside"].as_array_mut() else {
        return;
    };
    for guest in outside {
        let record = guest["node"]
            .as_str()
            .and_then(|node| nodes.get(node))
            .and_then(|machine| {
                machines.iter().find(|record| {
                    record["guest_of"].as_str() == Some(machine.as_str())
                        && record["guest_id"] == guest["id"]
                })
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
            {"node":"node-a","id":"4130"},{"node":"node-a","id":"4131"},{"node":"node-b","id":"4130"}]});
        let machines = vec![
            json!({"id":"machine-test-4130","guest_of":"machine-a","guest_id":"4130","owner":"agent-x"}),
            json!({"id":"machine-other","guest_of":"machine-c","guest_id":"4131","owner":"agent-y"}),
        ];
        let nodes = HashMap::from([("node-a".to_owned(), "machine-a".to_owned())]);
        annotate(&mut report, &machines, &nodes);
        assert_eq!(report["outside"][0]["owner"], "agent-x");
        assert_eq!(report["outside"][0]["record"], "machine-test-4130");
        assert_eq!(report["outside"][1]["owner"], Value::Null);
        assert_eq!(report["outside"][2]["owner"], Value::Null);
    }
}
