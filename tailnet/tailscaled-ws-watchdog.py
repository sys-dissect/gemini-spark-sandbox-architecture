#!/usr/bin/env python3
"""Self-healing watchdog for custom tailscaled-ws (/derp/h2, Region 900 oc1)."""
import fcntl
import os
import signal
import subprocess
import sys
import time
from typing import Optional

TAILSCALED_BIN = "/home/spark/.local/bin/tailscaled-ws"
TAILSCALE_BIN = "/home/spark/.local/bin/tailscale"
STATEDIR = "/home/spark/.local/share/tailscale"
SOCKET_PATH = "/tmp/tailscaled.sock"


def _resolve_log_dir() -> str:
    """Durable logs on /dev/vdb (ignored return was a bug: callers used
    hardcoded paths). Fall back to /tmp only if ~/logs is unwritable, and
    derive every log path from the resolved dir."""
    preferred = "/home/spark/logs"
    try:
        os.makedirs(preferred, exist_ok=True)
        return preferred
    except OSError:
        return "/tmp"


LOG_DIR = _resolve_log_dir()
DAEMON_LOG = os.path.join(LOG_DIR, "tailscaled-ws.log")
WATCHDOG_LOG = os.path.join(LOG_DIR, "tailscaled-ws-watchdog.log")
LOCK_PATH = os.path.join(LOG_DIR, "tailscaled-ws-watchdog.lock")
MAX_LOG_BYTES = 8 * 1024 * 1024
PREFERRED_DERP = "900"
JUMP_THRESHOLD_SEC = 15.0
SOCKET_WAIT_TIMEOUT_SEC = 25.0

DAEMON_CMD = [
    TAILSCALED_BIN,
    "--tun=userspace-networking",
    f"--statedir={STATEDIR}",
    f"--socket={SOCKET_PATH}",
]
HEALTH_CHECK_INTERVAL_SEC = 30.0
HEALTH_FAIL_THRESHOLD = 2  # consecutive failed checks before restart


def set_child_subreaper() -> None:
    """Become a subreaper so orphaned grandchildren reparent here, not PID 1
    (PID 1 python shell_wrapper does not reap, leaving zombies)."""
    try:
        import ctypes

        libc = ctypes.CDLL("libc.so.6", use_errno=True)
        PR_SET_CHILD_SUBREAPER = 36
        libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0)
    except Exception:
        pass


def reap_zombies(exclude_pid: Optional[int]) -> bool:
    """Reap orphaned children; never steal the owned daemon's exit status.

    Peek with waitid(WNOWAIT) first: if the first exited child is the
    daemon (exclude_pid), leave its zombie in place for Popen.poll() and
    return True to tell the caller the daemon exited. Only waitpid() a
    specific pid after confirming via the peek that it is not the daemon.
    Returns True iff exclude_pid was found exited (race window).
    """
    while True:
        try:
            info = os.waitid(
                os.P_ALL, 0, os.WEXITED | os.WNOHANG | os.WNOWAIT
            )
        except (ChildProcessError, OSError, AttributeError):
            return False
        if info is None:
            return False
        pid = info.si_pid
        if pid == exclude_pid:
            return True
        try:
            os.waitpid(pid, os.WNOHANG)
        except (ChildProcessError, OSError):
            continue
        log(f"reaped orphan pid={pid}")


def rotate_log_if_large(path: str) -> None:
    try:
        if os.path.exists(path) and os.path.getsize(path) > MAX_LOG_BYTES:
            os.replace(path, path + ".1")
    except OSError:
        pass


def log(msg: str) -> None:
    ts = time.strftime("%Y/%m/%d %H:%M:%S", time.gmtime())
    line = f"{ts} [watchdog] {msg}\n"
    with open(WATCHDOG_LOG, "a", encoding="utf-8") as f:
        f.write(line)
        f.flush()


def find_running_daemon_pids() -> list[int]:
    """Return PIDs of non-zombie tailscaled-ws processes."""
    pids: list[int] = []
    try:
        out = subprocess.check_output(
            ["ps", "-eo", "pid=,stat=,args="], text=True, stderr=subprocess.DEVNULL
        )
    except Exception:
        return pids
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        pid_s, stat, args = parts
        if "Z" in stat:
            continue
        # Require the daemon's own signature. Tailscale SSH/SFTP workers
        # run as "tailscaled-ws be-child ssh/sftp ..." under the daemon and
        # must never be mistaken for the daemon (killing them would kill
        # live sessions on watchdog restart).
        if (
            "--tun=userspace-networking" in args
            and "be-child" not in args
            and "watchdog" not in args
            and "awk" not in args
        ):
            try:
                pid = int(pid_s)
                if pid != os.getpid():
                    pids.append(pid)
            except ValueError:
                pass
    return pids


def pid_alive(pid: int) -> bool:
    """Return True if PID exists and is not a zombie."""
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8") as f:
            data = f.read()
        # Process state is the char right after the last ')'
        rparen = data.rfind(")")
        if rparen != -1:
            state = data[rparen + 2 : rparen + 3]
            if state == "Z":
                return False
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def socket_responsive() -> tuple[bool, str]:
    """Check if /tmp/tailscaled.sock responds to `tailscale status`."""
    if not os.path.exists(SOCKET_PATH):
        return False, "socket missing"
    try:
        res = subprocess.run(
            [TAILSCALE_BIN, f"--socket={SOCKET_PATH}", "status"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        out = (res.stdout or "") + (res.stderr or "")
        if res.returncode != 0:
            return False, f"rc={res.returncode}: {out.strip()[:120]}"
        for line in out.splitlines():
            if "100.x.y.z" in line and "offline" in line:  # replace 100.x.y.z with your node tailnet IP
                return False, "ace is offline"
        return True, "ok"
    except Exception as exc:
        return False, str(exc)


def kill_pid(pid: int) -> None:
    if not pid_alive(pid):
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return
        time.sleep(0.2)
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass


def cleanup_stale() -> None:
    for pid in find_running_daemon_pids():
        log(f"stopping stale tailscaled-ws pid={pid}")
        kill_pid(pid)
    if os.path.exists(SOCKET_PATH):
        try:
            os.unlink(SOCKET_PATH)
            log(f"removed stale socket {SOCKET_PATH}")
        except OSError as exc:
            log(f"warn: could not remove {SOCKET_PATH}: {exc}")


def configure_daemon() -> None:
    """Wait for socket responsiveness, then pin Region 900 and assert --ssh=true."""
    deadline = time.monotonic() + SOCKET_WAIT_TIMEOUT_SEC
    ready = False
    last_reason = "timeout"
    while time.monotonic() < deadline:
        if os.path.exists(SOCKET_PATH):
            try:
                res = subprocess.run(
                    [TAILSCALE_BIN, f"--socket={SOCKET_PATH}", "status"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if res.returncode == 0:
                    ready = True
                    break
                last_reason = f"rc={res.returncode}"
            except Exception as exc:
                last_reason = str(exc)
        time.sleep(0.5)

    if not ready:
        log(f"warn: socket did not become ready within {SOCKET_WAIT_TIMEOUT_SEC}s ({last_reason})")
        return

    for args, label in [
        (["debug", "force-prefer-derp", PREFERRED_DERP], f"force-prefer-derp {PREFERRED_DERP}"),
        (["set", "--ssh=true"], "set --ssh=true"),
    ]:
        try:
            res = subprocess.run(
                [TAILSCALE_BIN, f"--socket={SOCKET_PATH}", *args],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if res.returncode == 0:
                log(f"applied {label}")
            else:
                err = ((res.stdout or "") + (res.stderr or "")).strip()
                log(f"warn: {label} failed (rc={res.returncode}): {err}")
        except Exception as exc:
            log(f"warn: {label} exception: {exc}")


def start_daemon() -> tuple[int, subprocess.Popen]:
    cleanup_stale()
    env = os.environ.copy()
    env["TS_ASSUME_NETWORK_UP_FOR_TEST"] = "1"
    env["TS_DEBUG_DERP_H2_CLIENT"] = "1"
    if os.path.isfile("/etc/ssl/certs/ca-certificates.crt"):
        env.setdefault("SSL_CERT_FILE", "/etc/ssl/certs/ca-certificates.crt")

    rotate_log_if_large(DAEMON_LOG)
    with open(DAEMON_LOG, "a", encoding="utf-8") as log_f:
        proc = subprocess.Popen(
            DAEMON_CMD,
            env=env,
            stdout=log_f,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            close_fds=True,
        )
    log(f"started tailscaled-ws pid={proc.pid}")
    configure_daemon()
    return proc.pid, proc


def stop_daemon(pid: Optional[int], proc: Optional[subprocess.Popen]) -> None:
    if proc is not None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
    elif pid is not None:
        kill_pid(pid)


_LOCK_FD = None  # held for process lifetime; flock is released on exit


def main() -> int:
    global _LOCK_FD
    _LOCK_FD = open(LOCK_PATH, "w", encoding="utf-8")
    try:
        fcntl.flock(_LOCK_FD.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another tailscaled-ws-watchdog instance is running", file=sys.stderr)
        return 1
    set_child_subreaper()
    log("watchdog starting")
    proc: Optional[subprocess.Popen] = None
    daemon_pid: Optional[int] = None

    existing = find_running_daemon_pids()
    if len(existing) == 1:
        ok, reason = socket_responsive()
        if ok:
            daemon_pid = existing[0]
            log(f"adopting healthy existing tailscaled-ws pid={daemon_pid}")
            configure_daemon()
        else:
            log(f"existing tailscaled-ws pid={existing[0]} unhealthy ({reason}); restarting")
            daemon_pid, proc = start_daemon()
    elif len(existing) > 1:
        log(f"multiple tailscaled-ws processes found ({existing}); cleaning up and restarting")
        daemon_pid, proc = start_daemon()
    else:
        daemon_pid, proc = start_daemon()

    def handle_sig(signum: int, _frame) -> None:
        log(f"received signal {signum}, stopping")
        stop_daemon(daemon_pid, proc)
        sys.exit(0)

    signal.signal(signal.SIGTERM, handle_sig)
    signal.signal(signal.SIGINT, handle_sig)

    last_wall = time.time()
    last_mono = time.monotonic()
    last_health = time.monotonic()
    health_fails = 0

    while True:
        time.sleep(2.0)
        now_wall = time.time()
        now_mono = time.monotonic()
        jump = (now_wall - last_wall) - (now_mono - last_mono)
        last_wall = now_wall
        last_mono = now_mono

        if jump > JUMP_THRESHOLD_SEC:
            log(f"freeze/unfreeze detected (jump={jump:.1f}s), restarting tailscaled-ws")
            stop_daemon(daemon_pid, proc)
            daemon_pid, proc = start_daemon()
            health_fails = 0
            # Reset clock baseline after restart wait
            last_wall = time.time()
            last_mono = time.monotonic()
            last_health = time.monotonic()
            continue

        # Poll BEFORE reaping so the daemon's true exit status is preserved
        # (reap_zombies also peeks with WNOWAIT and never reaps exclude_pid).
        if proc is not None:
            rc = proc.poll()
            if rc is not None:
                log(f"tailscaled-ws pid={daemon_pid} exited (rc={rc}), restarting")
                daemon_pid, proc = start_daemon()
                health_fails = 0
                last_wall = time.time()
                last_mono = time.monotonic()
                last_health = time.monotonic()
                continue
        elif daemon_pid is not None and not pid_alive(daemon_pid):
            log(f"adopted tailscaled-ws pid={daemon_pid} exited, restarting")
            daemon_pid, proc = start_daemon()
            health_fails = 0
            last_wall = time.time()
            last_mono = time.monotonic()
            last_health = time.monotonic()
            continue

        if reap_zombies(exclude_pid=daemon_pid):
            # Daemon exited in the race window after poll(); poll again now
            # (its zombie was left in place by the WNOWAIT peek).
            rc = proc.poll() if proc is not None else None
            if rc is not None or (proc is None and daemon_pid is not None and not pid_alive(daemon_pid)):
                log(f"tailscaled-ws pid={daemon_pid} exited (rc={rc}), restarting")
                daemon_pid, proc = start_daemon()
                health_fails = 0
                last_wall = time.time()
                last_mono = time.monotonic()
                last_health = time.monotonic()
                continue

        # Periodic health check: a live-but-stuck daemon (e.g. DERP/control
        # down from egress 502s, wedged netstack) must not stay offline
        # indefinitely until the next freeze. Restart after repeated fails.
        if now_mono - last_health >= HEALTH_CHECK_INTERVAL_SEC:
            last_health = now_mono
            ok, reason = socket_responsive()
            if ok:
                if health_fails:
                    log("health check recovered")
                health_fails = 0
            else:
                health_fails += 1
                log(f"health check failed ({health_fails}/{HEALTH_FAIL_THRESHOLD}): {reason}")
                if health_fails >= HEALTH_FAIL_THRESHOLD:
                    log("restarting tailscaled-ws due to repeated health failures")
                    stop_daemon(daemon_pid, proc)
                    daemon_pid, proc = start_daemon()
                    health_fails = 0
                    last_wall = time.time()
                    last_mono = time.monotonic()
                    last_health = time.monotonic()


if __name__ == "__main__":
    raise SystemExit(main())
