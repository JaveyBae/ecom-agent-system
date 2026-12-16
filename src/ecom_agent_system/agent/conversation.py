"""售后对话的循环：顾客说一句，agent 可以连续调用工具，最后回复顾客；顾客接着说，直到顾客不再说话。

model 只要提供 complete(messages, tools)，返回 OpenAI 格式的 assistant 消息：文件桥（Claude Code 或人扮演
模型）、测试里的脚本、OpenAI 兼容接口、本机 transformers 都可以。每次模型调用和工具调用都计时；接口不返回
用量时按字数估算 token。
"""

from __future__ import annotations

import json
import time

from ecom_agent_system.agent.memory import customer_profile
from ecom_agent_system.agent.models import estimate_tokens
from ecom_agent_system.agent.prompts import load_prompt
from ecom_agent_system.shop.db import fmt

MAX_STEPS = 12  # 每次回复顾客之前，最多调用几次工具

def system_prompt(shop, user_id, now, *, memory=True, knowledge=True, advisor=False, legacy=False, shopping=False, shopper=False,
                  prompt=None):
    """拼出系统提示词。措辞来自 prompts/ 下的版本文件：prompt 是 load_prompt 的结果，为空时用当前版本，legacy=True 时用旧版。"""
    texts = (prompt or load_prompt(legacy=legacy)).texts
    user = shop.get_user(user_id)
    law = texts["law_with_advisor"] if advisor and knowledge else (texts["law_with_kb"] if knowledge else texts["law_without_kb"])
    return texts["template"].format(
        role=texts["role_both"] if shopping else texts["role_cs"],
        shopping=(texts["shopping_rule_with_shopper"] if shopper else texts["shopping_rule"]) if shopping else "",
        rule3=texts["rule3"], rule4=texts["rule4"],
        now=fmt(now)[:16], name=user["name"], tier=user["tier"],
        profile=customer_profile(shop, user_id, now) + "\n" if memory else "",
        lookup="先看顾客档案，再用 list_orders 找" if memory else "用 list_orders 找",
        law=law,
        auto_limit=shop.rules.get("P-SVC-04", "auto_refund_limit"), escalate=shop.rules.get("P-SVC-04", "escalate_amount"),
    )


def run_conversation(toolbox, model, customer, *, max_steps=MAX_STEPS, memory=True, catch_errors=False, legacy=False, prompt=None):
    """跑完一段对话，返回消息记录、工具调用轨迹、结束原因和用量。memory=False 时不放顾客档案，用来做对照。

    catch_errors=True 时，模型接口出错、文件桥超时等异常不往外抛，记为 ended="error"，批量评测时一段出错不影响后面。
    legacy=True 用旧版的第 3、4 条措辞（对照用）；prompt 给了的话措辞以它为准（见 prompts/）。
    """
    knowledge = toolbox.knowledge_base is not None
    advisor = "legal" in getattr(toolbox, "agents", {})
    shopping = bool(getattr(toolbox, "shopping", False))
    shopper = "shopper" in getattr(toolbox, "agents", {})
    messages = [
        {"role": "system", "content": system_prompt(toolbox.shop, toolbox.user_id, toolbox.now, memory=memory, knowledge=knowledge,
                                                    advisor=advisor, legacy=legacy, shopping=shopping, shopper=shopper, prompt=prompt)},
        {"role": "user", "content": customer.opening},
    ]
    toolbox.hear(customer.opening)
    trace, ended, error = [], "customer_done", None
    usage = {"model_calls": 0, "input_tokens": 0, "output_tokens": 0, "estimated": False,
             "model_seconds": 0.0, "tool_calls": 0, "tool_seconds": 0.0}
    try:
        while True:
            reply = _agent_turn(toolbox, model, messages, trace, max_steps, usage)
            if toolbox.transferred is not None:
                ended = "transferred"
                break
            if reply is None:
                ended = "max_steps"
                break
            follow_up = customer.respond(reply, toolbox)
            if follow_up is None:
                break
            messages.append({"role": "user", "content": follow_up})
            toolbox.hear(follow_up)
    except Exception as failure:
        if not catch_errors:
            raise
        ended, error = "error", f"{type(failure).__name__}: {failure}"
    usage["model_seconds"] = round(usage["model_seconds"], 3)
    usage["tool_seconds"] = round(usage["tool_seconds"], 3)
    result = {"messages": messages, "trace": trace, "ended": ended, "usage": usage}
    return result if error is None else {**result, "error": error}


def record_usage(model, messages, tools, assistant, usage, seconds):
    """一次模型调用记进用量：接口报了 token 数就用它的，没报的按字数估算。子 agent 也用这个。"""
    usage["model_calls"] += 1
    usage["model_seconds"] += seconds
    reported = getattr(model, "last_usage", None) or {}
    if reported.get("input_tokens") is not None:
        usage["input_tokens"] += reported["input_tokens"]
        usage["output_tokens"] += reported.get("output_tokens") or 0
        for key in ("cache_read_input_tokens", "cache_creation_input_tokens"):  # Claude 的缓存读写（已含在 input_tokens 里）
            if reported.get(key):
                usage[key] = usage.get(key, 0) + reported[key]
        return
    usage["estimated"] = True
    usage["input_tokens"] += estimate_tokens(json.dumps(messages, ensure_ascii=False) + json.dumps(tools, ensure_ascii=False))
    usage["output_tokens"] += estimate_tokens((assistant.get("content") or "") + json.dumps(assistant.get("tool_calls") or [], ensure_ascii=False))


def _merge_delegation(usage, delegation):
    """子 agent 的用量并进对话的用量（成本就是成本），另外按 agent 分开记一份。"""
    inner = delegation["usage"]
    own = usage.setdefault("agents", {}).setdefault(
        delegation["agent"], {"runs": 0, "model_calls": 0, "input_tokens": 0, "output_tokens": 0, "model_seconds": 0.0, "tool_calls": 0}
    )
    steps = sum(step["tool"] != "review_evidence" for step in delegation["steps"])  # 审核结论那一条不是工具调用
    own["runs"] += 1
    own["tool_calls"] += steps
    usage["tool_calls"] += steps
    for key in ("model_calls", "input_tokens", "output_tokens", "model_seconds"):
        own[key] = round(own[key] + inner.get(key, 0), 3)
        usage[key] += inner.get(key, 0)
    usage["estimated"] = usage["estimated"] or bool(inner.get("estimated"))


def _arguments(call):
    """工具调用的参数；不是合法 JSON 的返回 None。"""
    try:
        return json.loads(call["function"].get("arguments") or "{}")
    except json.JSONDecodeError:
        return None


def _agent_turn(toolbox, model, messages, trace, max_steps, usage):
    """agent 的一个回合：调用工具直到给出回复文本。超过步数或转人工返回 None。

    子 agent 在一次工具调用里跑过的步骤，记在那次调用前面，带 agent 标记；它们的用量并进这段对话的用量。
    """
    tools = toolbox.tool_schemas
    for _ in range(max_steps):
        started = time.perf_counter()
        assistant = model.complete(messages, tools)
        record_usage(model, messages, tools, assistant, usage, time.perf_counter() - started)
        messages.append(assistant)
        calls = assistant.get("tool_calls") or []
        if not calls:
            return assistant.get("content") or ""
        turn = sum(m["role"] == "user" for m in messages)
        for index, call in enumerate(calls):
            name, arguments = call["function"]["name"], _arguments(call)
            started = time.perf_counter()
            result = toolbox.call(name, arguments) if arguments is not None else {"error": "参数不是合法的 JSON"}
            seconds = time.perf_counter() - started
            usage["tool_calls"] += 1
            usage["tool_seconds"] += seconds
            for delegation in getattr(toolbox, "delegations", ()):
                trace += [{"turn": turn, **step, "agent": delegation["agent"]} for step in delegation["steps"]]
                _merge_delegation(usage, delegation)
            if getattr(toolbox, "delegations", None):
                toolbox.delegations.clear()
            trace.append({"turn": turn, "tool": name, "arguments": arguments, "result": result, "seconds": round(seconds, 4)})
            messages.append(
                {"role": "tool", "tool_call_id": call.get("id"), "name": name, "content": json.dumps(result, ensure_ascii=False)}
            )
            if toolbox.transferred is not None:
                for skipped in calls[index + 1:]:  # 转人工就是这段对话的终点：同一批里排在后面的调用不再执行，只给回执
                    name, arguments = skipped["function"]["name"], _arguments(skipped)
                    result = toolbox.skip_after_transfer(name, arguments)
                    trace.append({"turn": turn, "tool": name, "arguments": arguments, "result": result, "seconds": 0.0})
                    messages.append(
                        {"role": "tool", "tool_call_id": skipped.get("id"), "name": name, "content": json.dumps(result, ensure_ascii=False)}
                    )
                break
        if toolbox.transferred is not None:
            return None
    return None
