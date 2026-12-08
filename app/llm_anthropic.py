"""聊天點單解析的 Claude backend（Anthropic Messages API，官方 SDK）。"""

import os

import anthropic

DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-5"
# 這幾個模型被安全分類器婉拒時，可以讓 API 在同一個請求裡改由其他模型接手；
# Haiku 沒有這個機制，帶了反而會被拒
_SERVER_FALLBACK_MODELS = {
    "claude-fable-5-2",
    "claude-fable-5-1",
    "claude-opus-5-5",
    "claude-opus-5",
    "claude-sonnet-5-5",
}


async def run_anthropic(prompt: str, timeout_seconds: float) -> str:
    model = os.getenv("ANTHROPIC_MODEL") or DEFAULT_ANTHROPIC_MODEL
    extra: dict = {}
    if model in _SERVER_FALLBACK_MODELS:
        extra = {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    # 沒綁定單一 workspace 的 key，每個請求都要指名記到哪個 workspace，否則 API 回 400
    workspace = os.getenv("ANTHROPIC_WORKSPACE_ID")
    headers = {"anthropic-workspace-id": workspace} if workspace else None
    # 429／529 重試一次就好；外層 asyncio.timeout 會把總時間卡在 timeout_seconds
    async with anthropic.AsyncAnthropic(
        timeout=timeout_seconds, max_retries=1, default_headers=headers
    ) as client:
        response = await client.beta.messages.create(
            model=model,
            max_tokens=16000,
            # 從菜單挑品項、規格是單純的抽取，不需要深思
            output_config={"effort": "low"},
            messages=[{"role": "user", "content": prompt}],
            **extra,
        )
    if response.stop_reason == "refusal":
        raise RuntimeError("Claude declined the order prompt")
    return "".join(block.text for block in response.content if block.type == "text")
