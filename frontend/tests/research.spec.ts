import { expect, test } from "@playwright/test";

// 本文件使用隔离行情和公告，浏览器测试不会访问行情服务或模型。
const weeklyQuestion = "招商银行最近一周相对大盘表现怎样，有哪些公告值得看？";
const watchQuestion = "五只股票里，谁最接近本次填写的观察价？";
const bank = {
  symbol: "600036.SH",
  name: "招商银行",
  currency: "CNY",
  last_price: 40,
  quote_date: "2026-11-27",
  quote_status: "CURRENT",
  source_url: "https://example.org/fixture/stock",
  week_return: 2.5,
  benchmark_return: 1.25,
  excess_pp: 1.25,
  benchmark_name: "沪深300",
  start_date: "2026-11-20",
  end_date: "2026-11-27",
  benchmark_url: "https://example.org/fixture/index",
  watch_price: null,
  watch_source: null,
  distance_pct: null,
  rank: null,
};
const weekly = {
  status: "LIMITED",
  answer: "隔离夹具：招商银行涨幅高于基准，公告覆盖有限。",
  context: { symbol: bank.symbol },
  evidence: {
    type: "weekly",
    as_of: "2026-11-29",
    rows: [bank],
    notices: {
      status: "PARTIAL",
      source_url: "https://example.org/fixture/notices",
      items: [
        {
          date: "2026-11-25",
          title: "夹具公告标题",
          url: "https://example.org/fixture/notice",
        },
        {
          date: "2026-11-24",
          title: "无可用链接的夹具",
          url: "javascript:void(0)",
        },
      ],
    },
  },
};
const gold = {
  status: "LIMITED",
  answer: "夹具黄金回答",
  context: { horizon: 63, scope: "gold63" },
  evidence: { asset: "Au99.99", models: [] },
};
const watchlist = {
  status: "LIMITED",
  answer: "夹具观察价比较。",
  context: {},
  evidence: {
    type: "watchlist",
    as_of: "2026-11-29",
    rows: [
      bank,
      {
        ...bank,
        symbol: "00700.HK",
        name: "腾讯控股",
        currency: "HKD",
        last_price: 333,
      },
      {
        ...bank,
        symbol: "600741.SH",
        name: "华域汽车",
        quote_status: "STALE",
        rank: null,
        distance_pct: null,
      },
      {
        ...bank,
        symbol: "ADBE",
        name: "Adobe",
        currency: "USD",
        quote_status: "UNCONFIRMED",
        rank: null,
        distance_pct: null,
      },
      {
        ...bank,
        symbol: "00941.HK",
        name: "中国移动",
        currency: "HKD",
        last_price: null,
        quote_status: "UNAVAILABLE",
        source_url: null,
        rank: null,
        distance_pct: null,
      },
    ],
  },
};
test("统一入口直接处理两个研究问题、跨资产追问和手动观察价", async ({
  page,
}) => {
  await page.setViewportSize({ width: 390, height: 844 });
  const sent: { path: string; body: Record<string, any> }[] = [];
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/auth/me")
      return route.fulfill({ json: { username: "mock" } });
    if (path === "/api/auth/csrf")
      return route.fulfill({
        json: { header: "X-CSRF-TOKEN", token: "ui-fixture" },
      });
    if (
      path === "/api/gold/research/ask" ||
      path === "/api/research/stocks/ask"
    ) {
      const body = route.request().postDataJSON();
      sent.push({ path, body });
      if (path.includes("/gold/")) return route.fulfill({ json: gold });
      if (body.question === watchQuestion) {
        const price = body.watch_prices?.[bank.symbol];
        if (!price) {
          return route.fulfill({
            json: {
              ...watchlist,
              answer: "请填写至少一只股票的观察价后重新比较。",
              evidence: { ...watchlist.evidence, rows: [] },
            },
          });
        }
        return route.fulfill({
          json: {
            ...watchlist,
            evidence: {
              ...watchlist.evidence,
              rows: watchlist.evidence.rows.map((row) =>
                row.symbol === bank.symbol
                  ? {
                      ...row,
                      watch_price: price,
                      watch_source: "本次输入",
                      rank: 1,
                      distance_pct:
                        ((bank.last_price - Number(price)) / bank.last_price) *
                        100,
                    }
                  : row,
              ),
            },
          },
        });
      }
      return route.fulfill({ json: weekly });
    }
    return route.fulfill({ status: 404, json: { message: "未登记隔离接口" } });
  });
  await page.goto("/#/research");
  await expect(
    page
      .getByRole("navigation", { name: "主导航" })
      .getByRole("link", { name: "投资研究" }),
  ).toHaveAttribute("href", /#\/research/);
  const input = page.getByRole("textbox", { name: "研究问题" });
  const send = page.getByRole("button", { name: "发送问题" });
  const ask = async (q: string, n: number) => {
    await input.fill(q);
    await send.click();
    await expect(page.locator(".research-turn")).toHaveCount(n);
  };
  await ask(weeklyQuestion, 1);
  const first = page.getByTestId("stock-research-answer").first();
  await expect(first).toContainText("超额 +1.25 个百分点");
  await expect(first).toContainText("公告仅部分覆盖");
  await expect(
    first.getByRole("link", { name: "夹具公告标题" }),
  ).toHaveAttribute("href", "https://example.org/fixture/notice");
  await expect(
    first.getByRole("link", { name: "无可用链接的夹具" }),
  ).toHaveCount(0);
  await ask("它还有哪些公告？", 2);
  expect(sent[1].body.context).toEqual({ symbol: bank.symbol });
  await ask(watchQuestion, 3);
  await expect(page.getByTestId("stock-research-answer").last()).toContainText(
    "请填写至少一只股票的观察价",
  );
  await expect(page.getByRole("table", { name: "五股观察价比较" })).toHaveCount(
    0,
  );
  expect(sent[2].body).not.toHaveProperty("watch_prices");
  await ask("Au99.99 未来 63 个交易日怎么看？", 4);
  expect(sent[3].path).toBe("/api/gold/research/ask");
  expect(sent[3].body).not.toHaveProperty("context");
  await ask("那过去准吗？", 5);
  expect(sent[4].body.context).toEqual(gold.context);
  await page.locator("summary").filter({ hasText: "填写本次观察价" }).click();
  await page.getByLabel("招商银行（CNY）").fill("31.125");
  await ask(watchQuestion, 6);
  expect(sent[5].path).toBe("/api/research/stocks/ask");
  expect(sent[5].body.watch_prices).toEqual({ "600036.SH": "31.125" });
  const table = page.getByRole("table", { name: "五股观察价比较" }).last();
  await expect(table.locator("tbody tr")).toHaveCount(5);
  const entered = table.getByRole("row").filter({ hasText: bank.name });
  await expect(entered).toContainText("31.125");
  await expect(entered).toContainText("本次输入");
  const stale = table.getByRole("row").filter({ hasText: "华域汽车" });
  await expect(stale).toContainText("报价已过期");
  await expect(stale).toContainText("未设置");
  await expect(stale.getByRole("cell").first()).toHaveText("—");
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth + 1,
    ),
  ).toBe(true);
});

test("场外基金净值、预测与原条到期追问可在统一入口连续查询", async ({
  page,
}) => {
  const funds = [
    {
      asset: "460300",
      name: "华泰柏瑞沪深300ETF联接A",
      unit_nav: "1.2345",
      nav_date: "2026-11-27",
      nav_status: "VALID",
      source_url: "https://example.org/fixture/nav",
    },
    {
      asset: "007169",
      name: "易方达中债1–3年国开行债券指数A",
      unit_nav: null,
      nav_date: null,
      nav_status: "MISSING",
      source_url: null,
    },
    {
      asset: "008701",
      name: "华夏黄金ETF联接A",
      unit_nav: "2.0400",
      nav_date: "2026-11-26",
      nav_status: "STALE",
      source_url: "javascript:void(0)",
    },
  ];
  const ref = { source: "fund", id: "00000000-0000-4000-8000-000000000001" };
  const record = {
    asset: "008701",
    scheme: "FUND_LIGHTGBM",
    horizon: 20,
    model_version: "test-only",
    generated_at: "2026-10-21T10:00:00Z",
    anchor_date: "2026-10-20",
    point_return: "0.03",
    actual_return: null,
    actual_target_date: null,
    evaluation_eligible: false,
    ...ref,
  };
  const context = { asset: "008701", horizon: 20, refs: [ref] };
  const sent: { path: string; body: Record<string, unknown> }[] = [];
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/auth/me")
      return route.fulfill({ json: { username: "mock" } });
    if (path === "/api/auth/csrf")
      return route.fulfill({
        json: { header: "X-CSRF-TOKEN", token: "ui-fixture" },
      });
    const body = route.request().postDataJSON();
    sent.push({ path, body });
    if (path === "/api/gold/research/ask") return route.fulfill({ json: gold });
    if (path === "/api/research/stocks/ask")
      return route.fulfill({ json: weekly });
    if (path !== "/api/research/funds/ask")
      return route.fulfill({ status: 404 });
    if (body.question.includes("预测"))
      return route.fulfill({
        json: {
          status: "OK",
          answer: "夹具预测。",
          context,
          evidence: { kind: "forecast", records: [record] },
        },
      });
    if (body.question.includes("到期"))
      return route.fulfill({
        json: {
          status: "OK",
          answer: "夹具到期复盘。",
          context,
          evidence: {
            kind: "review",
            records: [
              {
                ...record,
                actual_return: "0",
                actual_target_date: "2026-11-18",
                evaluation_eligible: true,
              },
            ],
          },
        },
      });
    return route.fulfill({
      json: {
        status: "LIMITED",
        answer: "夹具公布净值。",
        context: {},
        evidence: { kind: "nav", rows: funds },
      },
    });
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto("/#/research");
  const scope = page.getByRole("combobox", { name: "研究范围" });
  for (const fund of funds) {
    await expect(
      scope.getByRole("option", { name: fund.name + " · " + fund.asset }),
    ).toHaveCount(1);
  }
  const ask = async (question: string) => {
    const count = sent.length + 1;
    await page.getByRole("textbox", { name: "研究问题" }).fill(question);
    await page.getByRole("button", { name: "发送问题" }).click();
    await expect(page.locator(".research-turn")).toHaveCount(count);
    return sent[count - 1];
  };
  expect((await ask("这三只场外基金最新净值是多少？")).body).toEqual({
    question: "这三只场外基金最新净值是多少？",
  });
  const table = page.getByRole("table", { name: "场外基金公布净值" });
  await expect(table.getByRole("row")).toHaveCount(4);
  await expect(
    table.getByRole("row").filter({ hasText: "460300" }),
  ).toContainText("1.2345");
  await expect(
    table.getByRole("row").filter({ hasText: "007169" }),
  ).toContainText("缺少数据");
  await expect(
    table.getByRole("row").filter({ hasText: "008701" }),
  ).toContainText("数据陈旧");
  await expect(table.getByRole("link", { name: "净值来源" })).toHaveCount(1);
  expect(
    await page.evaluate(
      () => document.documentElement.scrollWidth <= innerWidth + 1,
    ),
  ).toBe(true);
  expect((await ask("黄金联接A的20期预测怎么看？")).path).toBe(
    "/api/research/funds/ask",
  );
  const prediction = page.getByTestId("fund-research-answer").last();
  await expect(prediction).toContainText("预测净值涨跌幅 3.00%");
  await expect(prediction).toContainText("到期结果尚未核实");
  await expect(
    prediction.getByRole("link", { name: /原始预测记录/ }),
  ).toHaveAttribute(
    "href",
    new RegExp(
      "asset=008701.*target=FUND_NAV_CHANGE.*horizon=20.*record=fund(?::|%3A)" +
        ref.id,
    ),
  );
  expect((await ask("那它到期后怎样？")).body.context).toEqual(context);
  await expect(page.getByTestId("fund-research-answer").last()).toContainText(
    "实际净值涨跌幅 0.00%",
  );
  expect((await ask("金价未来63个交易日怎么看？")).body).toEqual({
    question: "金价未来63个交易日怎么看？",
  });
  expect((await ask("007169最新净值？")).body).toEqual({
    question: "007169最新净值？",
  });
  expect((await ask("腾讯表现怎样？")).path).toBe("/api/research/stocks/ask");
  expect((await ask("黄金连接A的20期预测怎样？")).path).toBe(
    "/api/research/funds/ask",
  );
  await scope.selectOption("460300");
  await expect(page.getByText("填写本次观察价")).toHaveCount(0);
  expect((await ask("看看最新的")).body).toEqual({
    question: "看看最新的",
    asset: "460300",
  });
});
