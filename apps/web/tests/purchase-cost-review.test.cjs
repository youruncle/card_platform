const { test, afterEach } = require("node:test");
const assert = require("node:assert/strict");
const { JSDOM } = require("jsdom");
const dom = new JSDOM("<html><body></body></html>", {url: "http://localhost:3000"});
global.window = dom.window;
global.document = dom.window.document;
Object.defineProperty(global, "navigator", {value: dom.window.navigator, configurable: true});
global.HTMLElement = dom.window.HTMLElement;
global.CustomEvent = dom.window.CustomEvent;
const React = global.React = require("react");
const {render, screen, fireEvent, cleanup, waitFor, within} = require("@testing-library/react");
const {OrderEvidenceSnapshot} = require("../components/purchase-cost-panel.tsx");
afterEach(cleanup);

function unit(id, overrides = {}) {
  return {
    unit_id: "unit-" + id, evidence_hash: "hash-" + id, order_id: String(900000 + id),
    ordered_at: "2026-09-01", seller: "测试商店", status: "已完成", item_id: String(id),
    unit_index: 0, title: "2025 Hoops 蓝折 " + id, image_urls: ["https://images.cardhobby.com/card.jpg"],
    source_url: "https://cardhobby.com.cn/Order/detail/" + (900000 + id),
    card_price: "10.00", shipping: "0.04", total_cost: "10.04", currency: "CNY",
    confidence: "0.95", reasons: ["年份一致"], missing: [], automatic: true,
    review_tier: "high", review_reason: "球员和版本一致", competitors: 0,
    can_confirm: true, allocation_method: "unique", comparison_status: "ready",
    comparison_back_status: "missing_order", comparison_back_image_url: null,
    comparison_image_url: "https://images.cardhobby.com/card.jpg", ...overrides,
  };
}

function row(id, overrides = {}) {
  return {
    item_id: "card-" + id, display_id: id, label: "球员 " + id,
    image_front_url: "/front-" + id + ".jpg", image_back_url: "/back-" + id + ".jpg",
    tier: "high", reason: "符合高置信要求", suggested_unit_id: "unit-" + id,
    candidates: [unit(id)], ...overrides,
  };
}

async function openQueue(rows, {available = true, status = 200, refreshed = [], broken = []} = {}) {
  const {PurchaseCostReview} = require("../components/purchase-cost-review.tsx");
  const posts = [];
  const recorded = [];
  window.Image = class {
    removeAttribute() {}
    set src(url) { if (url) queueMicrotask(() => broken.includes(url) ? this.onerror?.() : this.onload?.()); }
  };
  global.fetch = async (url, options) => {
    if (url.endsWith("/v1/client-capabilities")) return Response.json({image_variants: false});
    if (options?.method === "POST") {
      assert.ok(url.endsWith("/v1/purchase-cost/review/confirm"));
      posts.push(JSON.parse(options.body));
      return Response.json(status === 200 ? {recorded: posts[0].selections.length, automatic: 1}
        : {detail: "版本过期"}, {status});
    }
    assert.ok(url.endsWith("/v1/purchase-cost/review"));
    return Response.json({
      revision: posts.length ? "fresh" : "original", rows: posts.length ? refreshed : rows,
      automatic_available: available, notice: available ? "" : "尚未完成订单同步",
    });
  };
  render(React.createElement(PurchaseCostReview, {onClose() {}, onRecorded(ids) { recorded.push(ids); }}));
  await screen.findByRole("button", {name: "查看 #" + rows[0].display_id + " " + rows[0].label});
  return {posts, recorded};
}
const button = name => screen.getByRole("button", {name});
const click = name => fireEvent.click(button(name));
async function selectBatch() {
  click(/批选高置信/);
  await waitFor(() => assert.ok(button(/批选高置信/)));
}

test("order snapshots retain interchangeability and competition after reopening", () => {
  render(React.createElement(OrderEvidenceSnapshot, {candidate: unit(1, {
    competitors: 2, allocation_method: "interchangeable", inventory_label: "球员 1 标准版", unit_index: 1,
  })}));
  assert.match(document.body.textContent, /高置信.*同款/);
  assert.match(document.body.textContent, /另有 2 张/);
  assert.match(document.body.textContent, /球员和版本一致/);
  assert.match(document.body.textContent, /录入时库存.*球员 1 标准版/);
  assert.match(document.body.textContent, /商品 1 · 第 2 件/);
});

test("manual alternative adds exactly its evidence to the high-tier batch and refreshes after save", async () => {
  const {posts, recorded} = await openQueue([
    row(1), row(2, {tier: "review", reason: "请确认限编", suggested_unit_id: null,
      candidates: [unit(1, {competitors: 1}), unit(9, {review_tier: "review", total_cost: "12.06"})]}),
    row(3, {tier: "unmatched", candidates: [], suggested_unit_id: null, reason: "缺少订单证据"}),
  ], {refreshed: [row(4)]});
  assert.ok(await screen.findByAltText("#1 库存正面"));
  assert.ok(screen.getByAltText("#1 库存背面"));
  assert.equal(screen.getByAltText("订单正面对照图").getAttribute("src"), "https://images.cardhobby.com/card.jpg");
  assert.ok(screen.getByAltText("订单商品快照"));
  await selectBatch();
  assert.equal(posts.length, 0);
  click("查看 #2 球员 2");
  assert.match(document.body.textContent, /已被 #1 选中/);
  assert.equal(button("选用此订单").disabled, true);
  fireEvent.change(screen.getByLabelText("候选订单"), {target: {value: "unit-9"}});
  assert.match(document.body.textContent, /2025 Hoops 蓝折 9/);
  click("选用此订单");
  await screen.findByRole("button", {name: "确认录入 2 张"});
  click(/^无候选/);
  assert.ok(screen.getByText("缺少订单证据"));
  assert.ok(screen.getByText("暂无同款候选"));
  assert.match(document.body.textContent, /另有 2 张已选卡不在当前筛选中/);
  assert.match(document.body.textContent, /合计 ¥22.10/);
  click("确认录入 2 张");
  await screen.findByRole("button", {name: "查看 #4 球员 4"});
  assert.deepEqual(posts, [{revision: "original", selections: [
    {item_id: "card-1", unit_id: "unit-1", evidence_hash: "hash-1"},
    {item_id: "card-2", unit_id: "unit-9", evidence_hash: "hash-9"},
  ]}]);
  assert.deepEqual(recorded, [["card-1", "card-2"]]);
  assert.match(document.body.textContent, /已录入 2 张/);
  assert.equal(button("确认录入 0 张").disabled, true);
});

test("bulk selection honors search, skips, blocked units and competing rows, including across pages", async () => {
  const rows = Array.from({length: 55}, (_, i) => row(i+1));
  rows[1] = row(2, {candidates: [unit(2, {can_confirm: false})]});
  rows[2] = row(3, {suggested_unit_id: "unit-4", candidates: [unit(4)]});
  const {posts} = await openQueue(rows);
  click("暂时跳过");
  fireEvent.change(screen.getByRole("searchbox"), {target: {value: "900005"}});
  await selectBatch();
  assert.ok(button("确认录入 1 张"));
  fireEvent.change(screen.getByRole("searchbox"), {target: {value: ""}});
  await selectBatch();
  click("下一页");
  assert.ok(screen.getAllByRole("checkbox", {checked: true}).length > 0);
  assert.match(document.body.textContent, /合计 ¥502.00/);
  click("下一页");
  assert.equal(screen.getByRole("checkbox", {name:"选择 #55"}).disabled, true);
  click("查看 #55 球员 55");
  assert.match(document.body.textContent, /已选满 50 张/);
  click("确认录入 50 张");
  await screen.findByText(/已录入 50 张/);
  const chosen = posts[0].selections;
  assert.equal(new Set(chosen.map(c => c.unit_id)).size, 50);
  assert.equal(chosen.some(c => ["card-1", "card-2", "card-4"].includes(c.item_id)), false);
});

test("stale revision cannot be resubmitted and refresh drops stale decisions", async () => {
  const {posts, recorded} = await openQueue([row(1)], {status: 409, refreshed: [row(2)]});
  await selectBatch();
  click("确认录入 1 张");
  await screen.findByText(/分配已变化/);
  assert.equal(button("确认录入 1 张").disabled, true);
  click("重新加载");
  await screen.findByRole("button", {name: "查看 #2 球员 2"});
  assert.equal(button("确认录入 0 张").disabled, true);
  assert.equal(posts.length, 1);
  assert.equal(recorded.length, 0);
});

test("incomplete account data is viewable but disables both manual and bulk writes", async () => {
  const {posts} = await openQueue([row(1)], {available: false});
  assert.match(document.body.textContent, /尚未完成订单同步/);
  assert.equal(button(/批选高置信/).disabled, true);
  assert.equal(button("选用此订单").disabled, true);
  assert.equal(button("确认录入 0 张").disabled, true);
  assert.deepEqual(posts, []);
});

test("shared filter includes all rivals, limits auto selection and keeps manual review distinct", async () => {
  await openQueue([
    row(1),
    row(2, {candidates: [unit(2, {competitors: 1, match_method: "inferred"})]}),
    row(3, {tier: "review", suggested_unit_id: null, candidates: [
      unit(2, {competitors: 1, automatic: false, review_tier: "review", match_method: "exact"}),
    ]}),
  ]);
  click(/^共享候选 2/);
  assert.equal(screen.queryByRole("button", {name: "查看 #1 球员 1"}), null);
  await selectBatch();
  assert.equal(button("确认录入 1 张").disabled, false);
  click("查看 #3 球员 3");
  assert.match(document.body.textContent, /已被 #2 选中/);
  assert.doesNotMatch(document.body.textContent, /精确匹配/);
});

const proxy = "/v1/purchase-cost/review/photos/" + "a".repeat(64);

test("missing photos, an unverified ad and a wrong version cannot be selected singly or in bulk", async () => {
  const {posts} = await openQueue([
    row(639, {image_front_url: null, image_back_url: null, candidates: [unit(639, {
      comparison_status: "missing_both", comparison_image_url: null, image_urls: [],
    })]}),
    row(1255, {candidates: [unit(1255, {comparison_status: "unverified", comparison_image_url: null,
      image_urls: ["https://images.cardhobby.com/ad.jpg"]})]}),
    row(76, {candidates: [unit(76, {can_confirm: false, review_reason: "平行版本冲突"})]}),
    row(80, {image_front_url: null}),
    row(81, {candidates: [unit(81, {comparison_image_url: proxy + "?fake"})]}),
    row(82, {candidates: [unit(82, {comparison_status: "missing_order", comparison_image_url: null})]}),
    row(83, {candidates: [unit(83, {comparison_status: "missing_stock"})]}),
    row(84, {candidates: [unit(84, {comparison_status: undefined})]}),
    row(86, {candidates: [unit(86, {comparison_image_url: proxy, image_urls: []})]}),
    row(85),
  ]);
  assert.ok(screen.getByText("缺少库存正面图"));
  assert.ok(screen.getByText("缺少订单正面图"));
  assert.equal(button("选用此订单").disabled, true);
  click("查看 #1255 球员 1255");
  assert.ok(screen.getByText("订单正面图未核实"));
  assert.equal(screen.queryByAltText("订单正面对照图"), null);
  assert.equal(document.querySelector('img[src*="ad.jpg"]'), null);
  assert.equal(button("选用此订单").disabled, true);
  click("查看 #76 球员 76");
  assert.match(screen.getByRole("alert").textContent, /平行版本冲突/);
  assert.equal(button("选用此订单").disabled, true);
  await selectBatch();
  click("确认录入 1 张");
  await screen.findByText(/已录入 1 张/);
  assert.deepEqual(posts[0].selections.map(s => s.item_id), ["card-85"]);
});

test("the comparison uses the designated front and accepts only exact protected photo paths", async () => {
  await openQueue([row(1, {candidates: [unit(1, {comparison_image_url: proxy,
    comparison_back_image_url: "https://images.cardhobby.com/back.jpg", comparison_back_status: "ready",
    image_urls: ["https://images.cardhobby.com/back.jpg", proxy, proxy + "/extra", "//host" + proxy]})]})]);
  assert.equal(screen.getByAltText("订单正面对照图").getAttribute("src"), proxy);
  assert.deepEqual(screen.getAllByAltText("订单商品快照").map(img => img.getAttribute("src")),
    ["https://images.cardhobby.com/back.jpg", proxy]);
  assert.equal(button("选用此订单").disabled, false);
});

test("broken front and order images drop existing selections, stay blocked after navigation and explain why", async () => {
  await openQueue([row(1), row(2, {candidates: [unit(2, {comparison_image_url: proxy, image_urls: [proxy]})]})]);
  await selectBatch();
  assert.ok(button("确认录入 2 张"));
  fireEvent.error(screen.getByAltText("订单正面对照图"));
  assert.ok(screen.getByText("订单正面图加载失败"));
  assert.ok(button("确认录入 1 张"));
  assert.equal(button("选用此订单").disabled, true);
  click("查看 #2 球员 2");
  fireEvent.error(await screen.findByAltText("#2 库存正面"));
  assert.ok(screen.getByText("库存正面图加载失败"));
  assert.equal(button("确认录入 0 张").disabled, true);
  click("查看 #1 球员 1");
  assert.equal(button(/批选高置信/).disabled, true);
  assert.equal(button("选用此订单").disabled, true);
});

test("bulk preflight skips broken photos on pages never opened, with no blind write", async () => {
  const rows = Array.from({length: 28}, (_, i) => row(i+1));
  rows[26] = row(27, {candidates: [unit(27, {comparison_image_url: proxy, image_urls: [proxy]})]});
  const {posts} = await openQueue(rows, {broken: [proxy, "/front-28.jpg"]});
  await selectBatch();
  assert.equal(posts.length, 0);
  click("确认录入 26 张");
  await screen.findByText(/已录入 26 张/);
  assert.equal(posts[0].selections.some(s => ["card-27", "card-28"].includes(s.item_id)), false);
});

test("manual selection cannot race a failed load before the browser displays the order photo", async () => {
  const {posts} = await openQueue([row(1, {tier: "review", suggested_unit_id: null,
    candidates: [unit(1, {review_tier: "review"})]})], {broken: ["/front-1.jpg"]});
  click("选用此订单");
  assert.equal(button("确认录入 0 张").disabled, true);
  await screen.findByText("库存正面图加载失败");
  assert.equal(button("选用此订单").disabled, true);
  assert.equal(button("确认录入 0 张").disabled, true);
  assert.equal(posts.length, 0);
});

const back = "/v1/purchase-cost/review/photos/" + "b".repeat(64);
const pair = {
  image_urls: [proxy, back], comparison_image_url: proxy, comparison_back_image_url: back, comparison_back_status: "ready",
};
test("both faces stay paired by side and full-size order view switches between verified order photos only", async () => {
  const {GlobalImageViewer} = require("../components/image-viewer.tsx");
  render(React.createElement(GlobalImageViewer));
  await openQueue([row(1, {candidates: [unit(1, pair)]})]);
  const frontPair = within(screen.getByRole("group", {name: "正面对照"}));
  const backPair = within(screen.getByRole("group", {name: "背面对照"}));
  assert.ok(frontPair.getByAltText("#1 库存正面"));
  assert.equal(frontPair.getByAltText("订单正面对照图").getAttribute("src"), proxy);
  assert.ok(backPair.getByAltText("#1 库存背面"));
  fireEvent.click(backPair.getByAltText("订单背面对照图"));
  assert.equal(screen.getByRole("link", {name: "在新窗口打开原图"}).getAttribute("href"), back);
  click("查看上一张图片");
  assert.equal(screen.getByRole("link", {name: "在新窗口打开原图"}).getAttribute("href"), proxy);
  click("查看下一张图片");
  assert.equal(screen.getByRole("link", {name: "在新窗口打开原图"}).getAttribute("href"), back);
});

test("back-only order retains the verified snapshot and note without allowing manual or automatic booking", async () => {
  const {posts} = await openQueue([row(1, {candidates: [unit(1, {...pair, comparison_status: "missing_order",
    comparison_image_url: null, image_urls: [back, "https://images.cardhobby.com/advert.jpg"], photo_note:"仅核实到商品背面"})]})]);
  assert.ok(screen.getByText("缺少订单正面图"));
  assert.ok(screen.getByText("仅核实到商品背面"));
  assert.equal(screen.getByAltText("订单背面对照图").getAttribute("src"), back);
  assert.equal(screen.getByAltText("订单商品快照").getAttribute("src"), back);
  assert.equal(document.querySelector('img[src*="advert.jpg"]'), null);
  assert.equal(button("选用此订单").disabled, true);
  assert.equal(button(/批选高置信/).disabled, true);
  assert.deepEqual(posts, []);
});

test("invalid, unverified, duplicate and absent reverse photos never leak across candidates or block good fronts", async () => {
  await openQueue([row(1, {candidates: [
    unit(1, pair),
    unit(2, {...pair, image_urls:[proxy]}),
    unit(3, {...pair, comparison_back_status:"unverified"}),
    unit(4, {...pair, comparison_back_image_url:proxy}),
    unit(5),
  ]})]);
  assert.ok(screen.getByAltText("订单背面对照图"));
  for (const id of [2, 3, 4, 5]) {
    fireEvent.change(screen.getByLabelText("候选订单"), {target: {value: "unit-" + id}});
    assert.equal(document.querySelector('img[src="' + back + '"]'), null);
    assert.equal(screen.queryByAltText("订单背面对照图"), null);
    assert.ok(screen.getByText(id === 5 ? "缺少订单背面图" : "订单背面图未核实"));
    assert.equal(button("选用此订单").disabled, false);
  }
  click("选用此订单");
  await screen.findByRole("button", {name: "确认录入 1 张"});
});

test("failed backs are marked independently and leave the chosen front available", async () => {
  await openQueue([row(1, {candidates: [unit(1, pair)]})]);
  await selectBatch();
  fireEvent.error(screen.getByAltText("订单背面对照图"));
  fireEvent.error(screen.getByAltText("#1 库存背面"));
  assert.ok(screen.getByText("订单背面图加载失败"));
  assert.ok(screen.getByText("库存背面图加载失败"));
  assert.equal(button("确认录入 1 张").disabled, false);
  assert.ok(screen.getByAltText("订单正面对照图"));
});

test("excluded orders show both faces and the printed number conflict without changing selections or counts", async () => {
  const secondFront = "/v1/purchase-cost/review/photos/" + "c".repeat(64);
  const secondBack = "/v1/purchase-cost/review/photos/" + "d".repeat(64);
  const {posts} = await openQueue([
    row(587, {tier: "unmatched", candidates: [], suggested_unit_id: null, reason: "暂无可用的同款订单件", excluded: [
      unit(11, {...pair, review_reason: "印刷卡号冲突，库存 7，订单 12", competitors: 2}),
      unit(12, {...pair, comparison_image_url: secondFront, comparison_back_image_url: secondBack,
        image_urls: [secondFront, secondBack], review_reason: "印刷卡号冲突，库存 7，订单 15"}),
    ]}),
    row(2, {candidates: [unit(2, pair)], excluded: [unit(11)]}),
  ]);
  assert.ok(button(/^无候选 1$/));
  assert.ok(button(/^共享候选 0$/));
  assert.equal(screen.getByRole("checkbox", {name: "选择 #587"}).disabled, true);
  const detail = within(screen.getByRole("region", {name: "订单核对"}));
  assert.ok(detail.getByText(/已排除.*仅供对照/));
  assert.ok(detail.getByText(/库存 7，订单 12/));
  assert.equal(detail.getByAltText("订单正面对照图").getAttribute("src"), proxy);
  assert.equal(detail.getByAltText("订单背面对照图").getAttribute("src"), back);
  assert.equal(detail.queryByRole("button", {name: "选用此订单"}), null);
  assert.equal(detail.queryByText(/高置信|匹配评分|总成本/), null);
  assert.equal(button("确认录入 0 张").disabled, true);
  await selectBatch();
  assert.equal(button("确认录入 1 张").disabled, false);
  fireEvent.error(detail.getByAltText("订单正面对照图"));
  assert.equal(button("确认录入 1 张").disabled, false);
  fireEvent.change(detail.getByLabelText("已排除订单"), {target: {value: "unit-12"}});
  assert.equal(detail.getByAltText("订单正面对照图").getAttribute("src"), secondFront);
  assert.equal(detail.getByAltText("订单背面对照图").getAttribute("src"), secondBack);
  assert.ok(detail.getByText(/库存 7，订单 15/));
  assert.equal(detail.queryByText(/库存 7，订单 12/), null);
  assert.equal(detail.queryByRole("button", {name: "选用此订单"}), null);
  click("查看 #2 球员 2");
  assert.equal(screen.queryByLabelText("已排除订单"), null);
  assert.ok(screen.getByLabelText("候选订单"));
  assert.ok(screen.getByAltText("订单正面对照图"));
  click("确认录入 1 张");
  await screen.findByText(/已录入 1 张/);
  assert.deepEqual(posts[0].selections.map(s => s.item_id), ["card-2"]);
});
