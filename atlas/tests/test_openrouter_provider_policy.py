"""Regression tests for opt-in, fail-closed OpenRouter provider routing."""
import unittest

from pydantic import ValidationError

from atlas.modules.config.models import LLMConfig, ModelConfig, OpenRouterProviderPolicy
from atlas.modules.llm.litellm_caller import LiteLLMCaller

POLICY = {
    "only": ["digitalocean"],
    "allow_fallbacks": False,
    "data_collection": "deny",
    "zdr": True,
}
URL = "https://openrouter.ai/api/v1/chat/completions"

def model(**overrides):
    return ModelConfig(**{
        "model_name": "example/model",
        "model_url": URL,
        "api_key": "test-key",
        **overrides,
    })

class OpenRouterPolicyTests(unittest.IsolatedAsyncioTestCase):
    def test_defaults_are_strict(self):
        self.assertEqual(OpenRouterProviderPolicy(only=["digitalocean"]).model_dump(), POLICY)

    def test_invalid_policies_rejected(self):
        for bad in [
            {"only": []}, {"only": ["digitalocean", "digitalocean"]},
            {"only": [""]}, {"only": ["bad provider"]},
            {"allow_fallbacks": True}, {"data_collection": "allow"},
            {"zdr": False}, {"order": ["another-provider"]},
        ]:
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                OpenRouterProviderPolicy.model_validate({**POLICY, **bad})

    def test_policy_requires_official_https_endpoint(self):
        for url in [
            "http://openrouter.ai/api/v1",
            "https://example.invalid/openrouter/api/v1",
            "https://openrouter.ai.example.invalid/api/v1",
        ]:
            with self.subTest(url=url), self.assertRaises(ValidationError):
                model(model_url=url, openrouter_provider_policy=POLICY)

    def test_unconfigured_model_unchanged(self):
        cfg = LLMConfig(models={"unconfigured": model()})
        self.assertNotIn("extra_body", LiteLLMCaller(cfg)._get_model_kwargs("unconfigured"))

    async def test_common_call_target_carries_policy(self):
        cfg = LLMConfig(models={"pinned": model(openrouter_provider_policy=POLICY)})
        caller = LiteLLMCaller(cfg)
        target, kwargs = await caller._resolve_call_target("pinned", None, None)
        self.assertEqual(target, "openrouter/example/model")
        self.assertEqual(kwargs["extra_body"], {"provider": POLICY})
        streaming = caller._stream_usage_kwargs("pinned", kwargs)
        self.assertEqual(streaming["extra_body"], {"provider": POLICY})

    def test_call_kwargs_are_independent(self):
        cfg = LLMConfig(models={"pinned": model(openrouter_provider_policy=POLICY)})
        caller = LiteLLMCaller(cfg)
        first = caller._get_model_kwargs("pinned")
        first["extra_body"]["provider"]["only"].append("another-provider")
        self.assertEqual(caller._get_model_kwargs("pinned")["extra_body"], {"provider": POLICY})


class OpenRouterWireTests(unittest.IsolatedAsyncioTestCase):
    """Exercise the installed LiteLLM request transformation with mocked HTTP."""

    async def test_wire_policy_plain_streaming_and_tools(self):
        import json
        from unittest.mock import patch

        import httpx
        import litellm

        caller = LiteLLMCaller(LLMConfig(models={
            "pinned": model(openrouter_provider_policy=POLICY),
            "ordinary": model(),
        }))
        captured = []

        async def send(client, request, *args, **kwargs):
            assert request.url.host == "openrouter.ai"
            assert request.url.path == "/api/v1/chat/completions"
            body = json.loads(request.content)
            captured.append(body)
            base = {"id": "fixture", "created": 1, "model": "example/model"}
            if body.get("stream"):
                chunk = {
                    **base, "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {"role": "assistant", "content": "OK"},
                                 "finish_reason": None}],
                }
                end = {
                    **base, "object": "chat.completion.chunk",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
                data = "".join("data: " + json.dumps(x) + "\n\n" for x in (chunk, end))
                return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                                      content=data + "data: [DONE]\n\n")
            return httpx.Response(200, request=request, json={
                **base, "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "OK"},
                             "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            })

        fixture = [{"role": "user", "content": "Synthetic fixture."}]
        tools = [{"type": "function", "function": {"name": "lookup_fixture",
                  "parameters": {"type": "object", "properties": {}}}}]
        with patch.object(httpx.AsyncClient, "send", new=send):
            for name, stream, with_tools in [
                ("pinned", False, False), ("pinned", True, False),
                ("pinned", False, True), ("pinned", True, True),
                ("ordinary", False, False),
            ]:
                target, kwargs = await caller._resolve_call_target(name, None, None)
                if with_tools:
                    kwargs.update(tools=tools, tool_choice="auto")
                response = await litellm.acompletion(
                    model=target, messages=fixture, stream=stream, num_retries=0, **kwargs)
                if stream:
                    async for _ in response:
                        pass
        self.assertEqual(len(captured), 5)
        for body in captured[:4]:
            self.assertEqual(body["provider"], POLICY)
        self.assertNotIn("provider", captured[4])
        self.assertIn("tools", captured[2])
        self.assertIn("tools", captured[3])


if __name__ == "__main__":
    unittest.main(verbosity=2)
