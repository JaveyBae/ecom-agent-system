"""本地商品库上的 ShopSimulator：让训练好的购物 agent 在客服对话里当购物顾问。

shopping-grpo 的购物 agent 是在 ShopSimulator 里训练的：任务编号决定需求原文，模型看到的是
shopping-observation-v2 格式的页面（搜索结果、商品详情、信息子页，末尾是“可点击的按钮”），
动作是 search[...]、click[...]、finish[...]。ShopSimulator 的 reset 只收任务编号，不收自由文本的需求，
所以接进客服对话时，在这边的商品库上按同样的接口和页面格式模拟一个环境：

- reset 返回的 instruction 是客服交过来的需求（“Instruction: ...”），不是 ShopSimulator 的任务；
- 搜索、翻页、打开商品、选规格、信息子页、返回，和 ShopSimulator 的页面一样；
- 点 Buy Now 不下单，只记下选中的商品、规格和价格（purchase），对话结束（done）；下单由客服 agent
  用 buy_now 办，过确认卡片。finish[...] 是放弃购买。

和 ShopSimulator 不同的地方：搜索是按词命中商品名称、属性和类目打分，不是它的检索引擎；商品库没有
描述、卖点和评价，Description 页给商品名称，Features 页给属性，Reviews 为空；售罄的规格不列出来。
接口和 shopping_grpo.environment.client.ShopAgentEnv 一样（reset、step、release），可以直接交给它的
collect_for_task 当 env_factory 用。
"""

from __future__ import annotations

import json
import re

from ecom_agent_system.shop.catalog import variant_price

OBSERVATION_VERSION = "shopping-observation-v2"
PAGE_SIZE = 20
MAX_RESULTS = 200
NAVIGATION = ("back to search", "next >", "< prev", "description", "features", "reviews", "attributes", "buy now")
ACTION = re.compile(r"^(search|click|finish)\[(.*)\]$", re.DOTALL)
SUBPAGES = {"description": "Description", "features": "Features", "reviews": "Reviews"}


def _tokens(text):
    try:
        import jieba

        words = jieba.lcut_for_search(text)
    except ImportError:  # pragma: no cover
        words = text.split()
    return [w.strip().casefold() for w in dict.fromkeys(words) if w.strip() and not re.fullmatch(r"[\W_]+", w.strip())]


def _price_text(low, high):
    if low is None and high is None:
        return ""
    low, high = float(low if low is not None else high), float(high if high is not None else low)
    return str(low) if low == high else f"{low} to {high}"


class Catalog:
    """商品库读进内存，按 asin 查，按词打分搜索。同一个连接只读一次。"""

    _cache = {}

    def __init__(self, conn):
        self.items = {}
        for row in conn.execute("SELECT asin, title, shop_name, category, price_min, price_max, options, attributes FROM products"):
            attributes = [str(a) for a in json.loads(row["attributes"] or "[]") if str(a).strip()]
            self.items[row["asin"]] = {
                "asin": row["asin"], "title": row["title"], "brand": row["shop_name"] or "", "category": row["category"] or "",
                "price_min": row["price_min"], "price_max": row["price_max"], "options": json.loads(row["options"] or "{}"),
                "attributes": attributes,
                "_title": row["title"].casefold(), "_attributes": " ".join(attributes).casefold(), "_category": (row["category"] or "").casefold(),
            }

    @classmethod
    def of(cls, conn):
        catalog = cls._cache.get(id(conn))
        if catalog is None or catalog[0] is not conn:
            catalog = (conn, cls(conn))
            cls._cache[id(conn)] = catalog
        return catalog[1]

    def search(self, query):
        """命中名称的词记 2 分，命中属性、类目的各 1 分；一个词都没命中的不要。分高的在前，同分按 asin。"""
        words = _tokens(query)
        scored = []
        for item in self.items.values():
            score = sum(2 * (w in item["_title"]) + (w in item["_attributes"]) + (w in item["_category"]) for w in words)
            if score:
                scored.append((-score, item["asin"]))
        scored.sort()
        return [asin for _, asin in scored[:MAX_RESULTS]]


class LocalShopEnv:
    """一条购物轨迹用的本地环境。instruction 是需求原文；买下的东西记在 purchase 里，不下单。"""

    def __init__(self, conn, instruction, *, base_url=None):
        self.catalog = Catalog.of(conn)
        self.instruction = instruction
        self.env_idx = None
        self.done = False
        self.purchase = None
        self.finished = None
        self.page = "search_home"
        self.results, self.query, self.result_page = [], "", 1
        self.asin, self.selected, self.subpage = None, {}, None

    # ---------------------------------------------------------------- ShopAgentEnv 的接口
    def reset(self, task_id=0):
        self.env_idx, self.done, self.purchase, self.finished = 0, False, None, None
        self.page, self.results, self.query, self.result_page = "search_home", [], "", 1
        self.asin, self.selected, self.subpage = None, {}, None
        return {"instruction": self.instruction, "env_idx": 0, "idx": task_id, "observation_state": self._state()}

    def step(self, action):
        if self.env_idx is None:
            raise RuntimeError("reset must succeed before step")
        if self.done:
            raise RuntimeError("Environment is already done; release it before reset")
        match = ACTION.match((action or "").strip())
        if not match:
            return self._same("动作格式不对")
        verb, target = match.group(1), match.group(2).strip()
        if verb == "search":
            return self._search(target)
        if verb == "finish":
            self.done, self.finished, self.page = True, target or "no_suitable_product", "terminal"
            return {"instruction": "任务已结束，没有购买。", "done": True, "reward": 0.0}
        return self._click(target)

    def release(self):
        self.env_idx = None
        return {"released": True}

    # ---------------------------------------------------------------- 动作
    def _search(self, query):
        if self.page != "search_home":
            return self._same("当前页面不能搜索")
        self.query, self.results, self.result_page, self.page = query, self.catalog.search(query), 1, "search_results"
        return self._observe()

    def _click(self, target):
        key = target.casefold()
        if key not in {button.casefold() for button in self._buttons()}:
            return self._same(f"当前页面没有“{target}”")
        if key == "back to search":
            self.page, self.asin, self.selected, self.subpage = "search_home", None, {}, None
        elif key == "next >":
            self.result_page += 1
        elif key == "< prev":
            if self.page == "information_subpage":
                self.page, self.subpage = "product_detail", None
            elif self.page == "product_detail":
                self.page, self.asin, self.selected = "search_results", None, {}
            else:
                self.result_page -= 1
        elif key in SUBPAGES:
            self.page, self.subpage = "information_subpage", SUBPAGES[key]
        elif key == "buy now":
            item = self.catalog.items[self.asin]
            self.purchase = {"asin": self.asin, "options": dict(self.selected), "price": self._selected_price(item)}
            self.done, self.page = True, "terminal"
            return {"instruction": "购买已完成。", "done": True, "reward": 0.0, "purchase": dict(self.purchase)}
        elif self.page == "search_results":
            self.asin = next(asin for asin in self._page_asins() if asin.casefold() == key)
            self.page, self.selected = "product_detail", {}
        else:  # 规格选项
            for axis, values in self._options(self.catalog.items[self.asin]).items():
                value = next((v for v in values if v.casefold() == key), None)
                if value is not None:
                    self.selected[axis] = value
                    break
        return self._observe()

    def _same(self, message):
        return {**self._observe(), "message": message}

    def _observe(self):
        return {"done": False, "reward": 0.0, "observation_state": self._state()}

    # ---------------------------------------------------------------- 页面
    def _page_asins(self):
        start = (self.result_page - 1) * PAGE_SIZE
        return self.results[start:start + PAGE_SIZE]

    def _total_pages(self):
        return max(1, -(-len(self.results) // PAGE_SIZE))

    @staticmethod
    def _options(item):
        """有货的规格选项，{规格名: [选项]}。"""
        return {axis: [v["value"] for v in values if v.get("available", True)] for axis, values in item["options"].items()}

    def _selected_price(self, item):
        base = tuple(p for p in (item["price_min"], item["price_max"]) if p is not None)
        return variant_price(item["options"], self.selected, base) if self.selected or not item["options"] else None

    def _buttons(self):
        if self.page == "search_results":
            buttons = ["back to search"]
            if self.result_page > 1:
                buttons.append("< prev")
            if self.result_page < self._total_pages():
                buttons.append("next >")
            return buttons + self._page_asins()
        if self.page == "product_detail":
            item = self.catalog.items[self.asin]
            return ["back to search", "< prev", "description", "features", "reviews", "buy now",
                    *[value for values in self._options(item).values() for value in values]]
        if self.page == "information_subpage":
            return ["back to search", "< prev"]
        return []

    def _summary(self, item, rank=None):
        summary = {"asin": item["asin"], "title": item["title"], "brand": item["brand"], "category": item["category"],
                   "price": _price_text(item["price_min"], item["price_max"]), "key_attributes": item["attributes"][:10]}
        if rank is not None:
            summary["rank"] = rank
        return summary

    def _state(self):
        state = {"observation_version": OBSERVATION_VERSION, "page_type": self.page,
                 "search_available": self.page == "search_home", "actions": self._buttons()}
        if self.page == "search_results":
            asins = self._page_asins()
            start = (self.result_page - 1) * PAGE_SIZE
            state.update({
                "query": self.query, "normalized_query": " ".join(self.query.split()), "page": self.result_page,
                "total_pages": self._total_pages(), "total_results": len(self.results),
                "rank_start": start + 1 if asins else 0, "rank_end": start + len(asins),
                "products": [self._summary(self.catalog.items[asin], start + i + 1) for i, asin in enumerate(asins)],
            })
        elif self.page in ("product_detail", "information_subpage"):
            item = self.catalog.items[self.asin]
            state.update({"product": self._summary(item), "selected_options": dict(self.selected),
                          "available_options": self._options(item)})
            price = self._selected_price(item)
            if price is not None:
                state["selected_price"] = price
            if self.page == "information_subpage":
                state["subpage"] = self.subpage
                state["content"] = {"Description": item["title"], "Features": "，".join(item["attributes"]), "Reviews": ""}[self.subpage]
        return state
