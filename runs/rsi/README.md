# 自我改进用的开发集和留出集

由 `uv run ecom-agent split --scenarios runs/suite/scenarios.json --dir runs/rsi` 切出（种子 0，每种情形留出 25%，只有一段的情形全放开发集），切好就冻结，不再重切。

| 文件 | 内容 |
|---|---|
| `dev.json` | 开发集 178 段，每段带 `"split": "dev"`；自动改进只看这里的记录 |
| `holdout.json` | 留出集 59 段（29 种情形各 2 段，risk_review 1 段），每段带 `"split": "holdout"` |
| `split.json` | 清单：来源指纹、两份的编号和内容指纹 |
| `holdout-uses.jsonl` | 每跑一次留出集记一行（跑 `aftersales --holdout` 时自动写） |

核对没被改过：`uv run ecom-agent split --check --dir runs/rsi --scenarios runs/suite/scenarios.json`（有问题退出码为 1）。

规矩：
- 留出集的对话不进 `harvest`、`export-sft`，之后的诊断和提议也不读它（看记录里场景的 `split` 标记）。
- 跑留出集要显式加 `--holdout`，只在决定接不接受一个改动时跑。
- 两份共用 `runs/suite/shop.db`，`--db` 不变。

已有记录按这次切分拆开（不是新跑的，是从 `runs/suite/` 里的记录按编号分）：

| 记录 | 开发集 | 留出集 |
|---|---|---|
| 参考解法 | 178 / 178 | 59 / 59 |
| DeepSeek-V4.1-Flash，当前 harness（前 205 段） | 143 / 154（92.9%） | 46 / 51（90.2%） |
| DeepSeek-V4.1-Flash，旧 harness（前 205 段） | 127 / 154（82.5%） | 37 / 51（72.5%） |
| DeepSeek-V4.1-Flash，32 段混合对话 | 24 / 24 | 8 / 8 |

> 局限：这 237 段都是人看过、调过提示词的，留出集只保证“自动改进没看过”。真正没见过的测试集（新情形模板、新顾客表达、换种子的世界）还在路线图上。

## 失败诊断

`diagnose-dsflash-full.md` 是 `uv run ecom-agent diagnose runs/suite/aftersales-dsflash-full.jsonl --format md` 的输出（DeepSeek 当前 harness，开发集 154 段里没过的 11 段，6 类）。最多的一类是欺诈赔偿该直接转人工却先追问细节（4 段），和路线图里“提示词第 5 条”那一项对得上。
