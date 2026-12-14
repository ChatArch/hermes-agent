"""Resolve outbound MEDIA resource references onto the gateway filesystem."""

from __future__ import annotations

import logging
import os
import re
import uuid
from dataclasses import dataclass
from math import ceil
from pathlib import Path
from time import monotonic as _monotonic
from typing import Any
from urllib.parse import unquote, urlsplit

logger = logging.getLogger(__name__)

_ENV_UNSET = object()
MEDIA_RESOURCE_URI_RE = re.compile(
    r'''[`"']?MEDIA:\s*[`"']?'''
    r'''(?P<uri>(?:file|ssh)://[^\s\n`"',;\)\]}]+)'''
    r'''(?=[\s`"',;:\)\]}]|$)[`"']?''',
    re.IGNORECASE,
)

_MAX_REMOTE_MEDIA_REFS = 10


@dataclass(frozen=True)
class ArtifactRef:
    scheme: str
    path: str
    authority: str | None = None


@dataclass(frozen=True)
class MediaMaterializationFailure:
    source_path: str
    error: str


@dataclass(frozen=True)
class MediaMaterializationResult:
    response: str
    materialized_paths: tuple[str, ...] = ()
    failures: tuple[MediaMaterializationFailure, ...] = ()


def _mask_json_resource_media(content: str) -> str:
    """Mask resource URI directives embedded inside serialized JSON values."""
    if '"' not in content or "MEDIA:" not in content:
        return content
    chars = list(content)
    for match in re.finditer(r'(?<=[:,{\[])\s*"((?:[^"\\\n]|\\.)*)"', content):
        if re.search(r"MEDIA:\s*(?:file|ssh)://", match.group(1), re.IGNORECASE):
            for index in range(match.start(1), match.end(1)):
                if chars[index] != "\n":
                    chars[index] = " "
    return "".join(chars)


def _clean_legacy_path(value: str) -> str:
    path = str(value or "").strip()
    if len(path) >= 2 and path[0] == path[-1] and path[0] in "`\"'":
        path = path[1:-1].strip()
    return path.lstrip("`\"'").rstrip("`\"',.;:)}]")


def _parse_resource(value: str, *, ssh_alias: str | None) -> ArtifactRef:
    raw = _clean_legacy_path(value)
    lowered = raw.lower()
    if lowered.startswith("file://"):
        parsed = urlsplit(raw)
        if parsed.query or parsed.fragment or parsed.username or parsed.password or parsed.port:
            raise ValueError("file URI must not contain credentials, port, query, or fragment")
        if parsed.netloc not in {"", "localhost"}:
            raise ValueError("file URI authority must be empty or localhost")
        path = unquote(parsed.path)
        if os.name == "nt" and re.match(r"^/[A-Za-z]:/", path):
            path = path[1:]
        if not path:
            raise ValueError("file URI path is empty")
        return ArtifactRef(scheme="file", path=path)

    if lowered.startswith("ssh://"):
        parsed = urlsplit(raw)
        if parsed.query or parsed.fragment or parsed.username or parsed.password or parsed.port:
            raise ValueError("ssh URI must not contain credentials, port, query, or fragment")
        authority = parsed.netloc.strip()
        if not authority:
            raise ValueError("ssh URI requires a target alias")
        if not ssh_alias or authority.lower() != str(ssh_alias).strip().lower():
            raise PermissionError("ssh URI target does not match the current session binding")
        path = unquote(parsed.path)
        if not path.startswith("/"):
            raise ValueError("ssh URI requires an absolute remote path")
        return ArtifactRef(scheme="ssh", authority=authority, path=path)

    return ArtifactRef(scheme="legacy", path=raw, authority=ssh_alias)


def _cache_dir_for_suffix(suffix: str) -> Path:
    from gateway.platforms.base import (
        get_audio_cache_dir,
        get_document_cache_dir,
        get_image_cache_dir,
        get_video_cache_dir,
    )

    if suffix in {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff", ".svg"}:
        return get_image_cache_dir()
    if suffix in {".mp3", ".wav", ".ogg", ".opus", ".m4a", ".flac"}:
        return get_audio_cache_dir()
    if suffix in {".mp4", ".mov", ".avi", ".mkv", ".webm", ".3gp"}:
        return get_video_cache_dir()
    return get_document_cache_dir()


def _destination_for(ref: ArtifactRef, cache_dir: Path | None) -> Path:
    suffix = Path(ref.path).suffix.lower()
    target_dir = cache_dir if cache_dir is not None else _cache_dir_for_suffix(suffix)
    target_dir.mkdir(parents=True, exist_ok=True)
    return target_dir / f"remote_{uuid.uuid4().hex[:12]}{suffix}"


def _candidate_task_ids(task_id: str, fallback_task_ids: tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    candidates: list[str] = []
    for candidate in (task_id, *fallback_task_ids):
        candidate = str(candidate or "").strip()
        if not candidate or candidate in seen:
            continue
        seen.add(candidate)
        candidates.append(candidate)
    return tuple(candidates)


def _active_materialization_env(task_ids: tuple[str, ...]) -> Any | None:
    try:
        from terminal_backends.lifecycle import get_active_env
    except Exception:
        logger.debug("Remote MEDIA active environment lookup unavailable", exc_info=True)
        return None

    for candidate_task_id in task_ids:
        try:
            candidate_env = get_active_env(candidate_task_id)
        except Exception:
            logger.debug("Remote MEDIA active environment lookup failed", exc_info=True)
            continue
        if candidate_env is not None and getattr(
            candidate_env, "supports_file_materialization", False
        ):
            return candidate_env
    return None


def _task_overrides_match_ssh_alias(task_id: str, ssh_alias: str | None) -> bool:
    """Return True when *task_id* is explicitly bound to the current SSH alias."""
    if not ssh_alias:
        return False
    try:
        from tools.terminal_tool import resolve_task_overrides

        overrides = resolve_task_overrides(task_id)
    except Exception:
        logger.debug("Remote MEDIA task binding lookup failed", exc_info=True)
        return False
    if str(overrides.get("env_type") or "").strip().lower() != "ssh":
        return False
    override_alias = str(overrides.get("ssh_alias") or "").strip()
    return override_alias.lower() == str(ssh_alias).strip().lower()


def _bound_materialization_env(
    task_ids: tuple[str, ...],
    *,
    ssh_alias: str | None,
) -> Any | None:
    """Create/reuse a file-materializing env for the current SSH binding.

    ``get_active_env()`` is intentionally non-creating.  In a gateway turn the
    model may emit an explicit ``MEDIA:ssh://...`` reference without having used
    a terminal/file tool in that turn, or after the previous idle environment was
    cleaned up.  The section binding has already been registered as task env
    overrides before the agent ran; use the file-tool factory to recreate the
    same bounded SSH env instead of failing closed just because no active env is
    currently cached.
    """
    if not ssh_alias:
        return None

    last_error: Exception | None = None
    for candidate_task_id in task_ids:
        if not _task_overrides_match_ssh_alias(candidate_task_id, ssh_alias):
            continue
        try:
            from tools.builtin.files.tool import _get_file_ops

            file_ops = _get_file_ops(candidate_task_id)
            candidate_env = getattr(file_ops, "env", None)
        except Exception as exc:
            logger.debug("Remote MEDIA bound environment creation failed", exc_info=True)
            last_error = exc
            continue
        if candidate_env is not None and getattr(
            candidate_env, "supports_file_materialization", False
        ):
            return candidate_env

    if last_error is not None:
        raise RuntimeError(
            "failed to create current SSH materialization environment"
        ) from last_error
    return None


def _media_spans(response: str):
    from gateway.platforms.base import (
        BasePlatformAdapter,
        MEDIA_EXTENSIONLESS_TAG_RE,
        MEDIA_TAG_CLEANUP_RE,
    )

    masked = BasePlatformAdapter._mask_protected_spans(response)
    masked = BasePlatformAdapter._mask_json_string_media(masked)
    masked = _mask_json_resource_media(masked)

    spans = []

    def _append_non_overlapping(pattern, group_name):
        for match in pattern.finditer(masked):
            start, end = match.span()
            if any(not (end <= seen_start or start >= seen_end) for seen_start, seen_end, _ in spans):
                continue
            spans.append((start, end, match.group(group_name)))

    # URI refs must win before the two legacy path patterns. The extensionless
    # matcher intentionally overlaps known-extension paths, so dedupe by span.
    _append_non_overlapping(MEDIA_RESOURCE_URI_RE, "uri")
    _append_non_overlapping(MEDIA_TAG_CLEANUP_RE, "path")
    _append_non_overlapping(MEDIA_EXTENSIONLESS_TAG_RE, "path")
    spans.sort(key=lambda item: item[0])
    return spans


def _resolve_effective_max_bytes(max_bytes: int | None, default_max: int) -> int:
    effective_max = max_bytes
    if effective_max is None:
        try:
            from gateway.platforms.base import get_inbound_media_max_bytes  # health: allow PLC0415 -- breaks gateway.platforms.base cycle
            effective_max = get_inbound_media_max_bytes()
        except Exception:
            logger.debug("Remote MEDIA size limit lookup failed", exc_info=True)
            effective_max = default_max
    return int(effective_max) if effective_max and effective_max > 0 else default_max


def _materialize_remote_ref(
    ref: ArtifactRef,
    *,
    env: Any,
    target_cache: Path | None,
    remaining_bytes: int,
    remaining_seconds: float,
    validate_media_delivery_path: Any,
    recent_window: float | None,
) -> tuple[str, int]:
    if remaining_bytes <= 0:
        raise ValueError("remote MEDIA response exceeds the total transfer limit")
    if remaining_seconds <= 0:
        raise TimeoutError("remote MEDIA response deadline exceeded")
    destination = _destination_for(ref, target_cache)
    try:
        metadata = env.materialize_file(
            ref.path,
            destination,
            max_bytes=remaining_bytes,
            timeout=max(1, ceil(remaining_seconds)),
            require_recent_seconds=recent_window,
        )
        local_path = validate_media_delivery_path(str(destination))
        if not local_path:
            raise RuntimeError("materialized file failed gateway media validation")
        actual_size = destination.stat().st_size
        reported_size = int(metadata.get("size", actual_size))
        if reported_size != actual_size:
            raise RuntimeError("materialized file size metadata did not match the gateway file")
        return local_path, actual_size
    except Exception:
        try:
            destination.unlink(missing_ok=True)
        except OSError:
            logger.debug("Remote MEDIA rejected destination cleanup failed", exc_info=True)
        raise


def _resolve_single_media_span(
    raw_value: str,
    *,
    ssh_alias: str | None,
    task_ids: tuple[str, ...],
    env_box: list[Any],
    may_create_bound_env: bool,
    resolved_refs: dict[ArtifactRef, str | Exception],
    attempted_remote_refs: set[ArtifactRef],
    target_cache: Path | None,
    effective_max: int,
    materialized_bytes: int,
    response_deadline: float,
    validate_media_delivery_path: Any,
    recent_window: float | None,
) -> tuple[str | None, str | None, int]:
    ref = _parse_resource(raw_value, ssh_alias=ssh_alias)
    if ref.scheme == "file":
        local_path = validate_media_delivery_path(ref.path)
        if not local_path:
            raise ValueError("file URI is not a safe gateway-local file")
        return f"MEDIA:{local_path}", None, 0
    if ref.scheme == "legacy":
        if validate_media_delivery_path(ref.path):
            return None, None, 0
        if may_create_bound_env and env_box[0] is None:
            env_box[0] = _bound_materialization_env(task_ids, ssh_alias=ssh_alias)
        if env_box[0] is None or not getattr(env_box[0], "supports_file_materialization", False):
            return None, None, 0
    elif ref.scheme == "ssh":
        if may_create_bound_env and env_box[0] is None:
            env_box[0] = _bound_materialization_env(task_ids, ssh_alias=ssh_alias)
        if env_box[0] is None or not getattr(env_box[0], "supports_file_materialization", False):
            raise RuntimeError("current SSH environment cannot materialize files")
    cached = resolved_refs.get(ref)
    if isinstance(cached, Exception):
        raise cached
    if isinstance(cached, str):
        return f"MEDIA:{cached}", None, 0
    if len(attempted_remote_refs) >= _MAX_REMOTE_MEDIA_REFS:
        raise ValueError(f"remote MEDIA response exceeds the {_MAX_REMOTE_MEDIA_REFS}-file limit")
    attempted_remote_refs.add(ref)
    local_path, actual_size = _materialize_remote_ref(
        ref,
        env=env_box[0],
        target_cache=target_cache,
        remaining_bytes=effective_max - materialized_bytes,
        remaining_seconds=response_deadline - _monotonic(),
        validate_media_delivery_path=validate_media_delivery_path,
        recent_window=recent_window,
    )
    resolved_refs[ref] = local_path
    return f"MEDIA:{local_path}", local_path, actual_size


def materialize_response_media(
    response: str,
    *,
    task_id: str,
    fallback_task_ids: tuple[str, ...] = (),
    ssh_alias: str | None = None,
    env: Any = _ENV_UNSET,
    cache_dir: str | Path | None = None,
    max_bytes: int | None = None,
    timeout: int = 60,
) -> MediaMaterializationResult:
    """Rewrite explicit file/SSH MEDIA references to gateway-local paths."""
    if not response or "MEDIA:" not in response:
        return MediaMaterializationResult(response=response)

    from gateway.platforms.base import (  # health: allow PLC0415 -- breaks gateway.platforms.base cycle
        DEFAULT_INBOUND_MEDIA_MAX_BYTES,
        MEDIA_DELIVERY_STRICT_ENV,
        _TRUTHY,
        _media_delivery_recency_seconds,
        validate_media_delivery_path,
    )

    task_ids = _candidate_task_ids(task_id, fallback_task_ids)
    may_create_bound_env = env is _ENV_UNSET
    env_box = [_active_materialization_env(task_ids) if env is _ENV_UNSET else env]
    effective_max = _resolve_effective_max_bytes(max_bytes, DEFAULT_INBOUND_MEDIA_MAX_BYTES)
    target_cache = Path(cache_dir) if cache_dir is not None else None
    response_deadline = _monotonic() + max(1, int(timeout))
    recent_window = (
        _media_delivery_recency_seconds()
        if os.environ.get(MEDIA_DELIVERY_STRICT_ENV, "0").strip().lower() in _TRUTHY
        else None
    )
    replacements: list[tuple[int, int, str]] = []
    materialized: list[str] = []
    failures: list[MediaMaterializationFailure] = []
    resolved_refs: dict[ArtifactRef, str | Exception] = {}
    attempted_remote_refs: set[ArtifactRef] = set()
    materialized_bytes = 0

    for start, end, raw_value in _media_spans(response):
        source_for_error = _clean_legacy_path(raw_value)
        try:
            replacement, new_local, added_bytes = _resolve_single_media_span(
                raw_value,
                ssh_alias=ssh_alias,
                task_ids=task_ids,
                env_box=env_box,
                may_create_bound_env=may_create_bound_env,
                resolved_refs=resolved_refs,
                attempted_remote_refs=attempted_remote_refs,
                target_cache=target_cache,
                effective_max=effective_max,
                materialized_bytes=materialized_bytes,
                response_deadline=response_deadline,
                validate_media_delivery_path=validate_media_delivery_path,
                recent_window=recent_window,
            )
            if new_local:
                materialized.append(new_local)
                materialized_bytes += added_bytes
            if replacement is not None:
                replacements.append((start, end, replacement))
        except Exception as exc:
            try:
                parsed = _parse_resource(raw_value, ssh_alias=ssh_alias)
                resolved_refs[parsed] = exc
            except Exception:
                logger.debug("Remote MEDIA failed reference could not be cached", exc_info=True)
            failures.append(MediaMaterializationFailure(source_path=source_for_error, error=str(exc)))
            replacements.append((start, end, ""))
            logger.warning("Remote MEDIA materialization failed: %s: %s", type(exc).__name__, exc, exc_info=True)

    if not replacements:
        return MediaMaterializationResult(response=response)
    rewritten = response
    for start, end, repl in sorted(replacements, reverse=True):
        rewritten = rewritten[:start] + repl + rewritten[end:]
    rewritten = re.sub(r"\n{3,}", "\n\n", rewritten).strip()
    return MediaMaterializationResult(
        response=rewritten, materialized_paths=tuple(materialized), failures=tuple(failures),
    )


async def deliver_inline_response_media(adapter: Any, event: Any, extracted: Any, metadata: Any, reply_to: Any) -> Any:
    """Send a single Feishu image inline with its caption so text+image stay in one topic reply."""
    platform_val = str(getattr(getattr(adapter, "platform", None), "value", getattr(adapter, "platform", "")) or "").strip().lower()
    if (platform_val != "feishu" or len(extracted.media_files) != 1
            or extracted.images or extracted.local_files or extracted.force_document_attachments):
        return None
    path, is_voice = extracted.media_files[0]
    if is_voice or Path(path).suffix.lower() not in {".jpg", ".jpeg", ".png", ".webp", ".gif"}:
        return None
    try:
        return await adapter.send_image_file(
            chat_id=event.source.chat_id, image_path=path, caption=extracted.text_content or None,
            reply_to=reply_to, metadata=metadata)
    except Exception:
        logger.warning("[%s] Inline image delivery failed", getattr(adapter, "name", "feishu"), exc_info=True)
        return None
