import { collectHandoffs } from "./autoOpen";
import { NOTE_HANDOFF_FAILED, NOTE_HANDOFF_READY, NOTE_NEW_ARRIVAL } from "./test-data";
import type { AppNotification } from "./types";

const ready = (id: string, createdAt: string, read = false) =>
  ({ ...NOTE_HANDOFF_READY, id, created_at: createdAt, read }) satisfies AppNotification;

const OLD = ready("h1", "2026-11-25T12:00:00Z");
const NEW = ready("h2", "2026-11-25T12:00:05Z");
const READ = ready("h3", "2026-11-25T12:00:09Z", true);
const NO_SESSION = { ...ready("h4", "2026-11-25T12:00:10Z"), handoff: null };

describe("collectHandoffs", () => {
  it("on the first load, returns the unread handoffs with a session, oldest first", () => {
    const { handoffs, seen } = collectHandoffs(
      [NEW, READ, NOTE_HANDOFF_FAILED, OLD, NO_SESSION, NOTE_NEW_ARRIVAL],
      null,
    );

    expect(handoffs.map((n) => n.id)).toEqual(["h1", "h2"]);
    expect([...seen].sort()).toEqual(
      ["h1", "h2", "h3", "h4", NOTE_HANDOFF_FAILED.id, NOTE_NEW_ARRIVAL.id].sort(),
    );
  });

  it("afterwards, returns only handoffs not seen yet (read or not)", () => {
    const first = collectHandoffs([OLD], null);

    const { handoffs, seen } = collectHandoffs([READ, NEW, OLD], first.seen);

    expect(handoffs.map((n) => n.id)).toEqual(["h2", "h3"]);
    expect(seen.has("h1") && seen.has("h2") && seen.has("h3")).toBe(true);
  });

  it("never returns the same notification twice", () => {
    const first = collectHandoffs([OLD, NEW], null);

    expect(collectHandoffs([OLD, NEW], first.seen).handoffs).toEqual([]);
  });

  it("does not hand off failures or new-arrival notices", () => {
    const { handoffs } = collectHandoffs([NOTE_HANDOFF_FAILED, NOTE_NEW_ARRIVAL], null);

    expect(handoffs).toEqual([]);
  });
});
