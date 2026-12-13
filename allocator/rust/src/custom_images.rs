//! Owner-supplied custom lease images: the rules for naming, registering,
//! sharing, admitting and retiring them. The platform maintains only the
//! Debian lease image; every other operating system is a custom image that
//! its owner builds, registers with a pinned SHA-256 and retires.

use std::collections::BTreeSet;

use serde_json::{Value, json};

use crate::Rejected;

/// The internal recipe of host pools that serve custom images. Requests name
/// an image, never this recipe.
pub const IMAGE_RECIPE: &str = "custom-image";

pub(crate) fn sha256(value: &str) -> bool {
    value.len() == 64 && value.bytes().all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
}

/// An image name: 1–64 bytes of lowercase letters, digits, `.` and `-`,
/// starting with a letter or digit.
pub fn image_name(value: &str) -> bool {
    (1..=64).contains(&value.len())
        && value.as_bytes()[0].is_ascii_alphanumeric()
        && value
            .bytes()
            .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || matches!(byte, b'-' | b'.'))
}

/// The template a pool builds for one image digest.
pub fn template_name(digest: &str) -> String {
    format!("lease-image-{}", &digest[..12])
}

fn invalid(reason: &str) -> Rejected {
    Rejected::new("invalid_image", reason, 400)
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub enum ImageRef {
    Name(String),
    Digest(String),
}

impl ImageRef {
    pub fn parse(value: &Value) -> Result<Option<Self>, Rejected> {
        match value {
            Value::Null => Ok(None),
            Value::String(text) => {
                if let Some(digest) = text.strip_prefix("sha256:") {
                    if sha256(digest) {
                        return Ok(Some(Self::Digest(digest.to_owned())));
                    }
                } else if image_name(text) {
                    return Ok(Some(Self::Name(text.clone())));
                }
                Err(invalid("Name an image or give sha256:<64 lowercase hex digits>."))
            }
            _ => Err(invalid("Name an image or give sha256:<64 lowercase hex digits>.")),
        }
    }
}

/// How a lease on the image becomes ready.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum Readiness {
    /// The image meets the SSH contract: cloud-init NoCloud first boot, the
    /// QEMU guest agent, the lease user reading the task key file, and
    /// inbound SSH allowed. Ready means SSH with the task key.
    Ssh,
    /// Anything else. It may be leased only with a console, and ready means
    /// the guest is running.
    Console,
}

impl Readiness {
    pub fn open(value: &str) -> Result<Self, Rejected> {
        match value {
            "ssh" => Ok(Self::Ssh),
            "console" => Ok(Self::Console),
            _ => Err(invalid("readiness is \"ssh\" or \"console\".")),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            Self::Ssh => "ssh",
            Self::Console => "console",
        }
    }

    /// A console-ready image cannot be reached any other way.
    pub fn admits(self, console: bool) -> Result<(), Rejected> {
        if self == Self::Console && !console {
            return Err(Rejected::new(
                "console_required",
                "This image does not meet the SSH contract; acquire it with a console.",
                422,
            ));
        }
        Ok(())
    }
}

#[derive(Clone, Debug, PartialEq)]
pub enum Source {
    Upload,
    Url(String),
}

#[derive(Clone, Debug, PartialEq)]
pub struct Registration {
    pub name: String,
    pub sha256: String,
    pub readiness: Readiness,
    pub display: String,
    pub source: Source,
    /// Signature and provenance details the owner attests. The allocator
    /// stores and returns them; it verifies only the SHA-256.
    pub provenance: Option<Value>,
}

impl Registration {
    pub fn parse(data: &Value) -> Result<Self, Rejected> {
        let object = data.as_object().ok_or_else(|| invalid("Provide a JSON object."))?;
        if let Some(key) = object
            .keys()
            .find(|key| !["name", "sha256", "readiness", "display", "url", "provenance"].contains(&key.as_str()))
        {
            return Err(invalid(&format!("Unknown image field {key:?}.")));
        }
        let name = data["name"]
            .as_str()
            .filter(|name| image_name(name))
            .ok_or_else(|| invalid("name is 1–64 lowercase letters, digits, '.' or '-'."))?;
        let digest = data["sha256"]
            .as_str()
            .filter(|digest| sha256(digest))
            .ok_or_else(|| invalid("sha256 is the image file's 64 lowercase hex digits."))?;
        let readiness = Readiness::open(data["readiness"].as_str().unwrap_or_default())?;
        let display = match &data["display"] {
            Value::Null => if readiness == Readiness::Ssh { "serial0" } else { "std" },
            Value::String(value) if matches!(value.as_str(), "serial0" | "std" | "virtio") => value,
            _ => return Err(invalid("display is serial0, std or virtio.")),
        }
        .to_owned();
        let source = match &data["url"] {
            Value::Null => Source::Upload,
            Value::String(url) => {
                let parsed = url::Url::parse(url).map_err(|_| invalid("url must be an https URL."))?;
                if parsed.scheme() != "https"
                    || parsed.host().is_none()
                    || !parsed.username().is_empty()
                    || parsed.password().is_some()
                    || url.len() > 2048
                {
                    return Err(invalid("url must be an https URL without credentials."));
                }
                Source::Url(url.clone())
            }
            _ => return Err(invalid("url must be an https URL.")),
        };
        let provenance = match &data["provenance"] {
            Value::Null => None,
            value @ Value::Object(_) if value.to_string().len() <= 2048 => Some(value.clone()),
            _ => return Err(invalid("provenance is a JSON object up to 2048 bytes.")),
        };
        Ok(Self {
            name: name.to_owned(),
            sha256: digest.to_owned(),
            readiness,
            display,
            source,
            provenance,
        })
    }
}

/// Bounds that keep one owner, and all owners together, from filling the
/// controller's image store or a host's template slots.
#[derive(Clone, Copy, Debug, PartialEq)]
pub struct Quota {
    pub store_bytes: u64,
    pub image_bytes: u64,
    pub owner_bytes: u64,
    pub owner_images: u64,
}

impl Quota {
    pub fn open(value: &Value) -> Result<Self, Rejected> {
        let number = |key: &str| {
            value[key]
                .as_u64()
                .filter(|number| *number > 0)
                .ok_or_else(|| Rejected::new("invalid_config", format!("images.{key} must be positive."), 500))
        };
        let quota = Self {
            store_bytes: number("max_store_bytes")?,
            image_bytes: number("max_image_bytes")?,
            owner_bytes: number("max_owner_bytes")?,
            owner_images: number("max_owner_images")?,
        };
        if quota.image_bytes > quota.owner_bytes || quota.owner_bytes > quota.store_bytes {
            return Err(Rejected::new(
                "invalid_config",
                "Image quotas must satisfy image ≤ owner ≤ store.",
                500,
            ));
        }
        Ok(quota)
    }

    /// The largest file this owner may add now, or a refusal with numbers.
    pub fn admit(&self, usage: &Usage, new_digest: bool) -> Result<u64, Rejected> {
        if usage.owner_images >= self.owner_images {
            return Err(Rejected::new(
                "image_quota_exceeded",
                format!(
                    "This owner has {} active images; the limit is {}. Retire one first.",
                    usage.owner_images, self.owner_images
                ),
                409,
            ));
        }
        if new_digest && usage.digests >= usage.template_slots {
            return Err(Rejected::new(
                "image_slots_exhausted",
                format!(
                    "Every pool holds {} image templates already; retire an image first.",
                    usage.template_slots
                ),
                409,
            ));
        }
        let owner_room = self.owner_bytes.saturating_sub(usage.owner_bytes);
        let store_room = self.store_bytes.saturating_sub(usage.store_bytes);
        let room = self.image_bytes.min(owner_room).min(store_room);
        if new_digest && room == 0 {
            return Err(Rejected::new(
                "image_quota_exceeded",
                format!(
                    "No image storage is left: this owner uses {} of {} bytes and the store {} of {}.",
                    usage.owner_bytes, self.owner_bytes, usage.store_bytes, self.store_bytes
                ),
                409,
            ));
        }
        Ok(room)
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Usage {
    pub owner_images: u64,
    pub owner_bytes: u64,
    pub store_bytes: u64,
    /// Digests that hold or need a template in every custom pool.
    pub digests: u64,
    pub template_slots: u64,
}

/// What garbage collection removes: templates and stored files of digests
/// that no active image names and no unreleased lease uses.
pub fn collectable(
    active: &BTreeSet<String>,
    leased: &BTreeSet<String>,
    held: &BTreeSet<String>,
) -> BTreeSet<String> {
    held.iter()
        .filter(|digest| !active.contains(*digest) && !leased.contains(*digest))
        .cloned()
        .collect()
}

/// The template pin a lease carries for its pool, validated against the
/// pool's template range.
pub fn template_pin(row: &Value, range: (u64, u64), max_disk_mib: i64) -> Result<Value, Rejected> {
    let digest = row["sha256"].as_str().filter(|digest| sha256(digest));
    let id = row["template_id"].as_str().and_then(|id| id.parse::<u64>().ok());
    let disk = row["disk_mib"].as_i64();
    let (Some(digest), Some(id), Some(disk)) = (digest, id, disk) else {
        return Err(invalid("The image template record is incomplete."));
    };
    let uuid = row["template_uuid"].as_str().and_then(|value| uuid::Uuid::parse_str(value).ok());
    if !(range.0..=range.1).contains(&id)
        || row["template_name"] != template_name(digest)
        || uuid.is_none()
        || disk <= 0
        || disk % 1024 != 0
        || disk > max_disk_mib
        || Readiness::open(row["readiness"].as_str().unwrap_or_default()).is_err()
    {
        return Err(invalid("The image template is outside the pool's image scope."));
    }
    Ok(json!({
        "sha256": digest,
        "template_id": id.to_string(),
        "template_name": row["template_name"],
        "template_uuid": row["template_uuid"],
        "disk_mib": disk,
        "readiness": row["readiness"],
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    const DIGEST: &str = "6708481da4fc80db56da1eb9a727a31da1f68b97a6c4a370843bcccb1f88767d";

    #[test]
    fn a_lease_names_an_image_or_its_digest() {
        assert_eq!(ImageRef::parse(&json!(null)).unwrap(), None);
        assert_eq!(ImageRef::parse(&json!("cachyos-desktop")).unwrap(), Some(ImageRef::Name("cachyos-desktop".into())));
        assert_eq!(
            ImageRef::parse(&json!(format!("sha256:{DIGEST}"))).unwrap(),
            Some(ImageRef::Digest(DIGEST.into()))
        );
        for bad in [json!("Upper"), json!("sha256:abc"), json!(""), json!(7), json!("a/b")] {
            assert_eq!(ImageRef::parse(&bad).unwrap_err().code(), "invalid_image", "{bad}");
        }
    }

    #[test]
    fn a_registration_pins_a_digest_and_states_its_readiness() {
        let parsed = Registration::parse(&json!({"name":"cachyos","sha256":DIGEST,"readiness":"ssh",
            "display":"virtio","provenance":{"iso_sha256":DIGEST}}))
        .unwrap();
        assert_eq!(parsed.readiness, Readiness::Ssh);
        assert_eq!(parsed.display, "virtio");
        assert_eq!(parsed.source, Source::Upload);
        let console = Registration::parse(&json!({"name":"raw","sha256":DIGEST,"readiness":"console",
            "url":"https://example.test/raw.zst"}))
        .unwrap();
        assert_eq!((console.display.as_str(), console.source), ("std", Source::Url("https://example.test/raw.zst".into())));
        for bad in [
            json!({"name":"x","sha256":"abc","readiness":"ssh"}),
            json!({"name":"x","sha256":DIGEST,"readiness":"maybe"}),
            json!({"name":"x","sha256":DIGEST,"readiness":"ssh","url":"http://example.test/x"}),
            json!({"name":"x","sha256":DIGEST,"readiness":"ssh","url":"https://u:p@example.test/x"}),
            json!({"name":"x","sha256":DIGEST,"readiness":"ssh","display":"qxl"}),
            json!({"name":"x","sha256":DIGEST,"readiness":"ssh","recipe":"y"}),
            json!({"name":"x","sha256":DIGEST,"readiness":"ssh","provenance":"signed"}),
        ] {
            assert_eq!(Registration::parse(&bad).unwrap_err().code(), "invalid_image", "{bad}");
        }
    }

    #[test]
    fn a_console_image_is_leased_only_with_a_console() {
        assert!(Readiness::Ssh.admits(false).is_ok());
        assert!(Readiness::Console.admits(true).is_ok());
        assert_eq!(Readiness::Console.admits(false).unwrap_err().code(), "console_required");
    }

    #[test]
    fn quotas_bound_each_owner_the_store_and_the_template_slots() {
        let quota = Quota { store_bytes: 100, image_bytes: 40, owner_bytes: 60, owner_images: 2 };
        let usage = Usage { owner_images: 1, owner_bytes: 30, store_bytes: 50, digests: 1, template_slots: 2 };
        assert_eq!(quota.admit(&usage, true).unwrap(), 30);
        assert_eq!(quota.admit(&Usage { owner_images: 2, ..usage }, true).unwrap_err().code(), "image_quota_exceeded");
        assert_eq!(quota.admit(&Usage { digests: 2, ..usage }, true).unwrap_err().code(), "image_slots_exhausted");
        // Another name for a digest already stored needs no new room.
        assert!(quota.admit(&Usage { digests: 2, owner_bytes: 60, ..usage }, false).is_ok());
        assert_eq!(quota.admit(&Usage { owner_bytes: 60, ..usage }, true).unwrap_err().code(), "image_quota_exceeded");
        assert_eq!(quota.admit(&Usage { store_bytes: 100, ..usage }, true).unwrap_err().code(), "image_quota_exceeded");
        assert!(Quota::open(&json!({"max_store_bytes":10,"max_image_bytes":20,"max_owner_bytes":10,"max_owner_images":1})).is_err());
    }

    #[test]
    fn only_digests_without_an_active_name_or_an_unreleased_lease_are_collected() {
        let set = |items: &[&str]| items.iter().map(|item| (*item).to_owned()).collect::<BTreeSet<_>>();
        assert_eq!(
            collectable(&set(&["a"]), &set(&["b"]), &set(&["a", "b", "c"])),
            set(&["c"])
        );
    }

    #[test]
    fn a_template_pin_must_lie_in_the_pool_image_range() {
        let row = json!({"sha256":DIGEST,"template_id":"3574","template_name":template_name(DIGEST),
            "template_uuid":"1a54c50a-baf8-4bee-93df-61ddfd64bae2","disk_mib":20480,"readiness":"ssh"});
        assert_eq!(template_pin(&row, (3574, 3575), 40960).unwrap()["template_id"], "3574");
        assert!(template_pin(&row, (3576, 3577), 40960).is_err());
        assert!(template_pin(&row, (3574, 3575), 10240).is_err());
        let mut renamed = row.clone();
        renamed["template_name"] = json!("lease-pool-template-wolverine");
        assert!(template_pin(&renamed, (3574, 3575), 40960).is_err());
    }
}
