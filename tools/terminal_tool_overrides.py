"""Per-session/task backend override helpers for tools.terminal_tool."""
from __future__ import annotations

import hashlib
import logging
import os
import re
from typing import Any, Optional

from gateway.session_context import get_session_env
from gateway.ssh_switch_env import projection_update_active, retire_env
from terminal_backends.config import _is_container_backend, _is_unusable_container_cwd

logger = logging.getLogger(__name__)

_BACKEND_OVERRIDE_KEYS = frozenset({
    "env_type", "docker_image", "modal_image", "singularity_image", "daytona_image",
    "ssh_host", "ssh_user", "ssh_port", "ssh_key", "ssh_identities_only",
    "ssh_known_hosts", "ssh_host_key_policy", "ssh_persistent",
})

_SESSION_ENV_KEY_SAFE_RE = re.compile(r"[^a-z0-9-]+")


def _session_environment_key_from_raw(session_key: str) -> str:
    """Turn an arbitrary gateway session key into a safe container/task key."""
    raw = str(session_key or "").strip()
    if not raw:
        return ""
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]
    slug = _SESSION_ENV_KEY_SAFE_RE.sub("-", raw.lower()).strip("-") or "session"
    slug = slug[:32].rstrip("-") or "session"
    return f"session-{slug}-{digest}"


def _current_session_environment_key() -> str:
    """Return the terminal environment key for the active gateway session."""
    try:
        session_key = get_session_env("HERMES_SESSION_KEY", "")
    except Exception:
        logger.debug("Session context lookup failed; falling back to env", exc_info=True)
        session_key = os.getenv("HERMES_SESSION_KEY", "")
    return _session_environment_key_from_raw(session_key)


def apply_task_env_overrides(config: dict[str, Any], overrides: dict[str, Any] | None) -> dict[str, Any]:
    """Return terminal config with per-task backend overrides applied."""
    merged = dict(config or {})
    ov = overrides or {}
    if ov.get("env_type"):
        merged["env_type"] = str(ov["env_type"])
    if ov.get("cwd"):
        override_cwd = str(ov["cwd"])
        if _is_container_backend(merged.get("env_type")) and _is_unusable_container_cwd(override_cwd):
            logger.info(
                "Ignoring host/relative cwd override %r for %s backend; using %r instead.",
                override_cwd, merged.get("env_type"), merged.get("cwd"),
            )
        else:
            merged["cwd"] = override_cwd
    for key in ("ssh_host", "ssh_user", "ssh_key", "ssh_known_hosts", "ssh_host_key_policy"):
        if key in ov:
            merged[key] = str(ov.get(key) or "")
    for key in ("ssh_identities_only", "ssh_persistent"):
        if key in ov:
            merged[key] = bool(ov.get(key))
    if "ssh_port" in ov:
        try:
            merged["ssh_port"] = int(ov.get("ssh_port") or 22)
        except (TypeError, ValueError):
            merged["ssh_port"] = 22
    return merged


def evict_environments_for_keys(
    task_id: str,
    keys: set[str],
    active_environments: dict[str, Any],
    last_activity: dict[str, float],
    env_lock: Any,
) -> None:
    """Pop cached terminal/file environments for *keys* and stop or retire them."""
    evicted = []
    with env_lock:
        for key in keys:
            env = active_environments.pop(key, None)
            last_activity.pop(key, None)
            if env is not None:
                evicted.append(env)
    try:
        from tools.builtin.files.tool import clear_file_ops_cache  # health: allow PLC0415 -- breaks terminal/file_tools cycle
        for key in keys:
            clear_file_ops_cache(key)
    except Exception:
        logger.debug("Error clearing file ops cache for evicted task %s", task_id, exc_info=True)
    for env in evicted:
        if projection_update_active():
            retire_env(env)
            continue
        try:
            for attr in ("cleanup", "stop", "terminate"):
                fn = getattr(env, attr, None)
                if callable(fn):
                    fn()
                    break
        except Exception:
            logger.debug("Error cleaning evicted environment for task %s", task_id, exc_info=True)
