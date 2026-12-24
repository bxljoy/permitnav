// The conversation lives in this browser only (phase 6): it survives closing the tab on this
// device, it is sent back as `history` for follow-on questions, and the server stores none of it
// (except an answer the person chooses to save for review: see feedback.ts).

import type { AskResponse, ConversationSummary, StoredTurn } from "./api";

export interface UserTurn {
  role: "user";
  text: string;
  asOf: string | null; // the date the person asked about; null = today
  at: string; // when it was asked (ISO)
}

export interface AssistantTurn {
  role: "assistant";
  response: AskResponse;
  at: string;
  rated?: "helpful" | "not_helpful"; // the person's click under the answer, once made
  // Asked with an account that keeps conversations, and this answer could not be saved to it.
  unsaved?: boolean;
}

export type Turn = UserTurn | AssistantTurn;

/** Earlier questions the API uses for a follow-on: only the last few are read (intake). */
export const MAX_HISTORY = 6;

const STORED_CONVERSATION = "permitnav.conversation.v1";
const STORED_ACCESS = "permitnav.token";
const STORED_ID = "permitnav.conversation.id";
const STORED_OWNER = "permitnav.conversation.owner";

/** A short fingerprint of who the stored conversation belongs to: an account (its address,
 * not kept as such) or "token" for the shared access token. Not a secret and not for
 * security: only to notice that someone else has signed in to this browser. */
export function ownerOf(email: string | null): string {
  if (email === null) return "token";
  let hash = 0x811c9dc5; // FNV-1a
  for (const char of email.trim().toLowerCase()) {
    hash ^= char.codePointAt(0) ?? 0;
    hash = Math.imul(hash, 0x01000193) >>> 0;
  }
  return `account:${hash.toString(16)}`;
}

/** Whether the conversation kept in this browser is this person's to see: only when it is
 * recorded as theirs. A conversation with no owner recorded dates from before owners were
 * kept, when only the shared token existed: it passes for the token and for nobody else.
 * False means it must be cleared before anything is shown. Records the new owner either way. */
export function claimConversation(owner: string): boolean {
  try {
    const store = storage();
    const before = store?.getItem(STORED_OWNER) ?? null;
    store?.setItem(STORED_OWNER, owner);
    return before === owner || (before === null && owner === "token");
  } catch {
    return true; // storage blocked: nothing is kept between people either
  }
}

/** Whose the conversation kept in this browser is recorded as, without changing it; null:
 * nobody's (nothing was ever kept here, or storage is blocked). */
export function conversationOwner(): string | null {
  try {
    return storage()?.getItem(STORED_OWNER) ?? null;
  } catch {
    return null;
  }
}

export function isOwnerKey(key: string | null): boolean {
  return key === null || key === STORED_OWNER; // null: the whole storage was cleared
}

/** Forget whose conversation this browser held and how they left the list of conversations:
 * for an account that has been deleted, of which nothing is to stay here. */
export function forgetAccount(): void {
  try {
    storage()?.removeItem(STORED_OWNER);
    storage()?.removeItem(STORED_SIDE);
  } catch {
    // storage blocked: nothing was kept
  }
}

let idInMemory: string | null = null; // when storage is blocked: lasts until the tab closes

/** A random id for this conversation, made on its first question and forgotten when the
 * conversation is deleted. The server uses it only to show a conversation's questions
 * together in its technical records; it is tied to no person and says nothing about one. */
export function conversationId(): string {
  const valid = (id: string | null): id is string => !!id && /^[A-Za-z0-9_-]{16,64}$/.test(id);
  const store = storage();
  // With storage, the stored id is the only one: when another tab has deleted the
  // conversation, this tab must not bring the old id back from its own memory.
  let id: string | null = idInMemory;
  if (store) {
    try {
      id = store.getItem(STORED_ID);
    } catch {
      // unreadable: the one in memory
    }
  }
  if (!valid(id)) {
    const bytes = crypto.getRandomValues(new Uint8Array(16));
    id = btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }
  idInMemory = id;
  try {
    store?.setItem(STORED_ID, id);
  } catch {
    // full or blocked: kept in memory
  }
  return id;
}

/** The user's earlier questions in this conversation, oldest first, at most MAX_HISTORY. */
export function historyFor(turns: Turn[]): string[] {
  return turns
    .filter((t): t is UserTurn => t.role === "user")
    .map((t) => t.text)
    .slice(-MAX_HISTORY);
}

function storage(): Storage | null {
  try {
    return window.localStorage;
  } catch {
    return null; // blocked (private window, site data off): the page works, it just forgets
  }
}

export function loadTurns(): Turn[] {
  try {
    const raw = storage()?.getItem(STORED_CONVERSATION);
    const parsed: unknown = raw ? JSON.parse(raw) : [];
    return answered(Array.isArray(parsed) ? parsed.filter(isTurn) : []);
  } catch {
    return [];
  }
}

/** Without a trailing question that never got its answer (the tab closed while waiting, or
 * the request failed): it would otherwise be sent as history with every later question. */
export function answered(turns: Turn[]): Turn[] {
  let end = turns.length;
  while (end > 0 && turns[end - 1].role === "user") end--;
  return turns.slice(0, end);
}

export function saveTurns(turns: Turn[]): void {
  try {
    if (!turns.length) idInMemory = null; // an empty conversation: the next one gets a new id
    if (turns.length) storage()?.setItem(STORED_CONVERSATION, JSON.stringify(turns));
    else {
      storage()?.removeItem(STORED_CONVERSATION);
      storage()?.removeItem(STORED_ID);
    }
  } catch {
    // full or blocked: keep the conversation in memory only
  }
}

export function loadToken(): string | null {
  try {
    return storage()?.getItem(STORED_ACCESS) ?? null;
  } catch {
    return null;
  }
}

export function saveToken(token: string | null): void {
  try {
    if (token) storage()?.setItem(STORED_ACCESS, token);
    else storage()?.removeItem(STORED_ACCESS);
  } catch {
    // blocked: the token lasts until the tab closes
  }
}

function isTurn(value: unknown): value is Turn {
  if (typeof value !== "object" || value === null) return false;
  const t = value as Record<string, unknown>;
  if (t.role === "user") return typeof t.text === "string";
  if (t.role === "assistant") {
    const r = t.response as Record<string, unknown> | undefined;
    return typeof r === "object" && r !== null && typeof r.text === "string" && Array.isArray(r.citations);
  }
  return false;
}

// --- conversations kept in the person's account -------------------------------------------

/** A stored conversation as the turns the page shows. Anything that is not a whole question
 * or a whole answer is left out: half a turn must not be shown as one. */
export function turnsFrom(stored: StoredTurn[]): Turn[] {
  const turns: Turn[] = [];
  for (const turn of stored) {
    if (turn.role === "user" && typeof turn.text === "string") {
      turns.push({ role: "user", text: turn.text, asOf: turn.as_of ?? null, at: turn.at });
    } else if (turn.role === "assistant" && isTurn({ role: "assistant", response: turn.response })) {
      const rated = turn.rated === true ? "helpful" : turn.rated === false ? "not_helpful" : undefined;
      turns.push({ role: "assistant", response: turn.response as AskResponse, at: turn.at, ...(rated ? { rated } : {}) });
    }
  }
  return answered(turns);
}

/** What an answer is known by in this browser's own notes (which answers were saved for
 * review): in an account, the saved answer's id, which is the same on every visit; otherwise
 * (and for an answer that could not be saved) the moment it arrived here. */
export function answerKey(turn: AssistantTurn, kept: boolean): string {
  return kept && turn.response.message_id ? turn.response.message_id : turn.at;
}

/** The list after a question was answered in conversation `id`: that conversation first,
 * under its first question when it is new to the list. */
export function withAnswered(list: ConversationSummary[], id: string, question: string, now: string): ConversationSummary[] {
  const known = list.find((c) => c.id === id);
  return [{ id, title: known?.title ?? titleOf(question), updated_at: now }, ...list.filter((c) => c.id !== id)];
}

/** A conversation's title as the server makes it from the first question (conversations.py):
 * on one line, cut to 80 characters. */
export function titleOf(question: string): string {
  const line = question.replace(/\0/g, "").replace(/\s+/g, " ").trim();
  return line.length <= 80 ? line : line.slice(0, 79).trimEnd() + "…";
}

/** How many turns on the screen are stored in the account: every question with its answer,
 * except an answer that could not be saved (and the question it answers). */
export function storedCount(turns: Turn[]): number {
  return 2 * turns.filter((t) => t.role === "assistant" && !t.unsaved).length;
}

/** After a question whose reply never arrived: whether the stored conversation shows that
 * the server answered and kept it all the same (it then ends with that question's answer,
 * and holds more than the page had before asking). */
export function arrived(stored: Turn[], question: string, before: number): boolean {
  const last = stored.at(-2);
  return stored.length > before && last?.role === "user" && last.text === question.trim();
}

/** The list under the day each conversation was last used, in the order given (the most
 * recently used first): today, yesterday, the week before, and everything older. */
export function grouped(list: ConversationSummary[], now: Date = new Date()): { label: string; items: ConversationSummary[] }[] {
  // The start of a local day, so many days back: by the calendar, not by 24 hours, which a
  // day is not when the clocks change.
  const start = (back: number) => new Date(now.getFullYear(), now.getMonth(), now.getDate() - back).getTime();
  const labelOf = (at: string): string => {
    const time = new Date(at).getTime();
    if (Number.isNaN(time) || time >= start(0)) return "Today"; // unreadable: not hidden under "Older"
    if (time >= start(1)) return "Yesterday";
    if (time >= start(7)) return "Last 7 days";
    return "Older";
  };
  const groups: { label: string; items: ConversationSummary[] }[] = [];
  for (const one of list) {
    const label = labelOf(one.updated_at);
    const last = groups.at(-1);
    if (last?.label === label) last.items.push(one);
    else groups.push({ label, items: [one] });
  }
  return groups;
}

const STORED_SIDE = "permitnav.side";

/** Whether the person put the list of conversations away, or brought it out, on a wide
 * screen. A convenience kept in this browser; null: no choice made. */
export function loadSide(): "open" | "closed" | null {
  try {
    const kept = storage()?.getItem(STORED_SIDE);
    return kept === "open" || kept === "closed" ? kept : null;
  } catch {
    return null;
  }
}

export function saveSide(side: "open" | "closed"): void {
  try {
    storage()?.setItem(STORED_SIDE, side);
  } catch {
    // blocked: the choice lasts until the page is reloaded
  }
}
