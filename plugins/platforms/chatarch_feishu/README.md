# ChatArch Feishu compatibility extension

This first-party extension layers a narrow behavior difference over the installed official `feishu` plugin. It does not copy its SDK, credential handling, account configuration or adapter implementation into the core tree.

## Current behavior slice

- Native `send_card` and `create_thread` entrypoints retain the dependency's normal payload, request-builder and retry paths.
- Successful results retain the native topic identity in the additive `SendResult.thread_id` field.
- A topic send needs an explicit or recovered reply anchor. If none exists, it is refused before the SDK's parent-chat create API.
- Uploaded topic media cannot take the dependency's legacy parent-chat fallback. The route guard is task-local, so concurrent uploads and unrelated parent-chat sends do not share it.
- Disabling `platforms/chatarch_feishu` leaves the original official adapter in place.
- Stream completion uses the core's fresh-final send-then-delete path: the final stays at the bottom of the same topic, including when its text matches the last preview. If the fresh send fails, native edit recovery keeps the preview rather than deleting the only visible answer.

This is a partial port of `CA-FEISHU-INTERACTIONS` and `CA-MEDIA-DELIVERY`, not a declaration that all ChatArch compatibility is complete. Generic interactive-card callbacks, SSH grant callbacks and gateway thread/template commands have separate integration work and acceptance requirements.

## Loading and compatibility

The extension registers through the native scoped `PluginContext.register_platform` API. It reuses the loaded Feishu adapter class and the original platform metadata, preserving the official plugin's setup, authorization, SDK and delivery entrypoints.

`kind: backend` makes this existing-platform extension eager; `kind: platform` would defer it behind an unused second platform name. Backends with `requires_plugins` join the native dependency-ordered pass. An absent Feishu platform or a factory lacking the required transport methods is refused before registration; no legacy adapter is substituted.

Native `requires_plugins` version ranges are advisory. The extension probes its required adapter capabilities rather than claiming that manifest metadata enforces a version lock. The integration reference for this slice is official plugin version 2.0.0 at `5704038b05eb6ff476036b2eef03c02aed6a91c6`, with `lark-oapi` 1.7.5 and Hermes core `c700d85c43541e6193a042262a98867c6c7c2d16`. Later dependency versions need their own acceptance results.

The core's existing migration/installation flow still owns installing the official Feishu plugin. This extension neither downloads it nor changes profiles during discovery. A source checkout needs genuine release tags for the native `requires_hermes` gate; never fabricate a version or relax that gate to get a test to start.

## Validation

Run the behavior and native-discovery tests with the repository's canonical runner:

```bash
scripts/run_tests.sh tests/plugins/platforms/test_chatarch_feishu_extension.py
```

The unit dependency double covers transport contracts, ordinary scoped registration, real plugin discovery/order, explicit disable and task-local route isolation. A separate bounded integration must exercise the pinned official plugin and actual SDK request builders with fake network responses before claiming compatibility. Neither layer is a live Feishu message/voice-playback test; production acceptance remains separate.
