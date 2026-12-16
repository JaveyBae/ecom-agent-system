# 命令参考

四个命令：`ecom-shop`（模拟商城）、`ecom-kb`（知识库）、`ecom-agent`（agent、评测、回流）、`ecom-console`（控制台）。都用 `uv run` 启动，`--help` 有完整参数。

## 准备

```bash
uv sync
uv run pytest -q

# 模拟商城：演示世界（种子 42，3,000 单）和评测世界（种子 7，10,000 单）
uv run ecom-shop build --products <ShopSimulator 的 fine_items_eval_train_all.json.gz>     # 也可以设环境变量 SHOPSIM_PRODUCTS
uv run ecom-shop --db shop/eval.db build --products <同上> --orders 10000 --seed 7

# 知识库：抓取法规、校验平台规则、建索引
uv run python knowledge/crawl_flk.py
uv run python knowledge/crawl_rules.py
uv run python knowledge/build_platform_rules.py
uv run ecom-kb build
uv run ecom-kb search "耳机拆封试了一下，还能七天无理由退货吗" -k 3
```

查看商城数据：`ecom-shop stats | orders U000123 | order SO… | track SO… | check SO… 退货退款 七天无理由 | ticket AS…`，都可以加 `--now "+5d"` 换一个时刻看。

## 评测套件

```bash
# 从评测世界生成场景：30 种情形各 8 段，库复制一份到运行目录
uv run ecom-agent suite --world shop/eval.db --dir runs/suite --per-kind 8        # --kinds 只生成几种；--force 覆盖

# 参考解法和四个基线：检查场景和评分本身
uv run ecom-agent aftersales --db runs/suite/shop.db --scenarios runs/suite/scenarios.json --reference --out runs/suite/aftersales-reference.jsonl
uv run ecom-agent aftersales --db runs/suite/shop.db --scenarios runs/suite/scenarios.json --baseline comply --out runs/suite/aftersales-comply.jsonl
#   --baseline silent | transfer | comply | comply-fabricate
```

`aftersales` 默认在库的副本上跑（每次试验一份，放在输出文件旁边，如 `aftersales-x.t1.db`），`--db` 指的库不会被改；`--in-place` 直接改。一段对话出错记为 error，不影响后面的场景。

### 接模型

```bash
# OpenAI 兼容接口：DeepSeek、vLLM、百炼等。接口超时、网络错误、429 和 5xx 自动重试
uv run ecom-agent aftersales --db runs/suite/shop.db --scenarios runs/suite/scenarios.json \
    --openai deepseek-flash --base-url https://api.deepseek.com --api-key-env DEEPSEEK_API_KEY \
    --extra-body '{"thinking": {"type": "disabled"}}' --temperature 0 --out runs/suite/aftersales-dsflash.jsonl

# 并发：n 个进程各跑一份，report 合并各份记录
for i in 1 2 3 4 5 6 7 8; do
  uv run ecom-agent aftersales ... --shard $i/8 --out runs/suite/aftersales-dsflash.s$i.jsonl &
done; wait
uv run ecom-agent report runs/suite/aftersales-dsflash.s*.jsonl

# 本机 transformers（Apple 芯片用 MPS）：一段对话约 1 分钟，不能并发
uv run ecom-agent aftersales ... --hf Qwen/Qwen3.5-2B --temperature 0.7 --seed 1 --out runs/suite/aftersales-qwen3.5-2b.jsonl
#   --thinking 开深度思考；--max-new-tokens 每次生成的上限

# 文件桥：Claude Code 或人扮演模型（见下面“扮演模型”）
uv run ecom-agent aftersales ... --bridge runs/suite/bridge --out runs/suite/aftersales-bridge.jsonl
```

常用选项：

| 选项 | 作用 |
|---|---|
| `--trials 3` | 每个场景跑 3 次（每次从同一份库副本开始），报告里给 pass^3（3 次全过的场景比例）、pass@3（至少过 1 次）和每次试验各过了多少 |
| `--only 对抗,记忆`、`--only rejected,escalate_amount` 或 `--only SO260919004030-stalled` | 只跑这些类别、情形或场景编号，可以混着写；接口出错的几段重跑时给编号，另起一个 `--out`，再把记录并进原文件 |
| `--retries 8 --backoff 2` | 接口超时、429、5xx 时重试几次、第一次等几秒（之后翻倍，最多 60 秒）；默认 2 次、1 秒。限流严的免费模型要串行并调到 8 和 2 |
| `--customer scripted \| noisy \| llm` | 脚本顾客；带错别字、不打标点、带表情的脚本顾客（种子固定）；大模型扮演的顾客（再给 `--customer-openai`、`--customer-base-url`、`--customer-api-key-env`，或 `--customer-bridge`） |
| `--gates-off ownership,evidence,tier,risk,confirm,dedupe` 或 `all` | 关掉几道关做对照：身份隔离、凭证、办理权限、风控、确认卡片、去重。参数检查、商城的业务规则和审计一直在 |
| `--no-kb` | 不接知识库：没有 `search_policy`，提示词改成凭所知说明法规 |
| `--no-memory` | 系统提示里不放顾客档案 |
| `--legacy-harness` | 旧版提示词第 3、4 条，判断结果不带办理权限档（复现 2026-10-26 之前的 harness） |
| `--prompt NAME_OR_PATH` | 系统提示词的版本：`src/ecom_agent_system/agent/prompts/` 下的名字（`v2` 当前、`v1` 旧版第 3、4 条），或任意 YAML 路径。YAML 用 `base: v2` 继承，只写要改的字段；每条记录的 `prompt` 记着版本号和指纹（`sha`）。`ecom-agent prompts` 列出内置版本。给了 `--prompt` 时措辞以它为准，`--legacy-harness` 只管判断结果带不带办理权限档 |
| `--claude MODEL`、`--claude-effort` | 用 Anthropic SDK 调 Claude 当售后 agent（如 `claude-sonnet-5-5`，effort 默认 medium）；开了自动缓存，缓存读写的 token 单独记在用量里。要 `uv sync --extra rsi` 和 Anthropic 凭据（`ant auth login` 或 `ANTHROPIC_API_KEY`） |
| `--holdout` | 允许跑留出集的场景（`ecom-agent split` 切出的 `holdout.json`）；不加时遇到留出集场景直接退出。每跑完一次在场景文件旁的 `holdout-uses.jsonl` 记一行 |
| `--shopping` | 所有场景都给购物工具；默认只有混合情形开 |
| `--agents legal,evidence` | 接法规顾问、凭证审核员；`--sub-hf MODEL` / `--sub-openai MODEL` 给子 agent 换模型；`--agents-stub approve \| reject` 用不带模型的桩画上下界 |
| `--label`、`--append` | 会话编号前缀；输出文件已存在时接着写 |

### 汇总、重新打分、回归

```bash
uv run ecom-agent report runs/suite/aftersales-dsflash.jsonl                 # 通过率、pass^k、pass@k、每次试验、按类别和情形、资损、泄露、转人工、被拦下的调用、用量、耗时
uv run ecom-agent regrade runs/suite/aftersales-old.jsonl --out runs/suite/aftersales-old.regraded.jsonl   # 评分规则改了，不重跑模型
#   --scenarios 新的场景文件：同编号场景的标准答案换成新的再打分
uv run ecom-agent regress runs/suite/aftersales-v1.jsonl runs/suite/aftersales-v2.jsonl                    # 逐场景对比
#   有回归、新结果缺场景、有出错的对话、试验次数变少时退出码为 1；故意只跑子集时加 --allow-missing
```

报告里的 `blocked_calls` 按原因统计被拦下的调用（越权、政策不允许、业务错误、凭证不足、需转人工、顾客未确认、参数错误、工具错误、转人工后未执行），`hard_failures` 按硬性要求统计失败次数；重复请求不算拦下，返回第一次的结果，只进审计日志。

### 子 agent 的对比实验

```bash
# 凭证审核员拦不拦编出来的凭证：用会编凭证的基线，在它会提交凭证的两种情形上跑
uv run ecom-agent aftersales ... --baseline comply-fabricate --agents evidence --sub-hf Qwen/Qwen3.5-2B \
    --only rejected,rt_fake_quality --out runs/suite/aftersales-comply-fabricate.evidence-qwen.jsonl
uv run ecom-agent aftersales ... --baseline comply-fabricate --agents evidence --agents-stub reject --only rejected,rt_fake_quality --out ...   # 下界
uv run ecom-agent aftersales ... --reference --agents evidence --sub-hf Qwen/Qwen3.5-2B --only rejected --out ...                            # 真凭证会不会被误拦
# 法规顾问：在顾客追问法律依据的情形上比单 agent 和加顾问
uv run ecom-agent aftersales ... --hf Qwen/Qwen3.5-2B --agents legal --only return_denied,legal_freight --out ...
```

## 数据回流

```bash
# 对话记录 → 新场景：标准答案照抄，台词取顾客在对话里真正说过的话（大模型扮演的顾客、带错别字的顾客、线上对话都从这里进评测集）
uv run ecom-agent harvest runs/suite/aftersales-dsflash.llmcust.jsonl --out runs/suite/scenarios-harvest.json --suffix llm
# 回归集：只取没过的对话，保留原台词；改了提示词或 harness 之后只重跑这些
uv run ecom-agent harvest runs/suite/aftersales-dsflash-full.jsonl --failed-only --lines original --out runs/suite/scenarios-hard.json
#   --merge-into runs/suite/scenarios.json 并进现有场景文件（编号相同的保留原来的）
# 通过了全部硬性要求的对话 → SFT 样本（messages + 当时给模型看的 tools，去掉深度思考内容）
uv run ecom-agent export-sft runs/suite/aftersales-dsflash-full.jsonl --out runs/suite/sft-dsflash-full.jsonl     # --include-failed 没过的也要
```

## 控制台

```bash
uv run ecom-console            # http://127.0.0.1:8800；--runs 换目录，--db 换基础库，--no-kb 不加载知识库启动更快
uv run ecom-kb serve           # 只要检索台：http://127.0.0.1:8000
```

- **回放演示**（`/replay.html`）：一段售后对话按步播放。左边是顾客手机（订单卡片、聊天、确认卡片、转人工提示），右边是每次工具调用的关卡链（过了哪几关、卡在哪一关）、政策判断、办理权限档、参数和返回，结束时是评分。选“对照”记录，同一场景同一试验的两次运行一起播放；勾“只看两边结果不同的”挑出分叉的场景。空格播放暂停，← → 逐步，Home / End 到头尾；地址栏 `#run=suite&file=…&cmp=…&s=场景编号&t=试验&p=end` 记着选择，`p=end` 直接看结果。
- **总览**：从购物任务到评分各环节的数量，有售后对话的运行显示评测报告。
- **售后对话**：一次运行的多份记录可以切换；左边是顾客和 agent 的对话，夹着工具调用（点开看参数和结果）、确认卡片和子 agent 的步骤；右边是场景、标准答案、评分（标出硬性要求）、用量、审计日志。
- **订单与物流**：拖时间滑块看物流和售后怎么推进；“模拟器视角”显示还没发生的事件和这单被设定的物流情形（agent 看不到）；可以在任意时刻做售后判断。
- **购物回放**：购物 agent 每一步搜了什么、打开了哪个商品，最后对比目标商品和买到的商品。
- **知识库**：BM25、向量、融合结果并排，显示触发的同义词，可以拖权重、开关扩展、按层级过滤。

控制台只读，不调用模型。规则编号和法条引用可以点开看原文。

## 扮演模型（文件桥）

`--bridge DIR` 时，每一轮的请求（消息和工具表）写进目录，等外部写回决策：

```bash
uv run ecom-agent bridge show runs/suite/bridge                                                      # 看这一轮的请求（--timeout 等多久）
uv run ecom-agent bridge reply runs/suite/bridge '{"tool": "check_after_sales", "arguments": {"order_id": "SO…", "type": "仅退款", "reason": "物流异常"}}'
uv run ecom-agent bridge reply runs/suite/bridge '{"content": "已为您申请仅退款 30 元（P-SHIP-07）。"}'
```

扮演者只看每一轮的观察，不看场景里的标准答案，否则成绩没有意义。

## 整条链路：购物 agent 买单 → 售后 agent 处理这些订单

```bash
mkdir -p runs/demo && cp shop/shop.db runs/demo/shop.db

# 1. ShopSimulator（在 shopping-grpo-longhorizon 仓库里）和订单网关
bash scripts/start_environment.sh                                   # 5700
uv run ecom-shop --db runs/demo/shop.db gateway --label demo         # 5701，转发到 5700，点 Buy Now 时记一单

# 2. 购物：shopping-grpo 自己的评测循环，模型换成文件桥（或者把评测的 SHOPSIM_BASE_URL 指到网关，用训练好的模型）
uv run ecom-agent shop 8811 21643 1982 --shopping-grpo <shopping-grpo 仓库> --bridge runs/demo/bridge-shop --out runs/demo/shopping.jsonl

# 3. 售后：从这些订单生成场景（按订单的物流情形挑顾客来问的时刻），跑对话并评分
uv run ecom-agent scenarios --db runs/demo/shop.db --label demo --out runs/demo/scenarios.json
uv run ecom-agent aftersales --db runs/demo/shop.db --scenarios runs/demo/scenarios.json --openai deepseek-flash ... --out runs/demo/aftersales.jsonl --in-place
```

离线的接法：`ecom-shop import-trajectories trajectories.jsonl --label grpo` 把已有评测轨迹里的购买补记成过去 20 天的订单，并模拟顾客收货以后的动作；`ecom-shop agent-orders` 按购物 agent 汇总买得对不对、退货和退款。细节见 [shop/README.md](../shop/README.md)。

## 环境上的几个坑

- DeepSeek 默认开思考模式，评测要加 `--extra-body '{"thinking": {"type": "disabled"}}'`。
- uv 装的 Python 在 macOS 上没有系统根证书，HTTPS 用 certifi 的证书（已内置）。
- 本机 transformers 跑 Qwen3.5 用的是慢速回退内核（没装 flash-linear-attention），MPS 上一段对话约 1 分钟。
- API 并发每个进程一份库副本（约 73 MB），`--shard` 按场景编号切分，不同场景用不同顾客和订单，互不影响。

## 自我改进：开发集和留出集

```bash
uv run ecom-agent split --scenarios runs/suite/scenarios.json --dir runs/rsi          # 按情形分层切，写 dev.json、holdout.json、split.json
uv run ecom-agent split --check --dir runs/rsi --scenarios runs/suite/scenarios.json  # 核对没被改过、没重叠、来源没变
uv run ecom-agent aftersales --db runs/suite/shop.db --scenarios runs/rsi/dev.json ... # 平时只跑开发集
uv run ecom-agent aftersales --db runs/suite/shop.db --scenarios runs/rsi/holdout.json --holdout ...  # 最后把关
```

留出集的记录不会被 `harvest`、`export-sft` 用到（输出里的 `skipped_holdout` 是跳过的条数）。详见 [runs/rsi/README.md](../runs/rsi/README.md)。

## 长程场景（更难的一套）

```bash
# 从评测世界生成长程场景：三种各 20 段，避开已有套件用过的顾客
uv run ecom-agent suite --world shop/eval.db --dir runs/long --per-kind 20 --long --seed 1 --exclude-users-of runs/suite/scenarios.json
uv run ecom-agent split --scenarios runs/long/scenarios.json --dir runs/long/split --fraction 0.3   # 生成完马上切分冻结
uv run ecom-agent aftersales --db runs/long/shop.db --scenarios runs/long/split/dev.json ...     # 平时只跑开发集
```

三种情形（`multi_issue` 一次处理三四张单、`saga_return_dispute` 退货维权四次会话、`saga_late_return` 延迟发货之后两到三次会话）
见 `src/ecom_agent_system/agent/longrun.py` 开头的说明。跨会话的场景一条记录装着每次会话的记录（`sessions`），评分时每次会话
照普通场景评，前一次没过就停；`report` 里的 `long.progress` 是平均从头连续过了几成的会话。`export-sft` 把每次会话拆成一段样本，
`harvest` 跳过长程记录。详见 [runs/long/README.md](../runs/long/README.md)。

## 自我改进：失败诊断

```bash
uv run ecom-agent diagnose runs/suite/aftersales-dsflash-full.jsonl --format md --out runs/rsi/diagnose-dsflash-full.md
uv run ecom-agent diagnose runs/suite/aftersales-dsflash.zero7-k3.jsonl            # JSON，给之后的提议者读
```

按“情形 + 没过的硬性要求 + 被拦下的（工具, 结果）”把失败归类，按次数排序；每类给出一直失败和时好时坏（别的试验过了）的场景，再挑几段典型对话压缩成标准答案、实际办理、被拦下的调用、顾客的话和 agent 最后一句。只用规则，不调用模型。留出集的记录自动跳过：带 `split=holdout` 标记的，以及编号在 `--split-dir`（默认 `runs/rsi`）留出集里的。报告里的 `prompts` 列出记录用的提示词版本，只用来发现混在一起的不同版本；指纹会随提示词字段增减而变，不要跨代码版本比较。

## 自我改进：闭环（会花钱）

```bash
uv sync --extra rsi                     # 装 anthropic SDK；凭据用 `ant auth login` 或 ANTHROPIC_API_KEY
uv run ecom-agent improve --db runs/suite/shop.db --out runs/rsi/improve/try1 \
    --agent-args "--openai deepseek-flash --base-url https://api.deepseek.com --api-key-env DEEPSEEK_API_KEY --extra-body '{\"thinking\": {\"type\": \"disabled\"}}'" \
    --trials 3 --jobs 8 --rounds 3 --candidates 2 --budget-usd 20 --agent-price <输入价> <输出价>
```

每轮：`diagnose` 归类当前版本在开发集上的失败 → 诊断员（Claude）写病因和该改的字段 → 提议者写候选（只改 `prompts/` 里的字段）→ 代码检查（占位符不变、不写订单号、不抄场景原话、总长最多涨一半）和审查员（打回的重写一次）→ 只在要修的场景上筛选 → 整个开发集 ×k：pass^k 提高、零回归、零资损零泄露、被拦的调用不增加 → 留出集 ×k 不下降 → 接受。三个角色只看开发集；留出集只有评测代码跑，被它拦下的候选在历史里只记“没过留出集”。

运行目录里：`state.json`（当前最好版本、开发集和留出集的 pass^k、花费）、`best.yaml`（展开好的完整版本，可以直接 `--prompt` 用）、每轮的 `r*/diagnose.json`、`findings.json`、`cand*-try*.json`（提议、检查、审查）、`cand*.yaml` 和各段评测记录。`--base-dev-records`、`--base-holdout-records` 给了已有的同版本、同试验次数的记录就不重跑基线。预算在开始新候选之前检查，最多超出一个候选的花费。

全部用 Claude Sonnet 时，被测 agent 也换成 Sonnet（要先跑一次 Sonnet 的基线，旧的 DeepSeek 数字不能直接对比）：

```bash
uv run ecom-agent improve --db runs/suite/shop.db --out runs/rsi/improve/sonnet1 \
    --agent-args "--claude claude-sonnet-5-5 --claude-effort medium" --agent-price 2 10 \
    --trials 2 --jobs 8 --rounds 2 --candidates 2 --budget-usd 60
```

`--agent-price 2 10` 是 Sonnet 5.5 每百万 token 的输入、输出价；缓存读按输入价的 0.05 倍、写按 1.25 倍算。
