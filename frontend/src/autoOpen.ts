// 監視が確認画面まで進めた結果（handoff_ready）から、拡張に渡すセッションを拾う。
import type { Handoff, KeywordResult } from "./types";

/** 拡張に渡せる、確認画面まで進めた結果 */
export type ReadyHandoff = KeywordResult & { handoff: Handoff };

const isReady = (result: KeywordResult): result is ReadyHandoff =>
  result.kind === "handoff_ready" && result.handoff !== null;

const oldestFirst = (a: KeywordResult, b: KeywordResult) =>
  a.created_at.localeCompare(b.created_at);

/**
 * 取得した結果から、拡張に渡すもの（古い順。最後に渡したものが開いた確認画面に残る）と、既知のIDを返す。
 * seen が null（画面を開いて最初の取得）のときは、記録だけして渡さない（結果に既読が無いため、
 * 読み込み直すたびに同じ確認画面を開かないように）。
 */
export function collectHandoffs(
  results: KeywordResult[],
  seen: Set<string> | null,
): { handoffs: ReadyHandoff[]; seen: Set<string> } {
  const fresh = seen === null ? [] : results.filter((result) => !seen.has(result.id));
  return {
    handoffs: fresh.filter(isReady).sort(oldestFirst),
    seen: new Set([...(seen ?? []), ...results.map((result) => result.id)]),
  };
}
