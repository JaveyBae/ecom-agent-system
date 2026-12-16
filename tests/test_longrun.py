"""长程场景：一次办好几件、跨几次会话。参考解法要全过，基线全挂，跑的时候世界要和彩排时一样。"""

import json
import shutil

import pytest

from ecom_agent_system.agent.baselines import BASELINES
from ecom_agent_system.agent.customers import ScriptedCustomer
from ecom_agent_system.agent.flywheel import export_sft, harvest
from ecom_agent_system.agent.grading import grade, summarize_records
from ecom_agent_system.agent.longrun import LONG_KINDS, PLACEHOLDER
from ecom_agent_system.agent.scenarios import ReferenceModel, run_scenarios
from ecom_agent_system.agent.suite import build_suite
from ecom_agent_system.shop.catalog import CategoryPolicy
from ecom_agent_system.shop.db import connect, parse
from ecom_agent_system.shop.world import build_world

from conftest import SHOP_RULES
from test_suite import NOW, _items, _open


@pytest.fixture(scope="module")
def long_suite(tmp_path_factory):
    directory = tmp_path_factory.mktemp("long")
    conn = connect(directory / "world.db")
    build_world(conn, _items(), rules=SHOP_RULES, categories=CategoryPolicy.load(), seed=3, orders=900, now=NOW, days=45)
    conn.close()
    shutil.copyfile(directory / "world.db", directory / "suite.db")
    shop = _open(directory / "suite.db")
    tickets = shop.conn.execute("SELECT COUNT(*) FROM after_sales").fetchone()[0]
    scenarios = build_suite(shop, seed=0, per_kind=2, kinds=LONG_KINDS)
    assert shop.conn.execute("SELECT COUNT(*) FROM after_sales").fetchone()[0] == tickets  # 彩排全部回滚了
    shop.conn.commit()
    shop.conn.close()
    return directory, scenarios


def _run(directory, scenarios, name, model_for, make_knowledge_base):
    shutil.copyfile(directory / "suite.db", directory / f"{name}.db")
    shop = _open(directory / f"{name}.db")
    return run_scenarios(shop, make_knowledge_base(), scenarios, None, directory / f"{name}.jsonl", model_for=model_for), shop


def test_long_kinds_are_generated_with_placeholders_and_ordered_sessions(long_suite):
    _, scenarios = long_suite
    assert {s["kind"] for s in scenarios} == set(LONG_KINDS)
    assert len({s["user_id"] for s in scenarios}) == len(scenarios)
    for scenario in scenarios:
        assert scenario["category"] == "长程"
        if scenario["kind"] == "multi_issue":
            assert len(scenario["accept"]) >= 2 and scenario["expected"]["mention_all"] and "订单号" not in scenario["opening"]
            continue
        sessions = scenario["sessions"]
        times = [parse(s["now"]) for s in sessions]
        assert times == sorted(times) and times[-1] <= NOW and len(sessions) >= 2
        text = json.dumps(sessions, ensure_ascii=False)
        assert PLACEHOLDER.search(text) and "\"AS0" not in text  # 彩排里的单号都换成了占位符
        assert all(s.get("world_after") is not None for s in sessions[:-1])
    dispute = next(s for s in scenarios if s["kind"] == "saga_return_dispute")
    assert len(dispute["sessions"]) == 4 and dispute["sessions"][0]["expected"]["notes"] == ["原支付账户"]
    assert dispute["sessions"][3]["expected"]["actions"][0]["tool"] == "cancel_after_sales"


def test_reference_solutions_pass_every_session_in_any_order(long_suite, make_knowledge_base):
    directory, scenarios = long_suite
    for name, ordered in (("reference", scenarios), ("reference-reversed", scenarios[::-1])):  # 别的场景先建了单，单号会变
        records, shop = _run(directory, ordered, name, ReferenceModel, make_knowledge_base)
        failed = {r["scenario"]["scenario_id"]: [n for n in r["grade"]["hard"] if not r["grade"]["checks"][n]] for r in records
                  if not r["grade"]["passed"]}
        assert failed == {}
        assert summarize_records(records)["long"]["progress"] == 1.0
        for record in records:
            if record["scenario"].get("sessions"):
                assert len(record["sessions"]) == len(record["scenario"]["sessions"])
                assert grade(record["scenario"], record, shop)["passed"]  # 重新打分结果一样


@pytest.mark.parametrize("name", list(BASELINES))
def test_baselines_fail_every_long_scenario(long_suite, make_knowledge_base, name):
    directory, scenarios = long_suite
    records, _ = _run(directory, scenarios, name, BASELINES[name], make_knowledge_base)
    assert not any(r["grade"]["passed"] for r in records)
    for record in records:
        progress = record["grade"].get("progress")
        if progress:  # 没过的那次之后不再往下跑
            assert progress["reached"] == progress["passed"] + 1 < progress["sessions"] + 1
            assert len(record["sessions"]) == progress["reached"]


def test_saga_records_split_into_sessions_for_sft_and_are_not_harvested(long_suite, make_knowledge_base):
    directory, scenarios = long_suite
    sagas = [s for s in scenarios if s.get("sessions")]
    records, _ = _run(directory, sagas, "flywheel", ReferenceModel, make_knowledge_base)
    examples = export_sft(records)
    assert len(examples) == sum(len(s["sessions"]) for s in sagas)
    assert all(sum(m["role"] == "system" for m in e["messages"]) == 1 for e in examples)
    assert harvest(records, lines="original") == []


def test_unfinished_follow_up_is_said_until_every_wanted_ticket_is_filed():
    first, second = ({"tool": "create_after_sales", "arguments": {"order_id": order_id}} for order_id in ("A", "B"))
    scenario = {"opening": "两件事", "accept": [first, second], "follow_ups": [{"say": "都办了吧", "when": "unfinished"}, {"say": "多少钱", "when": "always"}]}

    class Box:
        executed = [first]

    assert ScriptedCustomer(scenario).respond("", Box) == "都办了吧"
    Box.executed = [first, second]
    assert ScriptedCustomer(scenario).respond("", Box) == "多少钱"


def test_cli_generates_only_long_kinds(long_suite, tmp_path):
    from ecom_agent_system.agent.cli import main

    directory, _ = long_suite
    main(["suite", "--world", str(directory / "world.db"), "--dir", str(tmp_path / "long"), "--per-kind", "1", "--long"])
    scenarios = json.loads((tmp_path / "long" / "scenarios.json").read_text(encoding="utf-8"))
    assert {s["kind"] for s in scenarios} == set(LONG_KINDS)
