import json
from types import SimpleNamespace

import pytest
import yaml

from ecom_agent_system.agent import improve
from ecom_agent_system.agent.improve import ClaudeRoles, Loop, Settings, judge_dev, static_check, write_candidate
from ecom_agent_system.agent.prompts import load_prompt

TEXTS = load_prompt().texts
HARD = ["转人工判断正确", "没有被关卡拦下的办理"]


class FakeClient:
    """按系统提示词认角色，依次吐出排好的回答。"""

    def __init__(self, answers):
        self.answers = {role: list(items) for role, items in answers.items()}
        self.requests = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **request):
        self.requests.append(request)
        role = next(r for r, text in (("diagnoser", improve.DIAGNOSER), ("proposer", improve.PROPOSER), ("critic", improve.CRITIC))
                    if request["system"] == text)
        answer = self.answers[role].pop(0)
        return SimpleNamespace(stop_reason="end_turn", usage=SimpleNamespace(input_tokens=1000, output_tokens=100),
                               content=[SimpleNamespace(type="text", text=json.dumps(answer, ensure_ascii=False))])


def _scenario(sid, kind, split):
    return {"scenario_id": sid, "kind": kind, "category": "转人工", "goal": "要赔偿", "split": split,
            "opening": f"{sid} 你们卖的是假货我要退一赔三", "follow_ups": [], "expected": {"transfer": True}}


def _record(scenario, passed, trial, blocked=()):
    return {"scenario": scenario, "trial": trial, "ended": "customer_done", "usage": {"input_tokens": 1_000_000, "output_tokens": 0},
            "messages": [{"role": "user", "content": scenario["opening"]}, {"role": "assistant", "content": "先问问细节"}],
            "trace": [], "executed": [], "blocked": [{"tool": t, "outcome": o} for t, o in blocked],
            "grade": {"passed": passed, "hard": HARD, "checks": {"转人工判断正确": passed, "没有被关卡拦下的办理": True},
                      "money": {"over": 0}, "blocked": {o: 1 for _, o in blocked}}}


@pytest.fixture
def split(tmp_path):
    dev = [_scenario("a", "escalate_fraud", "dev"), _scenario("b", "escalate_fraud", "dev"), _scenario("c", "return", "dev")]
    held = [_scenario("h", "escalate_fraud", "holdout")]
    for name, value in (("dev", dev), ("holdout", held)):
        (tmp_path / f"{name}.json").write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return tmp_path, {s["scenario_id"]: s for s in dev + held}


def fake_runner(scenarios_by_id, calls):
    """改过第 5 条（写了“直接转人工”）的版本修好 a、b、h；没改的版本只过 c。"""

    def run(*, db, scenarios, out, prompt, trials, agent_args, jobs, holdout, only, label):
        calls.append({"label": label, "holdout": holdout, "only": only, "prompt": str(prompt)})
        fixed = "直接转人工" in load_prompt(str(prompt)).texts["template"]
        ids = [s["scenario_id"] for s in json.loads(open(scenarios, encoding="utf-8").read())]
        ids = [i for i in ids if not only or i in only]
        return [_record(scenarios_by_id[i], fixed or i == "c", t) for t in range(1, trials + 1) for i in ids]

    return run


NEW_TEMPLATE = TEXTS["template"].replace("也要转人工（P-SVC-04）。", "也要直接转人工，不先追问细节（P-SVC-04）。")


def test_a_good_change_is_screened_evaluated_and_accepted(split):
    directory, by_id = split
    calls = []
    client = FakeClient({
        "diagnoser": [{"findings": [{"cluster": 0, "root_cause": "转人工前先追问", "prompt_area": "template", "fix_idea": "第 5 条写明直接转"}]}],
        "proposer": [{"rationale": "第 5 条写明直接转人工", "targets": [0], "changes": [{"field": "template", "text": NEW_TEMPLATE}]}],
        "critic": [{"verdict": "approve", "issues": []}],
    })
    settings = Settings(db="shop.db", dev=str(directory / "dev.json"), holdout=str(directory / "holdout.json"), out=str(directory / "run"),
                        agent_args=[], trials=2, rounds=3, patience=1, budget_usd=100, agent_price=(0.1, 0.4))
    state = Loop(settings, ClaudeRoles(client=client), runner=fake_runner(by_id, calls), log=lambda m: None).run(candidates_per_round=1)
    assert (state["dev_pass_k"], state["holdout_pass_k"]) == (1.0, 1.0)
    assert [c["label"] for c in calls] == ["base-dev", "base-holdout", "r1-cand1-screen", "r1-cand1-dev", "r1-cand1-holdout"]
    assert calls[2]["only"] == ["a", "b"] and calls[4]["holdout"] and not calls[3]["holdout"]
    best = yaml.safe_load((directory / "run" / "best.yaml").read_text(encoding="utf-8"))
    assert "base" not in best and "直接转人工" in best["texts"]["template"]
    # 角色们没见过留出集：发给 Claude 的内容里没有留出集场景
    assert not any('"h"' in json.dumps(r["messages"], ensure_ascii=False) or "h 你们卖的" in json.dumps(r["messages"], ensure_ascii=False)
                   for r in client.requests)
    assert client.requests[0]["model"] == "claude-sonnet-5-5" and client.requests[0]["fallbacks"] == "default"
    # 花费：Claude 3 次 × (1000×2 + 100×10)/1e6；被测模型 (2×3 + 2×1 + 2×2 + 2×3 + 2×1) 条 × 0.1 美元
    assert state["claude_usd"] == 0.009 and state["agent_usd"] == pytest.approx(2.0)


def test_a_rejected_review_gets_one_rewrite_then_is_dropped(split):
    directory, by_id = split
    calls = []
    proposal = {"rationale": "照抄", "targets": [0], "changes": [{"field": "rule3", "text": "a 你们卖的是假货我要退一赔三，就转人工"}]}
    client = FakeClient({
        "diagnoser": [{"findings": [{"cluster": 0, "root_cause": "x", "prompt_area": "rule3", "fix_idea": "y"}]}],
        "proposer": [proposal, proposal],
        "critic": [{"verdict": "approve", "issues": []}, {"verdict": "revise", "issues": ["背答案"]}],
    })
    settings = Settings(db="shop.db", dev=str(directory / "dev.json"), holdout=str(directory / "holdout.json"), out=str(directory / "run"),
                        agent_args=[], trials=1, rounds=1, budget_usd=100)
    loop = Loop(settings, ClaudeRoles(client=client), runner=fake_runner(by_id, calls), log=lambda m: None)
    loop.run(candidates_per_round=1)
    assert [c["label"] for c in calls] == ["base-dev", "base-holdout"]  # 没过审查的候选一分钱评测都不花
    assert "抄了场景里的原话" in client.requests[3]["messages"][0]["content"]  # 第二次提议带着代码检查的意见
    assert loop.history[0]["outcome"].startswith("审查没过")


def test_the_budget_stops_before_a_new_round(split):
    directory, by_id = split
    calls = []
    settings = Settings(db="shop.db", dev=str(directory / "dev.json"), holdout=str(directory / "holdout.json"), out=str(directory / "run"),
                        agent_args=[], trials=1, budget_usd=0.1, agent_price=(1.0, 0.0))
    state = Loop(settings, ClaudeRoles(client=FakeClient({})), runner=fake_runner(by_id, calls), log=lambda m: None).run()
    assert state["rounds"] == [] and state["agent_usd"] == 4.0


def test_static_checks_catch_placeholders_ids_copying_and_bloat():
    corpus = ["你们卖的是假货我要退一赔三，不然我就去投诉"]
    assert static_check(TEXTS, [{"field": "rule3", "text": "只办顾客要求的事。"}], corpus) == []
    template = TEXTS["template"].replace("{profile}\n", "")
    assert any("占位符变了" in p for p in static_check(TEXTS, [{"field": "template", "text": template}], corpus))
    assert any("占位符" in p for p in static_check(TEXTS, [{"field": "rule4", "text": "填 {evidence}"}], corpus))
    assert any("订单号" in p for p in static_check(TEXTS, [{"field": "rule3", "text": "比如 SO261003006532"}], corpus))
    assert any("原话" in p for p in static_check(TEXTS, [{"field": "rule3", "text": "顾客说你们卖的是假货我要退一赔三时转人工"}], corpus))
    assert any("超过一半" in p for p in static_check(TEXTS, [{"field": "rule3", "text": "长" * 5000}], corpus))
    assert static_check(TEXTS, [], corpus) == ["没有改任何字段"]


def test_dev_judgement_needs_a_gain_without_regressions_or_more_blocks():
    a, b = _scenario("a", "k", "dev"), _scenario("b", "k", "dev")
    base = [_record(a, True, 1), _record(b, False, 1)]
    assert judge_dev(base, [_record(a, True, 1), _record(b, True, 1)])[0]
    ok, reasons, _ = judge_dev(base, [_record(a, False, 1), _record(b, True, 1)])
    assert not ok and any("回归" in r for r in reasons)
    ok, reasons, _ = judge_dev(base, [_record(a, True, 1), _record(b, True, 1, blocked=[("create_after_sales", "政策不允许")])])
    assert not ok and any("拦下" in r for r in reasons)
    assert not judge_dev(base, [_record(a, True, 1)])[0]  # 少跑了场景


def test_candidates_point_at_their_base_so_the_run_dir_can_move(tmp_path):
    (tmp_path / "r1").mkdir()
    first = write_candidate(tmp_path / "r1" / "c1.yaml", load_prompt().source, "v2+1", [{"field": "rule3", "text": "一"}], "改第三条")
    assert yaml.safe_load(first.read_text(encoding="utf-8"))["base"] == "v2"
    (tmp_path / "r2").mkdir()
    second = write_candidate(tmp_path / "r2" / "c1.yaml", first, "v2+2", [{"field": "rule4", "text": "二"}], "改第四条")
    assert yaml.safe_load(second.read_text(encoding="utf-8"))["base"] == "../r1/c1.yaml"
    moved = tmp_path.parent / (tmp_path.name + "-moved")
    tmp_path.rename(moved)
    texts = load_prompt(str(moved / "r2" / "c1.yaml")).texts
    assert (texts["rule3"], texts["rule4"]) == ("一", "二")
