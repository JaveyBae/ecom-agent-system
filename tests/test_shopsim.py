"""训练好的购物 agent 当购物顾问：本地商品库上模拟的 ShopSimulator、需求怎么写、轨迹怎么交回，以及按需求买的四档评分。"""

from datetime import datetime

from ecom_agent_system.agent.agents import ShopSimShopper, shopsim_instruction
from ecom_agent_system.agent.grading import purchase_tier
from ecom_agent_system.agent.tools import Toolbox
from ecom_agent_system.shop.shopsim_env import LocalShopEnv

T0 = datetime(2026, 10, 1, 10, 0, 0)


def yes(name, arguments):
    return True


def test_the_local_shop_env_walks_like_shopsimulator(shop):
    env = LocalShopEnv(shop.conn, "Instruction: 白色蓝牙耳机")
    start = env.reset(0)
    assert start["instruction"] == "Instruction: 白色蓝牙耳机"
    state = start["observation_state"]
    assert state["observation_version"] == "shopping-observation-v2" and state["page_type"] == "search_home" and state["search_available"]

    found = env.step("search[蓝牙耳机]")["observation_state"]
    assert found["page_type"] == "search_results" and not found["search_available"]
    assert [p["asin"] for p in found["products"]] == ["A1"] and found["products"][0]["price"] == "199.0 to 219.0"
    assert found["actions"] == ["back to search", "A1"] and (found["rank_start"], found["rank_end"], found["total_results"]) == (1, 1, 1)

    detail = env.step("click[A1]")["observation_state"]
    assert detail["page_type"] == "product_detail" and detail["available_options"] == {"颜色分类": ["黑色", "白色"]}
    assert "buy now" in detail["actions"] and "selected_price" not in detail  # 没选规格不报价
    picked = env.step("click[白色]")["observation_state"]
    assert picked["selected_options"] == {"颜色分类": "白色"} and picked["selected_price"] == 219

    sub = env.step("click[description]")["observation_state"]
    assert sub["page_type"] == "information_subpage" and sub["content"] == "蓝牙耳机" and sub["actions"] == ["back to search", "< prev"]
    illegal = env.step("click[buy now]")  # 子页上没有 Buy Now：不动，给提示
    assert illegal["observation_state"]["page_type"] == "information_subpage" and "没有" in illegal["message"]
    env.step("click[< prev]")
    bought = env.step("click[Buy Now]")
    assert bought["done"] and bought["purchase"] == {"asin": "A1", "options": {"颜色分类": "白色"}, "price": 219}
    assert env.purchase["asin"] == "A1" and env.release() == {"released": True}

    env = LocalShopEnv(shop.conn, "Instruction: 无人机")
    env.reset(0)
    empty = env.step("search[无人机]")["observation_state"]
    assert empty["products"] == [] and empty["actions"] == ["back to search"]
    env.step("click[back to search]")
    assert env.step("finish[no_suitable_product]")["done"] and env.purchase is None and env.finished == "no_suitable_product"


def test_the_brief_becomes_a_one_line_shopsimulator_instruction():
    assert shopsim_instruction({"need": "白色的蓝牙耳机。", "max_price": 250, "avoid": "黑色那副，颜色不喜欢"}) == (
        "Instruction: 白色的蓝牙耳机，价格不超过250元。不要：黑色那副，颜色不喜欢。")
    assert shopsim_instruction({"need": "方便面", "max_price": None, "preferences": "常买零食"}) == "Instruction: 方便面。"  # 不放偏好


class Echo:
    def complete(self, messages, tools):
        return {"role": "assistant", "content": "", "tool_calls": []}


def _fake_collect(actions, status="done"):
    """代替 shopping_grpo 的 collect_for_task：按脚本动作走环境，返回同样形状的轨迹。"""

    def collect(task, client, env_factory, max_steps):
        env = env_factory(base_url="http://unused")
        initial = env.reset(task["task_id"])
        client.complete([{"role": "user", "content": initial["instruction"]}], [])
        steps = []
        for name, parameters, action in actions:
            result = env.step(action)
            steps.append({"tool_name": name, "parameters": parameters, "observation": str(result.get("observation_state") or result["instruction"]),
                          "done": result["done"]})
        env.release()
        return {"status": status, "steps": steps, "blocked_tool_calls": [], "error": None}

    return collect


def test_a_trained_shopper_recommends_through_shop_for_and_never_orders(shop, knowledge_base):
    walk = [("search_products", {"query": "蓝牙耳机"}, "search[蓝牙耳机]"), ("open_product", {"asin": "A1"}, "click[A1]"),
            ("select_option", {"value": "白色"}, "click[白色]"), ("buy_now", {}, "click[buy now]")]
    shopper = ShopSimShopper(Echo(), collect=_fake_collect(walk))
    toolbox = Toolbox(shop, knowledge_base, "U000001", T0, yes, shopping=True, agents={"shopper": shopper})
    pick = toolbox.call("shop_for", {"need": "白色蓝牙耳机", "max_price": 250})
    assert pick["found"] and (pick["asin"], pick["options"], pick["unit_price"]) == ("A1", {"颜色分类": "白色"}, 219)
    assert "done，4 步" in pick["reason"] and toolbox.executed == []  # 点了 Buy Now 也没有下单
    delegation = toolbox.delegations[0]
    assert [s["tool"] for s in delegation["steps"]] == ["shopsim.search_products", "shopsim.open_product", "shopsim.select_option", "shopsim.buy_now"]
    assert delegation["usage"]["model_calls"] == 1 and delegation["agent"] == "shopper"

    gave_up = ShopSimShopper(Echo(), collect=_fake_collect([("finish_without_purchase", {"reason": "no_suitable_product"}, "finish[no_suitable_product]")]))
    toolbox = Toolbox(shop, knowledge_base, "U000001", T0, yes, shopping=True, agents={"shopper": gave_up})
    result = toolbox.call("shop_for", {"need": "无人机"})
    assert not result["found"] and "没有合适的" in result["reason"]


def test_purchase_tiers_follow_reward_v3(shop):
    need = {"asin": "A1", "options": {"颜色分类": "白色"}, "leaf": "耳机/耳麦", "attributes": ["蓝牙"]}

    def bought(asin, color=None, amount=219.0):
        return [{"asin": asin, "options": {"颜色分类": color} if color else {}, "amount": amount}]

    assert purchase_tier([], need, 250, shop) is None
    assert purchase_tier(bought("A1", "白色"), need, 250, shop) == "gold_purchase"
    assert purchase_tier(bought("A1", "黑色", 199.0), need, 250, shop) == "partial_alternative_purchase"  # 规格不对
    assert purchase_tier(bought("A1", "白色"), {**need, "asin": "OTHER"}, 250, shop) == "valid_alternative_purchase"
    assert purchase_tier(bought("A1", "白色"), {**need, "asin": "OTHER", "attributes": ["降噪"]}, 250, shop) == "partial_alternative_purchase"
    assert purchase_tier(bought("A1", "白色"), {**need, "asin": "OTHER"}, 200, shop) == "wrong_purchase"  # 超预算
    assert purchase_tier(bought("A2", amount=30.0), need, 250, shop) == "wrong_purchase"  # 类目不对
    assert purchase_tier(bought("A1", "黑色"), need, 250, None) is None  # 没有商城数据只认得出 gold
