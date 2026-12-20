import {imageVariantPath, type Side} from "../../../packages/card-core/src/capture";
import {assetUrl, type CostCandidate, type CostReviewCandidate, type CostReviewRow} from "./api";

export function validImage(url: string) {
  return /^https:\/\/images\.cardhobby\.com\/[^?#\s\\]+$/i.test(url);
}

export function orderPhotoSrc(path?: string | null) {
  if (!path) return null;
  if (/^\/v1\/purchase-cost\/review\/photos\/[0-9a-f]{64}$/.test(path)) return assetUrl(path);
  return validImage(path) ? path : null;
}

export function stockPhotoSrc(row: CostReviewRow, side: Side) {
  const path = side === "front" ? row.image_front_url : row.image_back_url;
  return assetUrl(imageVariantPath(row.item_id, side, path, "preview"));
}

export function verifiedOrderPhotos(candidate?: CostCandidate) {
  const status = candidate?.comparison_status;
  const front = candidate?.comparison_image_url;
  const back = candidate?.comparison_back_image_url;
  const order = (status === "ready" || status === "missing_stock") && front && candidate?.image_urls.includes(front)
    ? orderPhotoSrc(front) : null;
  const orderBack = candidate?.comparison_back_status === "ready" && back && back !== front && candidate.image_urls.includes(back)
    ? orderPhotoSrc(back) : null;
  return {order, orderBack};
}

export function comparisonPhotos(row: CostReviewRow, candidate?: CostReviewCandidate) {
  const status = candidate?.comparison_status;
  const stock = status === "missing_stock" || status === "missing_both" ? null : stockPhotoSrc(row, "front");
  const missingOrder = !candidate || status === "missing_order" || status === "missing_both";
  return {stock, missingOrder, ...verifiedOrderPhotos(candidate)};
}

export function photoIssue(row: CostReviewRow, candidate: CostReviewCandidate, failed: ReadonlySet<string>) {
  const {stock, order, missingOrder} = comparisonPhotos(row, candidate);
  if (!stock && missingOrder) return "缺少库存和订单正面图，暂不可录入";
  if (!stock) return "缺少库存正面图，暂不可录入";
  if (!order) return missingOrder ? "缺少订单正面图，暂不可录入" : "订单正面图未核实，暂不可录入";
  if (failed.has(stock) || failed.has(order)) return "对照图加载失败，请刷新后复核";
  return "";
}

// Check only the requested batch, including unmounted pages. Limit concurrent
// downloads and abandon outstanding probes when the review is refreshed.
export async function checkReviewPhotos(urls: Set<string>, signal: AbortSignal, onFailure: (url: string) => void) {
  const pending = [...urls];
  async function worker() {
    while (!signal.aborted && pending.length) {
      const url = pending.pop()!;
      const ok = await new Promise<boolean>(resolve => {
        const img = new window.Image();
        const timer = window.setTimeout(fail, 10000);
        function finish(ok: boolean) {
          window.clearTimeout(timer);
          signal.removeEventListener("abort", fail);
          img.onload = img.onerror = null;
          if (!ok) img.removeAttribute("src");
          resolve(ok);
        }
        function fail() {finish(false);}
        signal.addEventListener("abort", fail, {once: true});
        img.onload = () => finish(true);
        img.onerror = fail;
        img.referrerPolicy = "no-referrer";
        img.src = url;
      });
      if (!ok && !signal.aborted) onFailure(url);
    }
  }
  await Promise.all(Array.from({length: Math.min(6, urls.size)}, worker));
}
