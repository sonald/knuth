import os
import unittest
from unittest.mock import patch

import anyio

from knuth.core.events import (
    InferenceContentDelta,
    InferenceFailed,
    InferenceGenerationCompleted,
    InferenceGenerationStarted,
    InferenceReasoningCompleted,
    InferenceReasoningDelta,
    InferenceToolCallCompleted,
    InferenceToolCallDelta,
    InferenceToolCallStarted,
)
from knuth.core.messages import ImageRef, InferenceMessage, InferenceRole, ToolCall
from knuth_llmd import (
    InferenceConfig,
    LiteLLMInferenceClient,
)
from knuth_llmd.client import (
    _configure_litellm_callbacks_from_env,
    _import_litellm_preserving_knuth_env,
)


class AsyncChunks:
    def __init__(self, chunks: list[dict[str, object]]) -> None:
        self._chunks = chunks

    def __aiter__(self):
        return self._iter()

    async def _iter(self):
        for chunk in self._chunks:
            yield chunk


class CapturingStreamCompletion:
    def __init__(self, chunks: list[dict[str, object]] | None = None) -> None:
        self.kwargs: dict[str, object] | None = None
        self._chunks = chunks or [
            {"choices": [{"delta": {"content": "hello "}}]},
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call-1",
                                    "function": {
                                        "name": "read_file",
                                        "arguments": "{\"path\":\"README.md\"}",
                                    },
                                }
                            ]
                        },
                        "finish_reason": "tool_calls",
                    }
                ]
            },
        ]

    async def __call__(self, **kwargs: object) -> AsyncChunks:
        self.kwargs = kwargs
        return AsyncChunks(self._chunks)


class CapturingResponsesCompletion:
    def __init__(self, chunks: list[dict[str, object]]) -> None:
        self.kwargs: dict[str, object] | None = None
        self._chunks = chunks

    async def __call__(self, **kwargs: object) -> AsyncChunks:
        self.kwargs = kwargs
        return AsyncChunks(self._chunks)


class FakeLiteLLMModule:
    def __init__(self) -> None:
        self.callbacks: list[str] = []
        self.success_callback: list[str] = []
        self.failure_callback: list[str] = []


class LiteLLMInferenceClientTests(unittest.TestCase):
    def test_invalid_tool_arguments_fail_inference_instead_of_becoming_empty(self) -> None:
        async def collect(arguments: str):
            completion = CapturingStreamCompletion(
                [
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call-1",
                                            "function": {
                                                "name": "read_file",
                                                "arguments": arguments,
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    }
                ]
            )
            client = LiteLLMInferenceClient(
                model="test-model",
                completion_fn=completion,
            )
            return [
                event
                async for event in client.stream(
                    messages=[InferenceMessage(role=InferenceRole.USER, content="hi")],
                    tools=[],
                    config=InferenceConfig(run_id="run-1"),
                )
            ]

        for arguments in ('{"path":', "[]", ""):
            with self.subTest(arguments=arguments):
                events = anyio.run(collect, arguments)
                self.assertIsInstance(events[-1], InferenceFailed)
                self.assertEqual(
                    events[-1].error.code, "invalid_tool_arguments_json"
                )
                self.assertEqual(events[-1].error.details["tool_call_id"], "call-1")
                self.assertEqual(len(events[-1].error.details["arguments_sha256"]), 64)
                self.assertFalse(
                    any(
                        isinstance(
                            event,
                            InferenceToolCallCompleted | InferenceGenerationCompleted,
                        )
                        for event in events
                    )
                )

    def test_stream_normalizes_litellm_chunks_into_typed_inference_events(self) -> None:
        completion = CapturingStreamCompletion(
            [
                {"choices": [{"delta": {"content": "hello "}}]},
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": "call-1",
                                        "function": {
                                            "name": "read_",
                                            "arguments": "{\"path\":",
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                },
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "function": {
                                            "name": "file",
                                            "arguments": "\"README.md\"}",
                                        },
                                    }
                                ]
                            }
                        }
                    ]
                },
                {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
            ]
        )
        client = LiteLLMInferenceClient(
            model="test-model",
            base_url="https://example.test/v1",
            api_key="test-key",
            completion_fn=completion,
        )

        async def collect():
            return [
                event
                async for event in client.stream(
                    messages=[InferenceMessage(role=InferenceRole.USER, content="hi")],
                    tools=[
                        {
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "description": "Read",
                                "parameters": {"type": "object"},
                            },
                        }
                    ],
                    config=InferenceConfig(run_id="run-1"),
                )
            ]

        events = anyio.run(collect)

        self.assertIsInstance(events[0], InferenceGenerationStarted)
        self.assertEqual(events[0].type, "inference.generation.started")
        self.assertEqual(events[0].model, "test-model")
        self.assertTrue(any(isinstance(event, InferenceContentDelta) for event in events))
        started = [event for event in events if isinstance(event, InferenceToolCallStarted)]
        deltas = [event for event in events if isinstance(event, InferenceToolCallDelta)]
        completed = [event for event in events if isinstance(event, InferenceToolCallCompleted)]
        self.assertEqual(started[0].index, 0)
        self.assertEqual(started[0].id, "call-1")
        self.assertEqual([event.name_delta for event in deltas], ["read_", "file"])
        self.assertEqual(
            [event.arguments_json_delta for event in deltas],
            ["{\"path\":", "\"README.md\"}"],
        )
        self.assertEqual(completed[0].tool_call.name, "read_file")
        self.assertEqual(completed[0].tool_call.arguments, {"path": "README.md"})
        self.assertIsInstance(events[-1], InferenceGenerationCompleted)
        self.assertEqual(events[-1].message.tool_calls[0].name, "read_file")
        self.assertIsNotNone(completion.kwargs)
        kwargs = completion.kwargs or {}
        self.assertEqual(kwargs["stream"], True)
        self.assertEqual(kwargs["model"], "openai/test-model")
        self.assertEqual(kwargs["base_url"], "https://example.test/v1")
        self.assertEqual(kwargs["api_key"], "test-key")
        self.assertEqual(kwargs["parallel_tool_calls"], False)
        self.assertEqual(kwargs["tool_choice"], "auto")
        # Streaming must opt-in to the trailing usage chunk so /usage can
        # report token counts.
        self.assertEqual(kwargs.get("stream_options"), {"include_usage": True})

    def test_stream_captures_usage_from_trailing_chunk(self) -> None:
        """OpenAI-style streaming emits a trailing chunk with empty choices
        and a populated ``usage`` block. The accumulator forwards those tokens
        to the final ``InferenceGenerationCompleted`` event."""
        completion = CapturingStreamCompletion(
            [
                {"choices": [{"delta": {"content": "hi"}}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
                {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 42,
                        "completion_tokens": 7,
                        "total_tokens": 49,
                    },
                },
            ]
        )
        client = LiteLLMInferenceClient(
            model="test-model",
            base_url="https://example.test/v1",
            api_key="test-key",
            completion_fn=completion,
        )

        async def collect():
            return [
                event
                async for event in client.stream(
                    messages=[InferenceMessage(role=InferenceRole.USER, content="hi")],
                    tools=[],
                    config=InferenceConfig(run_id="run-1"),
                )
            ]

        events = anyio.run(collect)
        completed = [
            event for event in events if isinstance(event, InferenceGenerationCompleted)
        ]
        self.assertEqual(len(completed), 1)
        usage = completed[0].usage
        self.assertIsNotNone(usage)
        self.assertEqual(usage.input_tokens, 42)
        self.assertEqual(usage.output_tokens, 7)
        self.assertEqual(usage.total_tokens, 49)

    def test_chatgpt_provider_omits_api_credentials_and_token_limit(self) -> None:
        responses = CapturingResponsesCompletion(
            [{"type": "response.output_text.delta", "delta": "ok"}]
        )
        client = LiteLLMInferenceClient(
            model="chatgpt/gpt-5.3-codex",
            responses_fn=responses,
        )

        async def collect():
            return [
                event
                async for event in client.stream(
                    messages=[InferenceMessage(role=InferenceRole.USER, content="hi")],
                    tools=[],
                    config=InferenceConfig(max_output_tokens=12),
                )
            ]

        anyio.run(collect)

        kwargs = responses.kwargs or {}
        self.assertEqual(kwargs["model"], "chatgpt/gpt-5.3-codex")
        self.assertNotIn("api_key", kwargs)
        self.assertNotIn("base_url", kwargs)
        self.assertNotIn("max_tokens", kwargs)

    def test_chatgpt_provider_streams_through_responses_api(self) -> None:
        completion = CapturingStreamCompletion(
            [{"choices": [{"delta": {"content": "wrong path"}}]}]
        )
        responses = CapturingResponsesCompletion(
            [
                {"type": "response.output_text.delta", "delta": "ok"},
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {
                        "id": "fc_1",
                        "call_id": "call-1",
                        "type": "function_call",
                        "name": "read_file",
                    },
                },
                {
                    "type": "response.function_call_arguments.delta",
                    "output_index": 0,
                    "delta": "{\"path\":",
                },
                {
                    "type": "response.function_call_arguments.delta",
                    "output_index": 0,
                    "delta": "\"README.md\"}",
                },
                {"type": "response.completed", "response": {}},
            ]
        )
        client = LiteLLMInferenceClient(
            model="chatgpt/gpt-5.4-mini",
            completion_fn=completion,
            responses_fn=responses,
        )

        async def collect():
            return [
                event
                async for event in client.stream(
                    messages=[InferenceMessage(role=InferenceRole.USER, content="hi")],
                    tools=[
                        {
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "description": "Read",
                                "parameters": {"type": "object"},
                            },
                        }
                    ],
                    config=InferenceConfig(max_output_tokens=12),
                )
            ]

        events = anyio.run(collect)

        self.assertIsNone(completion.kwargs)
        kwargs = responses.kwargs or {}
        self.assertEqual(kwargs["model"], "chatgpt/gpt-5.4-mini")
        self.assertEqual(
            kwargs["input"], [{"role": "user", "content": "hi"}]
        )
        self.assertEqual(kwargs["stream"], True)
        self.assertEqual(kwargs["no-log"], True)
        self.assertEqual(kwargs["parallel_tool_calls"], False)
        self.assertEqual(
            kwargs["tools"],
            [
                {
                    "type": "function",
                    "name": "read_file",
                    "description": "Read",
                    "parameters": {"type": "object"},
                }
            ],
        )
        self.assertEqual(kwargs["tool_choice"], "auto")
        self.assertNotIn("api_key", kwargs)
        self.assertNotIn("base_url", kwargs)
        self.assertNotIn("max_tokens", kwargs)
        self.assertTrue(any(isinstance(event, InferenceContentDelta) for event in events))
        completed = [event for event in events if isinstance(event, InferenceToolCallCompleted)]
        self.assertEqual(completed[0].tool_call.tool_call_id, "fc_1")
        self.assertEqual(completed[0].tool_call.name, "read_file")
        self.assertEqual(completed[0].tool_call.arguments, {"path": "README.md"})
        self.assertEqual(completed[0].tool_call.raw["responses_call_id"], "call-1")

    def test_chatgpt_provider_keeps_logging_when_litellm_callback_is_configured(self) -> None:
        responses = CapturingResponsesCompletion(
            [{"type": "response.output_text.delta", "delta": "ok"}]
        )
        client = LiteLLMInferenceClient(
            model="chatgpt/gpt-5.4-mini",
            responses_fn=responses,
        )

        async def collect():
            return [
                event
                async for event in client.stream(
                    messages=[InferenceMessage(role=InferenceRole.USER, content="hi")],
                    tools=[],
                    config=InferenceConfig(
                        provider_options={"callbacks": ["langfuse_otel"]}
                    ),
                )
            ]

        anyio.run(collect)

        kwargs = responses.kwargs or {}
        self.assertEqual(kwargs["callbacks"], ["langfuse_otel"])
        self.assertNotIn("no-log", kwargs)

    def test_litellm_callbacks_can_be_configured_from_env(self) -> None:
        fake_litellm = FakeLiteLLMModule()
        with patch.dict(
            os.environ,
            {
                "KNUTH_LITELLM_CALLBACKS": "langfuse_otel,opik",
                "KNUTH_LITELLM_SUCCESS_CALLBACKS": "langfuse",
                "KNUTH_LITELLM_FAILURE_CALLBACKS": "langfuse",
            },
            clear=True,
        ):
            _configure_litellm_callbacks_from_env(fake_litellm)
            _configure_litellm_callbacks_from_env(fake_litellm)

        self.assertEqual(fake_litellm.callbacks, ["langfuse_otel", "opik"])
        self.assertEqual(fake_litellm.success_callback, ["langfuse"])
        self.assertEqual(fake_litellm.failure_callback, ["langfuse"])

    def test_chatgpt_provider_reads_arguments_from_output_item_done(self) -> None:
        responses = CapturingResponsesCompletion(
            [
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {
                        "id": "fc_1",
                        "call_id": "call-1",
                        "type": "function_call",
                        "name": "shell",
                    },
                },
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": "fc_1",
                        "call_id": "call-1",
                        "type": "function_call",
                        "name": "shell",
                        "arguments": "{\"command\":\"ls\"}",
                    },
                },
                {"type": "response.completed", "response": {}},
            ]
        )
        client = LiteLLMInferenceClient(
            model="chatgpt/gpt-5.3-codex-spark",
            responses_fn=responses,
        )

        async def collect():
            return [
                event
                async for event in client.stream(
                    messages=[InferenceMessage(role=InferenceRole.USER, content="ls")],
                    tools=[],
                    config=InferenceConfig(),
                )
            ]

        events = anyio.run(collect)

        completed = [event for event in events if isinstance(event, InferenceToolCallCompleted)]
        self.assertEqual(completed[0].tool_call.name, "shell")
        self.assertEqual(completed[0].tool_call.arguments, {"command": "ls"})

    def test_chatgpt_provider_maps_tool_history_to_responses_input(self) -> None:
        responses = CapturingResponsesCompletion(
            [{"type": "response.output_text.delta", "delta": "done"}]
        )
        client = LiteLLMInferenceClient(
            model="chatgpt/gpt-5.4-mini",
            responses_fn=responses,
        )

        async def collect():
            return [
                event
                async for event in client.stream(
                    messages=[
                        InferenceMessage(role=InferenceRole.USER, content="list files"),
                        InferenceMessage(
                            role=InferenceRole.ASSISTANT,
                            tool_calls=[
                                ToolCall(
                                    tool_call_id="fc_1",
                                    name="shell",
                                    arguments={"command": "ls"},
                                    arguments_json="{\"command\":\"ls\"}",
                                    raw={"responses_call_id": "call-1"},
                                )
                            ],
                        ),
                        InferenceMessage(
                            role=InferenceRole.TOOL_RESULT,
                            tool_call_id="fc_1",
                            content="README.md",
                        ),
                    ],
                    tools=[],
                    config=InferenceConfig(),
                )
            ]

        anyio.run(collect)

        self.assertEqual(
            (responses.kwargs or {})["input"],
            [
                {"role": "user", "content": "list files"},
                {
                    "type": "function_call",
                    "id": "fc_1",
                    "call_id": "call-1",
                    "name": "shell",
                    "arguments": "{\"command\":\"ls\"}",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-1",
                    "output": "README.md",
                },
            ],
        )

    def test_completion_path_emits_multimodal_content_for_user_images(self) -> None:
        completion = CapturingStreamCompletion(
            [{"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}]
        )
        client = LiteLLMInferenceClient(
            model="test-model",
            base_url="https://example.test/v1",
            api_key="test-key",
            completion_fn=completion,
        )
        message = InferenceMessage(
            role=InferenceRole.USER,
            content="describe",
            images=[
                ImageRef(
                    artifact_id="art_1",
                    media_type="image/png",
                    data="QUJD",
                )
            ],
        )

        async def collect():
            return [
                event
                async for event in client.stream(
                    messages=[message],
                    tools=[],
                    config=InferenceConfig(run_id="run-1"),
                )
            ]

        anyio.run(collect)
        sent = (completion.kwargs or {})["messages"][0]
        self.assertEqual(sent["role"], "user")
        self.assertEqual(
            sent["content"],
            [
                {"type": "text", "text": "describe"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/png;base64,QUJD"},
                },
            ],
        )

    def test_responses_path_emits_input_image_parts_for_user_images(self) -> None:
        responses = CapturingResponsesCompletion(
            [{"type": "response.output_text.delta", "delta": "done"}]
        )
        client = LiteLLMInferenceClient(
            model="chatgpt/gpt-5.4-mini",
            responses_fn=responses,
        )
        message = InferenceMessage(
            role=InferenceRole.USER,
            content="describe",
            images=[
                ImageRef(
                    artifact_id="art_1",
                    media_type="image/png",
                    data="QUJD",
                )
            ],
        )

        async def collect():
            return [
                event
                async for event in client.stream(
                    messages=[message],
                    tools=[],
                    config=InferenceConfig(),
                )
            ]

        anyio.run(collect)
        self.assertEqual(
            (responses.kwargs or {})["input"],
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "input_text", "text": "describe"},
                        {
                            "type": "input_image",
                            "image_url": "data:image/png;base64,QUJD",
                        },
                    ],
                }
            ],
        )

    def test_chatgpt_default_responses_keeps_native_streaming(self) -> None:
        litellm = _import_litellm_preserving_knuth_env()

        original_aresponses = litellm.aresponses
        original_supports_native_streaming = litellm.utils.supports_native_streaming
        seen: dict[str, object] = {}

        def unsupported(model: str, custom_llm_provider: str | None = None) -> bool:
            return False

        async def fake_aresponses(**kwargs: object) -> AsyncChunks:
            seen["supports"] = litellm.utils.supports_native_streaming(
                "gpt-5.4-mini", "chatgpt"
            )
            return AsyncChunks([{"type": "response.output_text.delta", "delta": "ok"}])

        litellm.aresponses = fake_aresponses
        litellm.utils.supports_native_streaming = unsupported
        try:
            client = LiteLLMInferenceClient(model="chatgpt/gpt-5.4-mini")

            async def collect():
                return [
                    event
                    async for event in client.stream(
                        messages=[InferenceMessage(role=InferenceRole.USER, content="hi")],
                        tools=[],
                        config=InferenceConfig(),
                    )
                ]

            anyio.run(collect)

            self.assertEqual(seen["supports"], True)
            self.assertIs(litellm.utils.supports_native_streaming, unsupported)
        finally:
            litellm.aresponses = original_aresponses
            litellm.utils.supports_native_streaming = original_supports_native_streaming

    def test_chatgpt_native_streaming_patch_does_not_overlap(self) -> None:
        litellm = _import_litellm_preserving_knuth_env()

        original_aresponses = litellm.aresponses
        original_supports_native_streaming = litellm.utils.supports_native_streaming
        active = 0
        max_active = 0

        def unsupported(model: str, custom_llm_provider: str | None = None) -> bool:
            return False

        async def fake_aresponses(**kwargs: object) -> AsyncChunks:
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            try:
                self.assertEqual(
                    litellm.utils.supports_native_streaming(
                        "gpt-5.4-mini", "chatgpt"
                    ),
                    True,
                )
                await anyio.sleep(0.01)
                return AsyncChunks(
                    [{"type": "response.output_text.delta", "delta": "ok"}]
                )
            finally:
                active -= 1

        litellm.aresponses = fake_aresponses
        litellm.utils.supports_native_streaming = unsupported
        try:
            client = LiteLLMInferenceClient(model="chatgpt/gpt-5.4-mini")

            async def collect_once() -> None:
                [
                    event
                    async for event in client.stream(
                        messages=[InferenceMessage(role=InferenceRole.USER, content="hi")],
                        tools=[],
                        config=InferenceConfig(),
                    )
                ]

            async def collect_two() -> None:
                async with anyio.create_task_group() as tg:
                    tg.start_soon(collect_once)
                    tg.start_soon(collect_once)

            anyio.run(collect_two)

            self.assertEqual(max_active, 1)
            self.assertIs(litellm.utils.supports_native_streaming, unsupported)
        finally:
            litellm.aresponses = original_aresponses
            litellm.utils.supports_native_streaming = original_supports_native_streaming

    def test_chatgpt_default_responses_does_not_leak_knuth_env_from_dotenv(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            litellm = _import_litellm_preserving_knuth_env()

            original_aresponses = litellm.aresponses

            async def fake_aresponses(**kwargs: object) -> AsyncChunks:
                return AsyncChunks([{"type": "response.output_text.delta", "delta": "ok"}])

            litellm.aresponses = fake_aresponses
            try:
                client = LiteLLMInferenceClient(model="chatgpt/gpt-5.4-mini")

                async def collect() -> None:
                    [
                        event
                        async for event in client.stream(
                            messages=[InferenceMessage(role=InferenceRole.USER, content="hi")],
                            tools=[],
                            config=InferenceConfig(),
                        )
                    ]

                anyio.run(collect)
                self.assertNotIn("KNUTH_MODEL", os.environ)
                self.assertNotIn("KNUTH_API_KEY", os.environ)
                self.assertNotIn("KNUTH_BASE_URL", os.environ)
            finally:
                litellm.aresponses = original_aresponses

    def test_stream_splits_inline_think_tags_into_reasoning(self) -> None:
        # Reasoning arrives inline in `content` wrapped in <think> tags, with the
        # closing tag split across two chunks to exercise the buffered splitter.
        completion = CapturingStreamCompletion(
            [
                {"choices": [{"delta": {"content": "<think>17*23="}}]},
                {"choices": [{"delta": {"content": "391</thi"}}]},
                {"choices": [{"delta": {"content": "nk>The answer is 391."}}]},
            ]
        )
        client = LiteLLMInferenceClient(
            model="test-model", completion_fn=completion
        )

        async def collect():
            return [
                event
                async for event in client.stream(
                    messages=[InferenceMessage(role=InferenceRole.USER, content="hi")],
                    tools=[],
                    config=InferenceConfig(),
                )
            ]

        events = anyio.run(collect)

        reasoning = "".join(
            e.delta
            for e in events
            if isinstance(e, InferenceReasoningDelta)
        )
        content = "".join(
            e.delta
            for e in events
            if isinstance(e, InferenceContentDelta)
        )
        self.assertEqual(reasoning, "17*23=391")
        self.assertEqual(content, "The answer is 391.")
        self.assertTrue(any(isinstance(e, InferenceReasoningCompleted) for e in events))
        reasoning_done_index = next(
            index
            for index, event in enumerate(events)
            if isinstance(event, InferenceReasoningCompleted)
        )
        content_index = next(
            index
            for index, event in enumerate(events)
            if isinstance(event, InferenceContentDelta)
        )
        self.assertLess(reasoning_done_index, content_index)
        # The materialized assistant message must not leak think tags.
        self.assertEqual(events[-1].message.content, "The answer is 391.")

    def test_stream_uses_inference_messages_without_tools(self) -> None:
        completion = CapturingStreamCompletion(
            [{"choices": [{"delta": {"content": "real response"}}]}]
        )
        client = LiteLLMInferenceClient(
            model="openai/test-model",
            base_url="https://example.test/v1",
            api_key="test-key",
            completion_fn=completion,
        )

        async def collect():
            return [
                event
                async for event in client.stream(
                    messages=[InferenceMessage(role=InferenceRole.USER, content="hello")],
                    tools=[],
                    config=InferenceConfig(),
                )
            ]

        events = anyio.run(collect)

        self.assertIsInstance(events[-1], InferenceGenerationCompleted)
        self.assertEqual(events[-1].message.content, "real response")
        kwargs = completion.kwargs or {}
        self.assertNotIn("tools", kwargs)
        self.assertEqual(kwargs["parallel_tool_calls"], False)
        self.assertEqual(kwargs["model"], "openai/test-model")


if __name__ == "__main__":
    unittest.main()
