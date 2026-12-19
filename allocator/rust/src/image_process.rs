//! Private input and bounded local supervision for the host image helper.
//! The remote operation can outlive SSH. Its ledger intent and host lock
//! remain authoritative until the next successful reconciliation.
use std::{
    fs::File,
    io::{self, Read, Write},
    os::{fd::AsRawFd, unix::process::CommandExt},
    process::{Child, ChildStdout, Command, ExitStatus, Output, Stdio},
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
        mpsc,
    },
    time::{Duration, Instant},
};

// The controller has a single serial image worker. Reserve one independent
// waiter per child role before launch. A feeder stuck in kernel I/O must
// not consume the SSH waiter's capacity for reconciliation.
struct Reaper {
    sender: mpsc::SyncSender<Child>,
    busy: Arc<AtomicBool>,
}

impl Reaper {
    fn new() -> io::Result<Self> {
        let (sender, receiver) = mpsc::sync_channel::<Child>(1);
        let busy = Arc::new(AtomicBool::new(false));
        let pending = Arc::clone(&busy);
        std::thread::Builder::new().spawn(move || {
            while let Ok(mut child) = receiver.recv() {
                loop {
                    match child.wait() {
                        Ok(_) => break,
                        Err(e) if e.raw_os_error() == Some(libc::ECHILD) => break,
                        Err(_) => std::thread::sleep(Duration::from_millis(10)),
                    }
                }
                pending.store(false, Ordering::Release);
            }
        })?;
        Ok(Self { sender, busy })
    }
}

struct Waiters {
    ssh: Reaper,
    feeder: Reaper,
}

impl Waiters {
    fn reserve(new: impl Fn() -> io::Result<Reaper>) -> io::Result<Self> {
        Ok(Self {
            ssh: new()?,
            feeder: new()?,
        })
    }

    fn prepare<T>(&self, claim: impl FnOnce() -> T) -> Option<T> {
        if self.ssh.busy.load(Ordering::Acquire) || self.feeder.busy.load(Ordering::Acquire) {
            return None;
        }
        Some(claim())
    }
}

struct Group<'a>(Option<Child>, &'a Reaper);

impl<'a> Group<'a> {
    fn spawn(mut command: Command, owner: &'a Reaper) -> io::Result<Self> {
        if owner.busy.swap(true, Ordering::AcqRel) {
            return Err(io::ErrorKind::WouldBlock.into());
        }
        let mut group = Self(None, owner);
        // Drop the command's copies of all pipe ends at function return.
        let child = command.process_group(0).stderr(Stdio::null()).spawn()?;
        group.0 = Some(child);
        Ok(group)
    }

    fn child(&mut self) -> &mut Child {
        self.0.as_mut().expect("unreaped group leader")
    }

    fn wait(&mut self, end: Instant) -> io::Result<ExitStatus> {
        loop {
            let left = remaining(end)?;
            match self.child().try_wait() {
                Ok(Some(status)) => {
                    // try_wait reaped the leader. Never signal this ID again.
                    self.0.take();
                    return Ok(status);
                }
                Err(e) if e.raw_os_error() == Some(libc::ECHILD) => {
                    self.0.take();
                    return Err(e);
                }
                Err(e) => return Err(e),
                Ok(None) => {}
            }
            std::thread::sleep(left.min(Duration::from_millis(10)));
        }
    }
}

impl Drop for Group<'_> {
    fn drop(&mut self) {
        let Some(mut child) = self.0.take() else {
            self.1.busy.store(false, Ordering::Release);
            return;
        };
        // The leader is still ours, even if a wrapper exited and a descendant
        // kept a pipe open. Signal before transferring sole wait ownership.
        // SAFETY: spawn created a private group whose unreaped leader has this ID.
        if unsafe { libc::killpg(child.id() as libc::pid_t, libc::SIGKILL) } != 0 {
            let _ = child.kill();
        }
        // This role has one permit and its already-running receiver cannot
        // exit while this group borrows the sender. No allocation or spawn.
        drop(child.stdout.take());
        let _ = self.1.sender.try_send(child);
    }
}

fn remaining(end: Instant) -> io::Result<Duration> {
    end.checked_duration_since(Instant::now())
        .filter(|left| !left.is_zero())
        .ok_or_else(|| io::ErrorKind::TimedOut.into())
}

fn reply(mut pipe: ChildStdout, end: Instant, limit: usize) -> io::Result<Vec<u8>> {
    let mut bytes = Vec::new();
    let mut buffer = [0; 8192];
    let fd = pipe.as_raw_fd();
    // Only the parent read end is nonblocking. SSH stdin stays blocking.
    // SAFETY: fd belongs to pipe throughout this function.
    let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
    if flags < 0 || unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) } < 0 {
        return Err(io::Error::last_os_error());
    }
    loop {
        let millis = remaining(end)?.as_millis().clamp(1, i32::MAX as u128) as i32;
        let mut event = libc::pollfd {
            fd,
            events: libc::POLLIN,
            revents: 0,
        };
        // SAFETY: one initialized pollfd, valid through this call.
        let ready = unsafe { libc::poll(&mut event, 1, millis) };
        if ready < 0 {
            let err = io::Error::last_os_error();
            if err.kind() == io::ErrorKind::Interrupted {
                continue;
            }
            return Err(err);
        }
        if ready == 0 {
            continue;
        }
        match pipe.read(&mut buffer) {
            Ok(0) => return Ok(bytes),
            Ok(n) if n <= limit - bytes.len() => bytes.extend_from_slice(&buffer[..n]),
            Ok(_) => return Err(io::ErrorKind::InvalidData.into()),
            Err(e) if matches!(e.kind(), io::ErrorKind::Interrupted | io::ErrorKind::WouldBlock) => {}
            Err(e) => return Err(e),
        }
    }
}

fn with_waiters<T>(use_slots: impl FnOnce(&Waiters) -> io::Result<T>) -> io::Result<T> {
    static WORKER: Mutex<Option<Waiters>> = Mutex::new(None);
    let mut guard = WORKER.try_lock().map_err(|_| io::ErrorKind::WouldBlock)?;
    if guard.is_none() {
        *guard = Some(Waiters::reserve(Reaper::new)?);
    }
    let waiters = guard.as_ref().ok_or(io::ErrorKind::Other)?;
    use_slots(waiters)
}

/// Only the serial image worker launches these helpers. After its previous
/// job, a cancelled process can still hold a permit until it is reaped.
pub(crate) fn prepare_install<T>(claim: impl FnOnce() -> T) -> io::Result<Option<T>> {
    with_waiters(|waiters| Ok(waiters.prepare(claim)))
}

pub(crate) fn run(
    command: Command,
    upload: Option<(String, File)>,
    timeout: Duration,
    limit: usize,
) -> io::Result<Output> {
    with_waiters(|waiters| supervised(waiters, command, upload, timeout, limit))
}

fn supervised(
    waiters: &Waiters,
    mut command: Command,
    upload: Option<(String, File)>,
    timeout: Duration,
    limit: usize,
) -> io::Result<Output> {
    let end = Instant::now()
        .checked_add(timeout)
        .ok_or(io::ErrorKind::InvalidInput)?;
    if upload.is_some() && waiters.feeder.busy.load(Ordering::Acquire) {
        return Err(io::ErrorKind::WouldBlock.into());
    }
    let mut feed = None;
    let stdin = if let Some((ticket, file)) = upload {
        // uuid_field already checked the reply. Preload only the 37-byte
        // frame in a fresh pipe while we own both ends, before spawning SSH.
        if ticket.len() != 36 {
            return Err(io::ErrorKind::InvalidInput.into());
        }
        let (reader, mut writer) = io::pipe()?;
        writer.write_all(ticket.as_bytes())?;
        writer.write_all(b"\n")?;
        // The feeder receives only the file descriptor, never the ticket.
        // File reads can stall, so use an independently cancellable process.
        let mut cat = Command::new("/bin/cat");
        cat.stdin(file).stdout(writer);
        feed = Some(cat);
        Stdio::from(reader)
    } else {
        Stdio::null()
    };
    command.stdin(stdin).stdout(Stdio::piped());
    let mut ssh = Group::spawn(command, &waiters.ssh)?;
    let mut feeder = feed
        .map(|cmd| Group::spawn(cmd, &waiters.feeder))
        .transpose()?;
    let pipe = ssh.child().stdout.take().expect("piped image reply");
    let stdout = reply(pipe, end, limit)?;
    // Keep SSH unreaped until the entire upload has drained. A partial spawn,
    // short write, timeout or excess reply cancels all remaining groups.
    if let Some(child) = &mut feeder
        && !child.wait(end)?.success()
    {
        return Err(io::ErrorKind::BrokenPipe.into());
    }
    let status = ssh.wait(end)?;
    Ok(Output {
        status,
        stdout,
        stderr: Vec::new(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn attempt(command: Command, timeout: Duration) -> io::Result<Output> {
        let waiters = Waiters::reserve(Reaper::new)?;
        supervised(&waiters, command, upload(), timeout, 1024)
    }

    fn reaped(owner: &Reaper) {
        let end = Instant::now() + Duration::from_secs(5);
        while owner.busy.load(Ordering::Acquire) {
            assert!(Instant::now() < end);
            std::thread::sleep(Duration::from_millis(10));
        }
    }

    fn upload() -> Option<(String, File)> {
        let file = tempfile::tempfile().unwrap();
        file.set_len(8 * 1024 * 1024).unwrap();
        Some((uuid::Uuid::new_v4().to_string(), file))
    }

    fn shell(script: &str) -> Command {
        let mut command = Command::new("/bin/sh");
        command.args(["-c", script]);
        command
    }

    #[test]
    fn deadline_includes_blocked_feeder_and_inherited_reply_pipe() {
        for script in [
            "exec sleep 10",
            "sleep 10 & exit 0",
            "exec 3<&0; sleep 10 <&3 >/dev/null & exit 0",
        ] {
            let start = Instant::now();
            let waiters = Waiters::reserve(Reaper::new).unwrap();
            let error = supervised(
                &waiters,
                shell(script),
                upload(),
                Duration::from_millis(250),
                1024,
            )
            .unwrap_err();
            assert_eq!(error.kind(), io::ErrorKind::TimedOut);
            assert!(start.elapsed() < Duration::from_secs(5));
            reaped(&waiters.ssh);
            reaped(&waiters.feeder);
        }
    }

    #[test]
    fn early_exit_and_oversized_output_never_acknowledge_an_upload() {
        let timeout = Duration::from_secs(5);
        let error = attempt(shell("echo '{}'; exit 0"), timeout).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::BrokenPipe);
        let error = attempt(Command::new("/bin/cat"), timeout).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::InvalidData);
    }

    #[test]
    fn failure_after_receiving_the_entire_body_is_not_success() {
        let result = attempt(
            shell("cat >/dev/null && echo '{}'; echo private >&2; exit 1"),
            Duration::from_secs(5),
        )
        .unwrap();
        assert!(!result.status.success());
        assert!(result.stderr.is_empty());
    }

    #[test]
    fn a_pending_feeder_allows_reconciliation_but_defers_the_next_claim() {
        let waiters = Waiters::reserve(Reaper::new).unwrap();
        // Hold A's feeder permit through a successful SSH-only command.
        let feeder = Group::spawn(shell("exec sleep 10"), &waiters.feeder).unwrap();
        let result = supervised(
            &waiters,
            Command::new("/bin/true"),
            None,
            Duration::from_secs(5),
            1024,
        )
        .unwrap();
        assert!(result.status.success());

        let db = rusqlite::Connection::open_in_memory().unwrap();
        db.execute_batch(
            "CREATE TABLE custom_image(sha256 TEXT, state TEXT);
             CREATE TABLE image_blob(sha256 TEXT);
             CREATE TABLE image_import(sha256 TEXT);
             INSERT INTO custom_image VALUES ('B','installing');
             INSERT INTO image_blob VALUES ('B');",
        )
        .unwrap();
        let claim = || db.execute("INSERT INTO image_import VALUES ('B')", []).unwrap();
        assert!(waiters.prepare(claim).is_none());
        let counts = || {
            db.query_row(
                "SELECT (SELECT COUNT(*) FROM image_import),
                        (SELECT COUNT(*) FROM image_blob JOIN custom_image USING(sha256)
                         WHERE state='installing')",
                [],
                |row| Ok((row.get::<_, i64>(0)?, row.get::<_, i64>(1)?)),
            )
            .unwrap()
        };
        assert_eq!(counts(), (0, 1));
        drop(feeder);
        reaped(&waiters.feeder);
        assert_eq!(waiters.prepare(claim), Some(1));
        assert_eq!(counts(), (1, 1));
    }

    #[test]
    fn missing_second_waiter_fails_before_launch() {
        let calls = std::cell::Cell::new(0);
        let result = Waiters::reserve(|| {
            calls.set(calls.get() + 1);
            if calls.get() == 2 {
                Err(io::ErrorKind::WouldBlock.into())
            } else {
                Reaper::new()
            }
        });
        assert_eq!(result.err().unwrap().kind(), io::ErrorKind::WouldBlock);
        assert_eq!(calls.get(), 2);
    }

    #[test]
    fn failed_second_spawn_reaps_first_group_and_releases_pipes() {
        let waiters = Waiters::reserve(Reaper::new).unwrap();
        let (mut reader, writer) = io::pipe().unwrap();
        let launch = || -> io::Result<()> {
            let mut command = shell("exec sleep 10");
            command.stdout(writer);
            let _ssh = Group::spawn(command, &waiters.ssh)?;
            let _feed = Group::spawn(Command::new("/dev/null/no-such-cat"), &waiters.feeder)?;
            Ok(())
        };
        assert!(launch().is_err());
        reaped(&waiters.ssh);
        reaped(&waiters.feeder);
        assert_eq!(reader.read(&mut [0]).unwrap(), 0);
    }
}
