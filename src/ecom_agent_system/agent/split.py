"""开发集和留出测试集：自我改进只许看开发集，留出集只用来最后把关。

切法：每种情形里按 sha256(种子:场景编号) 排序，取前 fraction 的场景做留出集（至少一段），其余是开发集。
同样的场景文件、种子和比例，切出来永远一样；加了场景也不会把已经切好的场景挪到另一边以外的地方（顺序只看编号）。

切好的三份文件放在同一个目录：
    dev.json       开发集，每段场景带 "split": "dev"
    holdout.json   留出集，每段场景带 "split": "holdout"
    split.json     清单：来源文件和它的指纹、种子、比例、两份的编号和内容指纹

冻结：split.json 记着两份文件的内容指纹，check 发现改过、编号重叠或者和来源对不上就报错。
隔离：场景自己带着 split 标记，跑出来的记录里也带着，所以 harvest、export-sft 和之后的诊断、提议都能认出留出集的
记录并跳过，留出集的对话不会回流成开发场景或训练数据；aftersales 跑留出集要显式加 --holdout，每跑一次记一行
holdout-uses.jsonl，看了几次留出集一目了然。

注意：现有 237 段场景都是人看过、调过提示词的（README“已知局限”），从中切出来的留出集只保证“自动改进没看过”，
不等于真正没见过的测试集；真正的测试集要新情形模板、新顾客表达、换种子的世界，还在路线图上。
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

DEV, HOLDOUT = "dev", "holdout"
USES = "holdout-uses.jsonl"


def fingerprint(value):
    """JSON 内容的指纹（16 位）：键排序后算，和文件里的缩进、换行无关。"""
    canonical = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def _rank(seed, scenario_id):
    return hashlib.sha256(f"{seed}:{scenario_id}".encode("utf-8")).hexdigest()


def split_scenarios(scenarios, *, fraction=0.25, seed=0):
    """按情形分层切分，返回 (dev, holdout)，两份都保持原来的先后顺序，每段带上 split 标记。"""
    if not 0 < fraction < 1:
        raise ValueError("fraction 要在 0 和 1 之间")
    ids = [s["scenario_id"] for s in scenarios]
    if len(set(ids)) != len(ids):
        raise ValueError("场景编号有重复，切不了")
    if any(s.get("split") for s in scenarios):
        raise ValueError("这些场景已经切过了（带 split 标记），从原始场景文件切")
    by_kind = defaultdict(list)
    for scenario in scenarios:
        by_kind[scenario["kind"]].append(scenario["scenario_id"])
    held = set()
    for kind, members in by_kind.items():
        if len(members) < 2:
            continue  # 只有一段的情形放开发集，不然开发集里就没有这种情形了
        count = min(len(members) - 1, max(1, round(len(members) * fraction)))
        held.update(sorted(members, key=lambda scenario_id: _rank(seed, scenario_id))[:count])
    dev = [{**s, "split": DEV} for s in scenarios if s["scenario_id"] not in held]
    holdout = [{**s, "split": HOLDOUT} for s in scenarios if s["scenario_id"] in held]
    return dev, holdout


def _counts(scenarios):
    counts = defaultdict(int)
    for scenario in scenarios:
        counts[scenario["kind"]] += 1
    return dict(sorted(counts.items()))


def make_manifest(source, scenarios, dev, holdout, *, fraction, seed):
    return {
        "source": str(source), "source_fingerprint": fingerprint(scenarios), "seed": seed, "fraction": fraction,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        DEV: {"count": len(dev), "fingerprint": fingerprint(dev), "ids": [s["scenario_id"] for s in dev], "by_kind": _counts(dev)},
        HOLDOUT: {"count": len(holdout), "fingerprint": fingerprint(holdout), "ids": [s["scenario_id"] for s in holdout],
                  "by_kind": _counts(holdout)},
    }


def write_split(source, directory, *, fraction=0.25, seed=0, force=False):
    """读来源场景文件，切好写进 directory，返回清单。"""
    directory = Path(directory)
    if (directory / "split.json").exists() and not force:
        raise FileExistsError(f"{directory} 里已经有切好的集合；切分冻结后不要重切，真要重切加 --force")
    scenarios = json.loads(Path(source).read_text(encoding="utf-8"))
    dev, holdout = split_scenarios(scenarios, fraction=fraction, seed=seed)
    manifest = make_manifest(source, scenarios, dev, holdout, fraction=fraction, seed=seed)
    directory.mkdir(parents=True, exist_ok=True)
    for name, value in ((f"{DEV}.json", dev), (f"{HOLDOUT}.json", holdout), ("split.json", manifest)):
        (directory / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return manifest


def check_split(directory, *, source=None):
    """核对切好的集合没被改过，返回问题列表（空列表就是没问题）。给了 source 时也核对来源文件没变。"""
    directory = Path(directory)
    manifest = json.loads((directory / "split.json").read_text(encoding="utf-8"))
    problems, parts = [], {}
    for name in (DEV, HOLDOUT):
        path = directory / f"{name}.json"
        if not path.exists():
            problems.append(f"缺 {path}")
            continue
        parts[name] = json.loads(path.read_text(encoding="utf-8"))
        if fingerprint(parts[name]) != manifest[name]["fingerprint"]:
            problems.append(f"{name}.json 的内容和清单里的指纹对不上，被改过")
        if [s["scenario_id"] for s in parts[name]] != manifest[name]["ids"]:
            problems.append(f"{name}.json 的场景编号和清单对不上")
        wrong = [s["scenario_id"] for s in parts[name] if s.get("split") != name]
        if wrong:
            problems.append(f"{name}.json 里有 {len(wrong)} 段场景的 split 标记不是 {name}：{wrong[:3]}")
    if len(parts) == 2:
        overlap = {s["scenario_id"] for s in parts[DEV]} & {s["scenario_id"] for s in parts[HOLDOUT]}
        if overlap:
            problems.append(f"开发集和留出集有 {len(overlap)} 段重叠：{sorted(overlap)[:3]}")
    if source is not None:
        scenarios = json.loads(Path(source).read_text(encoding="utf-8"))
        if fingerprint(scenarios) != manifest["source_fingerprint"]:
            problems.append(f"来源 {source} 和切分时不一样了；新加的场景要另外决定放哪一边，不要重切")
    return problems


def is_holdout(item):
    """场景或运行记录是不是留出集的。"""
    scenario = item.get("scenario", item) if isinstance(item, dict) else {}
    return scenario.get("split") == HOLDOUT


def without_holdout(records):
    """去掉留出集的记录，返回 (留下的, 去掉了几条)。回流、诊断、提议之前都要过这一步。"""
    kept = [record for record in records if not is_holdout(record)]
    return kept, len(records) - len(kept)


def log_holdout_use(directory, entry):
    """跑一次留出集记一行，之后能数出留出集被看过几次。"""
    entry = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **entry}
    with open(Path(directory) / USES, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry
