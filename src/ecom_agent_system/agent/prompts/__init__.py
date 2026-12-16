"""售后 agent 系统提示词的版本：措辞放在这个目录的 YAML 里，代码只负责填占位符。

提示词是 harness 里唯一按评测结果改的部分（政策引擎、关卡、评分和场景都不在这里），所以单独放、带版本号：
一个版本文件可以用 base 继承另一个，只写要改的字段；运行记录里记版本号和展开后全文的指纹，改了哪个字都看得出来。

    load_prompt()              # 当前版本（v2）
    load_prompt(legacy=True)   # 旧版第 3、4 条（v1），--legacy-harness 用
    load_prompt("v1")          # 按名字找这个目录下的 v1.yaml
    load_prompt("runs/x.yaml") # 也可以给文件路径
"""

from __future__ import annotations

import hashlib
import json
import string
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import yaml

PROMPTS_DIR = Path(__file__).resolve().parent
DEFAULT = "v2"
LEGACY = "v1"
FIELDS = ("template", "role_cs", "role_both", "shopping_rule", "shopping_rule_with_shopper", "rule3", "rule4", "law_with_kb",
          "law_without_kb", "law_with_advisor")
# template 里允许的占位符；代码按这些名字填，多出来的名字在加载时就报错，不等到跑对话才发现
PLACEHOLDERS = {"role", "now", "name", "tier", "profile", "lookup", "rule3", "rule4", "auto_limit", "escalate", "law", "shopping"}


@dataclass(frozen=True)
class PromptSet:
    id: str
    texts: dict
    description: str = ""
    base: str = ""
    source: str = ""

    @property
    def sha(self):
        """展开 base 之后全部字段的指纹（12 位）。只看文字，不看文件名和注释。"""
        canonical = json.dumps({key: self.texts[key] for key in FIELDS}, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]

    def describe(self):
        """记进每条运行记录的那一份。"""
        return {"id": self.id, "sha": self.sha}


def _path(spec, relative_to=None):
    """名字（v2）找这个目录下的文件；带后缀或斜杠的当路径，相对路径从 relative_to（base 所在文件的目录）算起。"""
    spec = str(spec)
    if Path(spec).suffix in (".yaml", ".yml") or "/" in spec or "\\" in spec:
        candidate = Path(spec)
        if not candidate.is_absolute() and relative_to is not None:
            candidate = relative_to / candidate
        return candidate.resolve()
    return PROMPTS_DIR / f"{spec}.yaml"


def _load(path, seen):
    if path in seen:
        raise ValueError(f"提示词的 base 循环引用：{' → '.join(str(p) for p in [*seen, path])}")
    if not path.exists():
        raise FileNotFoundError(f"找不到提示词文件 {path}；内置的有 {available()}")
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    unknown = set(data) - {"id", "base", "description", "texts"}
    if unknown:
        raise ValueError(f"{path} 里有不认识的键 {sorted(unknown)}")
    texts = data.get("texts") or {}
    stray = set(texts) - set(FIELDS)
    if stray:
        raise ValueError(f"{path} 的 texts 里有不认识的字段 {sorted(stray)}；可以写的是 {list(FIELDS)}")
    if not all(isinstance(value, str) for value in texts.values()):
        raise ValueError(f"{path} 的 texts 每个字段都要是字符串")
    if data.get("base"):
        merged = {**_load(_path(data["base"], relative_to=path.parent), [*seen, path]), **texts}
    else:
        merged = dict(texts)
    return merged


def _check(texts, path):
    missing = [key for key in FIELDS if key not in texts]
    if missing:
        raise ValueError(f"{path} 展开后缺字段 {missing}")
    try:
        names = {name for _, name, _, _ in string.Formatter().parse(texts["template"]) if name is not None}
    except ValueError as error:
        raise ValueError(f"{path} 的 template 花括号不配对：{error}") from None
    extra = names - PLACEHOLDERS
    if extra:
        raise ValueError(f"{path} 的 template 用了不认识的占位符 {sorted(extra)}；可以用的是 {sorted(PLACEHOLDERS)}")


def load_prompt(spec=None, *, legacy=False):
    """按名字或路径加载一版提示词；spec 为空时用当前版本，legacy=True 时用旧版。文件改了会重新读。"""
    path = _path(spec if spec else (LEGACY if legacy else DEFAULT))
    if not path.exists():
        raise FileNotFoundError(f"找不到提示词文件 {path}；内置的有 {available()}")
    return _cached(path, path.stat().st_mtime_ns)


@lru_cache(maxsize=64)
def _cached(path, _mtime):
    texts = _load(path, [])
    _check(texts, path)
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return PromptSet(id=str(data.get("id") or path.stem), texts=texts, description=data.get("description", ""),
                     base=str(data.get("base") or ""), source=str(path))


def available():
    """这个目录里内置的版本名。"""
    return sorted(path.stem for path in PROMPTS_DIR.glob("*.yaml"))
