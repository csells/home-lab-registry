//! Installs the versioned lease image on every host pool's template.
//!
//! The image is built once from the Debian recipe and kept beside the
//! allocator. Each host's pinned helper identity receives the compressed image
//! on stdin, checks its SHA-256 and rebuilds that host's template in place, so
//! every pool clones from the same image.

use std::{
    error::Error,
    fs::File,
    io::Read,
    path::Path,
    process::{Command, Stdio},
    time::Duration,
};

use serde_json::Value;
use ring::digest;
use wait_timeout::ChildExt;

fn file_sha256(path: &Path) -> Result<String, Box<dyn Error>> {
    let mut file = File::open(path)?;
    let mut context = digest::Context::new(&digest::SHA256);
    let mut buffer = vec![0; 1 << 20];
    loop {
        let read = file.read(&mut buffer)?;
        if read == 0 {
            break;
        }
        context.update(&buffer[..read]);
    }
    Ok(context.finish().as_ref().iter().map(|byte| format!("{byte:02x}")).collect())
}

/// The SSH command that reaches a pool's helper, with the image verb in place
/// of the inventory verb.
fn install_command(dynamic: &Value, sha256: &str, version: &str) -> Option<Vec<String>> {
    let mut command: Vec<String> = serde_json::from_value(dynamic["inventory_command"].clone()).ok()?;
    if command.pop().as_deref() != Some("inventory") {
        return None;
    }
    command.extend(["install-image".into(), sha256.into(), version.into()]);
    Some(command)
}

pub fn install_images(configuration: &Path) -> Result<Vec<String>, Box<dyn Error>> {
    let config: Value = serde_json::from_reader(File::open(configuration)?)?;
    let pools = config["host_pools"].as_object().cloned().unwrap_or_default();
    let mut results = Vec::new();
    for (name, pool) in pools {
        let dynamic = &pool["dynamic"];
        let Some(image) = dynamic.get("image") else {
            results.push(format!("{name}: no image configured"));
            continue;
        };
        let (Some(version), Some(sha256), Some(file)) = (
            image["version"].as_str(),
            image["sha256"].as_str(),
            image["file"].as_str(),
        ) else {
            return Err(format!("{name}: incomplete image configuration").into());
        };
        let path = Path::new(file);
        let actual = file_sha256(path)?;
        if actual != sha256 {
            return Err(format!("{name}: {file} does not match the configured SHA-256").into());
        }
        let command = install_command(dynamic, sha256, version)
            .ok_or_else(|| format!("{name}: the inventory command does not end in 'inventory'"))?;
        let (program, args) = command.split_first().ok_or("empty command")?;
        let mut child = Command::new(program)
            .args(args)
            .stdin(Stdio::from(File::open(path)?))
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()?;
        let status = child
            .wait_timeout(Duration::from_secs(3600))?
            .ok_or_else(|| format!("{name}: image install timed out"))?;
        let mut out = String::new();
        child.stdout.take().map(|mut s| s.read_to_string(&mut out));
        let mut err = String::new();
        child.stderr.take().map(|mut s| s.read_to_string(&mut err));
        if !status.success() {
            return Err(format!("{name}: image install failed: {}", err.trim()).into());
        }
        results.push(format!("{name}: {}", out.trim()));
    }
    Ok(results)
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn the_install_verb_replaces_only_a_trailing_inventory_verb() {
        let dynamic = json!({"inventory_command":["ssh","-i","key","pool@host","inventory"]});
        assert_eq!(
            install_command(&dynamic, "ab", "v2").unwrap(),
            ["ssh", "-i", "key", "pool@host", "install-image", "ab", "v2"]
        );
        assert!(install_command(&json!({"inventory_command":["ssh","read-dynamic"]}), "ab", "v2").is_none());
    }
}
