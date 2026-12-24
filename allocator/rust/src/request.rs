use std::collections::BTreeSet;

use serde_json::{Value, json};

use crate::{
    Rejected,
    custom_images::{IMAGE_RECIPE, ImageRef},
    lifecycle::duration,
    protocol::{APPLE, LINUX, public_key},
};

#[derive(Clone, Debug)]
pub struct AcquireRequest {
    pub task: String,
    pub request_key: String,
    pub seconds: u64,
    pub ssh_key: String,
    pub requirements: Value,
    pub requirements_explicit: bool,
    pub recipe: Option<String>,
    /// An owner-registered custom image, by name or digest.
    pub image: Option<ImageRef>,
    pub reclaim: bool,
    pub reclaim_explicit: bool,
}

impl AcquireRequest {
    pub fn parse(data: &Value, reclaim_available: bool) -> Result<Self, Rejected> {
        let short = |key: &str| {
            data[key]
                .as_str()
                .filter(|value| (1..=128).contains(&value.chars().count()))
                .map(str::to_owned)
                .ok_or_else(|| {
                    Rejected::new(
                        "invalid_request",
                        "Provide a task and a request_key of 1–128 characters.",
                        400,
                    )
                })
        };
        let task = short("task")?;
        let request_key = short("request_key")?;
        let seconds = data["seconds"].as_u64().unwrap_or(0);
        duration(seconds)?;
        let reclaim = data
            .get("reclaim_on_expiry")
            .map_or(Some(true), Value::as_bool)
            .filter(|requested| !requested || reclaim_available)
            .ok_or_else(|| {
                Rejected::new(
                    "reclamation_unavailable",
                    "Automatic reclamation is unavailable for this request.",
                    422,
                )
            })?;
        let ssh_key = public_key(&data["ssh_public_key"])?;
        let selected = data
            .get("requirements")
            .cloned()
            .unwrap_or_else(|| json!({}));
        let requirements = serde_json::from_str(&canonical_requirements(&selected)?)
            .expect("requirements were serialized immediately before parsing");
        let recipe = match &data["recipe"] {
            Value::Null => None,
            Value::String(value) if matches!(value.as_str(), LINUX | APPLE) => Some(value.clone()),
            _ => {
                return Err(Rejected::new(
                    "unsupported_recipe",
                    "Choose a recipe advertised by the allocator.",
                    422,
                ));
            }
        };
        // Older clients could ask to restore a predecessor's checkpoint. Leases
        // are disposable, so refuse rather than hand back an empty guest.
        let image = ImageRef::parse(&data["image"])?;
        if image.is_some() && recipe.is_some() {
            return Err(Rejected::new(
                "unsupported_recipe",
                "Name either a recipe or a custom image.",
                422,
            ));
        }
        if !data["resume_from"].is_null() || !data["checkpoint_id"].is_null() {
            return Err(Rejected::new(
                "resume_unavailable",
                "Leases are disposable and keep no checkpoints. Acquire a fresh lease.",
                422,
            ));
        }
        Ok(Self {
            task,
            request_key,
            seconds,
            ssh_key,
            requirements,
            recipe,
            image,
            reclaim,
            requirements_explicit: data.get("requirements").is_some(),
            reclaim_explicit: data.get("reclaim_on_expiry").is_some(),
        })
    }

    pub fn key(&self, owner: &str) -> String {
        format!("{owner}/{}", self.request_key)
    }

    pub fn preferred_recipe(&self) -> &str {
        if self.image.is_some() {
            return IMAGE_RECIPE;
        }
        self.recipe.as_deref().unwrap_or_else(|| {
            if self.requirements["os"] == "macos" {
                APPLE
            } else {
                LINUX
            }
        })
    }

    pub fn validate_new(&self) -> Result<(), Rejected> {
        if self.reclaim {
            return Ok(());
        }
        Err(Rejected::new(
            "reclamation_required",
            "Every new lease is reclaimed when it expires.",
            422,
        ))
    }
}

pub(crate) fn dependency(value: &str) -> bool {
    value.as_bytes().first().is_some_and(u8::is_ascii_lowercase)
        && value.len() <= 64
        && value
            .bytes()
            .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'-')
}

/// Validity bounds, far above any host, that keep capacity arithmetic within
/// `i64` byte counts. They are not resource caps: admission decides what fits.
pub(crate) const MAX_MIB: u64 = i64::MAX as u64 / crate::capacity::MIB as u64;
pub(crate) const MAX_VCPUS: u64 = i64::MAX as u64;

pub fn canonical_requirements(value: &Value) -> Result<String, Rejected> {
    let raw = value.as_object().ok_or_else(|| {
        Rejected::new(
            "invalid_requirements",
            "Provide a requirements object.",
            400,
        )
    })?;
    let mut normalized = raw.clone();
    for (key, entry) in raw {
        match key.as_str() {
            "memory_mib" | "disk_mib" | "vcpus" => {
                let limit = match key.as_str() { "vcpus" => MAX_VCPUS, "disk_mib" => MAX_MIB / 1024 * 1024, _ => MAX_MIB };
                if !entry
                    .as_u64()
                    .is_some_and(|value| value > 0 && value <= limit)
                {
                    return Err(Rejected::new(
                        "invalid_requirements",
                        format!("{key} must be a positive integer no larger than {limit}."),
                        400,
                    ));
                }
            }
            "gpu" | "os" | "architecture" | "distribution" => {
                if !entry.as_str().is_some_and(|value| !value.is_empty()) {
                    return Err(Rejected::new(
                        "invalid_requirements",
                        format!("{key} must be a nonempty string."),
                        400,
                    ));
                }
            }
            "console" => {
                if entry != &Value::Bool(true) {
                    return Err(Rejected::new(
                        "invalid_requirements",
                        "Request a console with \"console\": true.",
                        400,
                    ));
                }
            }
            "dependencies" => {
                let names = entry
                    .as_array()
                    .filter(|values| values.len() <= 16)
                    .and_then(|values| {
                        values
                            .iter()
                            .map(|value| value.as_str().filter(|name| dependency(name)))
                            .collect::<Option<BTreeSet<_>>>()
                            .filter(|names| names.len() == values.len())
                    })
                    .ok_or_else(|| {
                        Rejected::new(
                            "invalid_requirements",
                            "Provide up to 16 distinct shared dependency names.",
                            400,
                        )
                    })?;
                normalized.insert(key.clone(), json!(names));
            }
            _ => {
                return Err(Rejected::new(
                    "unsupported_capability",
                    format!("Unknown requirement {key:?}. Use vcpus, memory_mib, disk_mib, os, architecture, distribution, gpu, console or dependencies."),
                    422,
                ));
            }
        }
    }
    Ok(Value::Object(normalized).to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn requirements_beyond_any_host_are_invalid_rather_than_overflowing() {
        assert!(canonical_requirements(&json!({"memory_mib": MAX_MIB, "vcpus": MAX_VCPUS})).is_ok());
        for request in [
            json!({"memory_mib": MAX_MIB + 1}),
            json!({"disk_mib": u64::MAX}),
            json!({"vcpus": MAX_VCPUS + 1}),
        ] {
            assert_eq!(canonical_requirements(&request).unwrap_err().code(), "invalid_requirements");
        }
    }

    #[test]
    fn a_console_is_requested_only_as_true() {
        assert_eq!(canonical_requirements(&json!({"console": true})).unwrap(), r#"{"console":true}"#);
        for request in [json!({"console": false}), json!({"console": "yes"}), json!({"console": 1})] {
            assert_eq!(canonical_requirements(&request).unwrap_err().code(), "invalid_requirements");
        }
    }
}
