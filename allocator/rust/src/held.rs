//! Capacity that leases and hand-made guests hold on the pool hosts, so an
//! owner can see what to free before admission refuses a request. This is an
//! observation: nothing here stops, holds or deletes a guest.

use serde_json::{Value, json};

/// A lease whose running guest uses at most this share of its memory is
/// reported as larger than its use.
const OVERSIZED_PERCENT: i64 = 25;
/// Leases smaller than this are not worth reporting as oversized.
const OVERSIZED_MIN_MEMORY_MIB: i64 = 4096;

fn mib(value: &Value) -> i64 {
    value.as_i64().unwrap_or_default()
}

fn add(total: &mut Value, item: &Value) {
    for field in ["vcpus", "memory_mib", "disk_mib"] {
        total[field] = json!(mib(&total[field]) + mib(&item[field]));
    }
}

/// Builds the held-capacity report.
///
/// `leases` are the ledger's unreleased leases, each with its `pool`, `node`,
/// `guest`, deadline, holds and committed shape. `hosts` are the pool hosts'
/// observations: their thin storage and every guest that is neither protected
/// nor a template, or an `error` when the host could not be read.
pub(crate) fn report(leases: &[Value], hosts: &[Value], now: f64) -> Value {
    let zero = || json!({"vcpus":0,"memory_mib":0,"disk_mib":0});
    let mut totals = json!({"overdue":zero(),"outside":zero(),"oversized":{"unused_memory_mib":0}});
    let observed = |lease: &Value| {
        hosts
            .iter()
            .filter(|host| host["node"] == lease["node"])
            .flat_map(|host| host["guests"].as_array().into_iter().flatten())
            .find(|guest| guest["id"] == lease["guest"])
    };
    let mut overdue = Vec::new();
    for lease in leases {
        let Some(deadline) = lease["deadline"].as_f64() else {
            continue;
        };
        if lease["phase"] != "ready" || deadline > now {
            continue;
        }
        let item = json!({"lease":lease["id"],"task":lease["task"],"owner":lease["owner"],
            "pool":lease["pool"],"node":lease["node"],"guest":lease["guest"],
            "overdue_seconds":(now - deadline).floor(),
            "hold":lease["hold_mode"].as_str().or(lease["reviewer_hold"].as_str()),
            "hold_reason":lease["hold_reason"].as_str().or(lease["reviewer_reason"].as_str()),
            "vcpus":lease["vcpus"],"memory_mib":lease["memory_mib"],"disk_mib":lease["disk_mib"]});
        // What the host reports for the guest is what it actually holds.
        let mut item = item;
        if let Some(guest) = observed(lease) {
            for field in ["vcpus", "memory_mib", "disk_mib"] {
                if guest[field].is_i64() {
                    item[field] = guest[field].clone();
                }
            }
        }
        add(&mut totals["overdue"], &item);
        overdue.push(item);
    }
    let mut summaries = Vec::new();
    let mut outside = Vec::new();
    let mut oversized = Vec::new();
    for host in hosts {
        let node = &host["node"];
        if let Some(error) = host["error"].as_str() {
            summaries.push(json!({"node":node,"pools":host["pools"],"error":error}));
            continue;
        }
        let storage = &host["storage"];
        summaries.push(json!({"node":node,"pools":host["pools"],
            "storage_total_mib":storage["total_mib"],"storage_free_mib":storage["free_mib"],
            "storage_floor_mib":storage["floor_mib"]}));
        for guest in host["guests"].as_array().into_iter().flatten() {
            let age = guest["created"].as_f64().map(|created| (now - created).max(0.0).floor());
            if guest["pool"] != true {
                let item = json!({"node":node,"id":guest["id"],"name":guest["name"],
                    "type":guest["type"],"status":guest["status"],"age_seconds":age,
                    "vcpus":guest["vcpus"],"memory_mib":guest["memory_mib"],"disk_mib":guest["disk_mib"]});
                add(&mut totals["outside"], &item);
                outside.push(item);
                continue;
            }
            let memory = mib(&guest["memory_mib"]);
            let Some(used) = guest["used_memory_mib"].as_i64() else {
                continue;
            };
            if guest["status"] != "running"
                || memory < OVERSIZED_MIN_MEMORY_MIB
                || used * 100 > memory * OVERSIZED_PERCENT
            {
                continue;
            }
            let Some(lease) = leases
                .iter()
                .find(|lease| lease["node"] == *node && lease["guest"] == guest["id"])
            else {
                continue;
            };
            totals["oversized"]["unused_memory_mib"] =
                json!(mib(&totals["oversized"]["unused_memory_mib"]) + memory - used);
            oversized.push(json!({"lease":lease["id"],"task":lease["task"],"owner":lease["owner"],
                "pool":lease["pool"],"node":node,"guest":guest["id"],"age_seconds":age,
                "vcpus":guest["vcpus"],"memory_mib":memory,"used_memory_mib":used,
                "disk_mib":lease["disk_mib"]}));
        }
    }
    json!({"as_of":now,"hosts":summaries,"overdue":overdue,"outside":outside,
        "oversized":oversized,"totals":totals})
}

#[cfg(test)]
mod tests {
    use super::*;

    fn lease(id: &str, guest: &str, deadline: f64) -> Value {
        json!({"id":id,"task":format!("task-{id}"),"owner":"agent","phase":"ready","deadline":deadline,
            "pool":"debian","node":"node-a","guest":guest,"hold_mode":null,"reviewer_hold":null,
            "vcpus":4,"memory_mib":16384,"disk_mib":65536})
    }

    fn host() -> Value {
        json!({"node":"node-a","pools":["debian"],
            "storage":{"total_mib":398336,"free_mib":187392,"floor_mib":39833},
            "guests":[
                {"id":"3501","name":"lease-a","type":"qemu","status":"running","pool":true,
                 "vcpus":4,"memory_mib":16384,"used_memory_mib":2048,"disk_mib":65536,"created":1000.0},
                {"id":"3502","name":"lease-b","type":"qemu","status":"running","pool":true,
                 "vcpus":4,"memory_mib":16384,"used_memory_mib":12288,"disk_mib":65536,"created":1000.0},
                {"id":"4130","name":"hand-made","type":"qemu","status":"stopped","pool":false,
                 "vcpus":2,"memory_mib":6144,"disk_mib":38912,"created":1000.0}
            ]})
    }

    #[test]
    fn overdue_leases_report_their_lateness_hold_and_commitment() {
        let mut held = lease("b", "3502", 5000.0);
        held["hold_mode"] = json!("running");
        held["hold_reason"] = json!("awaiting owner review");
        let leases = [lease("a", "3501", 9000.0), held, lease("c", "3503", 2000.0)];
        let report = report(&leases, &[], 8000.0);
        let overdue = report["overdue"].as_array().unwrap();
        assert_eq!(overdue.len(), 2);
        assert_eq!(overdue[0]["lease"], "b");
        assert_eq!(overdue[0]["overdue_seconds"], 3000.0);
        assert_eq!(overdue[0]["hold"], "running");
        assert_eq!(overdue[0]["hold_reason"], "awaiting owner review");
        assert_eq!(overdue[1]["hold"], Value::Null);
        assert_eq!(report["totals"]["overdue"], json!({"vcpus":8,"memory_mib":32768,"disk_mib":131072}));
        // A guest the host reports counts at its observed size.
        let mut small = host();
        small["guests"][1]["memory_mib"] = json!(8192);
        let report = super::report(&leases, &[small], 8000.0);
        assert_eq!(report["overdue"][0]["memory_mib"], 8192);
    }

    #[test]
    fn guests_outside_the_pools_report_their_size_and_age() {
        let report = report(&[], &[host()], 4600.0);
        let outside = report["outside"].as_array().unwrap();
        assert_eq!(outside.len(), 1);
        assert_eq!(outside[0]["id"], "4130");
        assert_eq!(outside[0]["age_seconds"], 3600.0);
        assert_eq!(report["totals"]["outside"], json!({"vcpus":2,"memory_mib":6144,"disk_mib":38912}));
        assert_eq!(report["hosts"][0]["storage_free_mib"], 187392);
    }

    #[test]
    fn a_running_lease_using_a_quarter_or_less_of_its_memory_is_oversized() {
        let leases = [lease("a", "3501", 9000.0), lease("b", "3502", 9000.0)];
        let report = report(&leases, &[host()], 4600.0);
        let oversized = report["oversized"].as_array().unwrap();
        assert_eq!(oversized.len(), 1);
        assert_eq!(oversized[0]["lease"], "a");
        assert_eq!(oversized[0]["used_memory_mib"], 2048);
        assert_eq!(oversized[0]["owner"], "agent");
        assert_eq!(report["totals"]["oversized"]["unused_memory_mib"], 14336);
    }

    #[test]
    fn an_unreadable_host_is_reported_rather_than_omitted() {
        let report = report(&[], &[json!({"node":"node-b","pools":["other"],"error":"Host capacity could not be verified"})], 1.0);
        assert_eq!(report["hosts"][0]["error"], "Host capacity could not be verified");
        assert_eq!(report["outside"], json!([]));
    }
}
