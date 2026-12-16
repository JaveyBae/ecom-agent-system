import json
from types import SimpleNamespace

import pytest

from ecom_agent_system.agent.claude import ClaudeModel, ClaudeRefused, to_anthropic, to_tools
from ecom_agent_system.agent.conversation import record_usage
from ecom_agent_system.agent.flywheel import export_sft
from ecom_agent_system.agent.improve import agent_cost


class Block(SimpleNamespace):
    def model_dump(self, mode="json", exclude_none=True):
        return {k: v for k, v in vars(self).items() if v is not None}


class FakeClient:
    def __init__(self, responses):
        self.responses, self.requests = list(responses), []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **request):
        self.requests.append(request)
        return self.responses.pop(0)


def _response(*blocks, stop="end_turn", read=0, written=0):
    return SimpleNamespace(content=list(blocks), stop_reason=stop, stop_details=None,
                           usage=SimpleNamespace(input_tokens=100, output_tokens=20, cache_read_input_tokens=read,
                                                 cache_creation_input_tokens=written))


TOOLS = [{"type": "function", "function": {"name": "get_order", "description": "查订单",
                                           "parameters": {"type": "object", "properties": {"order_id": {"type": "string"}}}}}]


def test_a_tool_round_trip_keeps_thinking_blocks_and_groups_tool_results():
    first = _response(Block(type="thinking", thinking="", signature="sig"), Block(type="text", text="我查一下"),
                      Block(type="tool_use", id="t1", name="get_order", input={"order_id": "SO1"}),
                      Block(type="tool_use", id="t2", name="get_order", input={"order_id": "SO2"}), stop="tool_use", written=900)
    second = _response(Block(type="text", text="两单都在路上"), read=900)
    client = FakeClient([first, second])
    model = ClaudeModel(client=client)
    messages = [{"role": "system", "content": "你是客服"}, {"role": "user", "content": "我的单呢"}]
    reply = model.complete(messages, TOOLS)
    assert reply["content"] == "我查一下" and [c["id"] for c in reply["tool_calls"]] == ["t1", "t2"]
    assert json.loads(reply["tool_calls"][0]["function"]["arguments"]) == {"order_id": "SO1"}
    assert model.last_usage == {"input_tokens": 1000, "output_tokens": 20, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 900}

    messages += [reply, {"role": "tool", "tool_call_id": "t1", "content": "{}"}, {"role": "tool", "tool_call_id": "t2", "content": "{}"}]
    assert model.complete(messages, TOOLS)["content"] == "两单都在路上"
    request = client.requests[1]
    assert request["system"] == "你是客服" and request["tools"] == to_tools(TOOLS)
    assert request["cache_control"] == {"type": "ephemeral"} and request["fallbacks"] == "default"
    assert request["output_config"] == {"effort": "medium"}
    roles = [m["role"] for m in request["messages"]]
    assert roles == ["user", "assistant", "user"]
    assert request["messages"][1]["content"][0] == {"type": "thinking", "thinking": "", "signature": "sig"}  # 原样回传
    assert [b["tool_use_id"] for b in request["messages"][2]["content"]] == ["t1", "t2"]  # 并行结果在同一条里


def test_history_without_raw_blocks_is_rebuilt_from_tool_calls():
    _, converted = to_anthropic([
        {"role": "user", "content": "在吗"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "get_order", "arguments": "{\"order_id\": \"SO1\"}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "user", "content": "好的"},
    ])
    assert converted[1]["content"] == [{"type": "tool_use", "id": "c1", "name": "get_order", "input": {"order_id": "SO1"}}]
    assert [b["type"] for b in converted[2]["content"]] == ["tool_result", "text"]


def test_a_refusal_raises_so_the_conversation_is_marked_as_an_error():
    with pytest.raises(ClaudeRefused):
        ClaudeModel(client=FakeClient([_response(stop="refusal")])).complete([{"role": "user", "content": "x"}], [])


def test_cache_tokens_reach_the_usage_the_cost_and_not_the_training_data():
    model = SimpleNamespace(last_usage={"input_tokens": 1000, "output_tokens": 20, "cache_read_input_tokens": 800,
                                        "cache_creation_input_tokens": 100})
    usage = {"model_calls": 0, "model_seconds": 0.0, "input_tokens": 0, "output_tokens": 0}
    record_usage(model, [], [], {}, usage, 0.1)
    assert usage["cache_read_input_tokens"] == 800 and usage["input_tokens"] == 1000
    # 100 原价 + 800×0.05 + 100×1.25 = 265 个输入当量，$2/百万；20 输出 $10/百万
    assert agent_cost([{"usage": usage}], 2.0, 10.0) == pytest.approx((265 * 2 + 20 * 10) / 1e6, abs=1e-4)
    record = {"scenario": {"scenario_id": "s", "kind": "k"}, "ended": "customer_done", "grade": {"passed": True}, "kb": True,
              "messages": [{"role": "assistant", "content": "好", "anthropic_content": [{"type": "text", "text": "好"}]}]}
    assert "anthropic_content" not in export_sft([record])[0]["messages"][0]
