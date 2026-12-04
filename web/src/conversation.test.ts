import { afterEach, describe, expect, it } from "vitest";
import { answerKey, answered, arrived, grouped, loadSide, saveSide, storedCount, titleOf, turnsFrom, withAnswered, claimConversation, conversationId, conversationOwner, ownerOf, historyFor, loadToken, loadTurns, MAX_HISTORY, saveToken, saveTurns, type Turn } from "./conversation";

function fakeStorage(): Storage {
  const data = new Map<string, string>();
  return {
    get length() { return data.size; },
    clear: () => data.clear(),
    getItem: (k) => data.get(k) ?? null,
    key: (i) => [...data.keys()][i] ?? null,
    removeItem: (k) => void data.delete(k),
    setItem: (k, v) => void data.set(k, v),
  };
}

const user = (text: string): Turn => ({ role: "user", text, asOf: null, at: "2026-11-24T10:00:00Z" });

afterEach(() => {
  delete (globalThis as { window?: unknown }).window;
});

describe("conversation memory", () => {
  it("sends only the user's earlier questions, the last few", () => {
    const turns = Array.from({ length: 9 }, (_, i) => user(`q${i}`));
    expect(historyFor(turns)).toEqual(["q3", "q4", "q5", "q6", "q7", "q8"]);
    expect(historyFor(turns)).toHaveLength(MAX_HISTORY);
  });

  it("round-trips through browser storage and forgets on delete", () => {
    (globalThis as { window?: unknown }).window = { localStorage: fakeStorage() };
    const pair: Turn[] = [user("Lönekrav?"), { role: "assistant", at: "x", response: { kind: "answered",
      text: "Svar.", citations: [], credits: [], as_of: "2026-11-24", notice: "", understood_as: null,
      situation: {} } }];
    saveTurns(pair);
    expect(loadTurns()).toEqual(pair);
    saveTurns([]);
    expect(loadTurns()).toEqual([]);
    saveToken("t");
    expect(loadToken()).toBe("t");
    saveToken(null);
    expect(loadToken()).toBeNull();
  });

  it("drops a trailing question that never got its answer", () => {
    const reply: Turn = {
      role: "assistant", at: "x",
      response: { kind: "answered", text: "Svar.", citations: [], credits: [], as_of: "2026-11-24",
                  notice: "", understood_as: null, situation: {} },
    };
    expect(answered([user("q1"), reply, user("q2")])).toEqual([user("q1"), reply]);
    (globalThis as { window?: unknown }).window = { localStorage: fakeStorage() };
    saveTurns([user("q1"), reply, user("lost on reload")]);
    expect(historyFor(loadTurns())).toEqual(["q1"]); // never sent as history later
  });

  it("survives broken or blocked storage", () => {
    const storage = fakeStorage();
    storage.setItem("permitnav.conversation.v1", "{not json");
    (globalThis as { window?: unknown }).window = { localStorage: storage };
    expect(loadTurns()).toEqual([]);
    const ok: Turn = { role: "assistant", at: "x", response: { kind: "answered", text: "ok", citations: [],
      credits: [], as_of: "2026-11-24", notice: "", understood_as: null, situation: {} } };
    storage.setItem("permitnav.conversation.v1", JSON.stringify([{ role: "user", text: 3 }, ok]));
    expect(loadTurns()).toEqual([ok]);
    (globalThis as { window?: unknown }).window = {
      get localStorage(): Storage { throw new Error("blocked"); },
    };
    expect(loadTurns()).toEqual([]);
    expect(() => saveTurns([user("x")])).not.toThrow();
  });

  it("keeps one random id per conversation and makes a new one after a delete", () => {
    (globalThis as { window?: unknown }).window = { localStorage: fakeStorage() };
    const first = conversationId();
    expect(first).toMatch(/^[A-Za-z0-9_-]{22}$/);
    saveTurns([user("q"), { role: "assistant", response: { text: "a", citations: [] } as never, at: "t" }]);
    expect(conversationId()).toBe(first); // the same conversation, also after a reload
    saveTurns([]); // deleted, or signed out
    expect(conversationId()).not.toBe(first);
  });

  it("does not bring a deleted conversation's id back from another tab's memory", () => {
    const shared = fakeStorage();
    (globalThis as { window?: unknown }).window = { localStorage: shared };
    const first = conversationId(); // this tab now also remembers it
    shared.removeItem("permitnav.conversation.id"); // another tab deleted the conversation
    expect(conversationId()).not.toBe(first);
  });

  it("still gives a conversation an id when storage is blocked", () => {
    (globalThis as { window?: unknown }).window = { get localStorage(): Storage { throw new Error("blocked"); } };
    const first = conversationId();
    expect(conversationId()).toBe(first);
    saveTurns([]);
    expect(conversationId()).not.toBe(first);
  });
});

describe("whose conversation is in this browser", () => {
  it("fingerprints an account without keeping its address, the same however it is typed", () => {
    expect(ownerOf("Anna@Example.org ")).toBe(ownerOf("anna@example.org"));
    expect(ownerOf("anna@example.org")).not.toBe(ownerOf("bert@example.org"));
    expect(ownerOf("anna@example.org")).not.toContain("anna");
    expect(ownerOf(null)).toBe("token");
  });
  it("is shown only to the person it is recorded as belonging to", () => {
    (globalThis as { window?: unknown }).window = { localStorage: fakeStorage() };
    const anna = ownerOf("anna@example.org");
    const bert = ownerOf("bert@example.org");
    expect(claimConversation(anna)).toBe(false); // nobody's on record: not shown to an account
    expect(claimConversation(anna)).toBe(true); // hers now
    expect(claimConversation(bert)).toBe(false); // someone else signs in: cleared first
    expect(claimConversation(bert)).toBe(true);
    expect(claimConversation("token")).toBe(false); // and the shared token is someone else too
  });
  it("lets a conversation from before owners were kept pass for the token only", () => {
    (globalThis as { window?: unknown }).window = { localStorage: fakeStorage() };
    expect(claimConversation("token")).toBe(true);
    expect(claimConversation(ownerOf("anna@example.org"))).toBe(false);
  });
});

describe("a conversation kept in an account", () => {
  const response = { kind: "answered" as const, text: "Svar.", citations: [], credits: [], as_of: "2026-11-30", notice: "n", understood_as: null, situation: {}, trace_id: "t".repeat(32) };

  it("comes back as the turns the page shows, with the date asked about and the click made", () => {
    const turns = turnsFrom([
      { role: "user", at: "2026-11-30T10:00:00Z", text: "Lönekrav?", as_of: "2026-06-01" },
      { role: "assistant", at: "2026-11-30T10:00:05Z", response, rated: false },
      { role: "user", at: "2026-11-30T10:01:00Z", text: "Och sambo?" },
      { role: "assistant", at: "2026-11-30T10:01:05Z", response, rated: null },
    ]);
    expect(turns).toEqual([
      { role: "user", text: "Lönekrav?", asOf: "2026-06-01", at: "2026-11-30T10:00:00Z" },
      { role: "assistant", response, at: "2026-11-30T10:00:05Z", rated: "not_helpful" },
      { role: "user", text: "Och sambo?", asOf: null, at: "2026-11-30T10:01:00Z" },
      { role: "assistant", response, at: "2026-11-30T10:01:05Z" },
    ]);
  });

  it("leaves out half a turn and a last question without its answer", () => {
    const turns = turnsFrom([
      { role: "user", at: "a", text: "q?" },
      { role: "assistant", at: "b", response: null },
      { role: "assistant", at: "c", response },
      { role: "user", at: "d", text: null },
      { role: "user", at: "e", text: "unanswered" },
    ]);
    expect(turns.map((t) => t.at)).toEqual(["a", "c"]);
  });

  it("knows a saved answer by its id, which is the same on every visit", () => {
    const saved = { ...response, message_id: "5d0e3c1e-58a7-4f0e-9a51-2c6f0d1b7a10" };
    const turn = { role: "assistant" as const, response: saved, at: "2026-11-30T10:00:05Z" };
    expect(answerKey(turn, true)).toBe(saved.message_id);
    expect(answerKey(turn, false)).toBe(turn.at); // in a browser's own conversation: as before
    expect(answerKey({ ...turn, response }, true)).toBe(turn.at); // one that could not be saved
  });

  it("lists the conversation just answered first, under its first question", () => {
    const list = [{ id: "a", title: "Första", updated_at: "1" }, { id: "b", title: "Andra", updated_at: "0" }];
    expect(withAnswered(list, "b", "ignored", "2")).toEqual([{ id: "b", title: "Andra", updated_at: "2" }, list[0]]);
    expect(withAnswered(list, "c", "  Ny\n fråga? ", "2")[0]).toEqual({ id: "c", title: "Ny fråga?", updated_at: "2" });
    expect(withAnswered(list, "c", "q", "2")).toHaveLength(3);
  });

  it("titles a new conversation as the server will: one line, 80 characters at most", () => {
    expect(titleOf("  Ny\n fråga? ")).toBe("Ny fråga?");
    expect(titleOf("ord ".repeat(40))).toBe("ord ".repeat(20).slice(0, 79).trimEnd() + "…");
    expect(titleOf("x".repeat(80))).toHaveLength(80);
    expect(titleOf("x".repeat(81))).toBe("x".repeat(79) + "…");
  });

  it("counts the turns the account holds, not an answer that could not be saved", () => {
    const q = (text: string): Turn => ({ role: "user", text, asOf: null, at: "a" });
    const a = (unsaved = false): Turn => ({ role: "assistant", response, at: "b", ...(unsaved ? { unsaved } : {}) });
    expect(storedCount([])).toBe(0);
    expect(storedCount([q("1"), a(), q("2"), a()])).toBe(4);
    expect(storedCount([q("1"), a(), q("2"), a(true), q("3")])).toBe(2);
  });

  it("recognises that a question whose reply was lost was answered and kept after all", () => {
    const q = (text: string): Turn => ({ role: "user", text, asOf: null, at: "a" });
    const a: Turn = { role: "assistant", response, at: "b" };
    expect(arrived([q("Första?"), a], " Första? ", 0)).toBe(true); // a first question
    expect(arrived([q("1"), a, q("Och sedan?"), a], "Och sedan?", 2)).toBe(true);
    expect(arrived([q("1"), a], "Och sedan?", 2)).toBe(false); // not there: ask again
    expect(arrived([q("Samma?"), a], "Samma?", 2)).toBe(false); // the earlier, same question is not it
    expect(arrived([q("1"), a, q("Annat?"), a], "Och sedan?", 2)).toBe(false); // another tab's question
    expect(arrived([], "q", 0)).toBe(false);
  });
});

describe("the list of an account's conversations", () => {
  const NOW = new Date("2026-11-30T12:00:00");
  const at = (updated_at: string, id = updated_at) => ({ id, title: id, updated_at });

  it("is shown under the day each was last used, in the order the server gave", () => {
    const list = [at("2026-11-30T11:59:00"), at("2026-11-30T00:00:00"), at("2026-11-29T23:59:59"), at("2026-11-29T00:00:00"),
      at("2026-11-28T23:59:59"), at("2026-11-23T00:00:00"), at("2026-11-22T23:59:59"), at("2025-01-01T00:00:00")];
    expect(grouped(list, NOW).map((g) => [g.label, g.items.length])).toEqual([["Today", 2], ["Yesterday", 2], ["Last 7 days", 2], ["Older", 2]]);
    expect(grouped(list, NOW).flatMap((g) => g.items)).toEqual(list); // none lost, none moved
    expect(grouped([], NOW)).toEqual([]);
  });

  it("goes by the calendar when the clocks change, not by 24 hours", () => {
    // Local midnights, whatever the zone the tests run in: a day back is yesterday's whole day.
    const monday = new Date(2026, 9, 26, 9, 0, 0); // the day after Sweden's clocks go back
    const local = (d: Date) => ({ id: String(d.getTime()), title: "t", updated_at: d.toISOString() });
    const labels = (d: Date) => grouped([local(d)], monday).map((g) => g.label);
    expect(labels(new Date(2026, 9, 25, 0, 30))).toEqual(["Yesterday"]); // half past midnight on Sunday
    expect(labels(new Date(2026, 9, 24, 23, 30))).toEqual(["Last 7 days"]);
    expect(labels(new Date(2026, 9, 19, 0, 0))).toEqual(["Last 7 days"]);
    expect(labels(new Date(2026, 9, 18, 23, 59))).toEqual(["Older"]);
  });

  it("does not hide one whose time cannot be read", () => {
    expect(grouped([at("not a time")], NOW)).toEqual([{ label: "Today", items: [at("not a time")] }]);
  });

  it("remembers whether the list was put away, when the browser lets it", () => {
    (globalThis as { window?: unknown }).window = { localStorage: fakeStorage() };
    expect(loadSide()).toBeNull();
    saveSide("closed");
    expect(loadSide()).toBe("closed");
    (globalThis as { window?: unknown }).window = { get localStorage(): Storage { throw new Error("blocked"); } };
    expect(loadSide()).toBeNull();
    expect(() => saveSide("open")).not.toThrow();
  });
});

describe("whose the browser's conversation is, before anyone enters", () => {
  it("is read without being changed, so that a visitor is not let in over somebody's own", () => {
    (globalThis as { window?: unknown }).window = { localStorage: fakeStorage() };
    expect(conversationOwner()).toBeNull(); // nothing was ever kept here
    const anna = ownerOf("anna@example.org");
    claimConversation(anna);
    expect(conversationOwner()).toBe(anna);
    expect(conversationOwner()).toBe(anna); // looking does not claim
    expect(claimConversation("guest")).toBe(false); // entering as a visitor would clear hers
    expect(conversationOwner()).toBe("guest");
    (globalThis as { window?: unknown }).window = { get localStorage(): Storage { throw new Error("blocked"); } };
    expect(conversationOwner()).toBeNull();
  });
});
