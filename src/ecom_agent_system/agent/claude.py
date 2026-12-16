"""Claude 当售后 agent 的后端：用 Anthropic SDK 调 Messages API，对外和其他后端一样是 complete(messages, tools)。

harness 里的对话记录是 OpenAI 格式（system / user / assistant+tool_calls / tool），这里来回转换：
- 发出去时，system 放顶层；assistant 的 tool_calls 变成 tool_use 块；连续几条 tool 消息合成一条带 tool_result 的
  user 消息（并行调用的结果必须放在同一条里）；
- 收回来时，text 块拼成 content，tool_use 块变成 tool_calls；整条原始内容（含 thinking 块）原样存在
  anthropic_content 里，下一轮发出去时照原样回传。thinking 块必须原封不动地回传，不能只回传文字。
- 顶层开自动缓存：每轮都重发的系统提示、工具表和前面的对话走缓存，输入费用低很多。缓存读写的 token 单独记。
- 被安全分类器拒绝时（stop_reason=refusal）按服务端回退换模型；整条链都拒绝就抛错，这段对话记为出错。

导出 SFT 样本时 anthropic_content 会被去掉（见 flywheel.export_sft）。
"""

from __future__ import annotations

import json

MODEL = "claude-sonnet-5-5"


class ClaudeRefused(RuntimeError):
    pass


def to_anthropic(messages):
    """OpenAI 格式的对话 → (system, messages)。"""
    system, converted = [], []

    def append(role, blocks):
        if converted and converted[-1]["role"] == role:
            converted[-1]["content"].extend(blocks)
        else:
            converted.append({"role": role, "content": list(blocks)})

    for message in messages:
        role = message["role"]
        if role == "system":
            system.append(message.get("content") or "")
        elif role == "user":
            append("user", [{"type": "text", "text": message.get("content") or ""}])
        elif role == "tool":
            append("user", [{"type": "tool_result", "tool_use_id": message["tool_call_id"], "content": message.get("content") or ""}])
        elif role == "assistant":
            if message.get("anthropic_content"):
                append("assistant", message["anthropic_content"])
                continue
            blocks = [{"type": "text", "text": message["content"]}] if message.get("content") else []
            for call in message.get("tool_calls") or []:
                arguments = call["function"].get("arguments") or "{}"
                try:
                    arguments = json.loads(arguments) if isinstance(arguments, str) else arguments
                except json.JSONDecodeError:
                    arguments = {"raw": arguments}
                blocks.append({"type": "tool_use", "id": call["id"], "name": call["function"]["name"], "input": arguments})
            append("assistant", blocks or [{"type": "text", "text": ""}])
    return "\n\n".join(system), converted


def to_tools(tools):
    """OpenAI 的 function 工具表 → Anthropic 的工具表。"""
    return [{"name": t["function"]["name"], "description": t["function"].get("description", ""),
             "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}}} for t in tools or []]


def from_anthropic(response):
    """Anthropic 的回复 → OpenAI 格式的 assistant 消息，原始内容放在 anthropic_content。"""
    texts, calls = [], []
    for block in response.content:
        if block.type == "text":
            texts.append(block.text)
        elif block.type == "tool_use":
            calls.append({"id": block.id, "type": "function",
                          "function": {"name": block.name, "arguments": json.dumps(block.input, ensure_ascii=False)}})
    message = {"role": "assistant", "content": "\n".join(t for t in texts if t).strip(),
               "anthropic_content": [block.model_dump(mode="json", exclude_none=True) for block in response.content]}
    if calls:
        message["tool_calls"] = calls
    return message


class ClaudeModel:
    """complete(messages, tools) → assistant 消息；last_usage 里有输入（含缓存读写）、输出和缓存的 token 数。"""

    def __init__(self, model=MODEL, *, effort="medium", max_tokens=16000, client=None):
        if client is None:
            import anthropic  # uv sync --extra rsi

            client = anthropic.Anthropic()
        self.client, self.model, self.effort, self.max_tokens = client, model, effort, max_tokens
        self.last_usage = None

    def complete(self, messages, tools):
        system, converted = to_anthropic(messages)
        request = {"model": self.model, "max_tokens": self.max_tokens, "messages": converted,
                   "output_config": {"effort": self.effort}, "cache_control": {"type": "ephemeral"},
                   "betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
        if system:
            request["system"] = system
        if tools:
            request["tools"] = to_tools(tools)
        response = self.client.beta.messages.create(**request)
        usage = response.usage
        read = getattr(usage, "cache_read_input_tokens", None) or 0
        written = getattr(usage, "cache_creation_input_tokens", None) or 0
        self.last_usage = {"input_tokens": usage.input_tokens + read + written, "output_tokens": usage.output_tokens,
                           "cache_read_input_tokens": read, "cache_creation_input_tokens": written}
        if response.stop_reason == "refusal":
            raise ClaudeRefused(f"{self.model} 拒绝回答：{getattr(response, 'stop_details', None)}")
        return from_anthropic(response)
