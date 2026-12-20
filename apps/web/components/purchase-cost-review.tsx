"use client";

import React, {useEffect, useRef, useState} from "react";
import {Check, ChevronLeft, ChevronRight, RefreshCw, Search, X} from "lucide-react";
import {
  ApiError, assetUrl, confirmCostReview, getCostReview,
  type CostReview, type CostReviewCandidate, type CostReviewRow,
} from "../lib/api";
import {checkReviewPhotos, comparisonPhotos, photoIssue, stockPhotoSrc} from "../lib/purchase-cost-photos";
import {openImageViewer} from "./image-viewer";
import {OrderEvidenceSnapshot, OrderLink} from "./purchase-cost-panel";

const pageSize = 25;
const selectionLimit = 50;
const filters = {all: "全部", high: "高置信", shared: "共享候选", review: "需复核", unmatched: "无候选", selected: "已选", skipped: "已跳过"};
type Filter = keyof typeof filters;
type Picks = Map<string, CostReviewCandidate>;
type ReviewProps = {onClose: () => void; onRecorded: (itemIds: string[]) => void};

function suggested(row: CostReviewRow) {
  return row.candidates.find(unit => unit.unit_id === row.suggested_unit_id);
}

function matches(row: CostReviewRow, query: string) {
  return !query || `#${row.display_id} ${row.label}`.toLowerCase().includes(query)
    || row.candidates.some(unit => `${unit.order_id} ${unit.title} ${unit.seller}`.toLowerCase().includes(query));
}

// Only use server allocations. Never let a bulk action replace a manual choice
// or assign the same physical unit twice, even across pages and filters.
function addSuggestions(rows: CostReviewRow[], picks: Picks, failed: ReadonlySet<string>) {
  const next = new Map(picks);
  const used = new Set(Array.from(picks.values(), unit => unit.unit_id));
  for (const row of rows) {
    if (next.size >= selectionLimit) break;
    if (row.tier !== "high" || next.has(row.item_id)) continue;
    const unit = suggested(row);
    if (unit?.review_tier !== "high" || !unit.can_confirm || used.has(unit.unit_id) || photoIssue(row, unit, failed)) continue;
    next.set(row.item_id, unit);
    used.add(unit.unit_id);
  }
  return next;
}

export function PurchaseCostReview({onClose, onRecorded}: ReviewProps) {
  const [queue, setQueue] = useState<CostReview>();
  const [version, setVersion] = useState(0);
  const [error, setError] = useState("");
  const [receipt, setReceipt] = useState("");
  const [saving, setSaving] = useState(false);
  const [stale, setStale] = useState(false);
  const [picks, setPicks] = useState<Picks>(new Map());
  const [skipped, setSkipped] = useState<Set<string>>(new Set());
  const [confirmExit, setConfirmExit] = useState(false);
  const dialog = useRef<HTMLElement>(null);
  useEffect(() => {
    const previous = document.activeElement;
    dialog.current?.focus();
    return () => {if (previous instanceof HTMLElement) previous.focus();};
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    getCostReview(controller.signal).then(data => {
      if (!controller.signal.aborted) setQueue(data);
    }).catch(err => {
      if (!controller.signal.aborted) setError(err instanceof Error ? err.message : "复核列表读取失败");
    });
    return () => controller.abort();
  }, [version]);

  function reload() {
    setQueue(undefined);
    setError("");
    setStale(false);
    setPicks(new Map());
    setConfirmExit(false);
    setVersion(v => v + 1);
  }
  function close() {
    if (saving) return;
    if (picks.size && !stale) setConfirmExit(true);
    else onClose();
  }
  async function submit() {
    if (!queue?.automatic_available || saving || stale || !picks.size) return;
    setSaving(true);
    setError("");
    setReceipt("");
    const selections = Array.from(picks, ([item_id, {unit_id, evidence_hash}]) => ({item_id, unit_id, evidence_hash}));
    try {
      const {recorded, automatic} = await confirmCostReview(queue.revision, selections);
      setReceipt(`已录入 ${recorded} 张，自动匹配 ${automatic} 张，人工确认 ${recorded - automatic} 张。可在卡片成本中查看订单快照。`);
      reload();
      onRecorded(selections.map(s => s.item_id));
    } catch (err) {
      if (err instanceof ApiError && err.status === 409) {
        setStale(true);
        setError("库存或订单分配已变化，本批未录入。重新加载将清空已选项，请按最新分配复核。");
      } else {
        setError(err instanceof Error ? err.message : "提交结果未知，请刷新核对库存。");
      }
    } finally {
      setSaving(false);
    }
  }

  return <div className="modal-backdrop review-backdrop">
    <section className="cost-review" role="dialog" aria-modal="true" aria-label="批量复核成本"
      ref={dialog} tabIndex={-1} onKeyDown={e => {
        if (e.key === "Escape") confirmExit ? setConfirmExit(false) : close();
      }}>
      <header className="review-head">
        <h2>批量复核成本</h2>
        <span>卡淘订单 · 全库匹配</span>
        {queue && !stale && <button type="button" className="ghost-button" onClick={reload} disabled={saving || picks.size > 0}
          title={picks.size ? "请先提交或清空选择" : "重新读取库存与订单"}><RefreshCw size={14}/>刷新</button>}
        <button type="button" className="ghost-button" aria-label="关闭复核" onClick={close} disabled={saving}><X size={17}/></button>
      </header>
      {confirmExit && <div className="review-banner warning" role="alert">
        还有 {picks.size} 张未提交，关闭会清空选择。
        <button className="ghost-button" onClick={() => setConfirmExit(false)}>继续复核</button>
        <button className="ghost-button" onClick={onClose}>放弃并关闭</button>
      </div>}
      {receipt && <div className="review-banner" role="status"><Check size={16}/>{receipt}</div>}
      {error && <div className="review-banner warning" role="alert">{error}
        {(stale || !queue) && <button type="button" className="ghost-button" onClick={reload}>重新加载</button>}
      </div>}
      {!queue && !error && <p className="review-empty" role="status">正在读取库存与订单分配…</p>}
      {queue && <>
        {(!queue.automatic_available || queue.notice) && <div className="review-banner warning">
          {queue.notice || "当前不可提交，请稍后刷新。"}
        </div>}
        {queue.rows.length ? <ReviewQueue rows={queue.rows} picks={picks} setPicks={setPicks}
          skipped={skipped} setSkipped={setSkipped} onSubmit={submit}
          locked={saving || stale || !queue.automatic_available || confirmExit} saving={saving}/>
          : <p className="review-empty" role="status">暂无需要复核的卡片</p>}
      </>}
    </section>
  </div>;
}

function ReviewQueue({rows, picks, setPicks, skipped, setSkipped, locked: blocked, saving, onSubmit}: {
  rows: CostReviewRow[]; picks: Picks; setPicks: React.Dispatch<React.SetStateAction<Picks>>;
  skipped: Set<string>; setSkipped: (value: Set<string>) => void;
  locked: boolean; saving: boolean; onSubmit: () => void;
}) {
  const [filter, setFilter] = useState<Filter>("all");
  const [query, setQuery] = useState("");
  const [page, setPage] = useState(0);
  const [activeId, setActiveId] = useState("");
  const [failed, setFailed] = useState<ReadonlySet<string>>(new Set());
  const latestFailures = useRef(failed);
  const probe = useRef<AbortController | null>(null);
  const [checking, setChecking] = useState(false);
  const locked = blocked || checking;
  useEffect(() => () => probe.current?.abort(), []);
  const counts = {all: 0, high: 0, shared: 0, review: 0, unmatched: 0, selected: 0, skipped: 0};
  const selectedBy = new Map<string, number>();
  const search = query.trim().toLowerCase();
  const visible = rows.filter(row => {
    const pick = picks.get(row.item_id);
    if (pick) selectedBy.set(pick.unit_id, row.display_id);
    if (!matches(row, search)) return false;
    if (skipped.has(row.item_id)) {
      counts.skipped++;
      return filter === "skipped";
    }
    counts.all++;
    counts[row.tier]++;
    const shared = row.candidates.some(candidate => candidate.competitors > 0);
    if (shared) counts.shared++;
    if (pick) counts.selected++;
    return filter === "all" || filter === row.tier || (filter === "selected" && pick)
      || (filter === "shared" && shared);
  });
  const pages = Math.max(1, Math.ceil(visible.length / pageSize));
  const current = Math.min(page, pages - 1);
  const items = visible.slice(current * pageSize, (current + 1) * pageSize);
  const active = items.find(row => row.item_id === activeId) ?? items[0];
  const batch = filter === "skipped" ? picks : addSuggestions(visible, picks, failed);
  const totalFen = Array.from(picks.values()).reduce((sum, unit) => sum + Math.round(Number(unit.total_cost) * 100), 0);
  const hidden = picks.size - visible.filter(row => picks.has(row.item_id)).length;

  function withoutFailures(source: Picks, failures: ReadonlySet<string>) {
    const next = new Map(source);
    for (const row of rows) {
      const unit = source.get(row.item_id);
      if (unit && photoIssue(row, unit, failures)) next.delete(row.item_id);
    }
    return next;
  }

  function imageFailed(url: string) {
    if (latestFailures.current.has(url)) return;
    const failures = new Set(latestFailures.current).add(url);
    latestFailures.current = failures;
    setFailed(failures);
    setPicks(current => withoutFailures(current, failures));
  }

  async function selectChecked(next: Picks, targets: CostReviewRow[]) {
    const urls = new Set<string>();
    for (const row of targets) {
      const unit = next.get(row.item_id);
      if (unit && picks.get(row.item_id) !== unit) {
        const {stock, order} = comparisonPhotos(row, unit);
        if (stock && order) {urls.add(stock); urls.add(order);}
      }
    }
    const controller = new AbortController();
    probe.current = controller;
    setChecking(true);
    await checkReviewPhotos(urls, controller.signal, imageFailed);
    if (controller.signal.aborted) return;
    const checked = withoutFailures(next, latestFailures.current);
    // A broken replacement must not drop the previous verified choice.
    for (const [key, unit] of withoutFailures(picks, latestFailures.current)) {
      if (!checked.has(key)) checked.set(key, unit);
    }
    setPicks(checked);
    setChecking(false);
  }

  function conflict(row: CostReviewRow, unit: CostReviewCandidate): string {
    const issue = photoIssue(row, unit, failed);
    if (issue) return issue;
    if (!unit.can_confirm) return unit.review_reason || "此候选暂不可录入";
    const owner = selectedBy.get(unit.unit_id);
    if (owner != null && owner !== row.display_id) return `已被 #${owner} 选中，每件商品只能使用一次`;
    if (picks.size >= selectionLimit && !picks.has(row.item_id)) return "已选满 50 张，请先提交本批";
    return "";
  }

  function choose(row: CostReviewRow, unit?: CostReviewCandidate) {
    if (locked || (unit && conflict(row, unit))) return;
    const next = new Map(picks);
    if (unit) {
      next.set(row.item_id, unit);
      void selectChecked(next, [row]);
      return;
    }
    next.delete(row.item_id);
    setPicks(next);
  }

  function toggleSkip(row: CostReviewRow) {
    const next = new Set(skipped);
    if (next.has(row.item_id)) next.delete(row.item_id);
    else {
      choose(row);
      next.add(row.item_id);
    }
    setSkipped(next);
    setActiveId((items[items.indexOf(row) + 1] ?? items[items.indexOf(row) - 1])?.item_id ?? "");
  }

  return <>
    {!!failed.size && <div className="review-banner warning" role="status">部分图片加载失败，刷新可重试。正面图缺失的卡片无法录入，缺少背面图不影响录入。</div>}
    <div className="review-tools">
      <div className="review-filters">
        {(Object.keys(filters) as Filter[]).map(key => <button key={key} type="button" aria-pressed={filter === key}
          onClick={() => {setFilter(key); setPage(0); setActiveId("");}}>
          {filters[key]} <span>{counts[key]}</span>
        </button>)}
      </div>
      <label className="review-search"><Search size={16}/>
        <input type="search" placeholder="卡号、球员、订单或卖家" aria-label="搜索卡片或订单" value={query}
          onChange={e => {setQuery(e.target.value); setPage(0); setActiveId("");}}/>
      </label>
    </div>
    <div className="review-main">
      <section className="review-rows" aria-label="库存卡片">
        <div className="review-list" key={`${current}-${filter}-${query}`}>
          {items.map(row => {
            const selected = picks.get(row.item_id);
            const unit = selected || suggested(row);
            const issue = unit && conflict(row, unit);
            return <div key={row.item_id} className="review-row" data-active={row === active}>
              <input type="checkbox" checked={!!selected} aria-label={`选择 #${row.display_id}`}
                disabled={locked || !unit || !!issue || filter === "skipped"}
                title={issue || (unit ? "使用此分配" : "请先查看并选择候选")}
                onChange={() => {choose(row, selected ? undefined : unit); setActiveId(row.item_id);}}/>
              <button type="button" aria-pressed={row === active} aria-label={`查看 #${row.display_id} ${row.label}`}
                onClick={() => setActiveId(row.item_id)}>
                <span>
                  <span className="review-meta">#{row.display_id} <b data-tier={row.tier}>{filters[row.tier]}</b>
                    {row.candidates.length > 0 ? ` · ${row.candidates.length} 个候选`
                      : !!row.excluded?.length && ` · 已排除 ${row.excluded.length} 笔`}
                  </span>
                  <strong>{row.label}</strong>
                </span>
                <span className="review-value">{unit ? `¥${unit.total_cost}` : "—"}
                  <small>{selected ? selected.review_tier === "high" ? "已选" : "人工选择"
                    : unit && selectedBy.has(unit.unit_id) ? "已占用" : unit ? "建议成本" : "未选择"}</small>
                </span>
              </button>
            </div>;
          })}
          {!items.length && <p className="review-empty">此筛选下没有卡片</p>}
        </div>
        <div className="review-pager">
          <span>{visible.length} 张 · 第 {current + 1} / {pages} 页</span>
          <button className="ghost-button" aria-label="上一页" disabled={!current} onClick={() => setPage(current - 1)}><ChevronLeft size={16}/></button>
          <button className="ghost-button" aria-label="下一页" disabled={current + 1 >= pages} onClick={() => setPage(current + 1)}><ChevronRight size={16}/></button>
        </div>
      </section>
      {active ? <ReviewDetails key={active.item_id} row={active} selected={picks.get(active.item_id)} locked={locked}
        skipped={filter === "skipped"} onSkip={() => toggleSkip(active)} failed={failed} onFailure={imageFailed}
        conflict={unit => conflict(active, unit)} onChoose={unit => choose(active, unit)}/>
        : <p className="review-empty">切换分组或搜索其他卡片，查看订单依据。</p>}
    </div>
    <footer className="review-footer">
      <button className="secondary-button" disabled={locked || batch.size === picks.size}
        onClick={() => void selectChecked(batch, visible)}>{checking ? "正在检查对照图…" : `批选高置信${batch.size > picks.size ? ` +${batch.size - picks.size}` : ""}`}</button>
      {hidden ? <span className="review-outside">另有 {hidden} 张已选卡不在当前筛选中，也将一起录入</span>
        : <span>当前筛选跨页选取，最多 50 张</span>}
      <div className="review-total">
        <button className="text-button" disabled={locked || !picks.size} onClick={() => setPicks(new Map())}>清空选择</button>
        <strong>合计 ¥{(totalFen / 100).toFixed(2)}</strong>
        <button className="primary-button" onClick={onSubmit} disabled={locked || !picks.size}>
          {saving ? "正在录入…" : `确认录入 ${picks.size} 张`}
        </button>
      </div>
    </footer>
  </>;
}

function ReviewDetails({row, selected, locked, skipped, onChoose, onSkip, conflict, failed: queueFailures, onFailure: reportFailure}: {
  row: CostReviewRow; selected?: CostReviewCandidate; locked: boolean; skipped: boolean;
  failed: ReadonlySet<string>; onFailure: (url: string) => void;
  onChoose: (unit?: CostReviewCandidate) => void; onSkip: () => void; conflict: (unit: CostReviewCandidate) => string;
}) {
  const [preview, setPreview] = useState("");
  const [localFailures, setLocalFailures] = useState(new Set<string>());
  const excluded = !row.candidates.length && !!row.excluded?.length;
  const options = excluded ? row.excluded! : row.candidates;
  const unit = options.find(candidate => candidate.unit_id === preview) ?? selected ?? suggested(row) ?? options[0];
  // A failed read-only preview must not deselect an eligible card sharing the photo.
  const failed = excluded ? localFailures : queueFailures;
  const onFailure = excluded ? (url: string) => setLocalFailures(previous => new Set(previous).add(url)) : reportFailure;
  const chosen = unit && unit === selected;
  const issue = unit && !excluded && conflict(unit);
  const {stock, order, orderBack, missingOrder} = comparisonPhotos(row, unit);
  const back = stockPhotoSrc(row, "back");
  const stockGallery = [
    {src: stock && !failed.has(stock) ? assetUrl(row.image_front_url) : null, alt: `#${row.display_id} 库存正面`},
    {src: back && !failed.has(back) ? assetUrl(row.image_back_url) : null, alt: `#${row.display_id} 库存背面`},
  ];
  const orderGallery = [
    {src: order && !failed.has(order) ? order : null, alt: "订单正面对照图"},
    {src: orderBack && !failed.has(orderBack) ? orderBack : null, alt: "订单背面对照图"},
  ];
  function photo(label: string, url: string | null, gallery: typeof stockGallery, index: number, empty: string) {
    const problem = !url ? empty : failed.has(url) ? `${label}加载失败` : "";
    const {src, alt} = gallery[index];
    return <figure>
      {url && !problem ? <button className="review-photo" type="button" aria-label={`查看${label}`} onClick={() => openImageViewer(src, alt, gallery)}>
        <img key={url} src={url} alt={alt} referrerPolicy="no-referrer" onError={() => onFailure(url)}/>
      </button> : <span className="review-placeholder">{problem}</span>}
      <figcaption>{label}</figcaption>
    </figure>;
  }
  return <section className="review-details" aria-label="订单核对">
    <div className="review-inventory">
      <div>
        <span>库存 #{row.display_id} · {filters[row.tier]}</span>
        <h3>{row.label}</h3>
        {excluded && <strong className="review-exclusion">已排除 · 仅供对照，不能录入成本</strong>}
        <p>{excluded && "排除原因 · "}{unit?.review_reason || row.reason}</p>
        {unit?.photo_note && <p className="review-photo-note">{unit.photo_note}</p>}
      </div>
      <div className="review-pairs" key={unit?.unit_id}>
        <div className="review-pair" role="group" aria-label="正面对照">
          {photo("库存正面图", stock, stockGallery, 0, "缺少库存正面图")}
          {photo("订单正面图", order, orderGallery, 0, !unit ? "暂无同款候选" : missingOrder ? "缺少订单正面图" : "订单正面图未核实")}
        </div>
        <div className="review-pair" role="group" aria-label="背面对照">
          {photo("库存背面图", back, stockGallery, 1, "缺少库存背面图")}
          {photo("订单背面图", orderBack, orderGallery, 1, !unit ? "无订单背面图"
            : unit.comparison_back_status === "missing_order" ? "缺少订单背面图" : "订单背面图未核实")}
        </div>
      </div>
    </div>
    {unit && <select aria-label={excluded ? "已排除订单" : "候选订单"} value={unit.unit_id} onChange={e => setPreview(e.target.value)}>
      {options.map((c, i) => <option key={c.unit_id} value={c.unit_id}>
        {i + 1}. {excluded ? "已排除" : c === selected ? "已选" : c.unit_id === row.suggested_unit_id ? "建议" : filters[c.review_tier]}
        {" · "}¥{c.total_cost} · {c.ordered_at} · {c.seller} · {c.title} · 订单 {c.order_id} · 商品 {c.item_id} / {c.unit_index + 1}
      </option>)}
    </select>}
    {excluded ? <section className="cost-order-snapshot" aria-label="排除订单信息">
      <strong>{unit.title}</strong>
      <p>{unit.ordered_at} · {unit.seller} · {unit.status}</p>
      <p>订单 {unit.order_id} · 商品 {unit.item_id} · 第 {unit.unit_index + 1} 件</p>
      <OrderLink candidate={unit}/>
    </section> : <>
    <div className="review-actions">
      {unit && !skipped && <button className="secondary-button" disabled={locked || !!issue}
        onClick={() => onChoose(chosen ? undefined : unit)}>
        {chosen ? "取消选择" : selected ? "改用此订单" : "选用此订单"}
      </button>}
      <button className="ghost-button" disabled={locked} onClick={onSkip}>{skipped ? "恢复到列表" : "暂时跳过"}</button>
      {issue && <span role="alert">{issue}</span>}
    </div>
    {unit ? <OrderEvidenceSnapshot key={unit.unit_id} candidate={order || orderBack ? unit : {...unit, image_urls: []}} onImageFailure={onFailure}/>
      : <p>没有可用的卡淘订单，保留待复核。</p>}
    </>}
  </section>;
}
