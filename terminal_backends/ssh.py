"""SSH remote execution environment with ControlMaster connection persistence."""

import contextlib
import hashlib
import inspect
import json
import logging
import os
import posixpath
import shlex
import shutil
import stat
import subprocess
import tempfile
import time
import uuid
from math import ceil
from pathlib import Path
from time import monotonic as _monotonic
from hermes_constants import get_hermes_home
from typing import Iterable

from hermes_constants import socket_safe_tmpdir
from terminal_backends.config import coerce_ssh_remote_cwd
from terminal_backends.environment import BaseEnvironment, EnvironmentConnectionError
from terminal_backends.environment_output import _popen_bash
from terminal_backends.file_sync import (
    FileSyncManager, iter_sync_files, quoted_mkdir_command, quoted_rm_command, unique_parent_dirs)
from terminal_backends.remote_common import (
    bash_argv, client_env_with, exec_group_kill_script, launch_remote_kill, load_hermes_env_vars, prepend_unset,
    record_exec_group, resolve_passthrough_env, run_capture, wait_remote_kills)
from utils.spill_safety import ensure_owned_private_dir

logger = logging.getLogger(__name__)

# Windows OpenSSH has no Unix-socket ControlMaster: ControlPath/ControlMaster options
# fail the connection outright ('getsockname failed: Not a socket'). Skip multiplexing there.
# Skip multiplexing there; each command pays a fresh connection but the backend works. See #73927.
_SSH_MULTIPLEX = os.name != "nt"


_MATERIALIZE_DENIED_SYSTEM_ROOTS = (
    "/etc", "/proc", "/sys", "/dev", "/root", "/boot", "/run",
    "/var/log", "/var/lib", "/var/run",
)
_MATERIALIZE_DENIED_HOME_DIRS = (
    ".ssh", ".aws", ".gnupg", ".kube", ".docker",
    ".config", ".azure", ".gcloud", "Library/Keychains",
)
_MATERIALIZE_HERMES_SECRET_FILES = (
    ".env", "auth.json", "auth.lock", "credentials", "config.yaml",
    ".anthropic_oauth.json", "google_token.json",
    "google_oauth_pending.json", "auth/google_oauth.json",
    "webhook_subscriptions.json", "cache/bws_cache.json",
    "cache/bws_cache.enc.json",
)
_MATERIALIZE_HERMES_SECRET_DIRS = ("pairing", "mcp-tokens")
_MATERIALIZE_TRUSTED_CACHE_DIRS = (
    "images", "audio", "videos", "documents", "screenshots",
)


def _posix_path_is_within(path: str, root: str) -> bool:
    clean_root = root.rstrip("/") or "/"
    return path == clean_root or path.startswith(clean_root + "/")


def _ensure_ssh_available(*, require_scp: bool = False) -> None:
    """Fail fast with a clear error when the SSH client is unavailable."""
    if not shutil.which("ssh"):
        raise RuntimeError(
            "SSH is not installed or not in PATH. Install OpenSSH client: apt install openssh-client"
        )
    if require_scp and not shutil.which("scp"):
        raise RuntimeError(
            "SCP is not installed or not in PATH. Install OpenSSH client: apt install openssh-client"
        )


def _sync_error(reason: str, subject: str, what: str = "the SSH connection") -> EnvironmentConnectionError:
    return EnvironmentConnectionError(
        reason, retry_hint=f"{subject} failed — verify {what} is healthy, then retry.")


def _normalize_host_key_policy(policy: str | None) -> str:
    """Map Hermes-friendly host-key policy names to OpenSSH values."""
    normalized = (policy or "accept-new").strip().lower()
    aliases = {
        "strict": "yes",
        "ask": "ask",
        "accept-new": "accept-new",
        "accept_new": "accept-new",
        "insecure": "no",
        "no": "no",
        "yes": "yes",
    }
    return aliases.get(normalized, "accept-new")

# A control dir must leave room for ``/<16 hex>.sock`` plus the 17-byte suffix OpenSSH appends to
# its temporary ControlMaster listener, inside macOS's 103 usable ``sun_path`` bytes (Linux: 107).
_CONTROL_DIR_MAX_BYTES = 103 - len("/0123456789abcdef.sock") - 17
_SHORT_TMP_ROOT = "/tmp"  # no-tmp: ok — AF_UNIX sun_path budget; every dir under it is ownership-checked


def _is_private_runtime_dir(path: str) -> bool:
    """``$XDG_RUNTIME_DIR`` as the spec promises it (a real dir we own, no group/other access), the same
    test the gateway's control socket applies: an inherited or mis-set value naming a shared dir must
    not host a ``hermes-ssh`` leaf another user could create first."""
    try:
        # Path drops trailing / and /. before lstat (which would otherwise follow a symlink),
        # while retaining .. components so lstat checks the actual traversed directory.
        st = Path(path).lstat()
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077  # windows-footgun: ok — POSIX only (_SSH_MULTIPLEX)


def _open_control_dir() -> tuple[Path, bool]:
    """Per-user ControlMaster socket dir that fits ``sun_path`` (#133436) and is proven ours (#80284).

    Candidates, best first: ``$XDG_RUNTIME_DIR`` (per-user 0700), then a per-uid name under the
    socket-safe temp root and under ``/tmp`` (a deep profile scratch TMPDIR does not fit). Those
    names are predictable and the roots may be shared, so a candidate that is not a real directory
    we own (pre-created by another user, or a planted symlink) is refused rather than adopted;
    when every one is squatted, a fresh ``mkdtemp`` dir keeps the backend up. The flag is True
    only for that fallback: it belongs to this instance alone and goes when the instance does."""
    if not _SSH_MULTIPLEX:  # no Unix-socket ControlMaster; %TEMP% is per-user
        return Path(ensure_owned_private_dir(Path(tempfile.gettempdir()) / "hermes-ssh")), False
    per_user = f"hermes-ssh-{os.getuid()}"  # windows-footgun: ok — POSIX only (_SSH_MULTIPLEX)
    roots = list(dict.fromkeys(r for r in (socket_safe_tmpdir(), _SHORT_TMP_ROOT) if os.path.isdir(r)))
    candidates = [Path(root) / per_user for root in roots]
    xdg = os.environ.get("XDG_RUNTIME_DIR", "")
    if os.path.isabs(xdg) and _is_private_runtime_dir(xdg):
        candidates.insert(0, Path(xdg) / "hermes-ssh")
    for candidate in candidates:
        if len(os.fsencode(candidate)) > _CONTROL_DIR_MAX_BYTES:
            continue
        try:
            return Path(ensure_owned_private_dir(candidate)), False
        except OSError as exc:
            logger.warning("SSH: not using control-socket dir %s: %s", candidate, exc)
    return Path(tempfile.mkdtemp(prefix="hssh-", dir=min(roots, key=len))), True


class SSHEnvironment(BaseEnvironment):
    """Run commands on a remote machine over SSH.

    Spawn-per-call: every execute() spawns a fresh ``ssh ... bash -c`` process.
    Session snapshot preserves exported env vars across calls (unless
    ``persistent=False``); CWD persists via in-band
    stdout markers. Uses SSH ControlMaster for connection reuse.
    """

    _profile_scoped_passthrough = True
    supports_file_materialization = True
    _passwordless_sudo_probe_supported = True
    cleanup_stops_processes = False

    def __init__(self, host: str, user: str, cwd: str = "~",
                 timeout: int = 60, port: int = 22, key_path: str = "",
                 identities_only: bool = True, known_hosts_path: str | Path = "",
                 host_key_policy: str = "accept-new", persistent: bool = True,
                 sync_back_on_cleanup: bool = False,
                 sync_hermes_files: bool = True, probe_only: bool = False, sync_files: bool | None = None,
                 passthrough_env: bool = True):
        super().__init__(cwd=coerce_ssh_remote_cwd(cwd, "ssh"), timeout=timeout, persist_env=persistent)
        self._passthrough_env = passthrough_env
        if not passthrough_env:
            self._profile_scoped_passthrough = False
        self._persistent = bool(persistent)
        # The upstream persist_env knob controls exports; cwd survives even a one-shot SSH shell.
        # SSH targets are real, long-lived machines with their own filesystem
        # and possibly their own Hermes installation.  Unlike disposable
        # container backends, default SSH execution must not upload local
        # ~/.hermes resources or pull remote ~/.hermes back.  Terminal and file
        # tools operate directly on the remote target; Hermes control-plane
        # state stays local.
        self._sync_hermes_files = bool(sync_hermes_files if sync_files is None else sync_files)
        self._sync_back_on_cleanup = bool(sync_back_on_cleanup)
        self._cleaned = False
        self.host = host
        self.user = user
        self.port = port
        self.key_path = key_path
        self.identities_only = identities_only
        self.known_hosts_path = (
            Path(known_hosts_path).expanduser()
            if known_hosts_path
            else get_hermes_home() / "ssh" / "known_hosts"
        )
        self.known_hosts_path.parent.mkdir(parents=True, exist_ok=True)
        self.known_hosts_path.touch(exist_ok=True)
        self.host_key_policy = _normalize_host_key_policy(host_key_policy)

        self.control_dir, self._owns_control_dir = _open_control_dir()
        socket_key = f"{user}@{host}:{port}"
        if probe_only:
            socket_key = f"{socket_key}:probe:{self._session_id}"
        _socket_id = hashlib.sha256(socket_key.encode()).hexdigest()[:16]
        self.control_socket = self.control_dir / f"{_socket_id}.sock"
        self._sync_manager = None  # cleanup() reads it; set before anything below can raise
        self._pending_remote_kills: list[subprocess.Popen] = []  # cleanup() lets these land first
        try:
            if "require_scp" in inspect.signature(_ensure_ssh_available).parameters:
                _ensure_ssh_available(require_scp=self._sync_hermes_files)
            else:
                _ensure_ssh_available()
            self._establish_connection()
        except BaseException:
            if self._owns_control_dir:  # no instance survives to clean up this private fallback
                shutil.rmtree(self.control_dir, ignore_errors=True)
            raise
        if probe_only:
            return
        self._remote_home_detected = False
        self._remote_home = self._detect_remote_home()
        if self._sync_hermes_files:
            self._ensure_remote_dirs()
            self._sync_manager = FileSyncManager(
                get_files_fn=lambda: iter_sync_files(f"{self._remote_home}/.hermes"),
                upload_fn=self._scp_upload,
                delete_fn=self._ssh_delete,
                bulk_upload_fn=self._ssh_bulk_upload,
                bulk_download_fn=self._ssh_bulk_download,
            )
            self._sync_manager.sync(force=True)

        self.init_session()

    @staticmethod
    def _control_dir_suffix() -> str:
        """Return a short local-user suffix for ControlMaster socket dirs."""
        getuid = getattr(os, "getuid", None)
        if callable(getuid):
            return str(getuid())
        user = os.getenv("USERNAME") or os.getenv("USER") or "user"
        return hashlib.sha256(user.encode()).hexdigest()[:8]

    @classmethod
    def _make_control_dir(cls) -> Path:
        """Create a local-user-isolated OpenSSH ControlMaster directory.

        ``/tmp`` is shared across local users on Linux/macOS.  A fixed global
        directory such as ``/tmp/hermes-ssh`` can be created by one gateway user
        and then block another user from binding a control socket.  Use a short
        per-local-user directory name to avoid cross-user permission pollution
        while preserving the macOS Unix-socket path length budget.
        """
        control_dir = Path(tempfile.gettempdir()) / f"hssh-{cls._control_dir_suffix()}"
        control_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not _SSH_MULTIPLEX:
            # Windows OpenSSH does not use this path as a Unix-domain control
            # socket. Its POSIX ownership/mode bits are not meaningful there.
            return control_dir
        if control_dir.is_symlink():
            raise RuntimeError(f"SSH control socket directory must not be a symlink: {control_dir}")
        getuid = getattr(os, "getuid", None)
        expected_uid = getuid() if callable(getuid) else None
        if expected_uid is not None:
            actual_uid = control_dir.stat().st_uid
            if actual_uid != expected_uid:
                raise RuntimeError(
                    "SSH control socket directory is owned by another local user: "
                    f"{control_dir} (uid {actual_uid}, expected {expected_uid})"
                )
        try:
            control_dir.chmod(0o700)
        except OSError:
            logger.debug("SSH: failed to chmod control dir %s", control_dir, exc_info=True)
        if not os.access(control_dir, os.W_OK | os.X_OK):
            raise RuntimeError(f"SSH control socket directory is not writable: {control_dir}")
        final_mode = control_dir.stat().st_mode & 0o777
        if final_mode & 0o077:
            raise RuntimeError(
                "SSH control socket directory must be private to the local user: "
                f"{control_dir} (mode {final_mode:o})"
            )
        return control_dir

    def _control_socket_for(self, send_env: tuple[str, ...]) -> Path:
        """One ControlMaster per SendEnv name-set, beside the plain target socket: a mux master only
        relays the env names it was itself started with and silently drops the rest, so a passthrough
        command must ride a master that knows its names. scp/sync/probes keep the plain socket."""
        plain = Path(self.control_socket)
        if not send_env:
            return plain
        # <target-id[:8]><names-hash[:8]>.sock: same length as the plain socket (macOS's 104-byte
        # sun_path cap) and prefix-globbable so cleanup() finds every sibling without extra state.
        digest = hashlib.sha256(" ".join(send_env).encode()).hexdigest()[:8]
        return plain.with_name(f"{plain.stem[:8]}{digest}.sock")

    def _control_sockets(self) -> list[Path]:
        """The plain socket plus every SendEnv-set sibling (shared 8-char target prefix)."""
        plain = Path(self.control_socket)
        siblings = sorted(plain.parent.glob(f"{plain.stem[:8]}*.sock")) if plain.parent.is_dir() else []
        return [plain, *(s for s in siblings if s != plain)]

    def _target_flags(self, port_flag: str) -> list:
        """Port/key flags shared by ssh (``-p``) and scp (``-P``)."""
        flags = [port_flag, str(self.port)] if self.port != 22 else []
        flags.extend(["-o", f"UserKnownHostsFile={self.known_hosts_path}",
                      "-o", f"StrictHostKeyChecking={self.host_key_policy}"])
        if self.key_path and self.identities_only:
            flags.extend(["-o", "IdentitiesOnly=yes"])
        return flags + (["-i", self.key_path] if self.key_path else [])

    def _build_ssh_command(self, extra_args: list | None = None, send_env: Iterable[str] = ()) -> list:
        send_env = tuple(sorted(send_env))
        cmd = ["ssh"]
        if _SSH_MULTIPLEX:
            cmd.extend(["-o", f"ControlPath={self._control_socket_for(send_env)}",
                        "-o", "ControlMaster=auto", "-o", "ControlPersist=300"])
        cmd.extend(["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"])
        # A peer that stops answering (NAT/firewall idle expiry, a suspended host) is dropped after
        # ~45 s instead of every command riding the dead master until its own timeout; the probes
        # also keep NAT mappings from idling out. Same values as the Desktop SSH tunnel.
        cmd.extend(["-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=3"])
        # Names only; values ride the ssh client's own environment (never the remote command text).
        cmd.extend(arg for name in send_env for arg in ("-o", f"SendEnv={name}"))
        cmd.extend(self._target_flags("-p"))
        cmd.extend(extra_args or [])
        cmd.append(f"{self.user}@{self.host}")
        return cmd

    def _run_ssh(self, remote_cmd: str, timeout: float) -> subprocess.CompletedProcess:
        """Run one remote shell command over the multiplexed connection, capturing output."""
        return run_capture(self._build_ssh_command() + [remote_cmd], timeout=timeout)

    def _run_ssh_checked(self, remote_cmd: str, timeout: float, reason: str, subject: str) -> None:
        result = self._run_ssh(remote_cmd, timeout=timeout)
        if result.returncode != 0:
            raise _sync_error(f"{reason}: {result.stderr.strip()}", subject)

    def _establish_connection(self):
        try:
            result = self._run_ssh("echo 'SSH connection established'", timeout=15)
        except subprocess.TimeoutExpired:
            raise EnvironmentConnectionError(
                f"SSH connection to {self.user}@{self.host} timed out",
                retry_hint=(f"Check that {self.host} is up and reachable on port {self.port} "
                            "and that sshd is running, then retry."))
        if result.returncode != 0:
            error_msg = result.stderr.strip() or result.stdout.strip()
            raise EnvironmentConnectionError(
                f"SSH connection failed: {error_msg}",
                retry_hint=(f"Check that {self.host} is up, sshd is running on port {self.port}, and "
                            f"{self.user} can log in with the configured key, then retry — "
                            "the connection is re-established automatically."))

    def _detect_remote_home(self) -> str:
        """Detect the remote user's home directory."""
        with contextlib.suppress(Exception):
            result = self._run_ssh("echo $HOME", timeout=10)
            if result.returncode == 0 and result.stdout.strip():
                logger.debug("SSH: remote home = %s", result.stdout.strip())
                self._remote_home_detected = True
                return result.stdout.strip()
        return "/root" if self.user == "root" else f"/home/{self.user}"

    def _normalize_materialize_source(self, source_path: str) -> str:
        """Return an absolute POSIX path in the remote filesystem."""
        raw = str(source_path or "").strip()
        if not raw or any(ord(char) < 32 or ord(char) == 127 for char in raw):
            raise ValueError("Remote materialization path is empty or contains control characters")
        if raw == "~":
            raw = self._remote_home
        elif raw.startswith("~/"):
            raw = f"{self._remote_home.rstrip('/')}/{raw[2:]}"
        if not posixpath.isabs(raw):
            raise ValueError("Remote materialization requires an absolute path or ~/ path")
        normalized = posixpath.normpath(raw)
        # POSIX permits implementation-defined semantics for exactly two
        # leading slashes. SSH targets are addressed from one filesystem root,
        # so collapse them before prefix-based security checks.
        if normalized.startswith("//"):
            normalized = "/" + normalized.lstrip("/")
        return normalized

    def _materialize_source_is_denied(self, source_path: str) -> bool:
        remote_home = posixpath.normpath(self._remote_home)
        for root in _MATERIALIZE_DENIED_SYSTEM_ROOTS:
            # A root SSH user may export ordinary files from their own home;
            # the more-specific credential paths below remain denied.
            if root == remote_home:
                continue
            if _posix_path_is_within(source_path, root):
                return True
        for relative in _MATERIALIZE_DENIED_HOME_DIRS:
            if _posix_path_is_within(
                source_path,
                posixpath.join(remote_home, relative),
            ):
                return True
        hermes_home = posixpath.join(remote_home, ".hermes")
        for relative in _MATERIALIZE_HERMES_SECRET_FILES:
            if _posix_path_is_within(
                source_path,
                posixpath.join(hermes_home, relative),
            ):
                return True
        for relative in _MATERIALIZE_HERMES_SECRET_DIRS:
            if _posix_path_is_within(
                source_path,
                posixpath.join(hermes_home, relative),
            ):
                return True
        return False

    def _materialize_source_is_trusted_cache(self, source_path: str) -> bool:
        cache_root = posixpath.join(self._remote_home, ".hermes", "cache")
        return any(
            _posix_path_is_within(source_path, posixpath.join(cache_root, name))
            for name in _MATERIALIZE_TRUSTED_CACHE_DIRS
        )

    def _inspect_materialize_source(self, source_path: str, timeout: int) -> dict:
        """Resolve symlinks and stat a remote file without transferring bytes."""
        script = (
            "import json, os, stat, sys\n"
            "path = os.path.realpath(sys.argv[1])\n"
            "try:\n"
            "    info = os.stat(path)\n"
            "except OSError as exc:\n"
            "    print(json.dumps({'error': str(exc)}))\n"
            "    raise SystemExit(2)\n"
            "if not stat.S_ISREG(info.st_mode):\n"
            "    print(json.dumps({'error': 'not a regular file'}))\n"
            "    raise SystemExit(3)\n"
            "print(json.dumps({'source_path': path, 'size': info.st_size, "
            "'mtime': info.st_mtime, 'device': info.st_dev, 'inode': info.st_ino}))\n"
        )
        cmd = self._build_ssh_command()
        cmd.append(
            f"python3 -c {shlex.quote(script)} {shlex.quote(source_path)}"
        )
        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Remote file metadata check timed out") from exc

        lines = [line for line in result.stdout.splitlines() if line.strip()]
        payload = None
        if lines:
            try:
                payload = json.loads(lines[-1])
            except json.JSONDecodeError:
                payload = None
        if result.returncode != 0 or not isinstance(payload, dict):
            detail = ""
            if isinstance(payload, dict):
                detail = str(payload.get("error") or "")
            if not detail:
                detail = result.stderr.strip() or "remote metadata check failed"
            raise RuntimeError(detail)
        if payload.get("error"):
            raise RuntimeError(str(payload["error"]))
        try:
            return {
                "source_path": str(payload["source_path"]),
                "size": int(payload["size"]),
                "mtime": float(payload["mtime"]),
                "device": int(payload["device"]),
                "inode": int(payload["inode"]),
            }
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("Remote file metadata response was invalid") from exc

    def materialize_file(
        self,
        source_path: str,
        destination_path: str | Path,
        *,
        max_bytes: int,
        timeout: int,
        require_recent_seconds: float | None = None,
    ) -> dict:
        """Copy one safe, bounded remote file onto the gateway host."""
        if max_bytes <= 0:
            raise ValueError("Remote file materialization requires a positive size limit")
        if timeout <= 0:
            raise ValueError("Remote file materialization requires a positive timeout")
        deadline = _monotonic() + timeout

        def _remaining_timeout() -> int:
            remaining = deadline - _monotonic()
            if remaining <= 0:
                raise RuntimeError("Remote file materialization timed out")
            return max(1, ceil(remaining))

        requested = self._normalize_materialize_source(source_path)
        if self._materialize_source_is_denied(requested):
            raise PermissionError("Remote materialization path is protected")

        metadata = self._inspect_materialize_source(requested, _remaining_timeout())
        canonical = self._normalize_materialize_source(metadata["source_path"])
        if self._materialize_source_is_denied(canonical):
            raise PermissionError("Resolved remote materialization path is protected")

        size = int(metadata["size"])
        if size > max_bytes:
            raise ValueError(
                f"Remote file is too large to materialize ({size} bytes > {max_bytes} bytes)"
            )
        if (
            require_recent_seconds is not None
            and require_recent_seconds > 0
            and not self._materialize_source_is_trusted_cache(canonical)
            and (time.time() - float(metadata["mtime"])) > require_recent_seconds
        ):
            raise PermissionError("Remote file is not recent enough for strict media delivery")

        transfer_timeout = _remaining_timeout()

        destination = Path(destination_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        transfer_script = (
            "import os, stat, sys\n"
            "path = sys.argv[1]\n"
            "limit, expected_dev, expected_ino, expected_size = map(int, sys.argv[2:])\n"
            "flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0)\n"
            "try:\n"
            "    fd = os.open(path, flags)\n"
            "except OSError as exc:\n"
            "    print(str(exc), file=sys.stderr)\n"
            "    raise SystemExit(2)\n"
            "with os.fdopen(fd, 'rb') as source:\n"
            "    info = os.fstat(source.fileno())\n"
            "    if (not stat.S_ISREG(info.st_mode) or info.st_dev != expected_dev "
            "or info.st_ino != expected_ino or info.st_size != expected_size):\n"
            "        print('remote file changed after metadata check', file=sys.stderr)\n"
            "        raise SystemExit(3)\n"
            "    remaining = limit + 1\n"
            "    while remaining > 0:\n"
            "        chunk = source.read(min(65536, remaining))\n"
            "        if not chunk:\n"
            "            break\n"
            "        sys.stdout.buffer.write(chunk)\n"
            "        remaining -= len(chunk)\n"
        )
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb",
                prefix=f".{destination.name}.",
                suffix=".part",
                dir=destination.parent,
                delete=False,
            ) as staged:
                temp_path = Path(staged.name)
                cmd = self._build_ssh_command()
                cmd.append(
                    "python3 -c "
                    f"{shlex.quote(transfer_script)} "
                    f"{shlex.quote(canonical)} {max_bytes} "
                    f"{int(metadata['device'])} {int(metadata['inode'])} {size}"
                )
                try:
                    result = subprocess.run(
                        cmd,
                        stdout=staged,
                        stderr=subprocess.PIPE,
                        timeout=transfer_timeout,
                        stdin=subprocess.DEVNULL,
                        check=False,
                    )
                except subprocess.TimeoutExpired as exc:
                    raise RuntimeError("Remote file transfer timed out") from exc

            if result.returncode != 0:
                stderr = result.stderr.decode(errors="replace").strip()
                raise RuntimeError(stderr or "remote file transfer failed")

            actual_size = temp_path.stat().st_size
            if actual_size > max_bytes:
                raise ValueError(
                    f"Remote file grew beyond the transfer limit ({actual_size} bytes > {max_bytes} bytes)"
                )
            if actual_size != size:
                raise RuntimeError(
                    f"Remote file changed during transfer (expected {size} bytes, received {actual_size})"
                )
            os.replace(temp_path, destination)
            temp_path = None
            return {
                "source_path": canonical,
                "path": str(destination),
                "size": actual_size,
                "mtime": float(metadata["mtime"]),
            }
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink()
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # File sync (via FileSyncManager)
    # ------------------------------------------------------------------

    def _ensure_remote_dirs(self) -> None:
        """Create base ~/.hermes directory tree on remote in one SSH call."""
        base = f"{self._remote_home}/.hermes"
        self._run_ssh(quoted_mkdir_command([base, f"{base}/skills", f"{base}/credentials", f"{base}/cache"]),
                      timeout=10)

    def _scp_upload(self, host_path: str, remote_path: str) -> None:
        """Upload a single file via scp over ControlMaster."""
        self._run_ssh(f"mkdir -p {shlex.quote(str(Path(remote_path).parent))}", timeout=10)
        scp_cmd = ["scp"] + (["-o", f"ControlPath={self.control_socket}"] if _SSH_MULTIPLEX else [])
        scp_cmd += self._target_flags("-P") + [host_path, f"{self.user}@{self.host}:{remote_path}"]
        result = run_capture(scp_cmd, timeout=30)
        if result.returncode != 0:
            raise _sync_error(f"scp failed: {result.stderr.strip()}", f"File sync to {self.user}@{self.host}")

    def _ssh_bulk_upload(self, files: list[tuple[str, str]]) -> None:
        """Upload many files in one tar-over-SSH stream: local ``tar c`` piped through one SSH
        connection to remote ``tar x``, after a single batched ``mkdir -p``."""
        if not files:
            return
        base = f"{self._remote_home}/.hermes"
        parents = unique_parent_dirs(files)
        if parents:
            self._run_ssh_checked(quoted_mkdir_command(parents), 30, "remote mkdir failed",
                                  f"Remote directory setup on {self.host}")

        # Symlink staging avoids fragile GNU tar --transform rules. On Windows
        # without Developer Mode symlink creation raises OSError winerror 1314;
        # only that case falls back to a plain copy, other OSErrors re-raise.
        with tempfile.TemporaryDirectory(prefix="hermes-ssh-bulk-") as staging:
            for host_path, remote_path in files:
                try:
                    rel_remote = os.path.relpath(remote_path, base)
                except ValueError as exc:
                    raise RuntimeError(f"remote path {remote_path!r} is not under sync base {base!r}") from exc
                if rel_remote == "." or rel_remote.startswith("../"):
                    raise RuntimeError(f"remote path {remote_path!r} escapes sync base {base!r}")
                staged = os.path.join(staging, rel_remote)
                os.makedirs(os.path.dirname(staged), exist_ok=True)
                try:
                    os.symlink(os.path.abspath(host_path), staged)
                except OSError as e:
                    if getattr(e, "winerror", None) != 1314:
                        raise
                    shutil.copy2(host_path, staged)

            # --no-overwrite-dir keeps tar from stamping the staging dir's mode onto
            # existing dirs (e.g. /home/<user>); a umask-002 0775 home breaks sshd StrictModes.
            ssh_cmd = self._build_ssh_command() + [f"tar xf - --no-overwrite-dir -C {shlex.quote(base)}"]
            tar_proc = subprocess.Popen(["tar", "-chf", "-", "-C", staging, "."], stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            try:
                ssh_proc = subprocess.Popen(ssh_cmd, stdin=tar_proc.stdout,
                                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except Exception:
                tar_proc.kill()
                tar_proc.wait()
                raise
            stdout = tar_proc.stdout
            assert stdout is not None  # the tar process was spawned with stdout=PIPE
            stdout.close()  # let tar_proc receive SIGPIPE if ssh_proc exits early
            try:
                _, ssh_stderr = ssh_proc.communicate(timeout=120)
                # communicate() (not wait()) drains stderr so tar can't deadlock on >PIPE_BUF errors.
                if tar_proc.poll() is None:
                    _, tar_stderr_raw = tar_proc.communicate(timeout=10)
                else:
                    tar_stderr_raw = tar_proc.stderr.read() if tar_proc.stderr else b""
            except subprocess.TimeoutExpired:
                for proc in (tar_proc, ssh_proc):
                    proc.kill()
                for proc in (tar_proc, ssh_proc):
                    proc.wait()  # kill both first, then reap: never wait on one while the other blocks
                raise EnvironmentConnectionError(
                    "SSH bulk upload timed out",
                    retry_hint=f"Bulk file sync to {self.host} timed out — check the connection and retry.")
            if tar_proc.returncode != 0:
                raise RuntimeError(f"tar create failed (rc={tar_proc.returncode}): "
                                   f"{tar_stderr_raw.decode(errors='replace').strip()}")
            if ssh_proc.returncode != 0:
                raise _sync_error(f"tar extract over SSH failed (rc={ssh_proc.returncode}): "
                                  f"{ssh_stderr.decode(errors='replace').strip()}",
                                  f"File sync over SSH to {self.host}", what="the connection")
        logger.debug("SSH: bulk-uploaded %d file(s) via tar pipe", len(files))

    def _ssh_bulk_download(self, dest: Path) -> None:
        """Download remote .hermes/ as a tar archive."""
        # Tar from / with the full path so archive entries keep absolute paths
        # (home/user/.hermes/skills/f.py), matching _pushed_hashes keys.
        rel_base = f"{self._remote_home}/.hermes".lstrip("/")
        # Live sockets inside .hermes (gateway.sock and friends) cannot be archived: tar prints
        # "socket ignored" and some builds exit 2, which failed every sync-back and left a
        # multi-GB temp tar behind on each retry. Exclude them up front.
        ssh_cmd = self._build_ssh_command() + [
            f"tar cf - --exclude='*.sock' -C / {shlex.quote(rel_base)}"]
        with open(dest, "wb") as f:
            result = subprocess.run(ssh_cmd, stdin=subprocess.DEVNULL, stdout=f, stderr=subprocess.PIPE, timeout=120, check=False)
        if result.returncode != 0:
            stderr = result.stderr.decode(errors="replace").strip()
            # A socket not named *.sock is the only rc=2 we knowingly accept, and only when
            # nothing else was reported — anchored to the diagnostic suffix so a filename merely
            # containing "socket ignored" cannot sneak through. Every other status still fails.
            diagnostic_lines = [line for line in stderr.splitlines() if line.strip()]
            tolerated = result.returncode == 2 and bool(diagnostic_lines) and all(
                line.endswith(": socket ignored") for line in diagnostic_lines)
            if not tolerated:
                raise _sync_error(f"SSH bulk download failed: {stderr}",
                                  f"File sync from {self.host}")

    def _ssh_delete(self, remote_paths: list[str]) -> None:
        self._run_ssh_checked(quoted_rm_command(remote_paths), 10, "remote rm failed",
                              f"Remote file cleanup on {self.host}")

    def _before_execute(self) -> None:
        """No-op by default; SSH targets must not receive local Hermes sync."""
        if self._sync_manager is not None:
            self._sync_manager.sync()

    def _run_bash(self, cmd_string: str, *, login: bool = False, timeout: int = 120,
                  stdin_data: str | None = None) -> subprocess.Popen:
        """Forward the passthrough allowlist (skill ``required_environment_variables`` +
        ``terminal.env_passthrough``) the way docker does: ``SendEnv`` carries the names, the ssh
        client's env carries the values, so secrets never enter the remote ``bash -c`` argv. The
        remote sshd must ``AcceptEnv`` them (#14091). Profile-scoped names missing from the active
        scope are unset remotely so a shared host cannot serve another profile's value."""
        values, unset_names = (
            resolve_passthrough_env(hermes_env_loader=load_hermes_env_vars)
            if getattr(self, "_passthrough_env", True) else ({}, set())
        )
        pidfile = f"{self.get_temp_dir().rstrip('/')}/.hermes-exec-{uuid.uuid4().hex}.pid"
        script = record_exec_group(prepend_unset(cmd_string, unset_names), pidfile)
        cmd = self._build_ssh_command(send_env=values) + bash_argv(shlex.quote(script), login)
        client_env = client_env_with(values)
        proc = _popen_bash(cmd, stdin_data, env=client_env) if client_env is not None else _popen_bash(cmd, stdin_data)
        proc._hermes_exec_pidfile = pidfile  # ty: ignore[missing-attribute]  # kill metadata, not a pipe
        return proc

    def _kill_process(self, proc):
        """Kill ``proc``'s remote command over a separate ssh (the ControlMaster when one is up),
        then the local client. Killing only the client closes the channel: sshd does not signal a
        session without a pty, so the command kept running on the host. Never waits for the round
        trip (``launch_remote_kill``); the base ``_force_kill_process`` (hard exit) lands here too."""
        pidfile = getattr(proc, "_hermes_exec_pidfile", None)
        if pidfile:
            argv = self._build_ssh_command() + [shlex.join(bash_argv(exec_group_kill_script(pidfile)))]
            killer = launch_remote_kill(argv, label="ssh-remote-kill")
            if killer is not None:
                self._pending_remote_kills = [*(p for p in self._pending_remote_kills if p.poll() is None), killer]
        super()._kill_process(proc)

    def _finalizer_cleanup(self) -> None:
        # The fallback dir goes only after the LAST cleanup() (a poller still reconnects through a
        # cleaned-up env), and after it, not before: a weakref finalizer runs ahead of __del__ in
        # cyclic GC and at exit, and sync_back() would then connect through a deleted ControlPath.
        # This runs on the finalizer worker when __del__ hands the cleanup off.
        super()._finalizer_cleanup()
        if getattr(self, "_owns_control_dir", False):
            shutil.rmtree(self.control_dir, ignore_errors=True)

    def cleanup(self):
        self.stop_all_processes()
        if self._sync_manager:
            logger.info("SSH: syncing files from sandbox...")
            self._sync_manager.sync_back()
        # Kills still in flight may ride the ControlMaster ``-O exit`` closes below: let them land
        # first (bounded once for all of them; they were launched concurrently).
        wait_remote_kills(self._pending_remote_kills)
        self._pending_remote_kills = []
        for socket in self._control_sockets():
            if not socket.exists():
                continue
            with contextlib.suppress(OSError, subprocess.SubprocessError):
                cmd = ["ssh", "-o", f"ControlPath={socket}", "-O", "exit", f"{self.user}@{self.host}"]
                subprocess.run(cmd, capture_output=True, timeout=5, stdin=subprocess.DEVNULL, check=False)
            with contextlib.suppress(OSError):
                socket.unlink()
