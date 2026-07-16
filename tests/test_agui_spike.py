"""End-to-end spike test: a scripted run streamed through the AG-UI endpoint.

Drives a realistic two-step run (reason -> call read_file -> answer) and asserts
the SSE output is a well-formed AG-UI event sequence. This validates both the
event translation and the FastAPI/anyio streaming path without a live model.
"""

from __future__ import annotations

import base64
import json
import tempfile
import unittest
from pathlib import Path

import anyio
from starlette.testclient import TestClient

from knuth.core.events import (
    InferenceContentDelta,
    InferenceGenerationCompleted,
    InferenceReasoningCompleted,
    InferenceReasoningDelta,
    InferenceToolCallCompleted,
    InferenceToolCallDelta,
    InferenceToolCallStarted,
)
from knuth.core.messages import (
    InferenceMessage,
    InferenceRole,
    ToolCall as CoreToolCall,
)
from knuth.core.types import RunStatus
from knuth_cli.tools import create_cli_tool_provider
from knuth_llmd import InferenceConfig
from knuth_runtime import MemoryRunLedger, build_memory_runtime
from knuth_toold import ToolBroker, create_default_registry
from knuth_runtime.policy import PolicyEngine

from knuth_agui import create_agui_client_tool_provider, create_app


def _tool_name(tool: object) -> str | None:
    if not isinstance(tool, dict):
        return None
    function = tool.get("function")
    if isinstance(function, dict):
        name = function.get("name")
        return name if isinstance(name, str) else None
    name = tool.get("name")
    return name if isinstance(name, str) else None


class _ScriptedSpikeClient:
    """Step 1: reason, then call read_file. Step 2: stream the answer."""

    model = "scripted-spike-model"

    def __init__(self, fact_path: str) -> None:
        self._fact_path = fact_path
        self.calls = 0
        self.seen_tool_names: list[list[str]] = []

    async def stream(self, messages, tools, config, runtime=None):
        self.calls += 1
        self.seen_tool_names.append(
            [name for tool in tools if (name := _tool_name(tool)) is not None]
        )
        gen = f"gen-{self.calls}"

        def started(seq):
            from knuth.core.events import InferenceGenerationStarted

            return InferenceGenerationStarted(
                generation_id=gen, seq=seq, run_id=config.run_id, model=self.model
            )

        if self.calls == 1:
            yield started(1)
            yield InferenceReasoningDelta(
                generation_id=gen, seq=2, run_id=config.run_id, delta="I should read the file."
            )
            yield InferenceReasoningCompleted(generation_id=gen, seq=3, run_id=config.run_id)
            message = InferenceMessage(
                role=InferenceRole.ASSISTANT,
                content="",
                tool_calls=[
                    CoreToolCall(
                        tool_call_id="call-1",
                        name="read_file",
                        arguments={"path": self._fact_path},
                    )
                ],
            )
            call = message.tool_calls[0]
            yield InferenceToolCallStarted(
                generation_id=gen,
                seq=4,
                run_id=config.run_id,
                index=0,
                id=call.tool_call_id,
            )
            yield InferenceToolCallDelta(
                generation_id=gen,
                seq=5,
                run_id=config.run_id,
                index=0,
                id=call.tool_call_id,
                name_delta="read_",
            )
            yield InferenceToolCallDelta(
                generation_id=gen,
                seq=6,
                run_id=config.run_id,
                index=0,
                id=call.tool_call_id,
                name_delta="file",
            )
            arguments_json = call.arguments_as_json()
            split = arguments_json.index(":") + 1
            yield InferenceToolCallDelta(
                generation_id=gen,
                seq=7,
                run_id=config.run_id,
                index=0,
                id=call.tool_call_id,
                arguments_json_delta=arguments_json[:split],
            )
            yield InferenceToolCallDelta(
                generation_id=gen,
                seq=8,
                run_id=config.run_id,
                index=0,
                id=call.tool_call_id,
                arguments_json_delta=arguments_json[split:],
            )
            yield InferenceToolCallCompleted(
                generation_id=gen,
                seq=9,
                run_id=config.run_id,
                tool_call=call,
            )
            yield InferenceGenerationCompleted(
                generation_id=gen, seq=10, run_id=config.run_id, message=message
            )
            return

        yield started(1)
        for i, piece in enumerate(["The file ", "says hello."], start=2):
            yield InferenceContentDelta(
                generation_id=gen, seq=i, run_id=config.run_id, delta=piece
            )
        yield InferenceGenerationCompleted(
            generation_id=gen,
            seq=5,
            run_id=config.run_id,
            message=InferenceMessage(
                role=InferenceRole.ASSISTANT, content="The file says hello."
            ),
        )


class _CapturingSpikeClient:
    """One-turn client that records the inbound user message list verbatim."""

    model = "capturing-spike-model"

    def __init__(self) -> None:
        self.captured: list[list[InferenceMessage]] = []

    async def stream(self, messages, tools, config, runtime=None):
        self.captured.append(list(messages))
        from knuth.core.events import InferenceGenerationStarted

        gen = "capturing-gen-1"
        yield InferenceGenerationStarted(
            generation_id=gen, seq=1, run_id=config.run_id, model=self.model
        )
        yield InferenceGenerationCompleted(
            generation_id=gen,
            seq=2,
            run_id=config.run_id,
            message=InferenceMessage(
                role=InferenceRole.ASSISTANT, content="image acknowledged"
            ),
        )


class _ScriptedClientToolClient:
    """Step 1 asks for a browser client tool; step 2 answers from its result."""

    model = "scripted-client-tool-model"

    def __init__(self) -> None:
        self.calls = 0
        self.seen_tool_names: list[list[str]] = []

    async def stream(self, messages, tools, config, runtime=None):
        self.calls += 1
        self.seen_tool_names.append(
            [name for tool in tools if (name := _tool_name(tool)) is not None]
        )
        gen = f"client-tool-gen-{self.calls}"

        def started(seq):
            from knuth.core.events import InferenceGenerationStarted

            return InferenceGenerationStarted(
                generation_id=gen, seq=seq, run_id=config.run_id, model=self.model
            )

        yield started(1)
        if self.calls == 1:
            yield InferenceGenerationCompleted(
                generation_id=gen,
                seq=2,
                run_id=config.run_id,
                message=InferenceMessage(
                    role=InferenceRole.ASSISTANT,
                    content="",
                    tool_calls=[
                        CoreToolCall(
                            tool_call_id="client-call-1",
                            name="browser_context",
                            arguments={},
                        )
                    ],
                ),
            )
            return

        tool_result = next(
            (
                message.content or ""
                for message in reversed(messages)
                if message.role == InferenceRole.TOOL_RESULT
            ),
            "",
        )
        answer = f"Browser context received: {tool_result}"
        yield InferenceContentDelta(
            generation_id=gen, seq=2, run_id=config.run_id, delta=answer
        )
        yield InferenceGenerationCompleted(
            generation_id=gen,
            seq=3,
            run_id=config.run_id,
            message=InferenceMessage(role=InferenceRole.ASSISTANT, content=answer),
        )


class _ScriptedPresentUIClient:
    model = "scripted-present-ui-model"

    def __init__(self) -> None:
        self.calls = 0
        self.seen_tool_names: list[list[str]] = []

    async def stream(self, messages, tools, config, runtime=None):
        self.calls += 1
        self.seen_tool_names.append(
            [name for tool in tools if (name := _tool_name(tool)) is not None]
        )
        gen = f"present-ui-gen-{self.calls}"
        from knuth.core.events import InferenceGenerationStarted

        yield InferenceGenerationStarted(
            generation_id=gen, seq=1, run_id=config.run_id, model=self.model
        )
        if self.calls == 1:
            yield InferenceGenerationCompleted(
                generation_id=gen,
                seq=2,
                run_id=config.run_id,
                message=InferenceMessage(
                    role=InferenceRole.ASSISTANT,
                    content="",
                    tool_calls=[
                        CoreToolCall(
                            tool_call_id="present-ui-call-1",
                            name="present_ui",
                            arguments={
                                "schema_version": 1,
                                "title": "Choose a path",
                                "components": [
                                    {
                                        "type": "card",
                                        "title": "Safe UI",
                                        "body": "No arbitrary HTML.",
                                    },
                                    {
                                        "type": "action",
                                        "action_id": "continue",
                                        "label": "Continue",
                                    },
                                ],
                            },
                        )
                    ],
                ),
            )
            return

        tool_result = next(
            (
                message.content or ""
                for message in reversed(messages)
                if message.role == InferenceRole.TOOL_RESULT
            ),
            "",
        )
        answer = f"UI result received: {tool_result}"
        yield InferenceContentDelta(
            generation_id=gen, seq=2, run_id=config.run_id, delta=answer
        )
        yield InferenceGenerationCompleted(
            generation_id=gen,
            seq=3,
            run_id=config.run_id,
            message=InferenceMessage(role=InferenceRole.ASSISTANT, content=answer),
        )


class _ScriptedMixedToolClient:
    """Request local, client, then local tools in one ordered batch."""

    model = "scripted-mixed-tool-model"

    def __init__(self, fact_path: str) -> None:
        self._fact_path = fact_path
        self.calls = 0

    async def stream(self, messages, tools, config, runtime=None):
        self.calls += 1
        from knuth.core.events import InferenceGenerationStarted

        gen = f"mixed-tool-gen-{self.calls}"
        yield InferenceGenerationStarted(
            generation_id=gen, seq=1, run_id=config.run_id, model=self.model
        )
        if self.calls == 1:
            yield InferenceGenerationCompleted(
                generation_id=gen,
                seq=2,
                run_id=config.run_id,
                message=InferenceMessage(
                    role=InferenceRole.ASSISTANT,
                    content="",
                    tool_calls=[
                        CoreToolCall(
                            tool_call_id="local-call-1",
                            name="read_file",
                            arguments={"path": self._fact_path},
                        ),
                        CoreToolCall(
                            tool_call_id="client-call-1",
                            name="browser_context",
                            arguments={},
                        ),
                        CoreToolCall(
                            tool_call_id="local-call-2",
                            name="read_file",
                            arguments={"path": self._fact_path},
                        ),
                    ],
                ),
            )
            return

        yield InferenceGenerationCompleted(
            generation_id=gen,
            seq=2,
            run_id=config.run_id,
            message=InferenceMessage(role=InferenceRole.ASSISTANT, content="done"),
        )


class _ScriptedApprovalClient:
    """Ask for a dangerous server tool so the runtime waits for approval."""

    model = "scripted-approval-model"

    async def stream(self, messages, tools, config, runtime=None):
        from knuth.core.events import InferenceGenerationStarted

        gen = "approval-gen-1"
        yield InferenceGenerationStarted(
            generation_id=gen, seq=1, run_id=config.run_id, model=self.model
        )
        yield InferenceGenerationCompleted(
            generation_id=gen,
            seq=2,
            run_id=config.run_id,
            message=InferenceMessage(
                role=InferenceRole.ASSISTANT,
                content="",
                tool_calls=[
                    CoreToolCall(
                        tool_call_id="shell-call-1",
                        name="shell",
                        arguments={"command": "pwd"},
                    )
                ],
            ),
        )


_BROWSER_CONTEXT_TOOL = {
    "name": "browser_context",
    "description": "Return current browser context.",
    "parameters": {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
}


def _collect_events(response_text: str) -> list[dict]:
    events = []
    for block in response_text.strip().split("\n\n"):
        block = block.strip()
        if block.startswith("data:"):
            events.append(json.loads(block[len("data:") :].strip()))
    return events


class AGUIM2Tests(unittest.TestCase):
    def _runtime(self, workspace: str, ledger: MemoryRunLedger | None = None):
        fact_path = Path(workspace, "fact.txt")
        fact_path.write_text("hello", encoding="utf-8")
        registry = create_default_registry()
        return build_memory_runtime(
            inference_client=_ScriptedSpikeClient(str(fact_path)),
            inference_config=InferenceConfig(),
            ledger=ledger or MemoryRunLedger(),
            tool_broker=ToolBroker(registry, PolicyEngine()),
        )

    def _cli_runtime(self, workspace: str):
        fact_path = Path(workspace, "fact.txt")
        fact_path.write_text("hello", encoding="utf-8")
        client = _ScriptedSpikeClient(str(fact_path))
        runtime = build_memory_runtime(
            inference_client=client,
            inference_config=InferenceConfig(),
            ledger=MemoryRunLedger(),
            tool_providers=[create_cli_tool_provider()],
            include_default_tools=True,
        )
        return runtime, client

    def _client_tool_runtime(self):
        scripted_client = _ScriptedClientToolClient()
        client_tool_provider = create_agui_client_tool_provider()
        runtime = build_memory_runtime(
            inference_client=scripted_client,
            inference_config=InferenceConfig(),
            ledger=MemoryRunLedger(),
            tool_providers=[client_tool_provider],
            include_default_tools=False,
        )
        return runtime, scripted_client, client_tool_provider

    def _present_ui_runtime(self):
        scripted_client = _ScriptedPresentUIClient()
        client_tool_provider = create_agui_client_tool_provider()
        runtime = build_memory_runtime(
            inference_client=scripted_client,
            inference_config=InferenceConfig(),
            ledger=MemoryRunLedger(),
            tool_providers=[client_tool_provider],
            include_default_tools=False,
        )
        return runtime, scripted_client, client_tool_provider

    def _mixed_tool_runtime(self, workspace: str):
        fact_path = Path(workspace, "fact.txt")
        fact_path.write_text("hello", encoding="utf-8")
        scripted_client = _ScriptedMixedToolClient(str(fact_path))
        client_tool_provider = create_agui_client_tool_provider()
        runtime = build_memory_runtime(
            inference_client=scripted_client,
            inference_config=InferenceConfig(),
            ledger=MemoryRunLedger(),
            tool_providers=[client_tool_provider],
            include_default_tools=True,
        )
        return runtime, client_tool_provider

    def _approval_runtime(self):
        return build_memory_runtime(
            inference_client=_ScriptedApprovalClient(),
            inference_config=InferenceConfig(),
            ledger=MemoryRunLedger(),
            tool_providers=[create_cli_tool_provider()],
            include_default_tools=True,
        )

    def _post_agent(
        self, client: TestClient, body: dict, expected_status: int = 200
    ) -> list[dict]:
        response = client.post("/agent", json=body)
        self.assertEqual(response.status_code, expected_status, response.text)
        if expected_status != 200:
            return []
        return _collect_events(response.text)

    def test_stream_is_wellformed_agui_sequence(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            app = create_app(self._runtime(workspace))
            with TestClient(app) as client:
                events = self._post_agent(
                    client,
                    {
                        "threadId": "run_t_1",
                        "messages": [
                            {"role": "user", "content": "what does the file say?"}
                        ],
                    },
                )
        types = [e["type"] for e in events]

        self.assertEqual(types[0], "RUN_STARTED")
        self.assertEqual(types[-1], "RUN_FINISHED")
        self.assertEqual(events[0]["threadId"], "run_t_1")
        self.assertEqual(events[0]["runId"], "run_t_1")

        # thinking region is bracketed
        self.assertIn("THINKING_START", types)
        self.assertIn("THINKING_TEXT_MESSAGE_CONTENT", types)
        self.assertLess(types.index("THINKING_START"), types.index("THINKING_END"))

        # tool call: start -> args -> end -> result, all for call-1
        self.assertIn("TOOL_CALL_START", types)
        start_i = types.index("TOOL_CALL_START")
        self.assertEqual(events[start_i]["toolCallName"], "read_file")
        self.assertEqual(events[start_i]["toolCallId"], "call-1")
        self.assertEqual(types.count("TOOL_CALL_START"), 1)
        self.assertEqual(types.count("TOOL_CALL_END"), 1)
        args_events = [event for event in events if event["type"] == "TOOL_CALL_ARGS"]
        self.assertEqual(len(args_events), 2)
        streamed_args = "".join(event["delta"] for event in args_events)
        self.assertEqual(json.loads(streamed_args)["path"][-8:], "fact.txt")
        result_event = events[types.index("TOOL_CALL_RESULT")]
        self.assertEqual(result_event["toolCallId"], "call-1")
        self.assertIn("hello", result_event["content"])
        self.assertLess(types.index("TOOL_CALL_START"), types.index("TOOL_CALL_END"))
        self.assertLess(types.index("TOOL_CALL_END"), types.index("TOOL_CALL_RESULT"))

        # streamed answer is bracketed start -> content -> end
        ts = types.index("TEXT_MESSAGE_START")
        te = types.index("TEXT_MESSAGE_END")
        self.assertLess(ts, types.index("TEXT_MESSAGE_CONTENT"))
        self.assertLess(types.index("TEXT_MESSAGE_CONTENT"), te)
        message_ids = {
            events[ts]["messageId"],
            events[types.index("TEXT_MESSAGE_CONTENT")]["messageId"],
            events[te]["messageId"],
        }
        self.assertEqual(len(message_ids), 1)  # same id across the message lifecycle

        # tool call comes before the final answer
        self.assertLess(types.index("TOOL_CALL_RESULT"), ts)

    def test_agent_passes_multimodal_user_images_to_runtime(self) -> None:
        # A user message with AG-UI image parts (data source, base64) must reach
        # the runtime hydrated as multimodal content, while the durable user
        # message event stores only the artifact_id.
        pixel = base64.b64encode(b"\x89PNG fake bytes").decode("ascii")
        with tempfile.TemporaryDirectory() as workspace:
            client = _CapturingSpikeClient()
            runtime = build_memory_runtime(
                inference_client=client,
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                tool_broker=ToolBroker(create_default_registry(), PolicyEngine()),
                artifact_root=Path(workspace),
            )
            app = create_app(runtime)
            with TestClient(app) as test_client:
                events = self._post_agent(
                    test_client,
                    {
                        "threadId": "run_img_1",
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": "describe this"},
                                    {
                                        "type": "image",
                                        "source": {
                                            "type": "data",
                                            "value": pixel,
                                            "mimeType": "image/png",
                                        },
                                    },
                                ],
                            }
                        ],
                    },
                )

        # Run completed.
        self.assertEqual(
            [e["type"] for e in events][0], "RUN_STARTED"
        )

        # The model received a hydrated multimodal user message.
        user_msgs = [
            m
            for turn in client.captured
            for m in turn
            if m.role == InferenceRole.USER and m.images
        ]
        self.assertTrue(user_msgs, "image user message never reached the model")
        payload = user_msgs[0].to_litellm_message()
        image_parts = [
            part for part in payload["content"] if part.get("type") == "image_url"
        ]
        self.assertEqual(len(image_parts), 1)
        self.assertIn("data:image/png;base64,", image_parts[0]["image_url"]["url"])

        # The durable user.message event carries only the artifact_id, no base64.
        # Re-derive it by querying the runtime's raw ledger messages.
        async def fetch_user_event():
            ledger_messages = await runtime.messages("run_img_1")
            return ledger_messages

        ledger_user_msgs = anyio.run(fetch_user_event)
        image_user = [m for m in ledger_user_msgs if m.role == InferenceRole.USER and m.images]
        self.assertEqual(len(image_user), 1)
        self.assertIsNotNone(image_user[0].images[0].artifact_id)
        self.assertIsNone(image_user[0].images[0].data)

    def test_canonical_model_completion_synthesizes_missing_text_deltas(self) -> None:
        runtime = build_memory_runtime(
            inference_client=_CapturingSpikeClient(),
            inference_config=InferenceConfig(),
            ledger=MemoryRunLedger(),
            tool_broker=ToolBroker(create_default_registry(), PolicyEngine()),
        )
        app = create_app(runtime)
        with TestClient(app) as client:
            events = self._post_agent(
                client,
                {
                    "threadId": "run_completed_only",
                    "messages": [{"role": "user", "content": "hello"}],
                },
            )

        contents = [
            event.get("delta")
            for event in events
            if event["type"] == "TEXT_MESSAGE_CONTENT"
        ]
        self.assertEqual(contents, ["image acknowledged"])

    def test_agent_rejects_oversized_image(self) -> None:
        from knuth_agui.app import _MAX_IMAGE_BYTES

        too_big = base64.b64encode(b"x" * (_MAX_IMAGE_BYTES + 1)).decode("ascii")
        with tempfile.TemporaryDirectory() as workspace:
            runtime = build_memory_runtime(
                inference_client=_CapturingSpikeClient(),
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                tool_broker=ToolBroker(create_default_registry(), PolicyEngine()),
                artifact_root=Path(workspace),
            )
            app = create_app(runtime)
            with TestClient(app) as test_client:
                events = self._post_agent(
                    test_client,
                    {
                        "threadId": "run_img_big",
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": "x"},
                                    {
                                        "type": "image",
                                        "source": {
                                            "type": "data",
                                            "value": too_big,
                                            "mimeType": "image/png",
                                        },
                                    },
                                ],
                            }
                        ],
                    },
                    expected_status=413,
                )
        self.assertEqual(events, [])

    def test_agent_rejects_unsupported_image_mime(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            runtime = build_memory_runtime(
                inference_client=_CapturingSpikeClient(),
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                tool_broker=ToolBroker(create_default_registry(), PolicyEngine()),
                artifact_root=Path(workspace),
            )
            app = create_app(runtime)
            with TestClient(app) as test_client:
                self._post_agent(
                    test_client,
                    {
                        "threadId": "run_img_bad_mime",
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {
                                        "type": "image",
                                        "source": {
                                            "type": "data",
                                            "value": "AAAA",
                                            "mimeType": "image/bmp",
                                        },
                                    }
                                ],
                            }
                        ],
                    },
                    expected_status=400,
                )

    def test_artifact_endpoint_serves_uploaded_image(self) -> None:
        pixel = base64.b64encode(b"\x89PNG fake bytes").decode("ascii")
        with tempfile.TemporaryDirectory() as workspace:
            runtime = build_memory_runtime(
                inference_client=_CapturingSpikeClient(),
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                tool_broker=ToolBroker(create_default_registry(), PolicyEngine()),
                artifact_root=Path(workspace),
            )
            app = create_app(runtime)
            with TestClient(app) as test_client:
                self._post_agent(
                    test_client,
                    {
                        "threadId": "run_img_dl",
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": "see image"},
                                    {
                                        "type": "image",
                                        "source": {
                                            "type": "data",
                                            "value": pixel,
                                            "mimeType": "image/png",
                                        },
                                    },
                                ],
                            }
                        ],
                    },
                )
                # Recover the artifact_id from the durable user message.
                async def fetch_artifact_id():
                    for m in await runtime.messages("run_img_dl"):
                        if m.role == InferenceRole.USER and m.images:
                            return m.images[0].artifact_id
                    return None

                artifact_id = anyio.run(fetch_artifact_id)
                self.assertIsNotNone(artifact_id)

                response = test_client.get(
                    f"/threads/run_img_dl/artifacts/{artifact_id}"
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.headers["content-type"], "image/png")
                self.assertEqual(response.content, b"\x89PNG fake bytes")

    def test_artifact_endpoint_requires_auth_when_token_configured(self) -> None:
        # The image download endpoint is gated by the same require_auth
        # middleware as every other route — an unauthenticated request is 401,
        # and a valid bearer token serves the bytes.
        pixel = base64.b64encode(b"\x89PNG fake bytes").decode("ascii")
        with tempfile.TemporaryDirectory() as workspace:
            runtime = build_memory_runtime(
                inference_client=_CapturingSpikeClient(),
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                tool_broker=ToolBroker(create_default_registry(), PolicyEngine()),
                artifact_root=Path(workspace),
            )
            app = create_app(runtime, auth_token="secret-token")
            with TestClient(app) as test_client:
                upload = test_client.post(
                    "/agent",
                    json={
                        "threadId": "run_img_auth",
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": "see image"},
                                    {
                                        "type": "image",
                                        "source": {
                                            "type": "data",
                                            "value": pixel,
                                            "mimeType": "image/png",
                                        },
                                    },
                                ],
                            }
                        ],
                    },
                    headers={"authorization": "Bearer secret-token"},
                )
                self.assertEqual(upload.status_code, 200, upload.text)

                async def fetch_artifact_id():
                    for m in await runtime.messages("run_img_auth"):
                        if m.role == InferenceRole.USER and m.images:
                            return m.images[0].artifact_id
                    return None

                artifact_id = anyio.run(fetch_artifact_id)
                self.assertIsNotNone(artifact_id)

                unauth = test_client.get(f"/threads/run_img_auth/artifacts/{artifact_id}")
                self.assertEqual(unauth.status_code, 401)

                authed = test_client.get(
                    f"/threads/run_img_auth/artifacts/{artifact_id}",
                    headers={"authorization": "Bearer secret-token"},
                )
                self.assertEqual(authed.status_code, 200)
                self.assertEqual(authed.content, b"\x89PNG fake bytes")


        # History must round-trip the image as a URL part (lazy-loaded by the
        # browser), not inline base64 — a long thread stays small in the JSON.
        pixel = base64.b64encode(b"\x89PNG fake bytes").decode("ascii")
        with tempfile.TemporaryDirectory() as workspace:
            runtime = build_memory_runtime(
                inference_client=_CapturingSpikeClient(),
                inference_config=InferenceConfig(),
                ledger=MemoryRunLedger(),
                tool_broker=ToolBroker(create_default_registry(), PolicyEngine()),
                artifact_root=Path(workspace),
            )
            app = create_app(runtime)
            with TestClient(app) as test_client:
                self._post_agent(
                    test_client,
                    {
                        "threadId": "run_img_hist",
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": "see image"},
                                    {
                                        "type": "image",
                                        "source": {
                                            "type": "data",
                                            "value": pixel,
                                            "mimeType": "image/png",
                                        },
                                    },
                                ],
                            }
                        ],
                    },
                )
                history = test_client.get(
                    "/threads/run_img_hist/history"
                ).json()
        user_msgs = [
            m for m in history["messages"] if m["role"] == "user"
        ]
        self.assertTrue(user_msgs, "no user message in history")
        content = user_msgs[0]["content"]
        self.assertIsInstance(content, list)
        image_parts = [p for p in content if p.get("type") == "image"]
        self.assertEqual(len(image_parts), 1)
        source = image_parts[0]["source"]
        self.assertEqual(source["type"], "url")
        self.assertEqual(source["mimeType"], "image/png")
        self.assertTrue(
            source["value"].startswith("threads/run_img_hist/artifacts/art_"),
            source["value"],
        )
        # No inline base64 anywhere in the history payload.
        self.assertNotIn(pixel, json.dumps(history))

    def test_stream_can_execute_cli_read_file_tool_provider(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            runtime, scripted_client = self._cli_runtime(workspace)
            app = create_app(runtime)
            with TestClient(app) as client:
                events = self._post_agent(
                    client,
                    {
                        "threadId": "run_cli_tool_1",
                        "messages": [{"role": "user", "content": "read the fact"}],
                    },
                )
        types = [event["type"] for event in events]
        self.assertIn("read_file", scripted_client.seen_tool_names[0])
        self.assertIn("TOOL_CALL_START", types)
        self.assertIn("TOOL_CALL_RESULT", types)
        self.assertIn("hello", events[types.index("TOOL_CALL_RESULT")]["content"])

    def test_client_tool_round_trip_waits_for_tool_result_then_resumes(self) -> None:
        runtime, scripted_client, client_tool_provider = self._client_tool_runtime()
        app = create_app(runtime, client_tool_provider=client_tool_provider)
        run_id = "run_client_tool_1"
        with TestClient(app) as client:
            first = self._post_agent(
                client,
                {
                    "threadId": run_id,
                    "messages": [
                        {"role": "user", "content": "use the browser context"}
                    ],
                    "tools": [_BROWSER_CONTEXT_TOOL],
                },
            )
            first_types = [event["type"] for event in first]
            self.assertIn("browser_context", scripted_client.seen_tool_names[0])
            self.assertIn("TOOL_CALL_START", first_types)
            self.assertIn("CUSTOM", first_types)
            approval = next(
                event
                for event in first
                if event["type"] == "CUSTOM"
                and event["name"] == "knuth.approval_requested"
            )
            approved = client.post(
                "/approve",
                json={
                    "approvalId": approval["value"]["approvalId"],
                    "decision": "approved",
                },
            )
            self.assertEqual(approved.status_code, 200, approved.text)
            waiting = self._post_agent(
                client,
                {
                    "threadId": run_id,
                    "messages": [],
                    "tools": [_BROWSER_CONTEXT_TOOL],
                },
            )
            custom = next(
                event
                for event in waiting
                if event["type"] == "CUSTOM"
                and event["name"] == "knuth.tool_result_required"
            )
            self.assertEqual(custom["value"]["runId"], run_id)
            self.assertEqual(custom["value"]["toolCallId"], "client-call-1")
            self.assertEqual(custom["value"]["toolName"], "browser_context")

            threads = client.get("/threads").json()["threads"]
            self.assertEqual(threads[0]["status"], "waiting_tool_result")

            pending = client.get(f"/threads/{run_id}/tool-requests")
            self.assertEqual(pending.status_code, 200, pending.text)
            self.assertEqual(
                pending.json(),
                {
                    "threadId": run_id,
                    "requests": [
                        {
                            "runId": run_id,
                            "toolCallId": "client-call-1",
                            "toolName": "browser_context",
                            "args": {},
                        }
                    ],
                },
            )

            tool_result = client.post(
                "/tool_result",
                json={
                    "runId": run_id,
                    "toolCallId": "client-call-1",
                    "result": {"href": "http://localhost:3000/", "locale": "en-US"},
                },
            )
            self.assertEqual(tool_result.status_code, 200, tool_result.text)
            self.assertEqual(tool_result.json()["status"], "succeeded")
            duplicate = client.post(
                "/tool_result",
                json={
                    "runId": run_id,
                    "toolCallId": "client-call-1",
                    "result": {"href": "http://localhost:3000/", "locale": "en-US"},
                },
            )
            self.assertEqual(duplicate.status_code, 200, duplicate.text)
            self.assertEqual(duplicate.json()["status"], "succeeded")
            conflict = client.post(
                "/tool_result",
                json={
                    "runId": run_id,
                    "toolCallId": "client-call-1",
                    "result": {"href": "http://example.com/", "locale": "en-US"},
                },
            )
            self.assertEqual(conflict.status_code, 409, conflict.text)
            self.assertIn("payload hash", conflict.json()["detail"])
            self.assertEqual(
                client.get(f"/threads/{run_id}/tool-requests").json()["requests"],
                [],
            )

            resumed = self._post_agent(
                client,
                {
                    "threadId": run_id,
                    "messages": [],
                    "tools": [_BROWSER_CONTEXT_TOOL],
                },
            )
            resumed_types = [event["type"] for event in resumed]
            self.assertEqual(scripted_client.calls, 2)
            self.assertIn("browser_context", scripted_client.seen_tool_names[1])
            self.assertIn("TEXT_MESSAGE_CONTENT", resumed_types)
            answer = "".join(
                event.get("delta", "")
                for event in resumed
                if event["type"] == "TEXT_MESSAGE_CONTENT"
            )
            self.assertIn("http://localhost:3000/", answer)

            threads = client.get("/threads").json()["threads"]
            self.assertEqual(threads[0]["status"], "succeeded")
            history = client.get(f"/threads/{run_id}/history").json()
            tool_messages = [
                message
                for message in history["messages"]
                if message["role"] == "tool"
            ]
            self.assertEqual(tool_messages[0]["toolCallId"], "client-call-1")
            self.assertIn("localhost:3000", tool_messages[0]["content"])

        global_tools = anyio.run(runtime.tools)
        self.assertNotIn(
            "browser_context",
            [name for tool in global_tools if (name := _tool_name(tool)) is not None],
        )
        self.assertIn(
            "present_ui",
            [name for tool in global_tools if (name := _tool_name(tool)) is not None],
        )
        self.assertTrue(client_tool_provider.has_tools)
        events = anyio.run(runtime.events, run_id)
        self.assertEqual(
            len(
                [
                    event
                    for event in events
                    if event.type == "tool.invocation_completed"
                    and event.tool_call_id == "client-call-1"
                ]
            ),
            1,
        )

    def test_present_ui_is_fixed_safe_client_tool_and_resumes_from_action(self) -> None:
        runtime, scripted_client, client_tool_provider = self._present_ui_runtime()
        app = create_app(runtime, client_tool_provider=client_tool_provider)
        run_id = "run_present_ui_1"
        with TestClient(app) as client:
            first = self._post_agent(
                client,
                {
                    "threadId": run_id,
                    "messages": [{"role": "user", "content": "show choices"}],
                    "tools": [],
                },
            )
            self.assertIn("present_ui", scripted_client.seen_tool_names[0])
            self.assertFalse(
                any(
                    event["type"] == "CUSTOM"
                    and event["name"] == "knuth.approval_requested"
                    for event in first
                )
            )
            required = next(
                event
                for event in first
                if event["type"] == "CUSTOM"
                and event["name"] == "knuth.tool_result_required"
            )
            self.assertEqual(required["value"]["toolName"], "present_ui")
            pending = client.get(f"/threads/{run_id}/tool-requests").json()
            self.assertEqual(
                pending["requests"][0]["args"]["schema_version"],
                1,
            )
            self.assertEqual(
                pending["requests"][0]["args"]["components"][1]["action_id"],
                "continue",
            )

            submitted = client.post(
                "/tool_result",
                json={
                    "runId": run_id,
                    "toolCallId": "present-ui-call-1",
                    "result": {"kind": "action", "action_id": "continue"},
                },
            )
            self.assertEqual(submitted.status_code, 200, submitted.text)
            resumed = self._post_agent(
                client,
                {"threadId": run_id, "messages": [], "tools": []},
            )

        answer = "".join(
            event.get("delta", "")
            for event in resumed
            if event["type"] == "TEXT_MESSAGE_CONTENT"
        )
        self.assertIn('"action_id":"continue"', answer)
        self.assertEqual(scripted_client.calls, 2)

    def test_mixed_tool_batch_waits_in_plan_order(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            runtime, client_tool_provider = self._mixed_tool_runtime(workspace)
            app = create_app(runtime, client_tool_provider=client_tool_provider)
            run_id = "run_mixed_tools_1"
            with TestClient(app) as client:
                first = self._post_agent(
                    client,
                    {
                        "threadId": run_id,
                        "messages": [{"role": "user", "content": "run the tools"}],
                        "tools": [_BROWSER_CONTEXT_TOOL],
                    },
                )

                result_ids = [
                    event["toolCallId"]
                    for event in first
                    if event["type"] == "TOOL_CALL_RESULT"
                ]
                self.assertEqual(result_ids, [])
                approval = next(
                    event
                    for event in first
                    if event["type"] == "CUSTOM"
                    and event["name"] == "knuth.approval_requested"
                )
                approved = client.post(
                    "/approve",
                    json={
                        "approvalId": approval["value"]["approvalId"],
                        "decision": "approved",
                    },
                )
                self.assertEqual(approved.status_code, 200, approved.text)
                waiting = self._post_agent(
                    client,
                    {
                        "threadId": run_id,
                        "messages": [],
                        "tools": [_BROWSER_CONTEXT_TOOL],
                    },
                )
                waiting_index = next(
                    index
                    for index, event in enumerate(waiting)
                    if event["type"] == "CUSTOM"
                    and event["name"] == "knuth.tool_result_required"
                )
                local_result_index = next(
                    index
                    for index, event in enumerate(waiting)
                    if event["type"] == "TOOL_CALL_RESULT"
                    and event["toolCallId"] == "local-call-1"
                )
                self.assertLess(local_result_index, waiting_index)

                pending = client.get(f"/threads/{run_id}/tool-requests").json()
                self.assertEqual(
                    [request["toolCallId"] for request in pending["requests"]],
                    ["client-call-1"],
                )

                response = client.post(
                    "/tool_result",
                    json={
                        "runId": run_id,
                        "toolCallId": "client-call-1",
                        "result": {"href": "http://localhost:3000/"},
                    },
                )
                self.assertEqual(response.status_code, 200, response.text)

                resumed = self._post_agent(
                    client,
                    {
                        "threadId": run_id,
                        "messages": [],
                        "tools": [_BROWSER_CONTEXT_TOOL],
                    },
                )
                resumed_result_ids = [
                    event["toolCallId"]
                    for event in resumed
                    if event["type"] == "TOOL_CALL_RESULT"
                ]
                self.assertEqual(resumed_result_ids, ["local-call-2"])

    def test_pending_approvals_endpoint_restores_approval_card_data(self) -> None:
        app = create_app(self._approval_runtime())
        run_id = "run_approval_restore_1"
        with TestClient(app) as client:
            events = self._post_agent(
                client,
                {
                    "threadId": run_id,
                    "messages": [{"role": "user", "content": "where am I?"}],
                },
            )
            custom = next(
                event
                for event in events
                if event["type"] == "CUSTOM"
                and event["name"] == "knuth.approval_requested"
            )
            response = client.get(f"/threads/{run_id}/approvals")

        self.assertEqual(response.status_code, 200, response.text)
        approvals = response.json()["approvals"]
        self.assertEqual(len(approvals), 1)
        self.assertEqual(approvals[0]["approvalId"], custom["value"]["approvalId"])
        self.assertEqual(approvals[0]["toolCallId"], "shell-call-1")
        self.assertEqual(approvals[0]["title"], "Approve tool call: shell")
        self.assertEqual(approvals[0]["preview"]["tool"], "shell")
        self.assertEqual(approvals[0]["preview"]["args"]["command"], "pwd")

    def test_approval_resolution_retry_is_idempotent_and_conflict_is_409(
        self,
    ) -> None:
        runtime = self._approval_runtime()
        app = create_app(runtime)
        run_id = "run_approval_idempotency_1"
        with TestClient(app) as client:
            events = self._post_agent(
                client,
                {
                    "threadId": run_id,
                    "messages": [{"role": "user", "content": "where am I?"}],
                },
            )
            approval_id = next(
                event["value"]["approvalId"]
                for event in events
                if event["type"] == "CUSTOM"
                and event["name"] == "knuth.approval_requested"
            )
            first = client.post(
                "/approve",
                json={"approvalId": approval_id, "decision": "approved"},
            )
            repeated = client.post(
                "/approve",
                json={"approvalId": approval_id, "decision": "approved"},
            )
            conflict = client.post(
                "/approve",
                json={"approvalId": approval_id, "decision": "denied"},
            )

        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(repeated.status_code, 200, repeated.text)
        self.assertEqual(first.json()["status"], "approved")
        self.assertEqual(repeated.json()["status"], "approved")
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertIn("resolution conflict", conflict.json()["detail"])
        durable = anyio.run(runtime.events, run_id)
        self.assertEqual(
            len([event for event in durable if event.type == "approval.resolved"]),
            1,
        )
        resolved = next(
            event for event in durable if event.type == "approval.resolved"
        )
        self.assertEqual(resolved.resolved_by, "web:user")

    def test_approval_endpoint_records_native_actor_and_rejects_unknown_actor(
        self,
    ) -> None:
        runtime = self._approval_runtime()
        app = create_app(runtime, native_approval_token="native-secret")
        run_id = "run_native_approval_actor_1"
        with TestClient(app) as client:
            events = self._post_agent(
                client,
                {
                    "threadId": run_id,
                    "messages": [{"role": "user", "content": "where am I?"}],
                },
            )
            approval_id = next(
                event["value"]["approvalId"]
                for event in events
                if event["type"] == "CUSTOM"
                and event["name"] == "knuth.approval_requested"
            )
            invalid = client.post(
                "/approve",
                json={
                    "approvalId": approval_id,
                    "decision": "approved",
                    "actor": "model:user",
                },
            )
            spoofed = client.post(
                "/approve",
                json={
                    "approvalId": approval_id,
                    "decision": "approved",
                },
                headers={"X-Knuth-Native-Approval-Token": "wrong-secret"},
            )
            resolved = client.post(
                "/approve",
                json={
                    "approvalId": approval_id,
                    "decision": "approved",
                },
                headers={"X-Knuth-Native-Approval-Token": "native-secret"},
            )

        self.assertEqual(invalid.status_code, 400, invalid.text)
        self.assertEqual(spoofed.status_code, 403, spoofed.text)
        self.assertEqual(resolved.status_code, 200, resolved.text)
        durable = anyio.run(runtime.events, run_id)
        resolution = next(
            event for event in durable if event.type == "approval.resolved"
        )
        self.assertEqual(resolution.resolved_by, "native:user")

    def test_reopening_waiting_approval_thread_returns_409_not_failed_stream(
        self,
    ) -> None:
        app = create_app(self._approval_runtime())
        run_id = "run_reopen_approval_1"
        with TestClient(app) as client:
            self._post_agent(
                client,
                {
                    "threadId": run_id,
                    "messages": [{"role": "user", "content": "where am I?"}],
                },
            )
            # The run is now WAITING_APPROVAL with no live session. Re-posting
            # /agent must not create a doomed resume; it returns a clear 409 and
            # the approval card data is still available via the dedicated route.
            reopen = client.post(
                "/agent",
                json={
                    "threadId": run_id,
                    "messages": [{"role": "user", "content": "still there?"}],
                },
            )
            approvals = client.get(f"/threads/{run_id}/approvals")

        self.assertEqual(reopen.status_code, 409, reopen.text)
        self.assertIn("approval", reopen.json()["detail"])
        self.assertEqual(approvals.status_code, 200)
        self.assertEqual(len(approvals.json()["approvals"]), 1)

    def test_missing_thread_id_generates_canonical_run_id_and_history(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            app = create_app(self._runtime(workspace))
            with TestClient(app) as client:
                events = self._post_agent(
                    client,
                    {"messages": [{"role": "user", "content": "read the fact"}]},
                )
                thread_id = events[0]["threadId"]
                self.assertRegex(thread_id, r"^run_[A-Za-z0-9_-]{1,80}$")
                self.assertEqual(events[0]["runId"], thread_id)

                threads = client.get("/threads").json()["threads"]
                self.assertEqual(threads[0]["threadId"], thread_id)

                history = client.get(f"/threads/{thread_id}/history")
                self.assertEqual(history.status_code, 200)
                snapshot = history.json()
                self.assertEqual(snapshot["type"], "MESSAGES_SNAPSHOT")
                self.assertGreater(snapshot["lastSeq"], 0)
                contents = [message.get("content") for message in snapshot["messages"]]
                self.assertIn("read the fact", contents)
                self.assertIn("The file says hello.", contents)

    def test_attach_mode_observes_without_starting_another_invocation(self) -> None:
        model = _CapturingSpikeClient()
        runtime = build_memory_runtime(
            inference_client=model,
            inference_config=InferenceConfig(),
            ledger=MemoryRunLedger(),
            tool_broker=ToolBroker(create_default_registry(), PolicyEngine()),
        )
        app = create_app(runtime)
        run_id = "run_observe_only"
        with TestClient(app) as client:
            self._post_agent(
                client,
                {
                    "threadId": run_id,
                    "messages": [{"role": "user", "content": "hello"}],
                },
            )
            history = client.get(f"/threads/{run_id}/history").json()
            attached = self._post_agent(
                client,
                {
                    "threadId": run_id,
                    "messages": [],
                    "forwardedProps": {
                        "knuthMode": "attach",
                        "afterSeq": history["lastSeq"],
                    },
                },
            )

        self.assertEqual(len(model.captured), 1)
        self.assertEqual(attached[0]["type"], "RUN_STARTED")
        self.assertIn("MESSAGES_SNAPSHOT", [event["type"] for event in attached])
        self.assertEqual(attached[-1]["type"], "RUN_FINISHED")

    def test_invalid_thread_id_is_rejected_before_runtime_start(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            app = create_app(self._runtime(workspace))
            with TestClient(app) as client:
                self._post_agent(
                    client,
                    {
                        "threadId": "../bad",
                        "messages": [{"role": "user", "content": "hi"}],
                    },
                    expected_status=400,
                )

    def test_existing_succeeded_thread_continues_same_run(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            run_id = "run_continue_1"
            app = create_app(self._runtime(workspace))
            with TestClient(app) as client:
                self._post_agent(
                    client,
                    {
                        "threadId": run_id,
                        "messages": [{"role": "user", "content": "first question"}],
                    },
                )
                second = self._post_agent(
                    client,
                    {
                        "threadId": run_id,
                        "messages": [{"role": "user", "content": "second question"}],
                    },
                )
                self.assertEqual(second[0]["threadId"], run_id)
                self.assertEqual(second[0]["runId"], run_id)

                history = client.get(f"/threads/{run_id}/messages").json()
                contents = [message.get("content") for message in history["messages"]]
                self.assertIn("first question", contents)
                self.assertIn("second question", contents)

    def test_pause_requires_a_live_invocation(self) -> None:
        with tempfile.TemporaryDirectory() as workspace:
            ledger = MemoryRunLedger()

            async def seed() -> None:
                await ledger.create_run("idle", run_id="run_pause_1")

            anyio.run(seed)
            app = create_app(self._runtime(workspace, ledger=ledger))
            with TestClient(app) as client:
                response = client.post("/pause", json={"runId": "run_pause_1"})
                self.assertEqual(response.status_code, 409)
            run = anyio.run(ledger.get_run, "run_pause_1")
            self.assertEqual(run.status, RunStatus.CREATED)


if __name__ == "__main__":
    unittest.main()
