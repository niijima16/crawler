import { collectHandoffs } from "./autoOpen";
import { RESULT_FAILED, RESULT_READY, RESULT_SKIPPED } from "./test-data";
import type { KeywordResult } from "./types";

const ready = (id: string, createdAt: string) =>
  ({ ...RESULT_READY, id, created_at: createdAt }) satisfies KeywordResult;

const OLD = ready("h1", "2026-11-25T12:00:00Z");
const NEW = ready("h2", "2026-11-25T12:00:05Z");
const NEWER = ready("h3", "2026-11-25T12:00:09Z");

describe("collectHandoffs", () => {
  it("on the first load, hands off nothing and only remembers what is there", () => {
    const { handoffs, seen } = collectHandoffs([NEW, OLD, RESULT_FAILED], null);

    expect(handoffs).toEqual([]);
    expect([...seen].sort()).toEqual(["h1", "h2", RESULT_FAILED.id].sort());
  });

  it("afterwards, returns only new handoffs, oldest first", () => {
    const first = collectHandoffs([OLD], null);

    const { handoffs, seen } = collectHandoffs([NEWER, NEW, OLD], first.seen);

    expect(handoffs.map((n) => n.id)).toEqual(["h2", "h3"]);
    expect(seen.has("h1") && seen.has("h2") && seen.has("h3")).toBe(true);
  });

  it("never returns the same result twice", () => {
    const first = collectHandoffs([], null);
    const second = collectHandoffs([OLD], first.seen);

    expect(second.handoffs.map((n) => n.id)).toEqual(["h1"]);
    expect(collectHandoffs([OLD], second.seen).handoffs).toEqual([]);
  });

  it("does not hand off failures, skips or results without a session", () => {
    const first = collectHandoffs([], null);

    const { handoffs } = collectHandoffs(
      [RESULT_FAILED, RESULT_SKIPPED, { ...ready("h4", "2026-11-25T12:00:10Z"), handoff: null }],
      first.seen,
    );

    expect(handoffs).toEqual([]);
  });
});
