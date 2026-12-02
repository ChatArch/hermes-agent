"""Tests for /compress --preview/--dry-run/--aggressive flags and the
/compact alias (PR #3243 salvage).

Covers the pure helpers in ``hermes_cli.partial_compress`` plus alias
resolution in the command registry. The CLI and gateway surfaces both
route through these helpers, so the flag semantics are pinned here once.
"""

from hermes_cli.commands import COMMANDS, resolve_command
from hermes_cli.partial_compress import (
    DEFAULT_KEEP_LAST,
    extract_compress_flags,
    parse_partial_compress_args,
    summarize_compress_preview,
)


def _history(n_pairs: int) -> list[dict[str, str]]:
    h: list[dict[str, str]] = []
    for i in range(n_pairs):
        h.append({"role": "user", "content": f"u{i}"})
        h.append({"role": "assistant", "content": f"a{i}"})
    return h


# ── /compact alias resolution ─────────────────────────────────────────


def test_compact_resolves_to_compress():
    cmd = resolve_command("compact")
    assert cmd is not None
    assert cmd.name == "compress"
    assert "compact" in cmd.aliases




def test_compact_listed_in_flat_commands():
    assert "/compact" in COMMANDS
    assert "alias for /compress" in COMMANDS["/compact"]




def test_compress_local_rescue_command_registered():
    cmd = resolve_command("compress-local")
    assert cmd is not None
    assert cmd.name == "compress-local"
    assert cmd.aliases == ()
    assert cmd.gateway_only is True


def test_compress_local_has_no_extra_aliases():
    assert resolve_command("compact-local") is None
    assert resolve_command("rescue-compress") is None


# ── extract_compress_flags ────────────────────────────────────────────



def test_no_flags_passthrough():
    rest, preview, aggressive = extract_compress_flags("here 3")
    assert rest == "here 3"
    assert preview is False
    assert aggressive is False




def test_dry_run_is_preview():
    for form in ("--dry-run", "--dryrun", "--DRY-RUN"):
        _, preview, _ = extract_compress_flags(form)
        assert preview is True, form


def test_flags_coexist_with_focus_topic():
    rest, preview, _ = extract_compress_flags("database schema --dry-run")
    assert rest == "database schema"
    assert preview is True
    partial, _, focus = parse_partial_compress_args(rest)
    assert partial is False and focus == "database schema"


# ── summarize_compress_preview ────────────────────────────────────────


def test_preview_full_compress_counts():
    hist = _history(5)
    report = summarize_compress_preview(hist, False, DEFAULT_KEEP_LAST, None, 1234)
    assert report["head_count"] == 10
    assert report["tail_count"] == 0
    assert report["total"] == 10
    assert report["partial"] is False


def test_preview_partial_boundary_counts():
    hist = _history(5)
    report = summarize_compress_preview(hist, True, 2, None, 999)
    # Keeping last 2 exchanges = 4 tail messages, 6 head messages.
    assert report["head_count"] == 6
    assert report["tail_count"] == 4
    assert report["partial"] is True


def test_preview_is_side_effect_free():
    hist = _history(4)
    before = [dict(m) for m in hist]
    summarize_compress_preview(hist, True, 1, None, 10)
    assert hist == before


def test_local_fallback_only_requires_explicit_compressor_support() -> None:
    """The rescue flag must not be hidden inside **kwargs-only plugin signatures."""
    from agent.conversation_compression import _supported_compression_kwargs

    def _kwargs_only_compress(messages, **kwargs):
        return messages

    def _explicit_local_compress(messages, local_fallback_only=False, **kwargs):
        return messages

    common = {
        "current_tokens": 120_000,
        "focus_topic": None,
        "force": True,
        "memory_context": "",
        "local_fallback_only": True,
    }

    kwargs_only = _supported_compression_kwargs(_kwargs_only_compress, **common)
    explicit = _supported_compression_kwargs(_explicit_local_compress, **common)

    assert "local_fallback_only" not in kwargs_only
    assert explicit["local_fallback_only"] is True
