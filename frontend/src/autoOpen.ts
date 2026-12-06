// ワーカーが確認画面まで進めた通知（handoff_ready）から、拡張に渡すセッションを拾う。
import type { AppNotification, Handoff } from "./types";

/** 拡張に渡せる、確認画面まで進めた通知 */
export type ReadyHandoff = AppNotification & { handoff: Handoff };

const isReady = (note: AppNotification): note is ReadyHandoff =>
  note.kind === "handoff_ready" && note.handoff !== null;

const oldestFirst = (a: AppNotification, b: AppNotification) =>
  a.created_at.localeCompare(b.created_at);

/**
 * 取得した通知から、拡張に渡す通知（古い順。最後に渡したものが開いた確認画面に残る）と、既知の通知IDを返す。
 * seen が null（画面を開いて最初の取得）のときは、未読の通知を対象にする。
 */
export function collectHandoffs(
  items: AppNotification[],
  seen: Set<string> | null,
): { handoffs: ReadyHandoff[]; seen: Set<string> } {
  const fresh = items.filter((note) => (seen === null ? !note.read : !seen.has(note.id)));
  return {
    handoffs: fresh.filter(isReady).sort(oldestFirst),
    seen: new Set([...(seen ?? []), ...items.map((note) => note.id)]),
  };
}
