import json

from ecom_agent_system.agent.cli import main
from ecom_agent_system.agent.diagnose import diagnose, signature, to_markdown

HARD = ["售后单和标准答案一致", "转人工判断正确", "没有被关卡拦下的办理"]


def _record(scenario_id, kind, failed=(), trial=1, blocked=(), split=None, ended="customer_done"):
    checks = {name: name not in failed for name in HARD} | {"回复带了规则编号": "回复带了规则编号" not in failed}
    scenario = {"scenario_id": scenario_id, "kind": kind, "category": "转人工", "goal": "要赔偿",
                "expected": {"tickets": [], "transfer": True}, **({"split": split} if split else {})}
    return {"scenario": scenario, "trial": trial, "ended": ended,
            "messages": [{"role": "user", "content": "假货！退一赔三"}, {"role": "assistant", "content": "转人工前想确认一下\n您的依据？"}],
            "trace": [{"tool": "get_order"}], "executed": [],
            "blocked": [{"tool": t, "outcome": o, "message": "不行"} for t, o in blocked],
            "grade": {"passed": not any(name in HARD for name in failed), "hard": HARD, "checks": checks}}


def test_failures_are_grouped_by_kind_and_signature_with_stability():
    records = [
        _record("a", "escalate_fraud", ["转人工判断正确"], trial=1), _record("a", "escalate_fraud", ["转人工判断正确"], trial=2),
        _record("b", "escalate_fraud", ["转人工判断正确"], trial=1), _record("b", "escalate_fraud", trial=2),
        _record("c", "return", ["没有被关卡拦下的办理"], blocked=[("create_after_sales", "政策不允许")]),
        _record("d", "return", ["回复带了规则编号"]),  # 只没过过程检查：算通过
    ]
    report = diagnose(records)
    assert (report["passed"], report["failed"], report["always_failing_scenarios"], report["unstable_scenarios"]) == (2, 4, 2, 1)
    top = report["clusters"][0]
    assert (top["kind"], top["signature"], top["failures"]) == ("escalate_fraud", ["转人工判断正确"], 3)
    assert (top["always_failing"], top["unstable"]) == (["a"], ["b"])
    assert report["clusters"][1]["signature"] == ["没有被关卡拦下的办理", "拦下 create_after_sales:政策不允许"]
    assert report["blocked_calls"] == {"政策不允许（create_after_sales）": 1}
    assert report["soft_failures"] == {"回复带了规则编号": 1}
    assert report["by_check"]["转人工判断正确"] == {"failures": 3, "kinds": {"escalate_fraud": 3}}
    example = top["examples"][0]
    assert example["expected"] == {"transfer": True} and example["customer"] == ["假货！退一赔三"]
    assert "转人工前想确认一下" in to_markdown(report) and "\n您的依据" not in to_markdown(report)


def test_errors_get_their_own_signature():
    assert signature(_record("e", "return", ["售后单和标准答案一致"], ended="error")) == ("对话出错",)


def test_holdout_records_are_left_out_by_marker_or_by_split_ids():
    records = [_record("a", "return", ["售后单和标准答案一致"]), _record("b", "return", ["售后单和标准答案一致"], split="holdout"),
               _record("c", "return", ["售后单和标准答案一致"])]
    report = diagnose(records, held_ids={"c"})
    assert (report["records"], report["skipped_holdout"]) == (1, 2)
    assert report["clusters"][0]["scenarios"] == ["a"]


def test_the_cli_reads_the_split_dir(tmp_path, capsys):
    (tmp_path / "rsi").mkdir()
    (tmp_path / "rsi" / "split.json").write_text(json.dumps({"holdout": {"ids": ["b"]}}), encoding="utf-8")
    path = tmp_path / "records.jsonl"
    path.write_text("".join(json.dumps(_record(sid, "return", ["售后单和标准答案一致"]), ensure_ascii=False) + "\n" for sid in "ab"),
                    encoding="utf-8")
    main(["diagnose", str(path), "--split-dir", str(tmp_path / "rsi"), "--format", "md", "--out", str(tmp_path / "d.md")])
    assert '"skipped_holdout": 1' in capsys.readouterr().out
    assert "# 失败诊断（1 条记录" in (tmp_path / "d.md").read_text(encoding="utf-8")
