import asyncio
import json
import os
import signal
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.agent_parser import AgentParser
from app.nidin import normalize_menu_from_api
from tests.fixtures import RAW_GROUP_MENU


@pytest.fixture(autouse=True)
def _no_claude_key(monkeypatch):
    # 部署環境可能設了 ANTHROPIC_API_KEY；這裡的測試各自決定要走哪個 backend
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    monkeypatch.delenv("ANTHROPIC_WORKSPACE_ID", raising=False)


@pytest.fixture
def menu():
    return normalize_menu_from_api(RAW_GROUP_MENU, "1717")


def assert_safe_reply(result):
    assert result.action == "reply"
    assert result.items == []
    assert result.raw_output == ""
    assert "手動點餐" in result.reply_message
    assert "沒有加入購物車" in result.reply_message
    assert "sensitive" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_no_backend_is_safe_reply(menu, monkeypatch):
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    parser = AgentParser(enable_fast_graph=False)
    with patch("app.agent_parser.shutil.which", return_value=None):
        result = await parser.parse("推薦飲料", menu)
    assert_safe_reply(result)


@pytest.mark.asyncio
async def test_provider_error_does_not_leak(menu, caplog):
    parser = AgentParser(enable_fast_graph=False)
    with patch.object(
        parser, "_run_llm", AsyncMock(side_effect=RuntimeError("sensitive-key"))
    ):
        result = await parser.parse("推薦飲料", menu)
    assert_safe_reply(result)
    assert "sensitive" not in caplog.text


@pytest.mark.asyncio
async def test_application_timeout_cancels_backend(menu, monkeypatch):
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "0.01")
    parser = AgentParser(enable_fast_graph=False)
    cancelled = asyncio.Event()

    async def stalled_backend(prompt):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    with patch.object(parser, "_run_llm", stalled_backend):
        result = await asyncio.wait_for(parser.parse("推薦飲料", menu), 1)
    assert cancelled.is_set()
    assert_safe_reply(result)
    assert "逾時" in result.reply_message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "output",
    [
        "sensitive raw model output",
        "[]",
        "null",
        '{"action": "unexpected", "items": []}',
        '{"action": "add_to_cart", "items": []}',
        '{"action": "add_to_cart", "items": [{"quantity": "sensitive"}]}',
        '{"action": "reply", "items": [{"item_id": "1", "item_name": "茶"}]}',
    ],
)
async def test_invalid_output_never_returns_cart_items(menu, output, caplog):
    parser = AgentParser(enable_fast_graph=False)
    with patch.object(parser, "_run_llm", AsyncMock(return_value=output)):
        result = await parser.parse("推薦飲料", menu)
    assert_safe_reply(result)
    assert "sensitive" not in caplog.text


@pytest.mark.parametrize(
    ("configured", "expected"),
    [("5", 5), ("999", 120), ("nan", 30), ("inf", 30), ("-1", 30),
     ("0", 30), ("bad", 30)],
)
def test_timeout_has_finite_upper_bound(monkeypatch, configured, expected):
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", configured)
    assert AgentParser().timeout_seconds == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_agy_timeout_and_cancel_reap_process_group(
    tmp_path, monkeypatch, cancel
):
    marker = tmp_path / "worker.pid"
    script = tmp_path / "fake-agy"
    # A real descendant checks cleanup beyond just killing the CLI process.
    script.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(marker)!r}).write_text(str(child.pid))\n"
        "time.sleep(60)\n"
    )
    script.chmod(0o700)
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "2" if cancel else "0.5")
    parser = AgentParser()
    real_spawn = asyncio.create_subprocess_exec
    spawned = []

    async def track_spawn(*args, **kwargs):
        proc = await real_spawn(*args, **kwargs)
        spawned.append(proc)
        return proc

    with patch("asyncio.create_subprocess_exec", track_spawn):
        task = asyncio.create_task(parser._run_agy(str(script), "ignored"))
        if cancel:
            async with asyncio.timeout(1):
                while not marker.exists():
                    await asyncio.sleep(0.01)
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
            await asyncio.wait_for(task, 3)
    assert spawned[0].returncode == -signal.SIGKILL
    with pytest.raises(ProcessLookupError):
        os.kill(spawned[0].pid, 0)
    child_pid = int(marker.read_text())
    # Container PID 1 may leave an orphan zombie, which is no longer running.
    child_stat = Path(f"/proc/{child_pid}/stat")
    async with asyncio.timeout(1):
        while child_stat.exists() and child_stat.read_text().split()[2] != "Z":
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_openai_compatible_request(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "some/model")
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers["Authorization"]
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": "response"}}]})

    real_client = httpx.AsyncClient
    with patch(
        "app.agent_parser.httpx.AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    ):
        result = await AgentParser()._run_openai_compatible(
            "https://llm.example/v1/", "fake-key", "prompt"
        )
    assert result == "response"
    assert seen["url"] == "https://llm.example/v1/chat/completions"
    assert seen["auth"] == "Bearer fake-key"
    assert seen["body"] == {
        "model": "some/model",
        "messages": [{"role": "user", "content": "prompt"}],
    }


@pytest.mark.asyncio
async def test_openai_compatible_http_error_is_safe_reply(menu, monkeypatch, caplog):
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("LLM_API_KEY", "sensitive-key")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="sensitive upstream body")

    real_client = httpx.AsyncClient
    with (
        patch("app.agent_parser.shutil.which", return_value=None),
        patch(
            "app.agent_parser.httpx.AsyncClient",
            lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
        ),
    ):
        result = await AgentParser(enable_fast_graph=False).parse("推薦飲料", menu)
    assert_safe_reply(result)
    assert "sensitive" not in caplog.text


@pytest.mark.asyncio
async def test_sdk_uses_async_transport_timeout_and_closes(monkeypatch):
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "1.25")
    parser = AgentParser()
    async_client = MagicMock()
    async_client.__aenter__ = AsyncMock(return_value=async_client)
    async_client.__aexit__ = AsyncMock()
    async_client.models.generate_content = AsyncMock(
        return_value=SimpleNamespace(text="response")
    )
    client = MagicMock()
    client.__enter__.return_value = client
    client.aio = async_client
    with patch("google.genai.Client", return_value=client) as factory:
        assert await parser._run_genai_sdk("fake-key", "prompt") == "response"
    assert factory.call_args.kwargs["http_options"].timeout == 1250
    async_client.models.generate_content.assert_awaited_once()
    async_client.__aexit__.assert_awaited_once()
    client.__exit__.assert_called_once()


@pytest.mark.asyncio
async def test_sdk_timeout_closes_async_client(monkeypatch):
    monkeypatch.setenv("LLM_TIMEOUT_SECONDS", "0.01")
    parser = AgentParser()

    async def stalled_request(**kwargs):
        await asyncio.Event().wait()

    async_client = MagicMock()
    async_client.__aenter__ = AsyncMock(return_value=async_client)
    async_client.__aexit__ = AsyncMock(return_value=False)
    async_client.models.generate_content = stalled_request
    client = MagicMock()
    client.__enter__.return_value = client
    client.aio = async_client
    with patch("google.genai.Client", return_value=client):
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(parser._run_genai_sdk("fake", "prompt"), 1)
    async_client.__aexit__.assert_awaited_once()
    client.__exit__.assert_called_once()


@pytest.mark.asyncio
async def test_agy_provider_error_discards_stderr(menu, caplog):
    parser = AgentParser(enable_fast_graph=False)
    proc = SimpleNamespace(
        returncode=1,
        communicate=AsyncMock(return_value=(b"", b"sensitive-key")),
    )
    with (
        patch("app.agent_parser.shutil.which", return_value="/fake/agy"),
        patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)),
    ):
        result = await parser.parse("推薦飲料", menu)
    assert_safe_reply(result)
    assert "sensitive" not in caplog.text


@pytest.mark.asyncio
async def test_fast_graph_still_works_without_backend(menu, monkeypatch):
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    parser = AgentParser()
    with patch.object(parser, "_run_llm", AsyncMock()) as backend:
        result = await parser.parse("小明要一杯中杯阿薩姆紅茶 半糖正常冰", menu)
    assert result.action == "add_to_cart"
    assert len(result.items) == 1
    backend.assert_not_awaited()


@pytest.mark.asyncio
async def test_endpoint_takes_priority_over_gemini(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("LLM_API_KEY", "endpoint-key")
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-key")
    parser = AgentParser()
    with (
        patch("app.agent_parser.shutil.which", return_value=None),
        patch.object(parser, "_run_openai_compatible", AsyncMock(return_value="a")) as endpoint,
        patch.object(parser, "_run_genai_sdk", AsyncMock(return_value="b")) as gemini,
    ):
        assert await parser._run_llm("prompt") == "a"
    endpoint.assert_awaited_once()
    gemini.assert_not_awaited()


class _FakeClaude:
    """代替 anthropic.AsyncAnthropic，記下收到的參數，回傳指定的 response。"""

    def __init__(self, response):
        self.calls: list[dict] = []
        self.init_kwargs: dict = {}
        self._response = response
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._create))

    def __call__(self, **kwargs):
        self.init_kwargs = kwargs
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def _create(self, **kwargs):
        self.calls.append(kwargs)
        return self._response


def _claude_response(text: str, stop_reason: str = "end_turn"):
    return SimpleNamespace(
        stop_reason=stop_reason,
        content=[
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text=text),
        ],
    )


@pytest.mark.asyncio
async def test_claude_takes_priority_when_its_key_is_set(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "claude-key")
    monkeypatch.setenv("LLM_BASE_URL", "https://llm.example/v1")
    monkeypatch.setenv("LLM_API_KEY", "endpoint-key")
    parser = AgentParser()
    with (
        patch("app.agent_parser.shutil.which", return_value=None),
        patch("app.agent_parser.run_anthropic", AsyncMock(return_value="a")) as claude,
        patch.object(parser, "_run_openai_compatible", AsyncMock(return_value="b")) as endpoint,
    ):
        assert await parser._run_llm("prompt") == "a"
    claude.assert_awaited_once_with("prompt", parser.timeout_seconds)
    endpoint.assert_not_awaited()


@pytest.mark.asyncio
async def test_claude_request_uses_low_effort_and_server_fallback():
    from app import llm_anthropic

    fake = _FakeClaude(_claude_response('{"action":"reply"}'))
    with patch.object(llm_anthropic.anthropic, "AsyncAnthropic", fake):
        assert await llm_anthropic.run_anthropic("prompt", 30.0) == '{"action":"reply"}'
    call = fake.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["output_config"] == {"effort": "low"}
    assert call["messages"] == [{"role": "user", "content": "prompt"}]
    assert (call["fallbacks"], call["betas"]) == ("default", ["server-side-fallback-2026-07-01"])
    assert fake.init_kwargs == {"timeout": 30.0, "max_retries": 1, "default_headers": None}


@pytest.mark.asyncio
async def test_claude_haiku_is_sent_without_server_fallback(monkeypatch):
    from app import llm_anthropic

    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-haiku-5-5")
    fake = _FakeClaude(_claude_response("{}"))
    with patch.object(llm_anthropic.anthropic, "AsyncAnthropic", fake):
        await llm_anthropic.run_anthropic("prompt", 30.0)
    assert fake.calls[0]["model"] == "claude-haiku-5-5"
    assert "fallbacks" not in fake.calls[0] and "betas" not in fake.calls[0]


@pytest.mark.asyncio
async def test_claude_refusal_becomes_a_safe_reply(menu, monkeypatch):
    from app import llm_anthropic

    monkeypatch.setenv("ANTHROPIC_API_KEY", "claude-key")
    fake = _FakeClaude(_claude_response("", stop_reason="refusal"))
    with (
        patch("app.agent_parser.shutil.which", return_value=None),
        patch.object(llm_anthropic.anthropic, "AsyncAnthropic", fake),
    ):
        result = await AgentParser(enable_fast_graph=False).parse("推薦飲料", menu)
    assert_safe_reply(result)


@pytest.mark.asyncio
async def test_claude_sends_the_workspace_header_when_configured(monkeypatch):
    from app import llm_anthropic

    monkeypatch.setenv("ANTHROPIC_WORKSPACE_ID", "wrkspc_test")
    fake = _FakeClaude(_claude_response("{}"))
    with patch.object(llm_anthropic.anthropic, "AsyncAnthropic", fake):
        await llm_anthropic.run_anthropic("prompt", 30.0)
    assert fake.init_kwargs["default_headers"] == {"anthropic-workspace-id": "wrkspc_test"}
