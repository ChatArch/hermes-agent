import asyncio
import logging
from pathlib import Path

from gateway.run import GatewayRunner
from terminal_backends import lifecycle as terminal_tool_lifecycle
from chatarch_custom.gateway import commands as custom_commands


class _FakeRemoteEnvironment:
    supports_file_materialization = True

    def __init__(self, payload: bytes = b"\x89PNG\r\n\x1a\nremote"):
        self.payload = payload
        self.calls = []

    def materialize_file(
        self,
        source_path,
        destination_path,
        *,
        max_bytes,
        timeout,
        require_recent_seconds=None,
    ):
        self.calls.append(
            {
                "source_path": source_path,
                "destination_path": str(destination_path),
                "max_bytes": max_bytes,
                "timeout": timeout,
                "require_recent_seconds": require_recent_seconds,
            }
        )
        destination = Path(destination_path)
        destination.write_bytes(self.payload)
        return {
            "source_path": source_path,
            "path": str(destination),
            "size": len(self.payload),
            "mtime": 1.0,
        }


class _FailingRemoteEnvironment(_FakeRemoteEnvironment):
    def materialize_file(self, *args, **kwargs):
        raise RuntimeError("remote transfer failed")


class _PartialFailingRemoteEnvironment(_FakeRemoteEnvironment):
    def materialize_file(self, source_path, destination_path, **kwargs):
        Path(destination_path).write_bytes(self.payload)
        raise RuntimeError("remote transfer failed after staging")


def test_materializes_explicit_remote_media_into_local_cache(tmp_path):
    from gateway.media_materializer import materialize_response_media

    env = _FakeRemoteEnvironment()
    result = materialize_response_media(
        "Screenshot\nMEDIA:ssh://build.example/srv/captures/page.png",
        task_id="session-1",
        ssh_alias="build.example",
        env=env,
        cache_dir=tmp_path,
        max_bytes=1024,
        timeout=9,
    )

    assert len(env.calls) == 1
    assert env.calls[0]["source_path"] == "/srv/captures/page.png"
    assert env.calls[0]["max_bytes"] == 1024
    assert env.calls[0]["timeout"] == 9
    assert "ssh://" not in result.response
    assert result.response.startswith("Screenshot\nMEDIA:")
    assert len(result.materialized_paths) == 1
    local_path = Path(result.materialized_paths[0])
    assert local_path.parent == tmp_path
    assert local_path.suffix == ".png"
    assert local_path.read_bytes() == env.payload
    assert result.failures == ()


def test_legacy_remote_path_uses_current_session_binding(tmp_path):
    from gateway.media_materializer import materialize_response_media

    env = _FakeRemoteEnvironment()
    response = "MEDIA:/srv/captures/page.png\nMEDIA:/srv/captures/page.png"
    result = materialize_response_media(
        response,
        task_id="session-1",
        env=env,
        cache_dir=tmp_path,
    )

    assert len(env.calls) == 1
    assert result.response.count(result.materialized_paths[0]) == 2


def test_preserves_existing_gateway_local_media_without_remote_copy(tmp_path):
    from gateway.media_materializer import materialize_response_media

    local_image = tmp_path / "already-local.png"
    local_image.write_bytes(b"\x89PNG\r\n\x1a\nlocal")
    env = _FakeRemoteEnvironment()

    result = materialize_response_media(
        f"MEDIA:{local_image}",
        task_id="session-1",
        env=env,
        cache_dir=tmp_path / "remote-cache",
    )

    assert result.response == f"MEDIA:{local_image}"
    assert result.materialized_paths == ()
    assert result.failures == ()
    assert env.calls == []


def test_ignores_media_examples_inside_protected_spans(tmp_path):
    from gateway.media_materializer import materialize_response_media

    env = _FakeRemoteEnvironment()
    response = (
        "```text\nMEDIA:/srv/example.png\n"
        "MEDIA:ssh://build.example/srv/example/Caddyfile\n```\n"
        "`MEDIA:/srv/inline.png`\n"
        "> MEDIA:/srv/quote.png\n"
        '{"example":"MEDIA:ssh://build.example/srv/example.png"}'
    )

    result = materialize_response_media(
        response,
        task_id="session-1",
        env=env,
        cache_dir=tmp_path,
    )

    assert result.response == response
    assert result.materialized_paths == ()
    assert result.failures == ()
    assert env.calls == []


def test_supports_quoted_remote_media_paths_with_spaces(tmp_path):
    from gateway.media_materializer import materialize_response_media

    env = _FakeRemoteEnvironment()
    result = materialize_response_media(
        'MEDIA:"/srv/captures/page one.png"',
        task_id="session-1",
        env=env,
        cache_dir=tmp_path,
    )

    assert env.calls[0]["source_path"] == "/srv/captures/page one.png"
    assert result.response == f"MEDIA:{result.materialized_paths[0]}"


def test_failed_remote_materialization_removes_directive_and_reports_failure(tmp_path, caplog):
    from gateway.media_materializer import materialize_response_media

    with caplog.at_level(logging.WARNING, logger="gateway.media_materializer"):
        result = materialize_response_media(
            "Screenshot\nMEDIA:/srv/captures/missing.png",
            task_id="session-1",
            env=_FailingRemoteEnvironment(),
            cache_dir=tmp_path,
        )

    assert result.response == "Screenshot"
    assert result.materialized_paths == ()
    assert len(result.failures) == 1
    assert result.failures[0].source_path == "/srv/captures/missing.png"
    assert "transfer failed" in result.failures[0].error
    warnings = [record for record in caplog.records if record.name == "gateway.media_materializer"]
    assert warnings and warnings[-1].exc_info is not None
    assert "/srv/captures/missing.png" not in warnings[-1].getMessage()


def test_failed_remote_materialization_removes_partial_gateway_file(tmp_path):
    from gateway.media_materializer import materialize_response_media

    result = materialize_response_media(
        "MEDIA:/srv/captures/missing.png",
        task_id="session-1",
        env=_PartialFailingRemoteEnvironment(),
        cache_dir=tmp_path,
    )

    assert result.materialized_paths == ()
    assert len(result.failures) == 1
    assert not list(tmp_path.rglob("remote_*.png"))


def test_remote_materializer_uses_gateway_selected_destination(tmp_path):
    from gateway.media_materializer import materialize_response_media

    unrelated = tmp_path / "unrelated.png"
    unrelated.write_bytes(b"\x89PNG\r\n\x1a\nunrelated")

    class _RedirectingEnvironment(_FakeRemoteEnvironment):
        def materialize_file(self, *args, **kwargs):
            result = super().materialize_file(*args, **kwargs)
            result["path"] = str(unrelated)
            return result

    cache = tmp_path / "cache"
    result = materialize_response_media(
        "MEDIA:/srv/captures/page.png",
        task_id="session-1",
        env=_RedirectingEnvironment(),
        cache_dir=cache,
    )

    assert len(result.materialized_paths) == 1
    assert Path(result.materialized_paths[0]).parent == cache
    assert Path(result.materialized_paths[0]).read_bytes().endswith(b"remote")


def test_remote_materializer_caps_unique_files_per_response(tmp_path):
    from gateway.media_materializer import materialize_response_media

    env = _FakeRemoteEnvironment()
    response = "\n".join(
        f"MEDIA:/srv/captures/page-{index}.png" for index in range(11)
    )
    result = materialize_response_media(
        response,
        task_id="session-1",
        env=env,
        cache_dir=tmp_path,
        max_bytes=1024,
    )

    assert len(env.calls) == 10
    assert len(result.materialized_paths) == 10
    assert len(result.failures) == 1
    assert "10-file limit" in result.failures[0].error


def test_remote_materializer_uses_one_response_deadline(monkeypatch, tmp_path):
    from gateway import media_materializer

    ticks = iter([0.0, 1.0, 11.0])
    monkeypatch.setattr(
        media_materializer,
        "_monotonic",
        lambda: next(ticks),
        raising=False,
    )
    env = _FakeRemoteEnvironment()
    result = media_materializer.materialize_response_media(
        "MEDIA:/srv/first.png\nMEDIA:/srv/second.png",
        task_id="session-1",
        env=env,
        cache_dir=tmp_path,
        timeout=10,
    )

    assert len(env.calls) == 1
    assert len(result.materialized_paths) == 1
    assert len(result.failures) == 1
    assert "deadline" in result.failures[0].error


def test_file_uri_normalizes_to_existing_gateway_path(tmp_path):
    from gateway.media_materializer import materialize_response_media

    local_image = tmp_path / "file uri.png"
    local_image.write_bytes(b"\x89PNG\r\n\x1a\nlocal")
    uri = local_image.as_uri()
    env = _FakeRemoteEnvironment()

    result = materialize_response_media(
        f"MEDIA:{uri}",
        task_id="session-1",
        ssh_alias="build.example",
        env=env,
        cache_dir=tmp_path / "remote-cache",
    )

    assert result.response == f"MEDIA:{local_image}"
    assert result.materialized_paths == ()
    assert result.failures == ()
    assert env.calls == []


def test_ssh_uri_must_match_current_session_binding(tmp_path):
    from gateway.media_materializer import materialize_response_media

    env = _FakeRemoteEnvironment()
    result = materialize_response_media(
        "MEDIA:ssh://other-target/srv/captures/page.png",
        task_id="session-1",
        ssh_alias="build.example",
        env=env,
        cache_dir=tmp_path,
    )

    assert result.response == ""
    assert result.materialized_paths == ()
    assert len(result.failures) == 1
    assert "does not match" in result.failures[0].error
    assert env.calls == []


def test_ssh_uri_percent_decodes_remote_path(tmp_path):
    from gateway.media_materializer import materialize_response_media

    env = _FakeRemoteEnvironment()
    result = materialize_response_media(
        "MEDIA:ssh://build.example/srv/captures/page%20one.png",
        task_id="session-1",
        ssh_alias="build.example",
        env=env,
        cache_dir=tmp_path,
    )

    assert env.calls[0]["source_path"] == "/srv/captures/page one.png"
    assert result.response == f"MEDIA:{result.materialized_paths[0]}"


def test_materializes_extensionless_ssh_uri(tmp_path):
    from gateway.media_materializer import materialize_response_media

    env = _FakeRemoteEnvironment(payload=b"server configuration")
    result = materialize_response_media(
        "MEDIA:ssh://build.example/srv/config/Caddyfile",
        task_id="session-1",
        ssh_alias="build.example",
        env=env,
        cache_dir=tmp_path,
    )

    assert env.calls[0]["source_path"] == "/srv/config/Caddyfile"
    assert len(result.materialized_paths) == 1
    assert Path(result.materialized_paths[0]).suffix == ""
    assert result.response == f"MEDIA:{result.materialized_paths[0]}"


def test_no_active_materializing_environment_keeps_response_unchanged(tmp_path):
    from gateway.media_materializer import materialize_response_media

    response = "MEDIA:/srv/captures/page.png"
    result = materialize_response_media(
        response,
        task_id="session-1",
        env=None,
        cache_dir=tmp_path,
    )

    assert result.response == response
    assert result.materialized_paths == ()
    assert result.failures == ()


def test_materializer_recreates_bound_ssh_env_when_active_env_was_cleaned(
    monkeypatch, tmp_path,
):
    from gateway.media_materializer import materialize_response_media
    from tools import terminal_tool
    from tools.builtin.files import tool as file_tools

    env = _FakeRemoteEnvironment()
    looked_up = []
    created_for = []

    class _FileOps:
        def __init__(self, materializing_env):
            self.env = materializing_env

    def _resolve_task_overrides(task_id):
        looked_up.append(task_id)
        if task_id == "session-1":
            return {"env_type": "ssh", "ssh_alias": "build.example"}
        return {}

    def _get_file_ops(task_id):
        created_for.append(task_id)
        return _FileOps(env)

    monkeypatch.setattr(terminal_tool_lifecycle, "get_active_env", lambda task_id: None)
    monkeypatch.setattr(terminal_tool, "resolve_task_overrides", _resolve_task_overrides)
    monkeypatch.setattr(file_tools, "_get_file_ops", _get_file_ops)

    result = materialize_response_media(
        "Screenshot\nMEDIA:ssh://build.example/srv/captures/page.png",
        task_id="session-1",
        fallback_task_ids=("agent:main:feishu:dm:chat:thread",),
        ssh_alias="build.example",
        cache_dir=tmp_path,
        max_bytes=1024,
    )

    assert looked_up[0] == "session-1"
    assert created_for == ["session-1"]
    assert len(env.calls) == 1
    assert env.calls[0]["source_path"] == "/srv/captures/page.png"
    assert result.failures == ()
    assert len(result.materialized_paths) == 1
    assert result.response == f"Screenshot\nMEDIA:{result.materialized_paths[0]}"


def test_materializer_does_not_create_env_for_unbound_ssh_alias(monkeypatch, tmp_path):
    from gateway.media_materializer import materialize_response_media
    from tools import terminal_tool
    from tools.builtin.files import tool as file_tools

    created_for = []

    monkeypatch.setattr(terminal_tool_lifecycle, "get_active_env", lambda task_id: None)
    monkeypatch.setattr(
        terminal_tool,
        "resolve_task_overrides",
        lambda task_id: {"env_type": "ssh", "ssh_alias": "other.example"},
    )
    monkeypatch.setattr(
        file_tools,
        "_get_file_ops",
        lambda task_id: created_for.append(task_id),
    )

    result = materialize_response_media(
        "MEDIA:ssh://build.example/srv/captures/page.png",
        task_id="session-1",
        ssh_alias="build.example",
        cache_dir=tmp_path,
    )

    assert created_for == []
    assert result.response == ""
    assert len(result.failures) == 1
    assert "current SSH environment cannot materialize files" in result.failures[0].error


def test_gateway_materializes_with_current_session_binding(monkeypatch, tmp_path):
    import gateway.run as gateway_run
    from tools import terminal_tool

    env = _FakeRemoteEnvironment()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr(
        custom_commands,
        "get_ssh_binding",
        lambda session_key: type("Binding", (), {"alias": "build.example"})(),
    )
    monkeypatch.setattr(terminal_tool_lifecycle, "get_active_env", lambda task_id: env)

    runner = GatewayRunner.__new__(GatewayRunner)
    result = asyncio.run(
        runner._materialize_media_for_delivery(
            "Screenshot\nMEDIA:ssh://build.example/srv/captures/page.png",
            session_id="session-1",
            session_key="agent:main:feishu:dm:chat:thread",
        )
    )

    assert len(env.calls) == 1
    assert env.calls[0]["source_path"] == "/srv/captures/page.png"
    assert result.failures == ()
    assert len(result.materialized_paths) == 1
    assert Path(result.materialized_paths[0]).is_file()
    assert result.response == f"Screenshot\nMEDIA:{result.materialized_paths[0]}"


def test_gateway_materializer_falls_back_to_turn_start_session_after_rotation(
    monkeypatch, tmp_path,
):
    import gateway.run as gateway_run
    from tools import terminal_tool

    env = _FakeRemoteEnvironment()
    looked_up = []

    def _get_active_env(task_id):
        looked_up.append(task_id)
        return env if task_id == "session-before-compression" else None

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr(
        custom_commands,
        "get_ssh_binding",
        lambda session_key: type("Binding", (), {"alias": "build.example"})(),
    )
    monkeypatch.setattr(terminal_tool_lifecycle, "get_active_env", _get_active_env)

    runner = GatewayRunner.__new__(GatewayRunner)
    result = asyncio.run(
        runner._materialize_media_for_delivery(
            "MEDIA:ssh://build.example/srv/captures/page.png",
            session_id="session-after-compression",
            fallback_session_id="session-before-compression",
            session_key="agent:main:feishu:dm:chat:thread",
        )
    )

    assert looked_up[:2] == [
        "session-after-compression",
        "session-before-compression",
    ]
    assert len(env.calls) == 1
    assert result.failures == ()
    assert len(result.materialized_paths) == 1


def test_materialized_remote_image_keeps_feishu_inline_reply_contract(monkeypatch, tmp_path):
    import gateway.run as gateway_run
    from gateway.config import Platform
    from gateway.platforms.base import BasePlatformAdapter, MessageEvent, SendResult
    from gateway.session import SessionSource
    from tools import terminal_tool
    from unittest.mock import AsyncMock, MagicMock

    env = _FakeRemoteEnvironment()
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / ".hermes"))
    monkeypatch.setattr(
        custom_commands,
        "get_ssh_binding",
        lambda session_key: type("Binding", (), {"alias": "build.example"})(),
    )
    monkeypatch.setattr(terminal_tool_lifecycle, "get_active_env", lambda task_id: env)

    runner = GatewayRunner.__new__(GatewayRunner)
    runner._reply_anchor_for_event = MagicMock(return_value="om_user")
    runner._thread_metadata_for_source = MagicMock(
        return_value={"thread_id": "omt_thread", "reply_to_message_id": "om_user"}
    )
    materialized = asyncio.run(
        runner._materialize_media_for_delivery(
            "Screenshot\nMEDIA:ssh://build.example/srv/captures/page.png",
            session_id="session-1",
            session_key="agent:main:feishu:dm:chat:thread",
        )
    )

    adapter = MagicMock()
    adapter.name = "Feishu"
    adapter.extract_media = MagicMock(side_effect=BasePlatformAdapter.extract_media)
    adapter.extract_images = MagicMock(side_effect=lambda text: ([], text))
    adapter.send_image_file = AsyncMock(
        return_value=SendResult(success=True, message_id="om_inline")
    )
    adapter.send_multiple_images = AsyncMock()
    adapter.delete_message = AsyncMock(return_value=True)
    event = MessageEvent(
        text="user",
        source=SessionSource(
            platform=(Platform._value2member_map_.get("feishu") or Platform._add_pseudo_member("feishu")),
            chat_id="oc_chat",
            user_id="ou_user",
            thread_id="omt_thread",
        ),
        message_id="om_user",
    )

    asyncio.run(
        runner._deliver_media_from_response(
            materialized.response,
            event,
            adapter,
            streamed_message_id="om_streamed",
        )
    )

    adapter.send_image_file.assert_awaited_once()
    kwargs = adapter.send_image_file.await_args.kwargs
    assert kwargs["image_path"] == materialized.materialized_paths[0]
    assert kwargs["caption"] == "Screenshot"
    assert kwargs["reply_to"] == "om_user"
    assert kwargs["metadata"] == {
        "thread_id": "omt_thread",
        "reply_to_message_id": "om_user",
    }
    adapter.delete_message.assert_awaited_once_with("oc_chat", "om_streamed")
    adapter.send_multiple_images.assert_not_awaited()


def test_remote_media_failure_response_strips_transport_directive():
    from gateway.run import GatewayRunner

    response = (
        "当前这张是正在等待扫码的 live QR：\n\n"
        "请扫这张：\n\n"
        "MEDIA:ssh://build.example/srv/captures/login-qr.png"
    )

    cleaned = GatewayRunner._remote_media_failure_response(response)

    assert "请扫这张" in cleaned
    assert "MEDIA:" not in cleaned
    assert "ssh://" not in cleaned
    assert "could not be retrieved" in cleaned


def test_remote_media_failure_response_notice_when_only_directive():
    from gateway.run import GatewayRunner

    cleaned = GatewayRunner._remote_media_failure_response(
        "MEDIA:ssh://build.example/srv/captures/login-qr.png"
    )

    assert cleaned == "⚠️ One or more remote attachments could not be retrieved."


def test_queued_followup_direct_send_fails_closed_for_remote_media():
    from gateway.run import GatewayRunner

    response = (
        "当前这张是正在等待扫码的 live QR：\n\n"
        "请扫这张：\n\n"
        "MEDIA:ssh://build.example/srv/captures/login-qr.png"
    )

    cleaned = GatewayRunner._queued_followup_first_response_for_direct_send(response)

    assert "请扫这张" in cleaned
    assert "MEDIA:" not in cleaned
    assert "ssh://" not in cleaned
    assert "could not be retrieved" in cleaned


def test_queued_followup_direct_send_leaves_plain_text_unchanged():
    from gateway.run import GatewayRunner

    response = "普通文本回复，不含附件 directive。"

    assert GatewayRunner._queued_followup_first_response_for_direct_send(response) == response
