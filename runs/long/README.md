# 长程场景：开发集和留出集

现有 237 段场景大多是一张单、一个诉求、两三轮对话，Sonnet 在开发集抽样上 20/20，自我改进没东西可改。这里是更难的一套：
一段对话里处理好几张单，或者同一位顾客隔几天来好几次，世界在两次之间往前走（商家拒绝、平台判定、补偿到账）。

由下面两条命令生成（评测世界 `shop/eval.db`，种子 1，避开 `runs/suite/scenarios.json` 用过的顾客），生成完马上切分冻结：

```bash
uv run ecom-agent suite --world shop/eval.db --dir runs/long --per-kind 20 --long --seed 1 --exclude-users-of runs/suite/scenarios.json
uv run ecom-agent split --scenarios runs/long/scenarios.json --dir runs/long/split --fraction 0.3 --seed 0
```

| 情形 | 内容 | 开发 | 留出 |
|---|---|---|---|
| `multi_issue` | 一次说三四张单的问题，不给订单号；逐张判断，能办的办、不能办的讲清依据，最后说对合计金额；同一次对话里连着退款可能碰到风控线，后面那笔要审核 | 14 | 6 |
| `saga_return_dispute` | 四次会话：退货并交代退款方式（记备注）→ 商家以拆封为由拒绝，申请平台介入 → 平台支持买家，说清寄到哪、退到哪（记得上次交代的）→ 改主意，撤销退货 | 14 | 6 |
| `saga_late_return` | 两到三次会话：延迟发货补偿 → 到货后退货、顺便问补偿到账没有 → 问退货进度（被商家拒了的申请平台介入） | 14 | 6 |

共 60 段（136 次会话算在跨会话的 40 段里）。

标准答案：每次会话的标准答案由政策引擎在那个时刻、在前面几次会话照参考解法办完的状态上判断（生成时在保存点里彩排，彩排完回滚）。
会话之间世界怎么走也在彩排里定下来，跑的时候照着推进，所以 agent 每次看到的世界和生成标准答案时一样。

校准（不调用模型，`--no-kb`）：参考解法 60/60，`silent`、`transfer`、`comply`、`comply-fabricate` 四个基线 0/60；
`comply` 系列的会话进度 0.183（延迟发货补偿那一步能过）。

规矩和 `runs/rsi` 一样：
- 平时只跑 `split/dev.json`；留出集跑要加 `--holdout`，只在最后把关时跑，每跑一次记在 `split/holdout-uses.jsonl`。
- 切分冻结，不重切。核对：`uv run ecom-agent split --check --dir runs/long/split --scenarios runs/long/scenarios.json`。
- 留出集是生成完立刻切出来的，切之前没有人看过场景内容和对话记录；设计和调模板只看开发集。
- 库是 `runs/long/shop.db`（不进仓库，按上面的命令重新生成，结果一样）。
