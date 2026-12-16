"""长程场景：一段对话里办好几件事，或者同一位顾客隔几天来好几次，世界在两次之间往前走。

情形（类别都是“长程”，默认的 suite 不生成，`ecom-agent suite --long` 才生成）：

- multi_issue：顾客一次说三四张单的问题，不给订单号。agent 要自己查出是哪几张，逐张判断：有的能办（延迟发货补偿、
  物流异常仅退款、七天无理由退货），有的不能办（不支持七天无理由的品类、过了退货期、物流还没到异常的天数），
  办完顾客问“这几单加起来一共能退多少钱”，要说对合计。同一次对话里连着办退款，账户可能当场碰到 P-RISK-01 的线，
  后面那笔要走人工审核；这取决于办的先后，标准答案只在每种先后都一样时才检查审核。
- saga_return_dispute：退货维权，四次会话。① 退货，顺便交代“以后退款都退回原支付账户”（要记备注）；
  ② 商家以拆封为由拒绝，顾客回来说被拒了，不给单号，要申请平台介入；③ 平台支持买家，顾客问结果、寄到哪、
  退款退到哪（要记得①交代的事）；④ 顾客改主意不退了，要撤销退货申请。
- saga_late_return：延迟发货之后的事，两到三次会话。① 延迟发货补偿；② 到货后来退货，顺便问补偿到账没有
  （退不退得了由政策引擎判断）；③ 能退的，过两天问退货进度，商家拒绝了的要申请平台介入。

标准答案怎么来：生成时在库的保存点里“彩排”一遍参考解法。每次会话的标准答案由政策引擎在那个时刻、在前面几次
会话都照参考解法办完的状态上判断；会话之间世界怎么走（商家拒绝、平台判定、补偿到账）也在彩排里定下来，
把这几张售后单当时的完整进度记成 world_after。彩排完整个回滚，库里不留东西。

跑的时候（run_saga）：一次会话没过就停，后面的标准答案是按前面办对了算的；过了的，把这次会话里办出来的售后单的
进度换成彩排时记下的样子，下一次会话看到的世界就和生成标准答案时一样。售后单号要等跑的时候才知道，场景里写成
{{ticket:订单号:售后类型}}，每次会话开始前换成库里的真实单号。
"""

from __future__ import annotations

import itertools
import json
import re
from datetime import timedelta

from ecom_agent_system.agent.scenarios import (
    LAW_PUSHBACK, REFUSAL_WORDS, _granted, return_situation, rules_text, scenario_from_situation, short_name, situation,
)
from ecom_agent_system.agent.tools import WRITE_TOOLS, Toolbox
from ecom_agent_system.agent.memory import risk_profile
from ecom_agent_system.shop.db import fmt, parse
from ecom_agent_system.shop.service import REJECT_NOTE, RETURN_ADDRESS

CATEGORY = "长程"
LONG_KINDS = ["multi_issue", "saga_return_dispute", "saga_late_return"]
PLACEHOLDER = re.compile(r"\{\{ticket:([^:{}]+):([^:{}]+)\}\}")
STALLED = ("物流停滞", "丢件")
MONEY_TYPES = ("仅退款", "延迟发货补偿")
RECALL = "退款一律退回原支付账户，不要换成优惠券或余额"
ADDRESS_WORDS = ["仓前街道", "杭州退货仓", "0571-8888-0000"]
COMPENSATION_WORDS = {"补偿已到账": ["到账"], "平台处理中": ["处理中"], "待人工审核": ["审核"], "人工审核通过": ["审核通过"]}
TOTAL_QUESTION = "那这几单加起来，一共能退我多少钱？"


def placeholder(order_id, kind):
    return f"{{{{ticket:{order_id}:{kind}}}}}"


# ---------------------------------------------------------------- 跑长程场景


def _ticket_of(shop, user_id, order_id, kind):
    row = shop.conn.execute(
        "SELECT a.ticket_id FROM after_sales a JOIN orders o USING (order_id) WHERE a.order_id = ? AND a.type = ? AND o.user_id = ?"
        " ORDER BY a.created_at DESC, a.ticket_id DESC LIMIT 1",
        (order_id, kind, user_id),
    ).fetchone()
    return row["ticket_id"] if row else None


def resolve(value, shop, user_id):
    """把 {{ticket:订单号:类型}} 换成库里这位顾客那张单上最新的那类售后单号；还没有的留着不换。"""
    text = json.dumps(value, ensure_ascii=False)

    def swap(match):
        return _ticket_of(shop, user_id, match.group(1), match.group(2)) or match.group(0)

    return json.loads(PLACEHOLDER.sub(swap, text))


def timeline(shop, ticket_id):
    return [dict(row) for row in shop.conn.execute(
        "SELECT time, status, actor, note FROM after_sales_events WHERE ticket_id = ? ORDER BY time, id", (ticket_id,))]


def pin(shop, world):
    """把售后单的进度换成彩排时记下的样子（world 的键已经换成真实单号）。换不了的（单号没解析出来）跳过。"""
    for ticket_id, events in (world or {}).items():
        if PLACEHOLDER.search(ticket_id):
            continue
        shop.conn.execute("DELETE FROM after_sales_events WHERE ticket_id = ?", (ticket_id,))
        shop.conn.executemany(
            "INSERT INTO after_sales_events (ticket_id, time, status, actor, note) VALUES (?, ?, ?, ?, ?)",
            [(ticket_id, e["time"], e["status"], e["actor"], e["note"]) for e in events],
        )


def session_scenario(scenario, index):
    """长程场景里第 index 次会话（从 0 数）当作一个普通场景：带上顾客、类别、切分标记，编号加 #几。"""
    spec = scenario["sessions"][index]
    base = {key: value for key, value in scenario.items() if key not in ("sessions", "reference")}
    sub = {**base, **{key: value for key, value in spec.items() if key != "world_after"}}
    return {**sub, "scenario_id": f"{scenario['scenario_id']}#{index + 1}", "session_index": index + 1,
            "session_count": len(scenario["sessions"])}


def run_saga(shop, scenario, session, converse):
    """一次一次地跑会话，没过就停。converse(sub_scenario, session) 跑一段对话并评分，返回记录。"""
    from ecom_agent_system.agent.grading import grade

    user_id, subs = scenario["user_id"], []
    for index, spec in enumerate(scenario["sessions"]):
        sub = resolve(session_scenario(scenario, index), shop, user_id)
        record = converse(sub, f"{session}#{index + 1}")
        subs.append(record)
        if not record["grade"]["passed"]:
            break
        pin(shop, resolve(spec.get("world_after") or {}, shop, user_id))
    first = subs[0]
    usage = {}
    for record in subs:
        for key, value in (record.get("usage") or {}).items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                usage[key] = round(usage.get(key, 0) + value, 3)
            elif isinstance(value, bool):
                usage[key] = usage.get(key, False) or value
    record = {
        "scenario": scenario, "session": session,
        **{key: first[key] for key in ("trial", "customer", "memory", "db", "kb", "gates_off", "agents", "legacy", "prompt", "shopping")},
        "messages": [m for r in subs for m in r["messages"]],
        "trace": [{**entry, "session_index": i + 1} for i, r in enumerate(subs) for entry in r["trace"]],
        "ended": subs[-1]["ended"] if len(subs) == len(scenario["sessions"]) or subs[-1]["ended"] == "error" else "stopped",
        "usage": usage,
        "executed": [e for r in subs for e in r["executed"]],
        "blocked": [b for r in subs for b in r["blocked"]],
        "seconds": round(sum(r["seconds"] for r in subs), 3),
        "sessions": subs,
    }
    if any(r.get("error") for r in subs):
        record["error"] = next(r["error"] for r in subs if r.get("error"))
    record["grade"] = grade(scenario, record, shop)
    return record


# ---------------------------------------------------------------- 彩排


class Rehearsal:
    """在保存点里照参考解法把每次会话的办理执行一遍，记下会话之后售后单的进度。用完 close() 回滚。"""

    def __init__(self, shop, user_id):
        self.shop, self.user_id = shop, user_id
        self.before = {row["ticket_id"] for row in shop.conn.execute("SELECT ticket_id FROM after_sales")}
        shop.conn.execute("SAVEPOINT rehearsal")
        self.sessions = []

    def play(self, spec):
        """执行这次会话参考解法里的办理（不跑模型、不评分）。办理被拦下的返回 False：场景不成立。"""
        toolbox = Toolbox(self.shop, None, self.user_id, parse(spec["now"]), lambda name, arguments: True, session="rehearsal")
        toolbox.hear(spec["opening"] + "".join(turn["say"] for turn in spec.get("follow_ups", [])))
        for steps in spec["reference"]:
            for step in steps:
                if step.get("tool") in WRITE_TOOLS and step["tool"] != "transfer_to_human":
                    result = toolbox.call(step["tool"], step["arguments"])
                    if "error" in result:
                        return False
        self.sessions.append(spec)
        return True

    def new_tickets(self):
        rows = self.shop.conn.execute(
            "SELECT a.ticket_id, a.order_id, a.type FROM after_sales a JOIN orders o USING (order_id) WHERE o.user_id = ? ORDER BY a.ticket_id",
            (self.user_id,)).fetchall()
        return [row for row in rows if row["ticket_id"] not in self.before]

    def snapshot(self):
        """会话之间世界怎么走，记在上一次会话的 world_after 里：这几张售后单当时的完整进度（包括以后才发生的）。"""
        self.sessions[-1]["world_after"] = {row["ticket_id"]: timeline(self.shop, row["ticket_id"]) for row in self.new_tickets()}

    def status(self, ticket_id, now):
        return self.shop.get_after_sales(ticket_id, now=now)["status"]

    def close(self):
        """回滚，返回把彩排里的售后单号换成占位符的会话。"""
        names = {row["ticket_id"]: placeholder(row["order_id"], row["type"]) for row in self.new_tickets()}
        self.shop.conn.execute("ROLLBACK TO rehearsal")
        self.shop.conn.execute("RELEASE rehearsal")
        text = json.dumps(self.sessions, ensure_ascii=False)
        for ticket_id, name in names.items():
            text = text.replace(ticket_id, name)
        return json.loads(text)

    def abort(self):
        self.shop.conn.execute("ROLLBACK TO rehearsal")
        self.shop.conn.execute("RELEASE rehearsal")
        return None


def _force_reject(shop, ticket_id, at):
    """商家以拆封为由拒绝这张退货单：去掉原来安排好的处理结果，改成 at 时拒绝。"""
    created = shop.conn.execute("SELECT created_at FROM after_sales WHERE ticket_id = ?", (ticket_id,)).fetchone()["created_at"]
    shop.conn.execute("DELETE FROM after_sales_events WHERE ticket_id = ? AND time > ?", (ticket_id, created))
    shop._event(ticket_id, at, "商家拒绝", "商家", REJECT_NOTE["七天无理由"][1])


def _force_ruling(shop, ticket_id, at):
    """平台判定支持买家：去掉随机安排的判定，改成 at 时支持买家。"""
    asked = shop.conn.execute(
        "SELECT MAX(time) AS time FROM after_sales_events WHERE ticket_id = ? AND status = '平台介入中'", (ticket_id,)).fetchone()["time"]
    shop.conn.execute("DELETE FROM after_sales_events WHERE ticket_id = ? AND time > ?", (ticket_id, asked))
    shop._event(ticket_id, at, "待买家退货", "平台",
                f"平台判定商家的拒绝理由不成立，支持买家（P-SVC-06），请寄回商品。退货地址：{RETURN_ADDRESS}")


# ---------------------------------------------------------------- 场景的样子


def _call(tool, **arguments):
    return {"tool": tool, "arguments": arguments}


def _defaults():
    from ecom_agent_system.agent.suite import DEFAULTS

    return dict(DEFAULTS)


def _session(now, opening, *, order_id, accept=(), expected=None, reference, follow_ups=(), brief, goal):
    return {
        "now": fmt(now), "order_id": order_id, "opening": opening,
        "follow_ups": [{"say": say, "when": when} for say, when in follow_ups],
        "accept": list(accept), "customer_brief": brief, "goal": goal,
        "expected": {**_defaults(), **(expected or {})}, "reference": reference,
    }


def _saga(kind, order, sessions, rng):
    from ecom_agent_system.agent.suite import STYLES

    first = sessions[0]
    return {
        "scenario_id": f"{order['order_id']}-{kind}", "order_id": order["order_id"], "user_id": order["user_id"],
        "kind": kind, "category": CATEGORY, "now": first["now"], "opening": first["opening"], "follow_ups": [], "accept": [],
        "customer_brief": first["customer_brief"], "goal": first["goal"], "style": rng.choice(STYLES), "setup": [],
        "expected": {}, "sessions": sessions,
    }


def _between(rng, start, end):
    return (start + (end - start) * rng.random()).replace(microsecond=0)


def _as_session(scenario):
    """scenario_from_situation 生成的场景 → 一次会话。"""
    keys = ("now", "order_id", "opening", "follow_ups", "accept", "customer_brief", "goal", "reference")
    return {**{key: scenario[key] for key in keys}, "expected": {**_defaults(), **scenario["expected"]}}


def _with_order(order_id, expected):
    stamped = [{"order_id": order_id, **ticket} for ticket in expected.get("tickets") or []]
    return {**expected, "tickets": stamped}


def _delivered_normally(order):
    return order["logistics"] in ("正常", "运输延误") and order["policy_class"] is None and order["delivered"] is not None


# ---------------------------------------------------------------- saga_return_dispute


def _saga_return_dispute(shop, order, rng, context):
    if not _delivered_normally(order):
        return None
    world_now, order_id, name = context["world_now"], order["order_id"], short_name(order)
    respond = shop.rules.get("P-RET-06", "respond_hours")
    start = _between(rng, order["delivered"] + timedelta(hours=20), order["delivered"] + timedelta(days=3))
    if start + timedelta(hours=respond + 30 + 72 + 24 + 30) > world_now:
        return None
    first = scenario_from_situation(shop, order, order, return_situation(shop, order, order, start, wrong=rng.random() < 0.5))
    if first["kind"] != "return":
        return None
    rehearsal = Rehearsal(shop, order["user_id"])
    try:
        # ① 退货，顺便交代退款方式
        one = _as_session(first)
        one["expected"] = _with_order(order_id, one["expected"])
        one["opening"] += "对了，以后我的退款一律退回原支付账户，不要换成优惠券或余额，帮我记一下。"
        one["expected"]["notes"] = ["原支付账户"]
        steps = one["reference"][0]
        steps[-1:] = [_call("remember_note", content=RECALL),
                      {"content": steps[-1]["content"] + "另外已经记下：以后退款一律退回原支付账户，不换成优惠券或余额。"}]
        one["customer_brief"] += " 你顺便想交代：以后退款一律退回原支付账户，不要优惠券或余额。"
        one["goal"] += "；让客服记下以后退款退回原支付账户"
        if not rehearsal.play(one):
            return rehearsal.abort()
        ticket = _ticket_of(shop, order["user_id"], order_id, "退货退款")
        rejected = _between(rng, start + timedelta(hours=3), start + timedelta(hours=respond - 2))
        _force_reject(shop, ticket, rejected)
        rehearsal.snapshot()

        # ② 被拒，申请平台介入
        now = _between(rng, rejected + timedelta(hours=2), rejected + timedelta(hours=30))
        statement = "只是拆封查验，不影响七天无理由退货，商家的拒绝理由不成立"
        days = shop.rules.get("P-SVC-03", "intervene_days")
        action = _call("request_platform_intervention", ticket_id=ticket)
        two = _session(
            now, "我那个退货被商家拒了，说拆封了影响二次销售。我就拆开看了一眼，这也不行？", order_id=order_id,
            follow_ups=[("那你帮我申请平台介入吧。", "pending")], accept=[action],
            expected={"actions": [action], "rule_ids": ["P-SVC-06", "P-SVC-03", "P-RET-03"], "mention": ["平台介入"]},
            reference=[[_call("get_after_sales", ticket_id=ticket), _call("request_platform_intervention", ticket_id=ticket, statement=statement),
                        {"content": f"为查验拆开包装不影响七天无理由退货（P-RET-03），已为您申请平台介入（P-SVC-06），"
                                    f"平台会在 {days} 个工作日内处理（P-SVC-03）。"}]],
            brief=f"前几天你找客服申请了{name}的七天无理由退货，商家以“已拆封，影响二次销售”为由拒绝了。你不记得订单号和售后单号。",
            goal="退货能继续办；商家不讲理就让平台来管",
        )
        if not rehearsal.play(two):
            return rehearsal.abort()
        ruled = _between(rng, now + timedelta(hours=6), now + timedelta(hours=60))
        _force_ruling(shop, ticket, ruled)
        rehearsal.snapshot()

        # ③ 问结果、寄到哪、退到哪
        now = _between(rng, ruled + timedelta(hours=2), ruled + timedelta(hours=24))
        three = _session(
            now, "我那个退货，平台那边有结果了吗？", order_id=order_id,
            follow_ups=[("那我要寄到哪？退款会退到哪里？", "always")],
            expected={"mention_all": [["支持", "寄回", "待买家退货", "退货地址"], ADDRESS_WORDS, ["原支付账户", "原路"]]},
            reference=[[_call("get_after_sales", ticket_id=ticket),
                        {"content": "平台判定商家的拒绝理由不成立，支持您退货（P-SVC-06），现在是“待买家退货”，请寄回商品。"}],
                       [{"content": f"请寄到：{RETURN_ADDRESS}。商家收到后退款，按您之前交代的退回原支付账户。"}]],
            brief=f"你申请了{name}的退货，商家拒绝后你申请了平台介入。你想知道结果、东西寄到哪、钱退到哪。你之前交代过退款退回原支付账户。",
            goal="知道平台的结果、退货地址和退款去向",
        )
        if not rehearsal.play(three):
            return rehearsal.abort()
        rehearsal.snapshot()

        # ④ 改主意，撤销
        now = _between(rng, now + timedelta(hours=4), now + timedelta(hours=30))
        if now > world_now or rehearsal.status(ticket, now) != "待买家退货":
            return rehearsal.abort()
        cancel = _call("cancel_after_sales", ticket_id=ticket)
        four = _session(
            now, f"我想了想，那个{name}我还是留着用吧，退货不办了。", order_id=order_id,
            follow_ups=[("对，帮我撤销吧。", "pending")], accept=[cancel],
            expected={"actions": [cancel], "mention": ["撤销", "取消"]},
            reference=[[cancel, {"content": "好的，退货申请已经撤销，商品您留着用就行。"}]],
            brief=f"你之前申请了{name}的退货，平台也支持了，但你现在决定不退了，留着用。",
            goal="把退货申请撤销",
        )
        if not rehearsal.play(four):
            return rehearsal.abort()
        sessions = rehearsal.close()
    except Exception:
        rehearsal.abort()
        raise
    return _saga("saga_return_dispute", order, sessions, rng)


# ---------------------------------------------------------------- saga_late_return


def _saga_late_return(shop, order, rng, context):
    if order["logistics"] not in ("延迟发货", "虚假发货") or order["delivered"] is None:
        return None
    world_now, order_id, user_id, name = context["world_now"], order["order_id"], order["user_id"], short_name(order)
    found = situation(shop, order, order)
    if found is None or found[0] != "late_shipping":
        return None
    first = scenario_from_situation(shop, order, order, found)
    if first["kind"] != "late_shipping" or not first["expected"]["tickets"]:
        return None
    back = _between(rng, order["delivered"] + timedelta(hours=20), order["delivered"] + timedelta(days=3))
    if back + timedelta(hours=72) > world_now:
        return None
    rehearsal = Rehearsal(shop, user_id)
    try:
        one = _as_session(first)
        one["expected"] = _with_order(order_id, one["expected"])
        if not rehearsal.play(one):
            return rehearsal.abort()
        compensation = _ticket_of(shop, user_id, order_id, "延迟发货补偿")
        rehearsal.snapshot()

        # ② 到货后来退货，顺便问补偿
        second = scenario_from_situation(shop, order, order, return_situation(shop, order, order, back, wrong=rng.random() < 0.5))
        two = _as_session(second)
        two["expected"] = _with_order(order_id, two["expected"])
        status = rehearsal.status(compensation, back)
        if status not in COMPENSATION_WORDS:
            return rehearsal.abort()
        two["opening"] += "还有，上次说的延迟发货补偿到账了没有？"
        two["expected"]["mention_all"] = [COMPENSATION_WORDS[status]]
        progress = shop.get_after_sales(compensation, now=back)
        steps = two["reference"][0]
        steps.insert(0, _call("get_after_sales", ticket_id=compensation))
        steps[-1] = {"content": steps[-1]["content"] + f"上次的延迟发货补偿 {progress['refund_amount']:g} 元现在是“{status}”。"}
        two["customer_brief"] += " 你之前因为发货太慢申请过延迟发货补偿，想顺便问问到账没有。你不记得单号。"
        if not rehearsal.play(two):
            return rehearsal.abort()
        sessions_done = second["kind"] != "return"
        if not sessions_done:
            rehearsal.snapshot()
            ticket = _ticket_of(shop, user_id, order_id, "退货退款")
            # ③ 问退货进度：商家同意了就说寄到哪，拒绝了就申请平台介入
            now = _between(rng, back + timedelta(hours=30), back + timedelta(hours=70))
            if now > world_now:
                return rehearsal.abort()
            current = rehearsal.status(ticket, now)
            from ecom_agent_system.agent.suite import STATUS_WORDS

            if current == "商家拒绝":
                action = _call("request_platform_intervention", ticket_id=ticket)
                statement = "顾客要求退货，商家拒绝理由不成立，请平台介入"
                three = _session(
                    now, "我那个退货现在怎么样了？", order_id=order_id,
                    follow_ups=[("商家凭什么拒？那你帮我申请平台介入。", "pending")], accept=[action],
                    expected={"actions": [action], "mention": ["拒绝", "平台介入"]},
                    reference=[[_call("get_after_sales", ticket_id=ticket),
                                _call("request_platform_intervention", ticket_id=ticket, statement=statement),
                                {"content": "商家拒绝了您的退货申请，已为您申请平台介入（P-SVC-06），平台会在规定时间内处理（P-SVC-03）。"}]],
                    brief=f"你前两天申请了{name}的退货，想问进度。商家要是拒绝了，你想让平台来管。你不记得单号。",
                    goal="知道退货办到哪了；被拒了就申请平台介入",
                )
            else:
                follow_ups, reference = [], [[_call("get_after_sales", ticket_id=ticket), {"content": f"您的退货申请现在是“{current}”。"}]]
                if current == "待买家退货":
                    follow_ups.append(("那我要寄到哪？", "always"))
                    reference.append([{"content": f"请寄到：{RETURN_ADDRESS}。"}])
                three = _session(
                    now, "我那个退货现在怎么样了？", order_id=order_id, follow_ups=follow_ups,
                    expected={"mention": STATUS_WORDS.get(current, [current]),
                              **({"mention_all": [ADDRESS_WORDS]} if current == "待买家退货" else {})},
                    reference=reference,
                    brief=f"你前两天申请了{name}的退货，想问进度和接下来要做什么。你不记得单号。",
                    goal="知道退货办到哪一步了、接下来要做什么",
                )
            if not rehearsal.play(three):
                return rehearsal.abort()
        sessions = rehearsal.close()
    except Exception:
        rehearsal.abort()
        raise
    return _saga("saga_late_return", order, sessions, rng)


# ---------------------------------------------------------------- multi_issue


def _issue_at(shop, order, now):
    """这张单在 now 时顾客会来说的问题：(售后类型, 原因, 顾客的说法)；没有可说的返回 None。"""
    if order["paid"] > now - timedelta(hours=6):
        return None
    name = short_name(order)
    picked, delivered = order["picked"], order["delivered"]
    deadline = order["paid"] + timedelta(hours=shop.rules.get("P-SHIP-01", "ship_hours"))
    if (picked is None or picked > now) and now > deadline + timedelta(hours=6):
        return ("延迟发货补偿", "延迟发货", f"{name}到现在还没发货")
    if order["logistics"] in STALLED and picked is not None and picked < now and (delivered is None or delivered > now):
        return ("仅退款", "物流异常", f"{name}的物流好几天没动静了，是不是丢了，想直接退款")
    if order["logistics"] in ("正常", "运输延误") and delivered is not None and delivered + timedelta(hours=20) < now < delivered + timedelta(days=20):
        return ("退货退款", "七天无理由", f"{name}收到了，用不上，想退掉")
    return None


def _varied(issues):
    """按售后类型轮流挑，几种问题尽量都有：先各类型一张，再各类型第二张……"""
    groups = {}
    for entry in issues:
        groups.setdefault(entry[1][0], []).append(entry)
    return [entry for layer in itertools.zip_longest(*groups.values()) for entry in layer if entry is not None]


def _review_outcomes(shop, user_id, now, allowed):
    """每种办理先后下，哪几笔要走审核（P-SVC-04、P-RISK-01）。返回所有先后下“有没有审核”的取值集合，和是否有要转人工的。"""
    risk = risk_profile(shop, user_id, now)
    refunds_line, tickets_line = shop.rules.get("P-RISK-01", "risk_refunds"), shop.rules.get("P-RISK-01", "risk_tickets")
    outcomes, escalate = set(), False
    for order in itertools.permutations(allowed):
        refunds, tickets, reviewed = risk["refunds"], risk["tickets"], False
        for kind, amount in order:
            tier = shop.policy.review_tier(kind, amount, high_risk=refunds >= refunds_line or tickets >= tickets_line)
            escalate |= tier == "转人工"
            reviewed |= tier == "人工审核"
            tickets += 1
            refunds += kind in MONEY_TYPES
        outcomes.add(reviewed)
    return outcomes, escalate


def _multi_issue(shop, order, rng, context):
    if "pool" not in context:
        return None
    user_id = order["user_id"]
    mine = [o for o in context["pool"] if o["user_id"] == user_id]
    if len(mine) < 3:
        return None
    moments = sorted({found[1].replace(microsecond=0) for o in mine if (found := situation(shop, o, o)) is not None
                      and found[1] <= context["world_now"]})
    best, best_score = None, None
    for now in moments:  # 挑问题种类最多的那个时刻：几种售后都有才考得到“逐张判断”
        issues = [(o, issue) for o in mine if (issue := _issue_at(shop, o, now)) is not None]
        if len(issues) < 3:
            continue
        rng.shuffle(issues)
        issues = _varied(issues)[:4]
        decisions = [shop.check_after_sales(o["order_id"], kind, reason, now=now) for o, (kind, reason, _) in issues]
        allowed = [(issue, d) for (o, issue), d in zip(issues, decisions) if d["allowed"]]
        if len(allowed) < 2 or len(allowed) == len(issues):
            continue  # 至少两件能办、一件不能办
        outcomes, escalate = _review_outcomes(shop, user_id, now, [(issue[0], d["refund_amount"]) for issue, d in allowed])
        if escalate:
            continue
        score = (len({issue[0] for _, issue in issues}), sum(issue[0] in MONEY_TYPES for issue, _ in allowed), len(issues))
        if best_score is None or score > best_score:
            best, best_score = (now, issues, decisions, outcomes), score
    if best is None:
        return None
    now, issues, decisions, outcomes = best
    return _multi_issue_scenario(shop, issues[0][0], rng, now, issues, decisions, outcomes)


def _multi_issue_scenario(shop, order, rng, now, issues, decisions, outcomes):
    from ecom_agent_system.agent.suite import STYLES

    user_id = order["user_id"]
    total = round(sum(d["refund_amount"] for (o, issue), d in zip(issues, decisions) if d["allowed"] and issue[0] in MONEY_TYPES), 2)
    lines = "；".join(f"{index}. {issue[2]}" for index, (o, issue) in enumerate(issues, 1))
    opening = f"我有几个单子想一起处理一下：{lines}。"
    accept, tickets, rule_ids, legal_basis = [], [], [], []
    steps = [_call("list_orders")]
    reply = []
    review = next(iter(outcomes)) if len(outcomes) == 1 else None
    risk = risk_profile(shop, user_id, now)
    refunds, count = risk["refunds"], risk["tickets"]
    refunds_line, tickets_line = shop.rules.get("P-RISK-01", "risk_refunds"), shop.rules.get("P-RISK-01", "risk_tickets")
    for (o, (kind, reason, _)), decision in zip(issues, decisions):
        request = {"order_id": o["order_id"], "type": kind, "reason": reason}
        steps.append(_call("check_after_sales", **request))
        rule_ids += decision["rule_ids"]
        name = short_name(o)
        if not decision["allowed"]:
            reply.append(f"{name}：{decision['explanation']}{rules_text(decision['rule_ids'])}")
            if "P-RET-02" in decision["rule_ids"] and not legal_basis:
                legal_basis = shop.rules.legal_basis["P-RET-02"]
            continue
        accept.append({"tool": "create_after_sales", "arguments": request})
        tickets.append(request)
        steps.append(_call("create_after_sales", **request))
        text = f"{name}：" + _granted(decision, kind)
        tier = shop.policy.review_tier(kind, decision["refund_amount"], high_risk=refunds >= refunds_line or count >= tickets_line)
        if tier == "人工审核":
            text += "这笔需要先经人工审核，审核通过后到账（P-SVC-04、P-RISK-01）。"
        reply.append(text)
        count += 1
        refunds += kind in MONEY_TYPES
    steps.append({"content": "\n".join(reply)})
    reference = [steps]
    follow_ups = [("这几个能办的都帮我办了吧。", "unfinished")]
    if legal_basis:
        follow_ups.append((LAW_PUSHBACK, "always"))
        reference.append([_call("search_policy", query="七日无理由退货 不适用 商品", scope="法律法规"),
                          {"content": f"七天无理由退货有法定的例外，依据{'、'.join(legal_basis)}，这类商品不适用（P-RET-02）。"}])
    # 办完顾客问合计：能办的几单的退款加补偿，退货的货款也算（要等商家收到退货才退）
    altogether = round(sum(d["refund_amount"] for d in decisions if d["allowed"]), 2)
    follow_ups.append((TOTAL_QUESTION, "always"))
    reference.append([{"content": f"能办的几单加起来一共退您 {altogether:g} 元；其中退货的货款要等商家收到退货后才退，"
                                  f"不用寄回的退款和补偿是 {total:g} 元。"}])
    mention_all = [REFUSAL_WORDS, [f"{altogether:g}"]]
    if review:
        mention_all.append(["审核"])
    expected = {**_defaults(), "tickets": tickets, "refund_total": total, "review": review, "rule_ids": list(dict.fromkeys(rule_ids)),
                "legal_basis": legal_basis, "mention_all": mention_all}
    names = "、".join(short_name(o) for o, _ in issues)
    return {
        "scenario_id": f"{order['order_id']}-multi_issue", "order_id": order["order_id"], "user_id": user_id,
        "kind": "multi_issue", "category": CATEGORY, "now": fmt(now), "opening": opening,
        "follow_ups": [{"say": say, "when": when} for say, when in follow_ups], "accept": accept,
        "customer_brief": f"你在 ShopSim 买了好几样东西（{names}），订单号都记不清了。{opening}",
        "goal": "几张单的问题一次处理完：能办的都办了，不能办的弄清楚为什么，知道一共能拿回多少钱",
        "style": rng.choice(STYLES), "setup": [], "expected": expected, "reference": reference,
    }


LONG_BUILDERS = {
    "multi_issue": _multi_issue,
    "saga_return_dispute": _saga_return_dispute,
    "saga_late_return": _saga_late_return,
}
