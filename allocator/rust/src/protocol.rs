use base64::{Engine, engine::general_purpose::STANDARD};
use serde_json::Value;

use crate::Rejected;

pub(crate) const LINUX: &str = "debian13-amd64";
pub(crate) const APPLE: &str = "macos-xcode-arm64";

pub(crate) fn public_key(value: &Value) -> Result<String, Rejected> {
    let approved = || {
        Rejected::new(
            "invalid_ssh_key",
            "Provide one OpenSSH Ed25519 public key.",
            400,
        )
    };
    let value = value
        .as_str()
        .filter(|value| value.chars().count() <= 1024 && value.trim().lines().count() == 1)
        .ok_or_else(approved)?;
    let parts: Vec<_> = value.split_whitespace().collect();
    // ssh-keygen ends every public key with a comment; only the key is kept.
    if let ["ssh-ed25519", body, ..] = parts.as_slice() {
        let public = STANDARD.decode(body).ok().filter(|decoded| {
            const SIGNATURE: &[u8] = b"\0\0\0\x0bssh-ed25519\0\0\0 ";
            decoded.len() == SIGNATURE.len() + 32 && decoded.starts_with(SIGNATURE)
        });
        if let Some(public) = public {
            return Ok(format!("ssh-ed25519 {}", STANDARD.encode(public)));
        }
    }
    Err(approved())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn a_public_key_file_is_accepted_as_ssh_keygen_writes_it() {
        let mut wire = b"\0\0\0\x0bssh-ed25519\0\0\0 ".to_vec();
        wire.extend([7u8; 32]);
        let bare = format!("ssh-ed25519 {}", STANDARD.encode(wire));
        for given in [
            bare.clone(),
            format!("{bare} agent@host\n"),
            format!("{bare} two words"),
        ] {
            assert_eq!(public_key(&json!(given)).unwrap(), bare);
        }
        for refused in [
            format!("{bare}\n{bare}"),
            format!("command=\"x\" {bare}"),
            "ssh-rsa AAAA".into(),
        ] {
            assert_eq!(
                public_key(&json!(refused)).unwrap_err().code(),
                "invalid_ssh_key"
            );
        }
    }
}
