import json

import pytest

from ecom_agent_system.agent.cli import main
from ecom_agent_system.agent.flywheel import export_sft, harvest
from ecom_agent_system.agent.split import check_split, split_scenarios, without_holdout, write_split


def _scenarios(kinds=(("a", 8), ("b", 8), ("c", 1))):
    return [{"scenario_id": f"{kind}-{i}", "kind": kind, "opening": "在吗", "follow_ups": [], "expected": {}}
            for kind, count in kinds for i in range(count)]


def test_each_kind_gives_a_quarter_to_the_holdout_and_keeps_singletons_in_dev():
    dev, holdout = split_scenarios(_scenarios())
    assert sorted(s["scenario_id"][0] for s in holdout) == ["a", "a", "b", "b"]
    assert len(dev) == 13 and "c-0" in {s["scenario_id"] for s in dev}
    assert {s["split"] for s in dev} == {"dev"} and {s["split"] for s in holdout} == {"holdout"}
    # 同样的输入切出来一样；换种子换一批
    assert split_scenarios(_scenarios())[1] == holdout
    assert split_scenarios(_scenarios(), seed=1)[1] != holdout


def test_the_split_refuses_duplicates_and_already_split_files():
    with pytest.raises(ValueError, match="重复"):
        split_scenarios(_scenarios() + _scenarios(kinds=(("a", 1),)))
    dev, _ = split_scenarios(_scenarios())
    with pytest.raises(ValueError, match="已经切过"):
        split_scenarios(dev)


def test_a_frozen_split_notices_edits_and_a_changed_source(tmp_path):
    source = tmp_path / "scenarios.json"
    source.write_text(json.dumps(_scenarios(), ensure_ascii=False), encoding="utf-8")
    write_split(source, tmp_path / "rsi")
    assert check_split(tmp_path / "rsi", source=source) == []
    with pytest.raises(FileExistsError):
        write_split(source, tmp_path / "rsi")

    holdout_path = tmp_path / "rsi" / "holdout.json"
    holdout = json.loads(holdout_path.read_text(encoding="utf-8"))
    holdout[0]["opening"] = "偷偷改了台词"
    holdout_path.write_text(json.dumps(holdout, ensure_ascii=False), encoding="utf-8")
    assert any("被改过" in problem for problem in check_split(tmp_path / "rsi"))

    source.write_text(json.dumps(_scenarios(kinds=(("a", 9),)), ensure_ascii=False), encoding="utf-8")
    assert any("来源" in problem for problem in check_split(tmp_path / "rsi", source=source))


def _record(scenario, passed=True):
    return {"scenario": scenario, "session": scenario["scenario_id"], "customer": "llm", "ended": "customer_done",
            "messages": [{"role": "user", "content": "换个说法"}], "grade": {"passed": passed}}


def test_holdout_records_never_flow_back_into_scenarios_or_training_data():
    dev, holdout = split_scenarios(_scenarios())
    records = [_record(dev[0]), _record(holdout[0]), _record(holdout[1], passed=False)]
    assert [s["scenario_id"] for s in harvest(records)] == [f"{dev[0]['scenario_id']}-harvest"]
    assert harvest(records, failed_only=True) == []
    assert [e["scenario_id"] for e in export_sft(records, include_failed=True)] == [dev[0]["scenario_id"]]
    kept, skipped = without_holdout(records)
    assert (len(kept), skipped) == (1, 2)


def test_running_the_holdout_needs_an_explicit_flag(tmp_path, capsys):
    source = tmp_path / "scenarios.json"
    source.write_text(json.dumps(_scenarios(), ensure_ascii=False), encoding="utf-8")
    main(["split", "--scenarios", str(source), "--dir", str(tmp_path / "rsi")])
    with pytest.raises(SystemExit, match="留出集"):
        main(["aftersales", "--db", str(tmp_path / "none.db"), "--scenarios", str(tmp_path / "rsi" / "holdout.json"),
              "--out", str(tmp_path / "o.jsonl"), "--baseline", "silent", "--no-kb"])
    assert not (tmp_path / "rsi" / "holdout-uses.jsonl").exists()
    with pytest.raises(SystemExit) as exit_code:
        main(["split", "--check", "--dir", str(tmp_path / "rsi"), "--scenarios", str(source)])
    assert exit_code.value.code == 0
