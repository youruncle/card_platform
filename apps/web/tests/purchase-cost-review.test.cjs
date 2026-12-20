const { test, afterEach } = require("node:test");
const assert = require("node:assert/strict");
const { JSDOM } = require("jsdom");
const dom = new JSDOM("<html><body></body></html>", {url: "http://localhost:3000"});
global.window = dom.window;
global.document = dom.window.document;
Object.defineProperty(global, "navigator", {value: dom.window.navigator, configurable: true});
global.HTMLElement = dom.window.HTMLElement;
const React = global.React = require("react");
const {render, screen, fireEvent, cleanup} = require("@testing-library/react");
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
    can_confirm: true, allocation_method: "unique", ...overrides,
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

async function openQueue(rows, {available = true, status = 200, refreshed = []} = {}) {
  const {PurchaseCostReview} = require("../components/purchase-cost-review.tsx");
  const posts = [];
  const recorded = [];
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
  assert.equal(screen.getByAltText("订单对照图").getAttribute("src"), "https://images.cardhobby.com/card.jpg");
  assert.ok(screen.getByAltText("订单商品快照"));
  click(/批选高置信/);
  assert.equal(posts.length, 0);
  click("查看 #2 球员 2");
  assert.match(document.body.textContent, /已被 #1 选中/);
  assert.equal(button("选用此订单").disabled, true);
  fireEvent.change(screen.getByLabelText("候选订单"), {target: {value: "unit-9"}});
  assert.match(document.body.textContent, /2025 Hoops 蓝折 9/);
  click("选用此订单");
  click(/^无候选/);
  assert.ok(screen.getByText("缺少订单证据"));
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
  click(/批选高置信/);
  assert.ok(button("确认录入 1 张"));
  fireEvent.change(screen.getByRole("searchbox"), {target: {value: ""}});
  click(/批选高置信/);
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
  click(/批选高置信/);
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
  click(/批选高置信/);
  assert.equal(button("确认录入 1 张").disabled, false);
  click("查看 #3 球员 3");
  assert.match(document.body.textContent, /已被 #2 选中/);
  assert.doesNotMatch(document.body.textContent, /精确匹配/);
});
