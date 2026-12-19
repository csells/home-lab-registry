//! Private input and bounded local supervision for the host image helper.
//! The remote operation can outlive SSH. Its ledger intent and host lock
//! remain authoritative until the next successful reconciliation.
use std::{
    fs::File,
    io::{self, Read, Write},
    os::{fd::AsRawFd, unix::process::CommandExt},
    process::{Child, ChildStdout, Command, ExitStatus, Output, Stdio},
    time::{Duration, Instant},
};

use wait_timeout::ChildExt;

struct Group(Option<Child>);

impl Group {
    fn spawn(mut command: Command) -> io::Result<Self> {
        // Drop the command's copies of all pipe ends at function return.
        let child = command.process_group(0).stderr(Stdio::null()).spawn()?;
        Ok(Self(Some(child)))
    }

    fn child(&mut self) -> &mut Child {
        self.0.as_mut().expect("unreaped group leader")
    }

    fn wait(&mut self, end: Instant) -> io::Result<ExitStatus> {
        let status = self.child().wait_timeout(remaining(end)?)?
            .ok_or(io::ErrorKind::TimedOut)?;
        // wait_timeout reaped the leader. Never signal this numeric ID again.
        self.0.take();
        Ok(status)
    }
}

impl Drop for Group {
    fn drop(&mut self) {
        let Some(mut child) = self.0.take() else { return };
        // The leader is still ours, even if a wrapper exited and a descendant
        // kept a pipe open. Signal before transferring sole wait ownership.
        // SAFETY: spawn created a private group whose unreaped leader has this ID.
        if unsafe { libc::killpg(child.id() as libc::pid_t, libc::SIGKILL) } != 0 {
            let _ = child.kill();
        }
        // A feeder in uninterruptible filesystem I/O may not be reapable
        // immediately. Never strand the controller on a synchronous wait.
        std::thread::spawn(move || {
            let _ = child.wait();
        });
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
        let mut event = libc::pollfd { fd, events: libc::POLLIN, revents: 0 };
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

pub(crate) fn run(
    mut command: Command,
    upload: Option<(String, File)>,
    timeout: Duration,
    limit: usize,
) -> io::Result<Output> {
    let end = Instant::now().checked_add(timeout).ok_or(io::ErrorKind::InvalidInput)?;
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
    let mut ssh = Group::spawn(command)?;
    let mut feeder = feed.map(Group::spawn).transpose()?;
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
    Ok(Output { status, stdout, stderr: Vec::new() })
}

#[cfg(test)]
mod tests {
    use super::*;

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
            let error = run(shell(script), upload(), Duration::from_millis(250), 1024)
                .unwrap_err();
            assert_eq!(error.kind(), io::ErrorKind::TimedOut);
            assert!(start.elapsed() < Duration::from_secs(5));
        }
    }

    #[test]
    fn early_exit_and_oversized_output_never_acknowledge_an_upload() {
        let timeout = Duration::from_secs(5);
        let error = run(shell("echo '{}'; exit 0"), upload(), timeout, 1024).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::BrokenPipe);
        let error = run(Command::new("/bin/cat"), upload(), timeout, 1024).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::InvalidData);
    }

    #[test]
    fn failure_after_receiving_the_entire_body_is_not_success() {
        let result = run(
            shell("cat >/dev/null && echo '{}'; echo private >&2; exit 1"),
            upload(),
            Duration::from_secs(5),
            1024,
        )
        .unwrap();
        assert!(!result.status.success());
        assert!(result.stderr.is_empty());
    }
}
