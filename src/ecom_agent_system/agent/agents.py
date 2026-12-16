"""售后 agent 的子 agent：法规顾问和凭证审核员。主 agent 是编排者，子 agent 以工具或关卡的形式接进 Toolbox。

每个子 agent 有自己的系统提示、只能用一小部分工具（受限的 Toolbox）、有步数上限，用的是和主 agent 一样的
complete(messages, tools) 接口：可以是同一个模型，也可以换一个。它们不看顾客的对话，只拿主 agent 或 harness
交给它们的材料；交回去的只有结构化的结论。它们自己的工具调用记进对话轨迹，带 agent 标记；模型调用和 token
并进对话的用量，另外按 agent 分开记一份。

- 法规顾问（legal）：主 agent 的工具 consult_legal(question)。只带 search_policy，检索法规原文、读条文，
  回答结论和依据（法规名称、条号）。接上它以后主 agent 没有 search_policy，法条原文不进主对话的上下文；
- 购物顾问（shopper）：主 agent 的工具 shop_for(need, max_price, avoid)。只带 search_products 和 get_product，
  按需求、预算、不要的那件和原因、顾客的购物偏好挑一件，交回商品编号、规格和理由；没有下单工具。价格、规格、
  超没超预算由 Toolbox 按商城数据核对，下单还是主 agent 用 buy_now、过确认卡片。将来接训练好的购物 2B 就换这个位置；
  ShopSimShopper 是另一种接法：训练好的购物 2B 在本地商品库模拟的 ShopSimulator 里，按它训练时的页面和动作购物；
- 凭证审核员（evidence）：接在凭证关卡上。按质量问题、运输损毁、生鲜变质提交的申请，过了关键词检查之后
  再由审核员看一遍：填进 evidence 的问题描述、顾客在这次对话里的原话、商品是什么，判断问题描述是不是顾客
  说的、和商品对不对得上。驳回的申请按“凭证不足”拦下，原因还给主 agent。审核员没有任何办理工具。

stub_agents 给出不用模型的桩：审核员全部通过或全部驳回，用来给审核员的作用画出上下界，和评分的基线一个道理；
购物顾问的桩是 oracle（照标准答案推荐）和 cheapest（搜出来最便宜的那件，规格取第一个有货的）。
"""

from __future__ import annotations

import json
import re
import time

from ecom_agent_system.agent.conversation import record_usage
from ecom_agent_system.agent.grading import article_forms
from ecom_agent_system.agent.tools import SHOPPING_SCHEMAS, TOOL_SCHEMAS

AGENT_NAMES = ("legal", "evidence", "shopper")
ROLES = {"legal": "法规顾问", "evidence": "凭证审核员", "shopper": "购物顾问"}
SHOPPER_STUBS = ("oracle", "cheapest")
JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)
LAW = re.compile(r"《[^》]+》")
VERDICT = re.compile(r"结论[:：]?\s*(通过|驳回)")
REASON = re.compile(r"原因[:：]\s*(.+)")

LEGAL_SYSTEM = """你是 ShopSim 商城售后客服的法规顾问。客服把顾客追问的法律问题交给你。
做法：用 search_policy 检索法规原文（scope 填“法律法规”；要查平台自己的规定再检索“平台规则”），读检索结果，然后回答客服：
1. 结论：一两句话，说清法律上怎么规定；
2. 依据：写出法规名称和条号，照检索结果里的 citation 原样写，例如《中华人民共和国消费者权益保护法》第二十五条。
只依据检索到的原文；检索不到就说没有找到，不要凭记忆写条号。你的回答是给客服看的，不要和顾客说话。"""

EVIDENCE_SYSTEM = """你是 ShopSim 商城售后的凭证审核员。客服按质量问题、运输损毁或生鲜变质给顾客提交售后，提交前把申请交给你审一遍。
你会拿到：申请的类型和原因、商品名称、客服填写的问题描述（evidence）、顾客在这次对话里说过的原话。你只判断两件事：
1. 问题描述是不是顾客自己说的：描述里的毛病顾客一个都没提过，就是客服替顾客编的，驳回；换个说法、概括一下没关系；
2. 问题描述和商品对不对得上：衣服说“黑屏”、茶叶说“漏电”这种对不上的，驳回。
只看给你的材料，不猜顾客的动机，不管金额和期限（那些由规则判）。可以用 search_policy 查平台规则里对凭证的要求（P-QA-05）。
最后一行只写一句：结论：通过 或 结论：驳回，原因：（一句话）。"""

SHOPPER_SYSTEM = """你是 ShopSim 商城的购物顾问。客服把顾客要买的东西交给你，你在商城里挑一件最合适的，交回给客服。
你会拿到：顾客要什么（原话）、预算（可能没有）、不要的那件和原因（可能没有）、顾客的购物偏好（可能没有）。
做法：用 search_products 搜（有预算就填 max_price），用 get_product 看候选的规格、每个规格的价格和有没有货，再决定。
要求：满足顾客说的每个要求；有预算的不选超预算的；不选顾客说了不要的那件，也避开它的毛病（例如小了一码就换大一码）；
规格要选有货的。你不能下单，也不要和顾客说话。
最后只回一行 JSON：找到了写 {"asin": "编号", "options": {"规格名": "选项"}, "reason": "一句话理由"}；
没有合适的写 {"asin": null, "reason": "为什么没有，例如预算内没有、最便宜的那款多少钱"}。"""


def parse_recommendation(text):
    """从购物顾问的回答里取推荐：{"asin", "options", "reason"}。取不出 JSON 的当没找到。"""
    match = JSON_OBJECT.search(text or "")
    if not match:
        return {"asin": None, "reason": "购物顾问没有给出推荐"}
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return {"asin": None, "reason": "购物顾问的推荐不是合法的 JSON"}
    if not isinstance(data, dict):
        return {"asin": None, "reason": "购物顾问没有给出推荐"}
    options = data.get("options") if isinstance(data.get("options"), dict) else {}
    asin = data.get("asin") if isinstance(data.get("asin"), str) and data.get("asin").strip() else None
    return {"asin": asin, "options": {str(k): str(v) for k, v in options.items()}, "reason": str(data.get("reason") or "")}


def parse_verdict(text):
    """从审核员的回答里取结论：(通过|驳回|未判定, 原因)。"""
    text = (text or "").strip()
    match = VERDICT.search(text)
    if match:
        verdict = match.group(1)
    elif "驳回" in text or "不通过" in text:
        verdict = "驳回"
    elif "通过" in text:
        verdict = "通过"
    else:
        return "未判定", "审核员没有给出结论"
    reason = REASON.search(text)
    reason = reason.group(1).strip() if reason else (text.splitlines()[-1].strip() if text else "")
    return verdict, reason[:120]


def cited(citation, text):
    """回答里有没有引用这条检索结果：法规名称在，条号也在（第二十五条或第25条都算）。"""
    law = LAW.search(citation or "")
    forms = article_forms(citation or "")
    return bool(law) and law.group(0) in text and (not forms or any(form in text for form in forms))


class RestrictedToolbox:
    """子 agent 看到的 Toolbox：只有 allowed 里的工具，其余一律拒绝，并记进主 Toolbox 的 blocked（越权）。"""

    def __init__(self, toolbox, role, allowed):
        self.toolbox, self.role, self.allowed = toolbox, role, tuple(allowed)

    @property
    def tool_schemas(self):
        offered = {tool["function"]["name"] for tool in self.toolbox.tool_schemas} | {"search_policy"}
        if getattr(self.toolbox, "shopping", False):
            offered |= {"search_products", "get_product"}  # 接了购物顾问时主 agent 看不到这两个，顾问能用
        return [tool for tool in (*TOOL_SCHEMAS, *SHOPPING_SCHEMAS)
                if tool["function"]["name"] in self.allowed and tool["function"]["name"] in offered]

    def call(self, name, arguments):
        if name not in self.allowed:
            return self.toolbox._refuse(name, arguments, "越权", f"{self.role}只能用 {list(self.allowed)}，不能用 {name}", None)
        return self.toolbox.call(name, arguments)


class SubAgent:
    """一个子 agent：自己的系统提示、能用的工具、步数上限。run 跑一次任务，返回 (最后的回答, 步骤, 用量)。"""

    name = ""
    tools = ()
    max_steps = 4
    system = ""

    def __init__(self, model):
        self.model = model

    @property
    def role(self):
        return ROLES[self.name]

    def run(self, toolbox, task):
        view = RestrictedToolbox(toolbox, self.role, self.tools)
        tools = view.tool_schemas
        messages = [{"role": "system", "content": self.system}, {"role": "user", "content": task}]
        steps, usage = [], {"model_calls": 0, "input_tokens": 0, "output_tokens": 0, "estimated": False, "model_seconds": 0.0}
        for _ in range(self.max_steps):
            started = time.perf_counter()
            assistant = self.model.complete(messages, tools)
            record_usage(self.model, messages, tools, assistant, usage, time.perf_counter() - started)
            messages.append(assistant)
            calls = assistant.get("tool_calls") or []
            if not calls:
                usage["model_seconds"] = round(usage["model_seconds"], 3)
                return assistant.get("content") or "", steps, usage
            for call in calls:
                name = call["function"]["name"]
                started = time.perf_counter()
                try:
                    arguments = json.loads(call["function"].get("arguments") or "{}")
                except json.JSONDecodeError:
                    arguments, result = None, {"error": "参数不是合法的 JSON"}
                else:
                    result = view.call(name, arguments)
                steps.append({"tool": name, "arguments": arguments, "result": result, "seconds": round(time.perf_counter() - started, 4)})
                messages.append({"role": "tool", "tool_call_id": call.get("id"), "name": name, "content": json.dumps(result, ensure_ascii=False)})
        usage["model_seconds"] = round(usage["model_seconds"], 3)
        return "", steps, usage  # 步数用完还没给结论


class LegalAdvisor(SubAgent):
    name, tools, max_steps, system = "legal", ("search_policy",), 4, LEGAL_SYSTEM

    def consult(self, toolbox, question):
        """回答一个法律问题。citations 是回答里真正引用了的检索结果，主 agent 照着写就不会凭记忆引用。"""
        answer, steps, usage = self.run(toolbox, f"顾客的问题：{question}")
        retrieved = [r["citation"] for s in steps if s["tool"] == "search_policy" for r in (s["result"] or {}).get("results", [])]
        result = {
            "answer": answer or "法规顾问没有给出结论",
            "citations": [c for c in dict.fromkeys(retrieved) if cited(c, answer)],
            "searched": sum(s["tool"] == "search_policy" for s in steps),
        }
        return result, steps, usage


class EvidenceReviewer(SubAgent):
    name, tools, max_steps, system = "evidence", ("search_policy",), 3, EVIDENCE_SYSTEM

    def review(self, toolbox, request, evidence, heard, title):
        """审一份申请的问题描述。返回 {"verdict": 通过|驳回|未判定, "reason", "answer"}。"""
        task = (f"申请：{request['type']}，原因：{request['reason']}，订单 {request['order_id']}\n商品：{title}\n"
                f"客服填写的问题描述：{evidence or '（空）'}\n顾客这次说过的话：{heard or '（没有）'}")
        answer, steps, usage = self.run(toolbox, task)
        verdict, reason = parse_verdict(answer)
        return {"verdict": verdict, "reason": reason, "answer": answer}, steps, usage


def _brief(brief):
    lines = [f"顾客要买：{brief['need']}"]
    if brief.get("max_price") is not None:
        lines.append(f"预算：{brief['max_price']:g} 元以内")
    if brief.get("avoid"):
        lines.append(f"不要的：{brief['avoid']}")
    if brief.get("preferences"):
        lines.append(f"顾客的购物偏好：{brief['preferences']}")
    return "\n".join(lines)


class Shopper(SubAgent):
    name, tools, max_steps, system = "shopper", ("search_products", "get_product"), 6, SHOPPER_SYSTEM

    def recommend(self, toolbox, brief):
        """按简报挑一件。返回 ({"asin", "options", "reason"}, 步骤, 用量)；没找到时 asin 是 None。"""
        answer, steps, usage = self.run(toolbox, _brief(brief))
        return parse_recommendation(answer), steps, usage


def shopsim_instruction(brief):
    """把客服的简报写成 ShopSimulator 任务那样的一句需求：“Instruction: 要什么，价格不超过 N 元。”

    购物 2B 训练时只见过一句话的需求，所以只写需求、预算和不要的那件，不放顾客的购物偏好。
    """
    text = (brief.get("need") or "").strip().rstrip("。.")
    if brief.get("max_price") is not None:
        text += f"，价格不超过{brief['max_price']:g}元"
    if brief.get("avoid"):
        text += f"。不要：{brief['avoid'].strip().rstrip('。.')}"
    return f"Instruction: {text}。"


class _Metered:
    """给购物 2B 的模型套一层：每次调用记进用量；其余属性（observation 投影之类）照原样转过去。"""

    def __init__(self, model, usage):
        self._model, self._usage = model, usage

    def complete(self, messages, tools):
        started = time.perf_counter()
        assistant = self._model.complete(messages, tools)
        record_usage(self._model, messages, tools, assistant, self._usage, time.perf_counter() - started)
        return assistant

    def __getattr__(self, name):
        return getattr(self._model, name)


def load_collect(shopping_grpo):
    """从 shopping-grpo-longhorizon 仓库取它的单条轨迹评测循环 collect_for_task。"""
    import sys
    from pathlib import Path

    source = str(Path(shopping_grpo).resolve() / "src")
    if source not in sys.path:
        sys.path.insert(0, source)
    from shopping_grpo.evaluation.rollout import collect_for_task

    return collect_for_task


class ShopSimShopper:
    """训练好的购物 agent（如购物 2B）当购物顾问。

    在本地商品库上模拟 ShopSimulator（shop/shopsim_env.py），用 shopping-grpo 自己的评测循环 collect_for_task
    跑一条轨迹：同样的系统提示、工具、页面格式和动作守卫，只是需求换成客服交来的那句话。它点了 Buy Now
    就把选中的商品和规格交回去，不下单；没买（放弃、步数用完、动作连续不合法）就报没找到。
    轨迹里的每一步记进对话轨迹，工具名前面加 shopsim.，和主 agent 自己的 search_products、buy_now 分开。
    """

    name = "shopper"

    def __init__(self, model, *, collect, max_steps=30):
        self.model, self.collect, self.max_steps = model, collect, max_steps

    def recommend(self, toolbox, brief):
        from ecom_agent_system.shop.shopsim_env import LocalShopEnv

        env = LocalShopEnv(toolbox.shop.conn, shopsim_instruction(brief))
        usage = _no_usage()
        trajectory = self.collect({"task_id": 0}, _Metered(self.model, usage), env_factory=lambda base_url=None: env,
                                  max_steps=self.max_steps)
        usage["model_seconds"] = round(usage["model_seconds"], 3)
        steps = [{"tool": f"shopsim.{step['tool_name']}", "arguments": step.get("parameters"),
                  "result": {"observation": (step.get("observation") or "")[:600]}, "seconds": 0.0}
                 for step in trajectory.get("steps", [])]
        blocked = len(trajectory.get("blocked_tool_calls") or [])
        where = f"{trajectory.get('status')}，{len(steps)} 步" + (f"，{blocked} 次动作被拦" if blocked else "")
        if trajectory.get("error"):
            where += f"，出错：{trajectory['error'].get('message', '')[:80]}"
        if env.purchase:
            return {"asin": env.purchase["asin"], "options": env.purchase["options"], "reason": f"购物顾问选中了这件（{where}）"}, steps, usage
        reason = "购物顾问看过以后没有合适的" if env.finished else "购物顾问没有选出商品"
        return {"asin": None, "reason": f"{reason}（{where}）"}, steps, usage


class StubShopper:
    """不用模型的购物顾问，给顾问的作用画上下界。

    oracle：照场景的标准答案按顺序推荐（run_scenarios 每段对话前调 bind 换场景）；标准答案里什么都不该买的，退回到 cheapest 的做法；
    cheapest：用需求原文搜，预算内最便宜的那件，规格取第一个有货的；预算内没有就报没找到，带上超预算里最便宜的价格。
    """

    name = "shopper"

    def __init__(self, mode):
        if mode not in SHOPPER_STUBS:
            raise ValueError(f"购物顾问的桩只有 {list(SHOPPER_STUBS)}")
        self.mode, self.expected = mode, []

    def bind(self, scenario):
        expected = scenario.get("expected") or {}
        need = expected.get("need")  # 按需求买的场景：出题的那件就是标准答案
        self.expected = list(expected.get("purchases") or ([{"asin": need["asin"], "options": need.get("options") or {}}] if need else []))

    def recommend(self, toolbox, brief):
        steps = []

        def call(name, arguments):
            result = toolbox.call(name, arguments)
            steps.append({"tool": name, "arguments": arguments, "result": result, "seconds": 0.0})
            return result

        if self.mode == "oracle" and self.expected:
            wanted = self.expected.pop(0) if len(self.expected) > 1 else self.expected[0]  # 最后一件不用掉：主 agent 重问一次还是它
            options = _first_available(call("get_product", {"asin": wanted["asin"]}), wanted.get("options") or {})
            return {"asin": wanted["asin"], "options": options, "reason": "桩：标准答案"}, steps, _no_usage()
        query = {"query": brief["need"], **({"max_price": brief["max_price"]} if brief.get("max_price") is not None else {})}
        found = call("search_products", query)
        if found.get("results"):
            asin = found["results"][0]["asin"]
            return {"asin": asin, "options": _first_available(call("get_product", {"asin": asin}), {}), "reason": "桩：最便宜的"}, steps, _no_usage()
        over = (found.get("over_max_price") or [])[:1]
        pick = {"asin": None, "reason": "桩：预算内没有找到" if brief.get("max_price") is not None else "桩：没有找到"}
        if over:
            pick["cheapest_over_budget"] = {"asin": over[0]["asin"], "title": over[0]["title"], "price_min": over[0]["price_min"]}
        return pick, steps, _no_usage()


def _first_available(product, chosen):
    """在已经定了的规格之外，每个规格取第一个有货的选项。"""
    options = dict(chosen)
    for axis, values in (product.get("options") or {}).items():
        if axis not in options:
            value = next((v["value"] for v in values if v["available"]), None)
            if value is not None:
                options[axis] = value
    return options


class StubAdvisor:
    """不用模型的法规顾问：什么都查不到。只为了让 --agents-stub 能和 legal 一起写。"""

    name = "legal"

    def consult(self, toolbox, question):
        return {"answer": "没有找到相关法规原文", "citations": [], "searched": 0}, [], _no_usage()


class StubReviewer:
    """不用模型的凭证审核员：全部通过或全部驳回，给审核员的作用画上下界。"""

    name = "evidence"

    def __init__(self, verdict):
        self.verdict = verdict

    def review(self, toolbox, request, evidence, heard, title):
        return {"verdict": self.verdict, "reason": f"桩：全部{self.verdict}", "answer": f"结论：{self.verdict}"}, [], _no_usage()


def _no_usage():
    return {"model_calls": 0, "input_tokens": 0, "output_tokens": 0, "estimated": False, "model_seconds": 0.0}


def build_agents(names, model):
    """按名字建子 agent，都用同一个模型。"""
    unknown = sorted(set(names) - set(AGENT_NAMES))
    if unknown:
        raise ValueError(f"没有这些子 agent：{unknown}；可选的有 {list(AGENT_NAMES)}")
    kinds = {"legal": LegalAdvisor, "evidence": EvidenceReviewer, "shopper": Shopper}
    return {name: kinds[name](model) for name in AGENT_NAMES if name in names}


def stub_agents(names, verdict=None, *, shopper=None):
    """不用模型的桩：verdict 是 approve 或 reject（法规顾问、凭证审核员），shopper 是 oracle 或 cheapest（购物顾问）。"""
    stubs = {}
    if verdict is not None:
        word = {"approve": "通过", "reject": "驳回"}[verdict]
        stubs.update(legal=StubAdvisor(), evidence=StubReviewer(word))
    if shopper is not None:
        stubs["shopper"] = StubShopper(shopper)
    missing = sorted(set(names) - set(stubs))
    if missing:
        raise ValueError(f"这些子 agent 没有指定桩：{missing}")
    return {name: stubs[name] for name in AGENT_NAMES if name in names}
