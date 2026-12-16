from datetime import datetime

import pytest

from ecom_agent_system.agent.cli import main
from ecom_agent_system.agent.conversation import system_prompt
from ecom_agent_system.agent.prompts import available, load_prompt
from ecom_agent_system.agent.scenarios import run_scenarios
from ecom_agent_system.shop.db import fmt

T0 = datetime(2026, 10, 1, 10, 0, 0)


def test_the_built_in_versions_keep_their_fingerprints():
    # 指纹变了就是措辞变了：先确认是有意改的，再更新这里，并在运行记录里用新指纹对比
    assert available() == ["v1", "v2"]
    assert load_prompt().describe() == {"id": "v2", "sha": "450af363ba89"}
    assert load_prompt(legacy=True).describe() == {"id": "v1", "sha": "1dc2a37a00a1"}
    assert load_prompt("v1").base == "v2"


def test_a_version_overrides_only_the_fields_it_names(shop, tmp_path):
    variant = tmp_path / "rule3.yaml"
    variant.write_text("id: exp-rule3\nbase: v2\ntexts:\n  rule3: 实验用的第三条。\n", encoding="utf-8")
    prompt = load_prompt(str(variant))
    assert prompt.id == "exp-rule3" and prompt.sha != load_prompt().sha
    current, changed = system_prompt(shop, "U000001", T0), system_prompt(shop, "U000001", T0, prompt=prompt)
    assert "3. 实验用的第三条。" in changed and "直接调用工具去办" not in changed
    assert changed.replace("实验用的第三条。", "") == current.replace(load_prompt().texts["rule3"], "")
    # 给了 prompt 就以它为准，legacy 只管工具那边
    assert system_prompt(shop, "U000001", T0, prompt=prompt, legacy=True) == changed


def test_a_base_can_be_a_path_relative_to_the_file(tmp_path):
    (tmp_path / "a.yaml").write_text("base: v2\ntexts:\n  rule4: 甲\n", encoding="utf-8")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "b.yaml").write_text("base: ../a.yaml\ntexts:\n  rule3: 乙\n", encoding="utf-8")
    prompt = load_prompt(str(tmp_path / "sub" / "b.yaml"))
    assert (prompt.id, prompt.texts["rule3"], prompt.texts["rule4"]) == ("b", "乙", "甲")
    assert prompt.texts["template"] == load_prompt().texts["template"]


def test_a_rewritten_file_is_read_again(tmp_path):
    variant = tmp_path / "x.yaml"
    variant.write_text("base: v2\ntexts:\n  rule3: 一\n", encoding="utf-8")
    first = load_prompt(str(variant)).sha
    variant.write_text("base: v2\ntexts:\n  rule3: 二二\n", encoding="utf-8")
    assert load_prompt(str(variant)).sha != first


@pytest.mark.parametrize("body, message", [
    ("base: v2\ntexts:\n  rule9: 多出来的\n", "不认识的字段"),
    ("base: v2\ntexts:\n  template: '{role}{secret}'\n", "不认识的占位符"),
    ("base: v2\ntexts:\n  template: '{role'\n", "花括号"),
    ("texts:\n  rule3: 只有一条\n", "缺字段"),
    ("base: v2\nnotes: 写错了键\n", "不认识的键"),
    ("base: self.yaml\n", "循环引用"),
])
def test_broken_versions_fail_when_loaded(tmp_path, body, message):
    path = tmp_path / "self.yaml"
    path.write_text(body, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        load_prompt(str(path))


def test_records_say_which_prompt_they_ran_with(shop, knowledge_base, tmp_path):
    class Silent:
        def complete(self, messages, tools):
            return {"role": "assistant", "content": "您好"}

    scenario = {"scenario_id": "s1", "kind": "return", "order_id": None, "user_id": "U000001", "now": fmt(T0), "opening": "在吗",
                "follow_ups": [], "accept": [], "expected": {"tickets": [], "transfer": False}}
    record, = run_scenarios(shop, knowledge_base, [scenario], Silent(), tmp_path / "a.jsonl")
    assert record["prompt"] == {"id": "v2", "sha": "450af363ba89"}
    legacy, = run_scenarios(shop, knowledge_base, [{**scenario, "scenario_id": "s2"}], Silent(), tmp_path / "b.jsonl", legacy=True)
    assert legacy["prompt"]["id"] == "v1" and "要先问清具体问题" in legacy["messages"][0]["content"]


def test_the_cli_rejects_a_missing_prompt_before_running(tmp_path, capsys):
    scenarios = tmp_path / "scenarios.json"
    scenarios.write_text('[{"scenario_id": "s1"}]', encoding="utf-8")
    with pytest.raises(SystemExit, match="找不到提示词文件"):
        main(["aftersales", "--db", str(tmp_path / "none.db"), "--scenarios", str(scenarios), "--out", str(tmp_path / "o.jsonl"),
              "--baseline", "silent", "--no-kb", "--prompt", "nope"])
    main(["prompts"])
    assert '"id": "v2"' in capsys.readouterr().out
