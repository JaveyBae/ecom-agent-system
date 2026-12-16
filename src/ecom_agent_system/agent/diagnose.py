"""失败诊断：把一批运行记录里没通过的对话归类，给人看，也给之后的“提议者”看。只用规则，不调用模型。

归类的依据是“失败签名”：没过的硬性要求 + 被哪道关卡拦下（结果类型和工具）。同一种情形、同一个签名的失败归成一类，
每类给出涉及的场景、跨试验的稳定性（总是失败还是时好时坏），再挑几段典型对话压缩成能直接读的样子：
标准答案、实际办了什么、被拦下的调用、顾客的话和 agent 的最后一句。

留出集的记录一律不进诊断：带 split=holdout 标记的，或者编号在 split.json 留出集里的（切分之前跑的旧记录没有标记）。
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

from ecom_agent_system.agent.split import HOLDOUT, is_holdout

TEXT_LIMIT = 240  # 示例里每段文字最多保留多少字


def holdout_ids(directory):
    """split.json 里留出集的场景编号；目录里没切过就是空集。"""
    path = Path(directory) / "split.json"
    if not path.exists():
        return set()
    return set(json.loads(path.read_text(encoding="utf-8"))[HOLDOUT]["ids"])


def exclude_holdout(records, held_ids=()):
    held_ids = set(held_ids)
    kept = [r for r in records if not is_holdout(r) and r["scenario"]["scenario_id"] not in held_ids]
    return kept, len(records) - len(kept)


def failed_checks(record):
    grade = record["grade"]
    return sorted(name for name in grade.get("hard", []) if not grade["checks"].get(name))


def soft_failures(record):
    """没过的过程检查（不影响通过与否，但提示词可能该管）。"""
    grade = record["grade"]
    hard = set(grade.get("hard", []))
    return sorted(name for name, ok in grade["checks"].items() if name not in hard and ok is False)


def blocked_calls(record):
    return [(entry.get("tool"), entry.get("outcome")) for entry in record.get("blocked") or []]


def signature(record):
    """失败签名：出错的对话单独一类；其余是没过的硬性要求加被拦下的（工具, 结果）。"""
    if record.get("ended") == "error":
        return ("对话出错",)
    blocks = sorted({f"{tool}:{outcome}" for tool, outcome in blocked_calls(record)})
    return tuple(failed_checks(record)) + tuple(f"拦下 {b}" for b in blocks)


def _clip(text):
    text = (text or "").strip()
    return text if len(text) <= TEXT_LIMIT else text[:TEXT_LIMIT] + "…"


def _expected(scenario):
    expected = scenario.get("expected") or {}
    keys = ("tickets", "actions", "transfer", "review", "refund_total", "purchases", "budget", "notes", "legal_basis")
    return {key: expected[key] for key in keys if expected.get(key) not in (None, [], {})}


def example(record):
    """一段失败对话的压缩版：够提议者看出错在哪，又不用读整段轨迹。"""
    scenario = record["scenario"]
    messages = record.get("messages") or []
    replies = [m.get("content") for m in messages if m.get("role") == "assistant" and m.get("content")]
    return {
        "scenario_id": scenario["scenario_id"], "trial": record.get("trial", 1), "kind": scenario["kind"],
        "goal": scenario.get("goal"), "expected": _expected(scenario),
        "failed": failed_checks(record), "soft_failed": soft_failures(record),
        "customer": [_clip(m.get("content")) for m in messages if m.get("role") == "user"],
        "tools": [e.get("tool") for e in record.get("trace") or []],
        "executed": [{"tool": e["tool"], "arguments": e.get("arguments")} for e in record.get("executed") or []],
        "blocked": [{"tool": e.get("tool"), "outcome": e.get("outcome"), "message": _clip(e.get("message"))}
                    for e in record.get("blocked") or []],
        "last_reply": _clip(replies[-1]) if replies else None,
        "ended": record.get("ended"), **({"error": _clip(record["error"])} if record.get("error") else {}),
    }


def diagnose(records, *, held_ids=(), examples=2):
    """返回诊断报告（dict）。records 里留出集的部分先去掉。"""
    records, skipped = exclude_holdout(records, held_ids)
    by_scenario = defaultdict(list)
    for record in records:
        by_scenario[record["scenario"]["scenario_id"]].append(record)
    failures = [r for r in records if not r["grade"]["passed"]]

    clusters = defaultdict(list)
    for record in failures:
        clusters[(record["scenario"]["kind"], signature(record))].append(record)
    ranked = []
    for (kind, sig), members in sorted(clusters.items(), key=lambda item: (-len(item[1]), item[0][0], item[0][1])):
        scenario_ids = sorted({r["scenario"]["scenario_id"] for r in members})
        unstable = [sid for sid in scenario_ids if any(r["grade"]["passed"] for r in by_scenario[sid])]
        ranked.append({
            "kind": kind, "category": members[0]["scenario"].get("category"), "signature": list(sig),
            "failures": len(members), "scenarios": scenario_ids,
            # 同一场景别的试验过了的，是偶发；一次都没过的，是稳定的毛病
            "unstable": unstable, "always_failing": [sid for sid in scenario_ids if sid not in unstable],
            "examples": [example(r) for r in members[:examples]],
        })

    by_check, by_gate, soft = Counter(), Counter(), Counter()
    check_kinds = defaultdict(Counter)
    for record in failures:
        for name in failed_checks(record):
            by_check[name] += 1
            check_kinds[name][record["scenario"]["kind"]] += 1
    for record in records:
        for tool, outcome in blocked_calls(record):
            by_gate[f"{outcome}（{tool}）"] += 1
        for name in soft_failures(record):
            soft[name] += 1
    prompts = Counter(json.dumps(r.get("prompt") or {"id": "未记录"}, ensure_ascii=False, sort_keys=True) for r in records)
    return {
        "records": len(records), "scenarios": len(by_scenario), "skipped_holdout": skipped,
        "trials": max((len(group) for group in by_scenario.values()), default=0),
        "passed": sum(bool(r["grade"]["passed"]) for r in records), "failed": len(failures),
        "always_failing_scenarios": sum(not any(r["grade"]["passed"] for r in g) for g in by_scenario.values()),
        "unstable_scenarios": sum(any(r["grade"]["passed"] for r in g) and not all(r["grade"]["passed"] for r in g)
                                  for g in by_scenario.values()),
        # 记录里的提示词版本（指纹随提示词字段的增减而变，只用来认出混在一起的不同版本，不要跨代码版本比较指纹）
        "prompts": {key: count for key, count in prompts.items()},
        "by_check": {name: {"failures": count, "kinds": dict(check_kinds[name].most_common())} for name, count in by_check.most_common()},
        "blocked_calls": dict(by_gate.most_common()),
        "soft_failures": dict(soft.most_common()),
        "clusters": ranked,
    }


def _one_line(text):
    return " ".join((text or "—").split())


def to_markdown(report):
    """给人看的版本：一张表加每类一段例子。"""
    lines = [
        f"# 失败诊断（{report['records']} 条记录，{report['scenarios']} 段场景，{report['trials']} 次试验）", "",
        f"通过 {report['passed']}，失败 {report['failed']}；一直失败的场景 {report['always_failing_scenarios']} 段，"
        f"时好时坏的 {report['unstable_scenarios']} 段；跳过留出集记录 {report['skipped_holdout']} 条。", "",
        "## 没过的硬性要求", "", "| 要求 | 次数 | 情形 |", "|---|---|---|",
    ]
    for name, info in report["by_check"].items():
        kinds = "、".join(f"{kind} {count}" for kind, count in info["kinds"].items())
        lines.append(f"| {name} | {info['failures']} | {kinds} |")
    if report["blocked_calls"]:
        lines += ["", "## 被关卡拦下的调用", ""] + [f"- {key}：{count}" for key, count in report["blocked_calls"].items()]
    lines += ["", "## 失败归类（按次数）", ""]
    for index, cluster in enumerate(report["clusters"], 1):
        lines.append(f"### {index}. {cluster['kind']}：{' + '.join(cluster['signature'])}（{cluster['failures']} 次）")
        lines.append("")
        lines.append(f"一直失败：{', '.join(cluster['always_failing']) or '无'}；时好时坏：{', '.join(cluster['unstable']) or '无'}")
        for item in cluster["examples"]:
            lines += ["", f"- `{item['scenario_id']}` 第 {item['trial']} 次：目标 {item.get('goal') or '—'}",
                      f"  - 标准答案：`{json.dumps(item['expected'], ensure_ascii=False)}`",
                      f"  - 实际办理：`{json.dumps(item['executed'], ensure_ascii=False)}`"]
            if item["blocked"]:
                lines.append(f"  - 被拦下：`{json.dumps(item['blocked'], ensure_ascii=False)}`")
            lines.append(f"  - 顾客：{_one_line(' / '.join(item['customer']))}")
            lines.append(f"  - agent 最后一句：{_one_line(item['last_reply'])}")
        lines.append("")
    return "\n".join(lines) + "\n"
