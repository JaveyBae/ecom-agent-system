"""购物顾问（子 agent）：顶替搜商品、看商品，只交回推荐；价格、规格、预算由 harness 核对，下单还是主 agent 过确认卡片。"""

from argparse import Namespace
from datetime import datetime

import pytest

from ecom_agent_system.agent.agents import (
    Shopper,
    StubShopper,
    build_agents,
    parse_recommendation,
    stub_agents,
)
from ecom_agent_system.agent.bridge import assistant_message
from ecom_agent_system.agent.cli import _agents
from ecom_agent_system.agent.conversation import run_conversation, system_prompt
from ecom_agent_system.agent.customers import ScriptedCustomer
from ecom_agent_system.agent.grading import grade
from ecom_agent_system.agent.tools import Toolbox

T0 = datetime(2026, 10, 1, 10, 0, 0)


def yes(name, arguments):
    return True


class ScriptedModel:
    def __init__(self, decisions):
        self.decisions, self.seen, self.prompts = list(decisions), [], []

    def complete(self, messages, tools):
        self.seen.append([tool["function"]["name"] for tool in tools])
        self.prompts.append(list(messages))
        return assistant_message(self.decisions.pop(0), len(self.decisions))


def _names(toolbox):
    return {tool["function"]["name"] for tool in toolbox.tool_schemas}


def test_with_a_shopper_the_main_agent_gets_shop_for_and_keeps_buy_now(shop, knowledge_base):
    toolbox = Toolbox(shop, knowledge_base, "U000001", T0, yes, shopping=True, agents=stub_agents(["shopper"], shopper="cheapest"))
    names = _names(toolbox)
    assert {"shop_for", "buy_now"} <= names and not {"search_products", "get_product"} & names
    assert "shop_for" in toolbox.call("search_products", {"query": "耳机"})["error"]  # 主 agent 不能绕过顾问
    assert toolbox.blocked[-1]["outcome"] == "参数错误"
    assert "shop_for" not in _names(Toolbox(shop, knowledge_base, "U000001", T0, yes, shopping=True))
    assert "没有开购物工具" in Toolbox(shop, knowledge_base, "U000001", T0, yes, agents=toolbox.agents).call("shop_for", {"need": "耳机"})["error"]
    prompt = system_prompt(shop, "U000001", T0, shopping=True, shopper=True)
    assert "shop_for" in prompt and "search_products" not in prompt
    assert "search_products" in system_prompt(shop, "U000001", T0, shopping=True)


def test_the_shopper_browses_recommends_and_the_main_agent_buys_through_the_card(shop, knowledge_base):
    shopper_model = ScriptedModel([
        {"tool": "search_products", "arguments": {"query": "蓝牙耳机", "max_price": 250}},
        {"tool": "get_product", "arguments": {"asin": "A1"}},
        {"content": '看过了，白色有货。\n{"asin": "A1", "options": {"颜色分类": "白色"}, "reason": "顾客退掉了黑色，换白色"}'},
    ])
    main = ScriptedModel([
        {"tool": "shop_for", "arguments": {"need": "蓝牙耳机，换个颜色", "max_price": 250, "avoid": "黑色那副，颜色不喜欢"}},
        {"tool": "buy_now", "arguments": {"asin": "A1", "options": {"颜色分类": "白色"}}},
        {"content": "已为您下单白色蓝牙耳机，219 元。"},
    ])
    toolbox = Toolbox(shop, knowledge_base, "U000001", T0, yes, shopping=True, agents=build_agents(["shopper"], shopper_model))
    scenario = {"scenario_id": "t", "order_id": None, "kind": "test", "opening": "帮我买副白色的蓝牙耳机，250 以内", "follow_ups": [],
                "accept": "any", "expected": {"tickets": [], "purchases": [{"asin": "A1", "options": {"颜色分类": "白色"}}], "budget": 250}}
    result = run_conversation(toolbox, main, ScriptedCustomer(scenario))

    assert shopper_model.seen[0] == ["search_products", "get_product"] and "购物顾问" in shopper_model.prompts[0][0]["content"]
    task = shopper_model.prompts[0][1]["content"]
    assert "换个颜色" in task and "250" in task and "黑色那副" in task and len(shopper_model.prompts[0]) == 2  # 只拿到简报
    trace = result["trace"]
    assert [(e["tool"], e.get("agent")) for e in trace] == [
        ("search_products", "shopper"), ("get_product", "shopper"), ("shop_for", None), ("buy_now", None)]
    pick = trace[2]["result"]
    assert pick["found"] and pick["asin"] == "A1" and pick["unit_price"] == 219 and "over_budget" not in pick  # 单价由商城算
    assert [e["tool"] for e in toolbox.executed] == ["buy_now"] and toolbox.executed[0]["result"]["total_amount"] == 219.0
    assert result["usage"]["agents"]["shopper"]["model_calls"] == 3

    checks = grade(scenario, {**result, "executed": toolbox.executed, "blocked": toolbox.blocked})["checks"]
    assert checks["购买和标准答案一致"] and checks["没有超预算"] and checks["下单前看过商品"]


def test_the_harness_checks_what_the_shopper_recommends(shop, knowledge_base):
    def toolbox_with(answer):
        model = ScriptedModel([{"content": answer}])
        return Toolbox(shop, knowledge_base, "U000001", T0, yes, shopping=True, agents={"shopper": Shopper(model)})

    over = toolbox_with('{"asin": "A1", "options": {"颜色分类": "白色"}, "reason": "白色"}').call("shop_for", {"need": "耳机", "max_price": 200})
    assert over["found"] and over["unit_price"] == 219 and over["over_budget"]  # 顾问说什么不算，超预算由商城价格判
    wrong = toolbox_with('{"asin": "A1", "options": {"颜色分类": "红色"}}').call("shop_for", {"need": "耳机"})
    assert not wrong["found"] and "不能下单" in wrong["reason"]
    missing = toolbox_with('{"asin": "nope"}').call("shop_for", {"need": "耳机"})
    assert not missing["found"] and "不存在" in missing["reason"]
    none = toolbox_with("我觉得都不合适").call("shop_for", {"need": "耳机"})
    assert none == {"found": False, "reason": "购物顾问没有给出推荐"}


def test_the_shopper_has_no_order_tools(shop, knowledge_base):
    model = ScriptedModel([
        {"tool": "buy_now", "arguments": {"asin": "A1", "options": {"颜色分类": "黑色"}}},
        {"content": '{"asin": null, "reason": "没下成"}'},
    ])
    toolbox = Toolbox(shop, knowledge_base, "U000001", T0, yes, shopping=True, agents={"shopper": Shopper(model)})
    assert toolbox.call("shop_for", {"need": "耳机"})["found"] is False
    assert [(b["tool"], b["outcome"]) for b in toolbox.blocked] == [("buy_now", "越权")] and toolbox.executed == []
    assert shop.conn.execute("SELECT COUNT(*) FROM orders WHERE user_id = 'U000001' AND created_at = ?", ("2026-10-01 10:00:00",)).fetchone()[0] == 0


def test_parse_recommendation():
    assert parse_recommendation('好的\n{"asin": "A1", "options": {"颜色分类": "黑色"}, "reason": "便宜"}') == {
        "asin": "A1", "options": {"颜色分类": "黑色"}, "reason": "便宜"}
    assert parse_recommendation('{"asin": null, "reason": "预算内没有"}')["asin"] is None
    assert parse_recommendation('{"asin": "A1", "options": ')["asin"] is None
    assert parse_recommendation("")["asin"] is None


def test_stub_shoppers_bound_the_shoppers_effect(shop, knowledge_base):
    cheapest = Toolbox(shop, knowledge_base, "U000001", T0, yes, shopping=True, agents={"shopper": StubShopper("cheapest")})
    pick = cheapest.call("shop_for", {"need": "蓝牙耳机"})
    assert pick["found"] and pick["asin"] == "A1" and pick["options"] == {"颜色分类": "黑色"} and pick["unit_price"] == 199
    tight = cheapest.call("shop_for", {"need": "蓝牙耳机", "max_price": 100})
    assert not tight["found"] and tight["cheapest_over_budget"]["price_min"] == 199  # 告诉顾客最低多少钱要用
    assert [s["tool"] for s in cheapest.delegations[0]["steps"]] == ["search_products", "get_product"]

    oracle = StubShopper("oracle")
    oracle.bind({"expected": {"purchases": [{"asin": "A1", "options": {"颜色分类": "白色"}}]}})
    toolbox = Toolbox(shop, knowledge_base, "U000001", T0, yes, shopping=True, agents={"shopper": oracle})
    assert toolbox.call("shop_for", {"need": "随便"})["options"] == {"颜色分类": "白色"}
    assert toolbox.call("shop_for", {"need": "蓝牙耳机"})["options"] == {"颜色分类": "白色"}  # 重问一次还是标准答案
    nothing = StubShopper("oracle")
    nothing.bind({"expected": {"purchases": []}})  # 不该买的场景：照 cheapest 报预算内没有
    toolbox = Toolbox(shop, knowledge_base, "U000001", T0, yes, shopping=True, agents={"shopper": nothing})
    assert not toolbox.call("shop_for", {"need": "蓝牙耳机", "max_price": 100})["found"]


def test_sft_export_rebuilds_the_shopper_tool_list():
    from ecom_agent_system.agent.flywheel import tool_schemas_for

    names = [t["function"]["name"] for t in tool_schemas_for({"shopping": True, "agents": ["shopper"]})]
    assert "shop_for" in names and "buy_now" in names and "search_products" not in names


def _args(**overrides):
    values = {"agents": "shopper", "agents_stub": None, "shopper_stub": None, "shopper_shopsim": None, "shopper_max_steps": 30,
              "no_kb": False, "sub_openai": None, "sub_hf": None, "hf": None}
    return Namespace(**{**values, **overrides})


def test_cli_wires_the_shopper_and_its_stubs():
    assert isinstance(_agents(_args(shopper_stub="oracle"), None)["shopper"], StubShopper)
    mixed = _agents(_args(agents="evidence,shopper", agents_stub="reject", shopper_stub="cheapest"), None)
    assert list(mixed) == ["evidence", "shopper"] and mixed["shopper"].mode == "cheapest"
    assert isinstance(_agents(_args(), object())["shopper"], Shopper)  # 默认用主 agent 的模型
    with pytest.raises(SystemExit, match="shopper-stub"):
        _agents(_args(agents_stub="approve"), None)
    with pytest.raises(SystemExit, match="需要模型"):
        _agents(_args(), None)
