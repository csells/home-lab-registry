//! The controller's registry of owner-supplied custom images: registration,
//! verified storage, per-pool templates, retirement and garbage collection.
//! Long work (downloads, template builds) runs in `run_image_job` without
//! the controller lock; the ledger records each step before and after it.

use std::{
    collections::{BTreeMap, BTreeSet},
    fs,
    io::Read,
    path::{Path, PathBuf},
    time::Duration,
};

use ring::digest;
use rusqlite::{OptionalExtension, params};
use serde_json::{Value, json};

use super::{Controller, now};
use crate::{
    Provider, Rejected,
    custom_images::{
        IMAGE_RECIPE, ImageRef, Readiness, Registration, Source, collectable, template_room,
    },
    rows::{sqlite_json, stored},
};

pub(crate) struct ImageStore {
    directory: PathBuf,
    // Keep the validated mount alive for every job, including queued uploads.
    _mount: fs::File,
    fetch_ca: Option<Vec<u8>>,
    /// The fewest template IDs any custom-image pool has.
    template_slots: u64,
    /// When each pool's templates were last compared with the ledger.
    reconciled: BTreeMap<String, std::time::Instant>,
}

impl ImageStore {
    fn pin_directory(path: &Path) -> Result<(fs::File, PathBuf), Rejected> {
        use std::os::fd::AsRawFd;
        use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
        let failed = || Rejected::new(
            "image_mount_unavailable",
            "Mount the separate image filesystem and provision images.directory before starting.",
            503,
        );
        let dir = fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_DIRECTORY | libc::O_NOFOLLOW)
            .open(path)
            .map_err(|_| failed())?;
        let device = dir.metadata().map_err(|_| failed())?.dev();
        if device == fs::metadata("/").map_err(|_| failed())?.dev() {
            return Err(failed());
        }
        // The Linux allocator opens all files through this descriptor. A lazy
        // unmount or replacement can never redirect a later write to root.
        let pinned = PathBuf::from(format!("/proc/self/fd/{}", dir.as_raw_fd()));
        if fs::read_link(&pinned).map_err(|_| failed())? != path {
            return Err(failed());
        }
        Ok((dir, pinned))
    }

    pub(crate) fn open(private: &Value) -> Result<Option<Self>, Rejected> {
        let settings = &private["images"];
        if settings.is_null() {
            return Ok(None);
        }
        let invalid = |reason: &str| Rejected::new("configuration_invalid", reason, 503);
        let directory = settings["directory"]
            .as_str()
            .filter(|path| Path::new(path).is_absolute())
            .ok_or_else(|| invalid("images.directory must be an absolute path."))?;
        let (mount, directory) = Self::pin_directory(Path::new(directory))?;
        let fetch_ca = match settings["fetch_ca_file"].as_str() {
            None => None,
            Some(path) => Some(fs::read(path).map_err(|_| invalid("images.fetch_ca_file is unreadable."))?),
        };
        let template_slots = private["host_pools"]
            .as_object()
            .into_iter()
            .flat_map(|pools| pools.values())
            .filter_map(|pool| pool["dynamic"]["custom_images"]["templates"].as_u64())
            .min()
            .ok_or_else(|| invalid("images needs at least one host pool with custom_images."))?;
        Ok(Some(Self {
            directory,
            _mount: mount,
            fetch_ca,
            template_slots,
            reconciled: BTreeMap::new(),
        }))
    }

    /// Called once under the exclusive ledger lock, before starting either
    /// writer. Only this allocator's private, registered transfer names are
    /// recoverable. Leave links, foreign owners and unknown digests alone.
    pub(super) fn recover(&self, db: &rusqlite::Connection) -> Result<(), Rejected> {
        use std::os::unix::fs::MetadataExt;
        let failed = |_| store_unavailable();
        for entry in fs::read_dir(&self.directory).map_err(failed)? {
            let entry = entry.map_err(failed)?;
            let name = entry.file_name();
            let Some((digest, nonce)) = name
                .to_str()
                .and_then(|s| s.strip_prefix('.'))
                .and_then(|s| s.strip_suffix(".part"))
                .and_then(|s| s.split_once('.'))
            else {
                continue;
            };
            if !crate::tokens::hex(digest, 64)
                || !crate::tokens::hex(nonce, 32)
                || !uuid::Uuid::parse_str(nonce).is_ok_and(|id| {
                    id.get_version_num() == 4 && id.get_variant() == uuid::Variant::RFC4122
                })
            {
                continue;
            }
            let meta = fs::symlink_metadata(entry.path()).map_err(failed)?;
            if meta.is_file()
                && meta.nlink() == 1
                && meta.uid() == unsafe { libc::geteuid() }
                && db
                    .query_row(
                        "SELECT 1 FROM custom_image WHERE sha256=? LIMIT 1",
                        [digest],
                        |_| Ok(()),
                    )
                    .optional()?
                    .is_some()
            {
                fs::remove_file(entry.path()).map_err(failed)?;
            }
        }
        Ok(())
    }

    /// A crash after the durable rename but before the SQLite commit can
    /// leave a complete file. Verify its content and ownership without
    /// allocating another copy or touching any unregistered path.
    fn unrecorded_blobs(&self, db: &rusqlite::Connection) -> Result<Vec<(String, u64)>, Rejected> {
        use std::os::unix::fs::{MetadataExt, OpenOptionsExt};
        let mut query = db.prepare("SELECT DISTINCT sha256 FROM custom_image EXCEPT SELECT sha256 FROM image_blob")?;
        let mut verified = Vec::new();
        let mut buffer = vec![0; 1 << 20];
        for row in query.query_map([], |row| row.get::<_, String>(0))? {
            let sha = row?;
            if !crate::custom_images::sha256(&sha) { return Err(store_unavailable()); }
            let path = self.blob(&sha);
            let meta = match fs::symlink_metadata(&path) {
                Ok(meta) => meta,
                Err(error) if error.kind() == std::io::ErrorKind::NotFound => continue,
                Err(_) => return Err(store_unavailable()),
            };
            if !meta.is_file() || meta.nlink() != 1 || meta.uid() != unsafe { libc::geteuid() } {
                continue;
            }
            let mut reader = fs::OpenOptions::new().read(true).custom_flags(libc::O_NOFOLLOW)
                .open(&path).map_err(|_| store_unavailable())?;
            let opened = reader.metadata().map_err(|_| store_unavailable())?;
            if (opened.dev(), opened.ino()) != (meta.dev(), meta.ino()) { return Err(store_unavailable()); }
            let mut context = digest::Context::new(&digest::SHA256);
            let mut size = 0_u64;
            loop {
                let count = reader.read(&mut buffer).map_err(|_| store_unavailable())?;
                if count == 0 { break; }
                size += count as u64;
                context.update(&buffer[..count]);
            }
            if size > 0 && size == meta.len() && hex(context.finish().as_ref()) == sha {
                verified.push((sha, size));
            } else {
                tracing::warn!("Unrecorded image does not match its registration. Preserved for reconciliation.");
            }
        }
        Ok(verified)
    }

    fn blob(&self, digest: &str) -> PathBuf {
        self.directory.join(format!("{digest}.raw.zst"))
    }

    fn part(&self, digest: &str) -> PathBuf {
        self.directory.join(format!(".{digest}.{}.part", uuid::Uuid::new_v4().simple()))
    }
}

/// One unit of image work, chosen under the controller lock and run without it.
#[derive(Debug)]
pub enum ImageJob {
    Fetch {
        owner: String,
        name: String,
        digest: String,
        url: String,
        limit: u64,
        part: PathBuf,
    },
    Install {
        digest: String,
        pool: String,
        slot: String,
        path: PathBuf,
        display: String,
        budget: i64,
        held: i64,
    },
    Remove {
        digest: String,
        pool: String,
        slot: String,
    },
    Delete {
        digest: String,
        path: PathBuf,
    },
    /// Removes templates a pool holds that the ledger never recorded (a
    /// build whose reply was lost) and that nothing needs.
    Reconcile {
        pool: String,
        slot: String,
        keep: BTreeSet<String>,
    },
}

pub enum ImageOutcome {
    Fetched { size: u64, digest: String },
    Installed(Value),
    Done,
    Failed(Rejected),
}

fn unknown_image() -> Rejected {
    Rejected::new("unknown_image", "No such image is registered for this task.", 404)
}

fn store_unavailable() -> Rejected {
    Rejected::new("images_unavailable", "This allocator has no custom image store.", 503)
}

pub(crate) fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|byte| format!("{byte:02x}")).collect()
}

/// Own a newly created path across await points. A cancelled transfer
/// drops this guard. A successful transfer moves the file into the store.
pub(crate) struct Partial(pub(crate) Option<PathBuf>);

impl Drop for Partial {
    fn drop(&mut self) {
        if let Some(path) = &self.0 {
            let _ = fs::remove_file(path);
        }
    }
}

/// Copies at most `limit` bytes from `input` to a new file at `part`,
/// returning the size and SHA-256. A longer input is refused and removed.
pub(crate) fn store_stream(
    mut input: impl Read,
    part: &Path,
    limit: u64,
) -> Result<(u64, String), Rejected> {
    let failed = || Rejected::new("image_store_failed", "The image could not be stored.", 503);
    let mut output = fs::File::create_new(part).map_err(|_| failed())?;
    let mut transfer = Partial(Some(part.to_owned()));
    let mut context = digest::Context::new(&digest::SHA256);
    let mut buffer = vec![0; 1 << 20];
    let mut size = 0u64;
    loop {
        let read = match input.read(&mut buffer) {
            Ok(read) => read,
            Err(_) => {
                return Err(Rejected::new(
                    "image_fetch_failed",
                    "The image download stopped early.",
                    502,
                ));
            }
        };
        if read == 0 {
            break;
        }
        size += read as u64;
        if size > limit {
            return Err(Rejected::new(
                "image_storage_exhausted",
                format!("The image is larger than the {limit} bytes available in the image store."),
                413,
            ));
        }
        context.update(&buffer[..read]);
        crate::capacity::write_image_chunk(&mut output, part, &buffer[..read])?;
    }
    output.sync_all().map_err(|_| failed())?;
    // The job owns the synced file until finish_image_job accepts it.
    transfer.0 = None;
    Ok((size, hex(context.finish().as_ref())))
}

/// Runs one job without the controller lock.
pub fn run_image_job(job: &ImageJob, provider: &Provider, fetch_ca: Option<&[u8]>) -> ImageOutcome {
    match job {
        ImageJob::Fetch { url, limit, part, .. } => match fetch(url, *limit, part, fetch_ca) {
            Ok((size, digest)) => ImageOutcome::Fetched { size, digest },
            Err(error) => ImageOutcome::Failed(error),
        },
        ImageJob::Install { digest, slot, path, display, budget, held, .. } => match provider.call(json!({
            "action":"custom-install","slot_id":slot,"budget":budget,"held":held,"sha256":digest,"path":path,"display":display})) {
            Ok(template) => ImageOutcome::Installed(template),
            Err(error) => ImageOutcome::Failed(error),
        },
        ImageJob::Remove { digest, slot, .. } => {
            match provider.call(json!({"action":"custom-remove","slot_id":slot,"sha256":digest})) {
                Ok(_) => ImageOutcome::Done,
                Err(error) => ImageOutcome::Failed(error),
            }
        }
        ImageJob::Reconcile { slot, keep, .. } => {
            let listed = match provider.call(json!({"action":"custom-list","slot_id":slot})) {
                Ok(listed) => listed,
                Err(error) => return ImageOutcome::Failed(error),
            };
            for template in listed.as_array().into_iter().flatten() {
                let Some(digest) = template["sha256"].as_str() else { continue };
                if keep.contains(digest) {
                    continue;
                }
                tracing::warn!(template = template["template_id"].as_str(), "Removing an unrecorded image template");
                if let Err(error) = provider.call(json!({"action":"custom-remove","slot_id":slot,"sha256":digest})) {
                    return ImageOutcome::Failed(error);
                }
            }
            ImageOutcome::Done
        }
        ImageJob::Delete { path, .. } => match fs::remove_file(path) {
            Ok(()) => ImageOutcome::Done,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => ImageOutcome::Done,
            Err(_) => ImageOutcome::Failed(Rejected::new("image_store_failed", "The image file could not be removed.", 503)),
        },
    }
}

fn fetch(url: &str, limit: u64, part: &Path, ca: Option<&[u8]>) -> Result<(u64, String), Rejected> {
    use reqwest::{blocking::Client, redirect};
    let failed = || Rejected::new("image_fetch_failed", "The image URL could not be read over HTTPS.", 502);
    let mut builder = Client::builder()
        .tls_backend_native()
        .https_only(true)
        .redirect(redirect::Policy::limited(3))
        .connect_timeout(Duration::from_secs(20))
        .timeout(Duration::from_secs(3600));
    if let Some(pem) = ca {
        for certificate in reqwest::Certificate::from_pem_bundle(pem).map_err(|_| failed())? {
            builder = builder.add_root_certificate(certificate);
        }
    }
    let response = builder
        .build()
        .map_err(|_| failed())?
        .get(url)
        .send()
        .map_err(|_| failed())?;
    if !response.status().is_success() {
        return Err(failed());
    }
    if response
        .content_length()
        .is_some_and(|length| length > limit)
    {
        return Err(Rejected::new(
            "image_storage_exhausted",
            format!("The image is larger than the {limit} bytes available in the image store."),
            413,
        ));
    }
    store_stream(response, part, limit)
}

impl Controller {
    fn store(&self) -> Result<&ImageStore, Rejected> {
        self.images.as_ref().ok_or_else(store_unavailable)
    }

    pub fn provider_handle(&self) -> Provider {
        self.provider.clone()
    }

    pub fn fetch_ca(&self) -> Option<Vec<u8>> {
        self.images.as_ref().and_then(|store| store.fetch_ca.clone())
    }

    /// Each custom-image pool and one of its slots, through which its helper
    /// is reached.
    fn custom_pools(&self) -> BTreeMap<String, String> {
        let mut pools = BTreeMap::new();
        for (id, slot) in &self.slots {
            if slot.recipe == IMAGE_RECIPE
                && let Some(pool) = &slot.pool
            {
                pools.entry(pool.clone()).or_insert_with(|| id.clone());
            }
        }
        pools
    }

    fn active_digests(&self) -> Result<BTreeSet<String>, Rejected> {
        let mut query = self.database().prepare(
            "SELECT DISTINCT sha256 FROM custom_image WHERE retired_at IS NULL AND state!='failed'",
        )?;
        let digests = query.query_map([], |row| row.get(0))?.collect::<Result<_, _>>()?;
        Ok(digests)
    }

    fn leased_digests(&self) -> Result<BTreeSet<String>, Rejected> {
        let mut query = self
            .database()
            .prepare("SELECT image_template FROM lease WHERE phase!='released' AND image_template IS NOT NULL")?;
        let rows = query.query_map([], |row| row.get::<_, String>(0))?.collect::<Result<Vec<_>, _>>()?;
        Ok(rows
            .iter()
            .filter_map(|text| serde_json::from_str::<Value>(text).ok())
            .filter_map(|pin| pin["sha256"].as_str().map(str::to_owned))
            .collect())
    }

    fn template_count(&self) -> Result<u64, Rejected> {
        let db = self.database();
        let mut held = self.active_digests()?;
        let mut query = db.prepare("SELECT DISTINCT sha256 FROM image_template")?;
        for digest in query.query_map([], |row| row.get::<_, String>(0))? {
            held.insert(digest?);
        }
        Ok(held.len() as u64)
    }

    fn image_row(&self, owner: &str, name: &str) -> Result<Value, Rejected> {
        self.database()
            .query_row(
                "SELECT * FROM custom_image WHERE owner=? AND name=?",
                [owner, name],
                sqlite_json,
            )
            .optional()?
            .ok_or_else(unknown_image)
    }

    fn describe_image(&self, row: &Value) -> Result<Value, Rejected> {
        let digest = row["sha256"].as_str().unwrap_or_default();
        let size: Option<i64> = self
            .database()
            .query_row("SELECT size FROM image_blob WHERE sha256=?", [digest], |r| r.get(0))
            .optional()?;
        let mut query = self
            .database()
            .prepare("SELECT pool,template_id,disk_mib,state FROM image_template WHERE sha256=?")?;
        let templates = query
            .query_map([digest], sqlite_json)?
            .collect::<Result<Vec<_>, _>>()?;
        Ok(json!({
            "name": row["name"], "sha256": digest, "readiness": row["readiness"],
            "display": row["display"], "url": row["url"], "provenance": stored(&row["provenance"])?,
            "state": row["state"], "error": row["error"], "created_at": row["created_at"],
            "retired_at": row["retired_at"], "size": size, "templates": templates,
        }))
    }

    pub fn register_image(&mut self, owner: &str, data: &Value) -> Result<Value, Rejected> {
        let registration = Registration::parse(data)?;
        self.store()?;
        if let Ok(existing) = self.image_row(owner, &registration.name)
            && existing["retired_at"].is_null()
            && existing["state"] != "failed"
        {
            let same = existing["sha256"] == registration.sha256
                && existing["readiness"] == registration.readiness.as_str()
                && existing["display"] == registration.display;
            if same {
                return self.describe_image(&existing);
            }
            return Err(Rejected::new(
                "image_name_in_use",
                "This name already holds another image. Retire it or choose another name.",
                409,
            ));
        }
        let stored_blob: bool = self
            .database()
            .query_row("SELECT 1 FROM image_blob WHERE sha256=?", [&registration.sha256], |_| Ok(()))
            .optional()?
            .is_some();
        let new_digest = !self.active_digests()?.contains(&registration.sha256)
            && self
                .database()
                .query_row(
                    "SELECT 1 FROM image_template WHERE sha256=? LIMIT 1",
                    [&registration.sha256],
                    |_| Ok(()),
                )
                .optional()?
                .is_none();
        template_room(
            self.template_count()?,
            self.store()?.template_slots,
            new_digest,
        )?;
        if !stored_blob {
            self.upload_allowance()?;
        }
        let (state, url) = match (&registration.source, stored_blob) {
            (_, true) => ("installing", None),
            (Source::Url(url), false) => ("fetching", Some(url.clone())),
            (Source::Upload, false) => ("awaiting-upload", None),
        };
        let provenance = registration.provenance.as_ref().map(Value::to_string);
        self.ledger.verify()?;
        self.ledger.mutate(|tx| {
            tx.execute(
                "INSERT OR REPLACE INTO custom_image (owner,name,sha256,readiness,display,url,provenance,state,
                 error,created_at,retired_at) VALUES (?,?,?,?,?,?,?,?,NULL,?,NULL)",
                params![owner, registration.name, registration.sha256, registration.readiness.as_str(),
                    registration.display, url, provenance, state, now()],
            )?;
            Ok(())
        })?;
        let row = self.image_row(owner, &registration.name)?;
        self.describe_image(&row)
    }

    pub fn images(&self, owner: &str) -> Result<Value, Rejected> {
        let mut query = self
            .database()
            .prepare("SELECT * FROM custom_image WHERE owner=? ORDER BY retired_at IS NOT NULL, name")?;
        let rows = query.query_map([owner], sqlite_json)?.collect::<Result<Vec<_>, _>>()?;
        let images = rows.iter().map(|row| self.describe_image(row)).collect::<Result<Vec<_>, _>>()?;
        Ok(json!({"images": images}))
    }

    pub fn image(&self, owner: &str, name: &str) -> Result<Value, Rejected> {
        let row = self.image_row(owner, name)?;
        let mut image = self.describe_image(&row)?;
        // An owner about to upload learns how many bytes it may send, so a
        // refusal comes before the transfer rather than cutting it off.
        if row["state"] == "awaiting-upload" && row["retired_at"].is_null() {
            image["upload_limit"] = json!(self.upload_allowance()?);
        }
        Ok(image)
    }

    fn upload_allowance(&self) -> Result<u64, Rejected> {
        crate::capacity::image_room(&self.store()?.directory)
    }

    /// Stops new leases of the image. Its template and file are deleted once
    /// no other active name holds the digest and no unreleased lease uses it.
    pub fn retire_image(&mut self, owner: &str, name: &str) -> Result<Value, Rejected> {
        self.image_row(owner, name)?;
        self.ledger.verify()?;
        self.ledger.mutate(|tx| {
            tx.execute(
                "UPDATE custom_image SET retired_at=coalesce(retired_at,?),state='retired' WHERE owner=? AND name=?",
                params![now(), owner, name],
            )?;
            Ok(())
        })?;
        self.image(owner, name)
    }

    /// Where an upload streams and how many bytes it may hold.
    pub fn begin_upload(&mut self, owner: &str, name: &str) -> Result<(PathBuf, u64, String), Rejected> {
        let row = self.image_row(owner, name)?;
        if row["state"] != "awaiting-upload" || !row["retired_at"].is_null() {
            return Err(Rejected::new(
                "image_upload_unexpected",
                "This image is not waiting for an upload.",
                409,
            ));
        }
        let digest = row["sha256"].as_str().unwrap_or_default().to_owned();
        let limit = self.upload_allowance()?;
        Ok((self.store()?.part(&digest), limit, digest))
    }

    /// Accepts a completed upload whose SHA-256 matches its registration.
    pub fn finish_upload(
        &mut self,
        owner: &str,
        name: &str,
        part: &Path,
        size: u64,
        actual: &str,
    ) -> Result<Value, Rejected> {
        let row = self.image_row(owner, name)?;
        let digest = row["sha256"].as_str().unwrap_or_default().to_owned();
        if actual != digest {
            let _ = fs::remove_file(part);
            return Err(Rejected::new(
                "image_digest_mismatch",
                format!("The uploaded file's SHA-256 is {actual}, not the registered {digest}. Nothing was stored."),
                422,
            ));
        }
        self.accept_blob(&digest, part, size)?;
        self.image(owner, name)
    }

    fn accept_blob(&mut self, digest: &str, part: &Path, size: u64) -> Result<(), Rejected> {
        let path = self.store()?.blob(digest);
        fs::rename(part, &path)
            .map_err(|_| Rejected::new("image_store_failed", "The image could not be stored.", 503))?;
        fs::File::open(&self.store()?.directory).and_then(|dir| dir.sync_all())
            .map_err(|_| store_unavailable())?;
        self.record_blob(digest, size)
    }

    pub(super) fn recover_transfers(&mut self) -> Result<(), Rejected> {
        let Some(store) = &self.images else { return Ok(()); };
        store.recover(self.database())?;
        for (sha, size) in store.unrecorded_blobs(self.database())? {
            self.record_blob(&sha, size)?;
        }
        Ok(())
    }

    fn record_blob(&mut self, digest: &str, size: u64) -> Result<(), Rejected> {
        self.ledger.verify()?;
        self.ledger.mutate(|tx| {
            tx.execute(
                "INSERT OR REPLACE INTO image_blob (sha256,size,stored_at) VALUES (?,?,?)",
                params![digest, size as i64, now()],
            )?;
            tx.execute(
                "UPDATE custom_image SET state='installing',error=NULL WHERE sha256=? AND retired_at IS NULL
                 AND state IN ('awaiting-upload','fetching')",
                [digest],
            )?;
            Ok(())
        })
    }

    /// The next piece of image work, recorded before it starts.
    pub fn next_image_job(&mut self) -> Result<Option<ImageJob>, Rejected> {
        let Some(store) = &self.images else {
            return Ok(None);
        };
        let directory = store.directory.clone();
        let pools = self.custom_pools();
        // An interrupted helper can outlive its SSH connection. Only an
        // authenticated inventory under the host import lock can release
        // the witnessed intent. The normal pass adopts an existing digest.
        let pending: Option<(String, String, String)> = self
            .database()
            .query_row(
                "SELECT node,pool,sha256 FROM image_import LIMIT 1",
                [],
                |row| Ok((row.get(0)?, row.get(1)?, row.get(2)?)),
            )
            .optional()?;
        if let Some((node, pool, digest)) = pending {
            let slot = pools.get(&pool).ok_or_else(store_unavailable)?;
            if self.slots[slot].node != node {
                return Err(store_unavailable());
            }
            let report = self
                .provider
                .call(json!({"action":"custom-fence","slot_id":slot,"sha256":digest}))?;
            report.as_array().ok_or_else(store_unavailable)?;
            self.ledger.verify()?;
            self.ledger.mutate(|tx| {
                tx.execute(
                    "DELETE FROM image_import WHERE node=? AND pool=? AND sha256=?",
                    params![node, pool, digest],
                )?;
                Ok(())
            })?;
        }
        // 1. Downloads.
        let fetch: Option<Value> = self
            .database()
            .query_row(
                "SELECT * FROM custom_image WHERE state='fetching' AND retired_at IS NULL ORDER BY created_at LIMIT 1",
                [],
                sqlite_json,
            )
            .optional()?;
        if let Some(row) = fetch {
            let owner = row["owner"].as_str().unwrap_or_default().to_owned();
            let digest = row["sha256"].as_str().unwrap_or_default().to_owned();
            match self.upload_allowance() {
                Ok(limit) => {
                    return Ok(Some(ImageJob::Fetch {
                        owner,
                        name: row["name"].as_str().unwrap_or_default().to_owned(),
                        part: self.store()?.part(&digest),
                        digest,
                        url: row["url"].as_str().unwrap_or_default().to_owned(),
                        limit,
                    }));
                }
                Err(error) => {
                    self.fail_image(&owner, row["name"].as_str().unwrap_or_default(), &error)?;
                    return Ok(None);
                }
            }
        }
        // 2. Templates for stored, active digests.
        let active = self.active_digests()?;
        for digest in &active {
            let stored_blob: bool = self
                .database()
                .query_row("SELECT 1 FROM image_blob WHERE sha256=?", [digest], |_| Ok(()))
                .optional()?
                .is_some();
            if !stored_blob {
                continue;
            }
            let display: String = self.database().query_row(
                "SELECT display FROM custom_image WHERE sha256=? AND retired_at IS NULL AND state!='failed'
                 ORDER BY created_at LIMIT 1",
                [digest],
                |row| row.get(0),
            )?;
            let mut complete = true;
            for (pool, slot) in &pools {
                let state: Option<String> = self
                    .database()
                    .query_row(
                        "SELECT state FROM image_template WHERE sha256=? AND pool=?",
                        [digest, pool],
                        |row| row.get(0),
                    )
                    .optional()?;
                match state.as_deref() {
                    Some("ready") => {}
                    // A removal in flight finishes before the template is rebuilt.
                    Some(_) => complete = false,
                    None => {
                        // Reconcile any earlier intent first, even if its local
                        // feeder is still being reaped. Defer a new install
                        // before claiming it so its registration stays active
                        // and its blob cannot be collected as a failed job.
                        return crate::image_process::prepare_install(|| -> Result<_, Rejected> {
                            // Snapshot the remaining physical budget under the same
                            // controller lock as acquire, grow and reservations.
                            let observed = self.provider.call(json!({"action":"image-budget","slot_id":slot,
                                "reservations":self.totals(slot)?, "host_leases":self.host_leases(slot)?}))?;
                            let budget = observed["disk_mib"]
                                .as_i64()
                                .and_then(|mib| mib.checked_mul(crate::capacity::MIB))
                                .ok_or_else(store_unavailable)?;
                            let held = observed["held_bytes"]
                                .as_i64()
                                .filter(|n| *n >= 0)
                                .ok_or_else(store_unavailable)?;
                            let node = &self.slots[slot].node;
                            self.ledger.verify()?;
                            self.ledger.mutate(|tx| {
                                tx.execute(
                                    "INSERT INTO image_import(node,pool,sha256) VALUES(?,?,?)",
                                    params![node, pool, digest],
                                )?;
                                Ok(())
                            })?;
                            Ok(ImageJob::Install {
                                budget,
                                held,
                                digest: digest.clone(),
                                pool: pool.clone(),
                                slot: slot.clone(),
                                path: directory.join(format!("{digest}.raw.zst")),
                                display,
                            })
                        })
                        .map_err(|_| store_unavailable())?
                        .transpose();
                    }
                }
            }
            if complete {
                self.ledger.mutate(|tx| {
                    tx.execute(
                        "UPDATE custom_image SET state='ready' WHERE sha256=? AND state='installing' AND retired_at IS NULL",
                        [digest],
                    )?;
                    Ok(())
                })?;
            }
        }
        // 3. Garbage: digests no active name or unreleased lease needs.
        let leased = self.leased_digests()?;
        let mut held = BTreeSet::new();
        {
            let mut query = self.database().prepare("SELECT sha256 FROM image_blob UNION SELECT sha256 FROM image_template")?;
            for digest in query.query_map([], |row| row.get::<_, String>(0))? {
                held.insert(digest?);
            }
        }
        for digest in collectable(&active, &leased, &held) {
            let template: Option<(String, String)> = self
                .database()
                .query_row(
                    "SELECT pool,state FROM image_template WHERE sha256=? ORDER BY state='removing' DESC LIMIT 1",
                    [&digest],
                    |row| Ok((row.get(0)?, row.get(1)?)),
                )
                .optional()?;
            if let Some((pool, _)) = template {
                let Some(slot) = pools.get(&pool).cloned() else {
                    continue;
                };
                self.ledger.verify()?;
                self.ledger.mutate(|tx| {
                    tx.execute(
                        "UPDATE image_template SET state='removing' WHERE sha256=? AND pool=?",
                        [&digest, &pool],
                    )?;
                    Ok(())
                })?;
                return Ok(Some(ImageJob::Remove { digest, pool, slot }));
            }
            return Ok(Some(ImageJob::Delete {
                path: directory.join(format!("{digest}.raw.zst")),
                digest,
            }));
        }
        // 4. Now and then, templates the ledger does not know about.
        let mut keep = active.clone();
        keep.extend(leased);
        {
            let mut query = self.database().prepare("SELECT sha256 FROM image_template")?;
            for digest in query.query_map([], |row| row.get::<_, String>(0))? {
                keep.insert(digest?);
            }
        }
        let store = self.images.as_mut().ok_or_else(store_unavailable)?;
        for (pool, slot) in pools {
            let due = store
                .reconciled
                .get(&pool)
                .is_none_or(|last| last.elapsed() >= Duration::from_secs(600));
            if due {
                store.reconciled.insert(pool.clone(), std::time::Instant::now());
                return Ok(Some(ImageJob::Reconcile { pool, slot, keep }));
            }
        }
        Ok(None)
    }

    fn fail_image(&mut self, owner: &str, name: &str, error: &Rejected) -> Result<(), Rejected> {
        let detail = format!("{}: {}", error.code(), error.reason());
        self.ledger.mutate(|tx| {
            tx.execute(
                "UPDATE custom_image SET state='failed',error=? WHERE owner=? AND name=? AND retired_at IS NULL",
                params![detail, owner, name],
            )?;
            Ok(())
        })
    }

    pub fn finish_image_job(&mut self, job: ImageJob, outcome: ImageOutcome) -> Result<(), Rejected> {
        self.ledger.verify()?;
        match (job, outcome) {
            (ImageJob::Fetch { owner, name, digest, part, .. }, ImageOutcome::Fetched { size, digest: actual }) => {
                if actual == digest {
                    self.accept_blob(&digest, &part, size)
                } else {
                    let _ = fs::remove_file(&part);
                    self.fail_image(
                        &owner,
                        &name,
                        &Rejected::new(
                            "image_digest_mismatch",
                            format!("The downloaded file's SHA-256 is {actual}, not the registered {digest}. Nothing was stored."),
                            422,
                        ),
                    )
                }
            }
            (ImageJob::Fetch { owner, name, part, .. }, ImageOutcome::Failed(error)) => {
                let _ = fs::remove_file(&part);
                self.fail_image(&owner, &name, &error)
            }
            (ImageJob::Install { digest, pool, .. }, ImageOutcome::Installed(template)) => self.ledger.mutate(|tx| {
                tx.execute("DELETE FROM image_import WHERE pool=? AND sha256=?", [&pool, &digest])?;
                tx.execute(
                    "INSERT OR REPLACE INTO image_template (sha256,pool,template_id,template_name,template_uuid,disk_mib,state)
                     VALUES (?,?,?,?,?,?,'ready')",
                    params![digest, pool, template["template_id"].as_str(), template["template_name"].as_str(),
                        template["template_uuid"].as_str(), template["disk_mib"].as_i64()],
                )?;
                Ok(())
            }),
            (ImageJob::Install { digest, .. }, ImageOutcome::Failed(error)) => {
                let detail = format!("{}: {}", error.code(), error.reason());
                self.ledger.mutate(|tx| {
                    tx.execute(
                        "UPDATE custom_image SET state='failed',error=? WHERE sha256=? AND state='installing' AND retired_at IS NULL",
                        params![detail, digest],
                    )?;
                    Ok(())
                })
            }
            (ImageJob::Remove { digest, pool, .. }, ImageOutcome::Done) => self.ledger.mutate(|tx| {
                tx.execute("DELETE FROM image_template WHERE sha256=? AND pool=?", [&digest, &pool])?;
                Ok(())
            }),
            (ImageJob::Delete { digest, .. }, ImageOutcome::Done) => self.ledger.mutate(|tx| {
                tx.execute("DELETE FROM image_blob WHERE sha256=?", [&digest])?;
                Ok(())
            }),
            // A failed removal is retried on the next pass.
            (_, ImageOutcome::Failed(error)) => Err(error),
            _ => Ok(()),
        }
    }

    /// The owner's ready image a lease names, with its template in each pool.
    pub(super) fn resolve_image(
        &self,
        owner: &str,
        reference: &ImageRef,
        console: bool,
    ) -> Result<(String, BTreeMap<String, Value>), Rejected> {
        let row: Option<Value> = match reference {
            ImageRef::Name(name) => self.image_row(owner, name).ok(),
            ImageRef::Digest(digest) => self
                .database()
                .query_row(
                    "SELECT * FROM custom_image WHERE owner=? AND sha256=? AND retired_at IS NULL
                     ORDER BY state='ready' DESC, created_at LIMIT 1",
                    [owner, digest],
                    sqlite_json,
                )
                .optional()?,
        };
        // Images are the owner's alone: another task's image is unknown here.
        let row = row.filter(|row| row["retired_at"].is_null()).ok_or_else(unknown_image)?;
        if row["state"] != "ready" {
            return Err(Rejected::new(
                "image_not_ready",
                format!("The image is {}; wait until it is ready.", row["state"].as_str().unwrap_or("unknown")),
                409,
            ));
        }
        let readiness = Readiness::open(row["readiness"].as_str().unwrap_or_default())?;
        readiness.admits(console)?;
        let digest = row["sha256"].as_str().unwrap_or_default().to_owned();
        let mut query = self.database().prepare(
            "SELECT pool,template_id,template_name,template_uuid,disk_mib FROM image_template WHERE sha256=? AND state='ready'",
        )?;
        let mut templates = BTreeMap::new();
        for template in query.query_map([&digest], sqlite_json)? {
            let template = template?;
            templates.insert(
                template["pool"].as_str().unwrap_or_default().to_owned(),
                json!({"sha256":digest,"template_id":template["template_id"],"template_name":template["template_name"],
                    "template_uuid":template["template_uuid"],"disk_mib":template["disk_mib"],
                    "readiness":readiness.as_str()}),
            );
        }
        Ok((digest, templates))
    }
}

#[cfg(test)]
mod tests {
    use super::store_stream;

    #[cfg(target_os = "linux")]
    #[test]
    fn missing_or_system_image_directory_is_never_created_or_used() {
        use std::os::unix::fs::MetadataExt;
        let dir = tempfile::tempdir().unwrap();
        let missing = dir.path().join("absent");
        assert!(super::ImageStore::pin_directory(&missing).is_err());
        assert!(!missing.exists());
        assert!(super::ImageStore::pin_directory(std::path::Path::new("/")).is_err());
        if dir.path().metadata().unwrap().dev() == std::fs::metadata("/").unwrap().dev() {
            assert!(super::ImageStore::pin_directory(dir.path()).is_err());
        }
    }

    #[cfg(target_os = "linux")]
    #[test]
    #[ignore = "run under sudo unshare --mount --propagation private on a disposable VM"]
    fn image_mount_loss_never_falls_back_to_root() {
        use std::process::Command;
        let namespace = |pid: &str| std::fs::read_link(format!("/proc/{pid}/ns/mnt")).unwrap();
        assert_ne!(namespace("self"), namespace("1"));
        let dir = tempfile::tempdir_in("/var/tmp").unwrap();
        let path = dir.path();
        assert!(super::ImageStore::pin_directory(path).is_err());
        assert!(Command::new("mount").args(["-t", "tmpfs", "-o", "size=8m", "tmpfs"])
            .arg(path).status().unwrap().success());
        let (_mount, pinned) = super::ImageStore::pin_directory(path).unwrap();
        assert!(Command::new("umount").arg("-l").arg(path).status().unwrap().success());
        assert!(super::ImageStore::pin_directory(path).is_err());
        store_stream("verified".as_bytes(), &pinned.join("transfer"), 8).unwrap();
        assert!(path.read_dir().unwrap().next().is_none());
        assert_eq!(std::fs::read(pinned.join("transfer")).unwrap(), b"verified");
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn image_writes_stay_on_the_opened_filesystem() {
        let dir = tempfile::tempdir_in("/dev/shm").unwrap();
        let live = dir.path().join("images");
        let original = dir.path().join("original");
        std::fs::create_dir(&live).unwrap();
        let (_mount, pinned) = super::ImageStore::pin_directory(&live).unwrap();
        std::fs::rename(&live, &original).unwrap();
        std::fs::create_dir(&live).unwrap();
        store_stream("verified".as_bytes(), &pinned.join("transfer"), 8).unwrap();
        assert!(!live.join("transfer").exists());
        assert_eq!(std::fs::read(original.join("transfer")).unwrap(), b"verified");
        let link = dir.path().join("alias");
        std::os::unix::fs::symlink(&live, &link).unwrap();
        assert!(super::ImageStore::pin_directory(&link).is_err());
    }

    #[test]
    fn only_abandoned_registered_transfers_are_recovered() {
        let dir = tempfile::tempdir().unwrap();
        let store = super::ImageStore {
            directory: dir.path().into(),
            _mount: std::fs::File::open(dir.path()).unwrap(),
            fetch_ca: None,
            template_slots: 1,
            reconciled: Default::default(),
        };
        let db = rusqlite::Connection::open_in_memory().unwrap();
        let digest = "a".repeat(64);
        db.execute("CREATE TABLE custom_image (sha256 TEXT)", [])
            .unwrap();
        db.execute("INSERT INTO custom_image VALUES (?)", [&digest])
            .unwrap();
        let interrupted = store.part(&digest);
        let foreign = store.part(&"b".repeat(64));
        let link = store.part(&digest);
        let cancelled = store.part(&digest);
        for path in [&interrupted, &foreign, &cancelled] {
            std::fs::write(path, b"x").unwrap();
        }
        std::os::unix::fs::symlink(&foreign, &link).unwrap();
        drop(super::Partial(Some(cancelled.clone())));
        assert!(!cancelled.exists());
        store.recover(&db).unwrap();
        assert!(!interrupted.exists());
        assert!(foreign.exists() && link.is_symlink());

        db.execute("CREATE TABLE image_blob (sha256 TEXT)", []).unwrap();
        let verified = super::hex(ring::digest::digest(&ring::digest::SHA256, b"ok").as_ref());
        db.execute("INSERT INTO custom_image VALUES (?)", [&verified]).unwrap();
        std::fs::write(store.blob(&verified), b"ok").unwrap();
        std::fs::write(store.blob(&digest), b"wrong").unwrap();
        let unknown = store.blob(&"c".repeat(64));
        std::fs::write(&unknown,b"other").unwrap();
        assert_eq!(store.unrecorded_blobs(&db).unwrap(),vec![(verified.clone(),2)]);
        db.execute("INSERT INTO image_blob VALUES (?)", [&verified]).unwrap();
        assert!(store.unrecorded_blobs(&db).unwrap().is_empty());
        assert!(unknown.exists() && store.blob(&digest).exists());
    }

    #[test]
    fn a_stored_image_is_hashed_and_bounded() {
        let directory = tempfile::tempdir().unwrap();
        let part = directory.path().join("part");
        let (size, digest) = store_stream(&b"abc"[..], &part, 3).unwrap();
        assert_eq!(size, 3);
        assert_eq!(
            digest,
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(std::fs::read(&part).unwrap(), b"abc");
        assert!(store_stream(&b"abc"[..], &part, 3).is_err());
        assert_eq!(std::fs::read(&part).unwrap(), b"abc");
        std::fs::remove_file(&part).unwrap();
        let error = store_stream(&b"abcd"[..], &part, 3).unwrap_err();
        assert_eq!(error.code(), "image_storage_exhausted");
        assert!(!part.exists(), "a refused image leaves no partial file");
    }
}
