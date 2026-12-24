// The PermitNav API, as the server returns it (src/permitnav/api.py).

export type Kind = "answered" | "follow_up" | "not_settled" | "out_of_scope" | "failed";

export interface Citation {
  marker: string;
  unit_id: string;
  heading: string;
  url: string;
  authority: string;
  dates: string;
  quote: string;
  translation: string;
  version_id?: number | null; // the exact wording cited (absent in conversations saved before)
}

export interface AskResponse {
  kind: Kind;
  text: string;
  citations: Citation[];
  credits: string[];
  as_of: string;
  notice: string;
  understood_as: string | null;
  situation: Record<string, string>;
  trace_id?: string | null; // the answer's technical record, when there is one (for a rating)
  recorded?: boolean; // this question was kept with its text (the maintainer's own)
  // The conversation in the person's account this answer was saved to. Null or absent: it
  // was not saved there (no account, or the saving failed).
  conversation_id?: string | null;
  message_id?: string | null; // the saved answer's own id, the same on every visit
  // Asked without an account: how many more questions this internet address may ask today.
  guest_left?: number | null;
}

export interface Source {
  unit_id: string;
  heading: string;
  authority: string;
  url: string;
  dates: string;
  text: string;
}

/** A failed request, with a message a person can act on. `signedOut`: the token was refused. */
export class ApiError extends Error {
  constructor(
    message: string,
    readonly signedOut = false,
    // What the server answered with, when it answered. Absent: the request or its reply was
    // lost on the way, and whether the server acted on it is not known.
    readonly status?: number,
  ) {
    super(message);
  }
}

/** What to tell the person when a request fails, per endpoint. */
interface Messages {
  invalid: string; // 422
  missing: string; // 404
  failed: string; // anything else
}

const QUESTION: Messages = {
  invalid: "The question could not be sent: it is empty or too long (2,000 characters at most).",
  missing: "PermitNav could not find what it needed. Try again.",
  failed: "The answer could not be prepared just now. Try again in a moment.",
};
const SOURCE: Messages = {
  invalid: "This source cannot be opened from here.",
  missing: "This source is no longer available.",
  failed: "The source could not be loaded just now. Try again, or open the original.",
};

const WITHDRAW: Messages = {
  invalid: "This submission cannot be withdrawn from here.",
  missing: "gone",
  failed: "It could not be withdrawn just now. Try again in a moment.",
};

/** The site's daily spend cap was reached (the server's 429): trying again today won't help. */
export const DAILY_LIMIT = "PermitNav has reached its limit for today. Try again tomorrow.";
/** A signed-in person's own limits, in the server's words (api.py): the day's questions are
 * used up, or they are coming faster than answers can be read. */
export const USER_DAILY_LIMIT = "You have reached your limit of questions for today. It starts again at midnight, Swedish time.";
export const TOO_FAST = "You are asking faster than PermitNav can answer. Wait a minute and ask again.";

/** The limits for asking without an account, in the server's words (api.py): this internet
 * address has asked its questions for today, or all such questions for today are used up.
 * Both are said with a way to sign in. */
export const GUEST_DAILY_LIMIT = "You have asked as many questions as one can in a day without an account. Sign in to go on: it is free.";
export const GUESTS_FULL = "PermitNav has answered as many questions without an account as it can today. Sign in to ask yours: it is free.";
/** Whether a message is one of those: the page then offers the way to sign in beside it. */
export function needsAccount(message: string | null): boolean {
  return message === GUEST_DAILY_LIMIT || message === GUESTS_FULL;
}

/** A question for a conversation in the person's account that is not there any more
 * (deleted, perhaps in another tab), and for one that holds as many questions as it may. */
export const CONVERSATION_GONE = "This conversation no longer exists. Start a new one.";
export const CONVERSATION_FULL = "This conversation is full. Start a new one to go on.";
/** The account keeps no more conversations: the server's own words for it (api.py). */
export const TOO_MANY_CONVERSATIONS = "Your account holds as many conversations as it can keep. Delete one to start another.";
/** The conversation holds other turns than this page shows (another tab, another device). */
export const CONVERSATION_CHANGED = "This conversation was continued somewhere else. It is shown as it is now.";

/** What to tell the person when a question fails with this status. `kept`: it was asked
 * in a conversation kept in their account, where "not found" means the conversation.
 * `said`: the server's message, shown only when it is one this page knows word for word. */
export function messageFor(status: number | undefined, kept = false, said?: string): string {
  if (status === 422) return QUESTION.invalid;
  if (status === 404) return kept ? CONVERSATION_GONE : QUESTION.missing;
  if (status === 409 && kept) return said === TOO_MANY_CONVERSATIONS || said === CONVERSATION_CHANGED ? said : CONVERSATION_FULL;
  // The person's own limit when the server says so in words this page knows; else the site's.
  if (status === 429) return said === USER_DAILY_LIMIT || said === TOO_FAST || needsAccount(said ?? null) ? (said as string) : DAILY_LIMIT;
  return QUESTION.failed;
}

/** How a request says who is asking. With an access token: the token. Signed in with an
 * account (`SESSION`): nothing, because the browser sends the session cookie itself, which
 * this page cannot read. */
export const SESSION = "";
/** Asking without an account, where the server offers it: the page says so with each
 * request, and the server counts it by the internet address it comes from. Never a token:
 * those are trimmed before they are kept, and this begins with a space. */
export const GUEST = " guest";
export function authorization(token: string): Record<string, string> {
  if (token === GUEST) return { "X-PermitNav-Guest": "1" };
  return token === SESSION ? {} : { Authorization: `Bearer ${token}` };
}
/** What a browser is told when the access token it holds is refused. */
export const TOKEN_REFUSED = "The access token was not accepted. Enter it again.";
/** The same, where the way back in is an account: there is nowhere to enter a token. */
export const TOKEN_REFUSED_SIGN_IN = "The access token saved in this browser is no longer accepted. Sign in with your email address or Google.";
/** What a page that asks without an account is told when the server no longer offers that. */
export const NO_GUESTS = "Asking without an account is not available just now. Sign in to go on.";
function signedOutMessage(token: string): string {
  if (token === GUEST) return NO_GUESTS;
  return token === SESSION ? "You have been signed out. Sign in again." : TOKEN_REFUSED;
}

async function call<T>(
  token: string,
  path: string,
  init: RequestInit = {},
  messages: Messages = QUESTION,
): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, {
      ...init,
      headers: { ...(init.headers ?? {}), ...authorization(token) },
    });
  } catch {
    throw new ApiError("Could not reach PermitNav. Check your connection and try again.");
  }
  if (response.status === 401) {
    throw new ApiError(signedOutMessage(token), true);
  }
  if (response.status === 422) throw new ApiError(messages.invalid);
  if (response.status === 404) throw new ApiError(messages.missing);
  if (!response.ok) throw new ApiError(messages.failed);
  return (await response.json()) as T;
}

/** `recorded`: questions sent with this token are kept with their text (the maintainer's own). */
export function checkToken(token: string): Promise<{ ok: boolean; recorded?: boolean }> {
  return call(token, "/auth-check");
}

/** A click under an answer: helpful or not. Only the click is sent, never any text.
 * Resolves with whether the server counted it. */
export async function rate(token: string, traceId: string | null | undefined, helpful: boolean, messageId?: string | null): Promise<boolean> {
  const reply = await call<{ saved?: boolean }>(token, "/rating", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    // `message_id`: an answer saved in the person's account, where the click is kept with it.
    body: JSON.stringify({ helpful, trace_id: traceId ?? null, ...(messageId ? { message_id: messageId } : {}) }),
  });
  return reply.saved === true;
}

/** The exact wording an answer cited. A POST body, so which sources a person opens never
 * appears in a URL or a server's access log. */
export function source(token: string, versionId: number): Promise<Source> {
  return call(
    token,
    "/source",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ version_id: versionId }),
    },
    SOURCE,
  );
}

export interface FeedbackCase {
  question: string;
  answer: string;
  comment: string;
  kind: Kind;
  as_of: string;
  cited: string[];
}

/** A failed save whose outcome is not known: the request may have reached the server. */
export const SAVE_UNSURE =
  "PermitNav did not confirm the save, so it may or may not be stored. Save again to be sure (it is stored only once), or cancel and it will be removed as soon as PermitNav can be reached.";

/** Save what the person confirmed in the form, under a withdrawal code made in the browser.
 * Only ever called from the form's Save button. Saving again with the same code replaces. */
export async function saveFeedback(token: string, feedback: FeedbackCase, code: string): Promise<void> {
  let response: Response;
  try {
    response = await fetch("/feedback", {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authorization(token) },
      body: JSON.stringify({ consent: true, withdraw_code: code, ...feedback }),
    });
  } catch {
    throw new ApiError(SAVE_UNSURE);
  }
  if (response.status === 401) throw new ApiError(signedOutMessage(token), true);
  if (response.status === 422) {
    // refused, so not stored: the server says what to remove, or that the queue is full
    const detail = await response.json().then((b: { detail?: unknown }) => b.detail, () => null);
    throw new ApiError(typeof detail === "string" ? detail : "This could not be saved as written. Check the text and the date, and try again.");
  }
  if (response.status === 429) {
    // the account's or visitor's limit, in the server's words; without them, nothing is known
    const detail = await response.json().then((b: { detail?: unknown } | null) => b?.detail, () => null);
    if (typeof detail === "string") throw new ApiError(detail);
  }
  if (!response.ok) throw new ApiError(SAVE_UNSURE); // a proxy error can follow a completed save
}

/** Undo a submission. Resolves also when there is nothing to undo (never stored, or
 * already reviewed and deleted). */
export async function withdrawFeedback(token: string, code: string): Promise<void> {
  const init = { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ withdraw_code: code }) };
  try {
    await call(token, "/feedback/withdraw", init, WITHDRAW);
  } catch (e) {
    if (e instanceof ApiError && e.message === WITHDRAW.missing) return;
    throw e;
  }
}

export type Stage = "understanding" | "searching" | "checking" | "writing";

/** Server-sent events, parsed from a fetch body (EventSource cannot POST or send a token). */
export function parseEvents(buffer: string): { events: { event: string; data: unknown }[]; rest: string } {
  const events: { event: string; data: unknown }[] = [];
  const blocks = buffer.replace(/\r\n?/g, "\n").split("\n\n"); // the standard allows CRLF and CR
  const rest = blocks.pop() ?? "";
  for (const block of blocks) {
    let event = "message";
    const data: string[] = [];
    for (const line of block.split("\n")) {
      const colon = line.indexOf(":");
      if (colon <= 0) continue;
      const field = line.slice(0, colon);
      const value = line.slice(colon + 1).replace(/^ /, ""); // one optional space after ':'
      if (field === "event") event = value;
      else if (field === "data") data.push(value);
    }
    if (data.length) {
      try {
        events.push({ event, data: JSON.parse(data.join("\n")) });
      } catch {
        // a malformed event is skipped; the answer or error event decides the outcome
      }
    }
  }
  return { events, rest };
}

/** Where a question belongs. In this browser: the earlier questions travel with it, under
 * the browser's own id for the conversation. In the person's account (`kept`): only which
 * stored conversation it continues (null: a new one); the server has the earlier questions. */
export type Place = { kept: false; history: string[]; conversation: string } | { kept: true; id: string | null; seen: number };

/** `seen`: how many of the stored conversation's turns this page shows, so the server can
 * refuse a question from a page that is behind (the conversation continued elsewhere). */
export function askBody(question: string, asOf: string | null, place: Place): Record<string, unknown> {
  if (!place.kept) return { question, as_of: asOf, history: place.history, conversation: place.conversation };
  return { question, as_of: asOf, conversation_id: place.id, ...(place.id ? { turns_seen: place.seen } : {}) };
}

/** /ask/stream: calls `onStage` as the answer is prepared, resolves with the answer. */
export async function askStream(
  token: string,
  question: string,
  asOf: string | null,
  place: Place,
  onStage: (stage: Stage) => void,
  signal?: AbortSignal,
): Promise<AskResponse> {
  let response: Response;
  try {
    response = await fetch("/ask/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json", ...authorization(token) },
      body: JSON.stringify(askBody(question, asOf, place)),
      signal,
    });
  } catch (e) {
    if (signal?.aborted) throw e;
    throw new ApiError("Could not reach PermitNav. Check your connection and try again.");
  }
  // With the status: the server answered, so it is known that nothing was asked or kept.
  if (response.status === 401) throw new ApiError(signedOutMessage(token), true, 401);
  if (response.status === 422) throw new ApiError(QUESTION.invalid, false, 422);
  if (response.status === 404) throw new ApiError(QUESTION.missing, false, 404);
  if (response.status === 429) throw new ApiError(DAILY_LIMIT, false, 429);
  if (!response.ok) throw new ApiError(QUESTION.failed, false, response.status);
  if (!response.body) throw new ApiError(QUESTION.failed);
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  for (;;) {
    const { done, value } = await reader.read();
    if (value) buffer += decoder.decode(value, { stream: true });
    const parsed = parseEvents(done ? buffer + "\n\n" : buffer);
    buffer = parsed.rest;
    for (const { event, data } of parsed.events) {
      if (event === "stage") onStage((data as { stage: Stage }).stage);
      else if (event === "answer") {
        void reader.cancel().catch(() => {}); // done: release the connection
        return data as AskResponse;
      } else if (event === "error") {
        const { status, message } = data as { status?: number; message?: string };
        throw new ApiError(messageFor(status, place.kept, message), false, status ?? 500);
      }
    }
    if (done) throw new ApiError(QUESTION.failed); // ended without an answer
  }
}

// --- accounts (sign-in with a link by email or with Google; off unless the server says so) ---

/** Who runs the site and how to reach them, as the server states it (for the privacy notice). */
export interface Operator {
  name?: string;
  contact?: string;
  policy?: string; // their own general privacy policy, if they have one
}

export interface AuthConfig {
  enabled: boolean;
  operator?: Operator;
  google?: boolean;
  registration?: "open" | "closed";
  conversations?: boolean; // a signed-in person's conversations are kept on the server
  deletions_replayed?: boolean; // deletions are listed outside the database and applied again after a restore
  tokens?: boolean; // beside accounts, a request may also come in with an access token
  daily_questions?: number; // questions one account may ask in a Stockholm day, where there is a limit
  guest_questions?: number; // questions one internet address may ask in a day without an account, where that is offered
  maintainer_token?: boolean; // ... and the maintainer's own token is one (its questions are recorded in full)
  mcp?: boolean; // an AI assistant may be connected over MCP, signed in as the person
}

const UNREACHABLE = "PermitNav could not be reached just now. Try again in a moment.";

/** Whether the server has accounts switched on. A server that cannot be reached is an
 * error, not "no": taking it for "no" would show a signed-in person the token screen. */
export async function authConfig(): Promise<AuthConfig> {
  let response: Response;
  try {
    response = await fetch("/auth/config");
  } catch {
    throw new ApiError(UNREACHABLE);
  }
  if (response.status === 404) return { enabled: false }; // a server from before accounts
  if (!response.ok) throw new ApiError(UNREACHABLE);
  const config = (await response.json().catch(() => null)) as AuthConfig | null;
  if (config === null || typeof config.enabled !== "boolean") throw new ApiError(UNREACHABLE);
  return config.enabled ? config : { enabled: false, ...(config.operator ? { operator: config.operator } : {}) };
}

export interface Account {
  email: string;
  role: string;
  recorded: boolean;
}

/** Who is signed in; null when nobody is. Anything else the server says is an error. */
export async function account(): Promise<Account | null> {
  let response: Response;
  try {
    response = await fetch("/me");
  } catch {
    throw new ApiError(UNREACHABLE);
  }
  if (response.status === 401) return null;
  if (!response.ok) throw new ApiError(UNREACHABLE);
  return (await response.json()) as Account;
}

async function post(path: string, body: unknown): Promise<Response> {
  try {
    return await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
  } catch {
    throw new ApiError("Could not reach PermitNav. Check your connection and try again.");
  }
}

/** Ask for a sign-in link. The server answers the same for every address, so this says
 * only that the request went through. */
export async function startEmailLink(email: string): Promise<void> {
  const response = await post("/auth/email/start", { email });
  if (response.ok) return;
  if (response.status === 422) throw new ApiError("That does not look like an email address.");
  if (response.status === 429) throw new ApiError("Too many links were asked for. Try again in an hour.");
  throw new ApiError(signInProblem(response.status, await detailOf(response)));
}

function detailOf(response: Response): Promise<string> {
  return response.json().then(
    (b: { detail?: unknown }) => (typeof b.detail === "string" ? b.detail : ""),
    () => "",
  );
}

/** What the page should do after trying to complete a sign-in with the link's code.
 * "need-email": the link was opened in a browser that did not ask for it. "refused": the
 * provider did not take the code with the address it was given, which is also what happens
 * when this browser last asked a link for another address: the person may name the one. */
export type Finished = "signed-in" | "need-email" | "refused";

export const LINK_REFUSED =
  "That did not work. If the link was sent to another address than you last asked for here, enter that address and try again. Otherwise the link has been used or is too old: ask for a new one.";

export async function finishEmailLink(code: string, email?: string): Promise<Finished> {
  const response = await post("/auth/email/finish", email ? { code, email } : { code });
  if (response.ok) return "signed-in";
  const detail = await detailOf(response);
  if (response.status === 400) return detail.startsWith("which email") ? "need-email" : "refused";
  if (response.status === 422) throw new ApiError("That does not look like an email address.");
  throw new ApiError(signInProblem(response.status, detail));
}

/** Why a sign-in did not happen, for the person, from the status and the server's own
 * fixed wording (never shown as such). */
export function signInProblem(status: number, detail = ""): string {
  if (status === 403 && detail.startsWith("registration")) return "Registration is not open yet.";
  if (status === 403) return "This page could not confirm where the request came from. Reload it and try again.";
  if (status === 429) return "Too many attempts. Try again later.";
  if (status >= 500) return "Signing in is not available just now. Try again in a moment.";
  return "That link did not work: it may have been used already or be too old. Ask for a new one.";
}

/** The word the server puts in the address after a round trip to Google (`/?signin=…`). */
export function googleOutcome(search: string): string | null {
  const outcome = new URLSearchParams(search).get("signin");
  if (!outcome || outcome === "ok") return null;
  if (outcome === "closed") return signInProblem(403, "registration");
  if (outcome === "unavailable") return signInProblem(503);
  return "Signing in with Google did not work. Try again, or use a link by email.";
}

/** The one-time code in the address the emailed link opens, or null. */
export function linkCode(search: string): string | null {
  const code = new URLSearchParams(search).get("oobCode");
  return code && code.length >= 8 ? code : null;
}

/** End the session on the server. False when that could not be confirmed: the person is
 * then still signed in, and must be told so. */
export async function signOut(): Promise<boolean> {
  try {
    return (await post("/auth/logout", {})).ok;
  } catch {
    return false;
  }
}

// --- conversations kept in the person's account (only when the server says it keeps them) ---

export interface ConversationSummary {
  id: string;
  title: string;
  updated_at: string;
}

/** One stored question, or one stored answer in the shape it was first sent. */
export interface StoredTurn {
  role: "user" | "assistant";
  at: string;
  text?: string | null;
  as_of?: string | null; // the date the person asked about, when they chose one
  response?: AskResponse | null;
  rated?: boolean | null;
}

const CONVERSATIONS: Messages = {
  invalid: "This conversation cannot be opened from here.",
  missing: CONVERSATION_GONE,
  failed: "Your conversations could not be loaded just now. Try again in a moment.",
};
const DELETING: Messages = {
  invalid: "This conversation cannot be deleted from here.",
  missing: "gone",
  failed: "The conversation could not be deleted just now. It is still in your account. Try again.",
};

/** A conversation is named in the request's body, never in its address. */
function named(id: string): RequestInit {
  return { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id }) };
}

/** The person's own conversations, the most recently used first. */
export async function listConversations(): Promise<ConversationSummary[]> {
  const reply = await call<{ conversations?: ConversationSummary[] }>(SESSION, "/conversations", {}, CONVERSATIONS);
  return Array.isArray(reply.conversations) ? reply.conversations : [];
}

export async function openConversation(id: string): Promise<StoredTurn[]> {
  const reply = await call<{ turns?: StoredTurn[] }>(SESSION, "/conversations/open", named(id), CONVERSATIONS);
  return Array.isArray(reply.turns) ? reply.turns : [];
}

/** Delete one from the account. One that is already gone counts as deleted. */
export async function deleteConversation(id: string): Promise<void> {
  try {
    await call(SESSION, "/conversations/delete", named(id), DELETING);
  } catch (e) {
    if (e instanceof ApiError && e.message === "gone") return;
    throw e;
  }
}


// --- one's own account: a copy of what is kept, and deleting it (the server's own words) ---

export const WRONG_CONFIRMATION = "That is not the address of this account. Nothing was deleted.";
export const NOT_DELETED = "Your account could not be deleted just now. Nothing was deleted. Try again later.";
export const NOT_FINISHED = "Deleting your account did not finish. It will be completed automatically; you do not need to ask again.";
export const DELETION_UNKNOWN = "We could not tell whether your account was deleted. Look again in a few minutes: if you are signed out, it was.";
export const EXPORT_TOO_OFTEN = "You have downloaded your data several times this hour. Try again later.";
const NOT_SIGNED_IN = "You have been signed out. Sign in again.";

/** Remove every conversation in the account; how many there were. */
export async function deleteAllConversations(): Promise<number> {
  const response = await post("/conversations/delete-all", {});
  if (response.status === 401) throw new ApiError(NOT_SIGNED_IN, true);
  if (!response.ok) throw new ApiError("Your conversations could not be deleted just now. They are still in your account. Try again.");
  return ((await response.json()) as { deleted: number }).deleted;
}

/** Remove the account with everything in it. `confirm`: its address, typed by the person. */
export async function deleteAccount(confirm: string): Promise<void> {
  const response = await post("/account/delete", { confirm });
  if (response.ok) return;
  if (response.status === 401) throw new ApiError(NOT_SIGNED_IN, true, 401);
  if (response.status === 400 || response.status === 422) throw new ApiError(WRONG_CONFIRMATION, false, response.status);
  // Only the server's own words are repeated: that nothing was deleted, or that the
  // deletion is written down and will be completed. Anything else (a gateway's error while
  // the server was restarting, a reply that cannot be read) says nothing about what the
  // server did, and is treated like a reply that never came: no status.
  const detail = await response.json().then((body: { detail?: unknown }) => body.detail, () => null);
  if (detail === NOT_DELETED || detail === NOT_FINISHED) throw new ApiError(detail, false, response.status);
  throw new ApiError(DELETION_UNKNOWN);
}

/** The copy of everything kept about the signed-in person, and the name the server gives the file. */
export async function exportAccount(): Promise<{ blob: Blob; name: string }> {
  const response = await post("/account/export", {}); // a POST: only our own pages can ask
  if (response.status === 401) throw new ApiError(NOT_SIGNED_IN, true);
  if (response.status === 429) throw new ApiError(EXPORT_TOO_OFTEN);
  if (!response.ok) throw new ApiError("The copy could not be made just now. Try again in a moment.");
  const named = /filename="([\w.-]+)"/.exec(response.headers.get("Content-Disposition") ?? "");
  return { blob: await response.blob(), name: named?.[1] ?? "permitnav-my-data.json" };
}
