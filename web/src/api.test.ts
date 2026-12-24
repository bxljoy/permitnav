import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, askBody, askStream, TOO_FAST, USER_DAILY_LIMIT, CONVERSATION_CHANGED, CONVERSATION_FULL, CONVERSATION_GONE, TOO_MANY_CONVERSATIONS, DAILY_LIMIT, deleteConversation, listConversations, messageFor, openConversation, type Place, parseEvents, rate, authorization, GUEST, GUEST_DAILY_LIMIT, GUESTS_FULL, needsAccount, NO_GUESTS, source, googleOutcome, linkCode, SESSION, signInProblem, account, authConfig, finishEmailLink, saveFeedback, SAVE_UNSURE, signOut, withdrawFeedback } from "./api";

const ANSWER = { kind: "answered", text: "Svar.", citations: [], credits: [], as_of: "2026-11-24", notice: "",
  understood_as: null, situation: {} };

function streamOf(chunks: string[], status = 200): Response {
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const c of chunks) controller.enqueue(new TextEncoder().encode(c));
      controller.close();
    },
  });
  return new Response(body, { status, headers: { "Content-Type": "text/event-stream" } });
}

afterEach(() => vi.unstubAllGlobals());

const HERE: Place = { kept: false, history: [], conversation: "c0nversation-id-0001" };

describe("server-sent events", () => {
  it("accepts CRLF line breaks and 'data:' without a space", () => {
    const { events } = parseEvents('event:stage\r\ndata:{"stage":"writing"}\r\n\r\n');
    expect(events).toEqual([{ event: "stage", data: { stage: "writing" } }]);
  });

  it("keeps an unfinished event for the next chunk", () => {
    const { events, rest } = parseEvents('event: stage\ndata: {"stage":"searching"}\n\nevent: ans');
    expect(events).toEqual([{ event: "stage", data: { stage: "searching" } }]);
    expect(rest).toBe("event: ans");
  });

  it("reports each stage and returns the answer, however the stream is split", async () => {
    const whole = `event: stage\ndata: {"stage":"searching"}\n\nevent: stage\ndata: {"stage":"writing"}\n\n` +
      `event: answer\ndata: ${JSON.stringify(ANSWER)}\n\n`;
    const chunks = [whole.slice(0, 17), whole.slice(17, 60), whole.slice(60)]; // mid-event splits
    vi.stubGlobal("fetch", vi.fn(async () => streamOf(chunks)));
    const stages: string[] = [];
    const answer = await askStream("t", "q?", null, HERE, (s) => stages.push(s));
    expect(stages).toEqual(["searching", "writing"]);
    expect(answer.text).toBe("Svar.");
  });

  it("turns an error event, or a stream without an answer, into a message", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => streamOf(['event: error\ndata: {"status":502,"message":"x"}\n\n'])));
    await expect(askStream("t", "q?", null, HERE, () => {})).rejects.toBeInstanceOf(ApiError);
    vi.stubGlobal("fetch", vi.fn(async () => streamOf(['event: stage\ndata: {"stage":"searching"}\n\n'])));
    await expect(askStream("t", "q?", null, HERE, () => {})).rejects.toThrow("could not be prepared");
    vi.stubGlobal("fetch", vi.fn(async () => streamOf([], 401)));
    await expect(askStream("t", "q?", null, HERE, () => {})).rejects.toMatchObject({ signedOut: true });
  });

  it("says the daily limit was reached, whether it comes as a status or as an event", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => streamOf(['event: error\ndata: {"status":429,"message":"x"}\n\n'])));
    await expect(askStream("t", "q?", null, HERE, () => {})).rejects.toThrow(DAILY_LIMIT);
    vi.stubGlobal("fetch", vi.fn(async () => streamOf([], 429)));
    await expect(askStream("t", "q?", null, HERE, () => {})).rejects.toThrow(DAILY_LIMIT);
    expect(messageFor(502)).not.toBe(DAILY_LIMIT);
  });

  it("sends the conversation id with a question, and a rating as a click without text", async () => {
    const whole = `event: answer\ndata: ${JSON.stringify(ANSWER)}\n\n`;
    const fetched = vi.fn(async (_url: string, _init?: RequestInit) => streamOf([whole]));
    vi.stubGlobal("fetch", fetched);
    await askStream("t", "q?", null, { kept: false, history: ["earlier"], conversation: "c0nversation-id-0001" }, () => {});
    expect(JSON.parse(String(fetched.mock.calls[0][1]?.body))).toEqual({ question: "q?", as_of: null, history: ["earlier"], conversation: "c0nversation-id-0001" });

    const posted = vi.fn(async (_url: string, _init?: RequestInit) => new Response(JSON.stringify({ saved: true }), { status: 200 }));
    vi.stubGlobal("fetch", posted);
    expect(await rate("t", "0123456789abcdef0123456789abcdef", false)).toBe(true);
    expect(posted.mock.calls[0][0]).toBe("/rating");
    expect(JSON.parse(String(posted.mock.calls[0][1]?.body))).toEqual({ helpful: false, trace_id: "0123456789abcdef0123456789abcdef" });
    await rate("t", undefined, true); // an answer from before ratings: counted, tied to nothing
    expect(JSON.parse(String(posted.mock.calls[1][1]?.body))).toEqual({ helpful: true, trace_id: null });
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify({ saved: false }), { status: 200 })));
    expect(await rate("t", null, true)).toBe(false); // not counted: the page keeps its buttons
  });
});

describe("signing in with an account", () => {
  it("sends no token when signed in with a session: the cookie is the browser's to send", () => {
    expect(authorization(SESSION)).toEqual({});
    expect(authorization("abc")).toEqual({ Authorization: "Bearer abc" });
  });
  it("reads the one-time code from the address the emailed link opens, and nothing else", () => {
    expect(linkCode("?apiKey=k&oobCode=AbCdEfGh123&mode=signIn&lang=en")).toBe("AbCdEfGh123");
    expect(linkCode("?mode=signIn")).toBeNull();
    expect(linkCode("?oobCode=short")).toBeNull();
    expect(linkCode("")).toBeNull();
  });
  it("turns the server's one word after Google into a message, and success into none", () => {
    expect(googleOutcome("?signin=ok")).toBeNull();
    expect(googleOutcome("")).toBeNull();
    expect(googleOutcome("?signin=closed")).toBe("Registration is not open yet.");
    expect(googleOutcome("?signin=unavailable")).toContain("not available just now");
    expect(googleOutcome("?signin=refused")).toContain("did not work");
    expect(googleOutcome("?signin=<script>")).toContain("did not work"); // never echoed
  });
  it("says why a sign-in did not happen without repeating anything the server said", () => {
    expect(signInProblem(403, "registration is not open yet")).toBe("Registration is not open yet.");
    expect(signInProblem(403, "not from this site")).toContain("Reload it and try again"); // not "registration"
    for (const status of [500, 502, 503, 504]) expect(signInProblem(status)).toContain("not available just now");
    expect(signInProblem(400)).toContain("Ask for a new one");
  });
});

describe("asking the server who is signed in", () => {
  afterEach(() => vi.unstubAllGlobals());
  const answers = (status: number, body: unknown = {}) =>
    vi.stubGlobal("fetch", vi.fn(async () => new Response(JSON.stringify(body), { status })));

  it("takes only a 401 for 'nobody': a server that is away is an error, not a sign-out", async () => {
    answers(401);
    expect(await account()).toBeNull();
    answers(200, { email: "a@x.se", role: "user", recorded: false });
    expect((await account())?.email).toBe("a@x.se");
    for (const status of [500, 502, 503]) {
      answers(status);
      await expect(account()).rejects.toThrow("could not be reached");
    }
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("offline"); }));
    await expect(account()).rejects.toThrow("could not be reached");
  });
  it("takes accounts for off only when the server says so, or is from before accounts", async () => {
    answers(200, { enabled: false });
    expect(await authConfig()).toEqual({ enabled: false });
    answers(404);
    expect(await authConfig()).toEqual({ enabled: false });
    answers(200, { enabled: true, google: true, registration: "closed" });
    expect((await authConfig()).registration).toBe("closed");
    answers(502);
    await expect(authConfig()).rejects.toThrow("could not be reached");
    vi.stubGlobal("fetch", vi.fn(async () => new Response("<html>", { status: 200 }))); // a proxy's page
    await expect(authConfig()).rejects.toThrow("could not be reached");
  });
  it("tells a link refused apart from one opened elsewhere, and both from a server error", async () => {
    answers(400, { detail: "which email address was the link sent to?" });
    expect(await finishEmailLink("code-code")).toBe("need-email");
    answers(400, { detail: "the sign-in was refused" });
    expect(await finishEmailLink("code-code")).toBe("refused"); // the person may name the address
    answers(200, { signed_in: true });
    expect(await finishEmailLink("code-code", "a@x.se")).toBe("signed-in");
    answers(502);
    await expect(finishEmailLink("code-code")).rejects.toThrow("not available just now");
    answers(403, { detail: "registration is not open yet" });
    await expect(finishEmailLink("code-code")).rejects.toThrow("Registration is not open yet.");
  });
  it("says whether signing out was confirmed", async () => {
    answers(200, { signed_out: true });
    expect(await signOut()).toBe(true);
    answers(503);
    expect(await signOut()).toBe(false);
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("offline"); }));
    expect(await signOut()).toBe(false);
  });
});

describe("conversations kept in an account", () => {
  const ID = "3f0e3c1e-58a7-4f0e-9a51-2c6f0d1b7a10";
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

  it("sends a question with the stored conversation it continues, and none of the browser's own history", () => {
    // ... and with how many of its stored turns this page shows, so a page that is behind is told.
    expect(askBody("q?", "2026-12-01", { kept: true, id: ID, seen: 4 })).toEqual({ question: "q?", as_of: "2026-12-01", conversation_id: ID, turns_seen: 4 });
    expect(askBody("q?", null, { kept: true, id: null, seen: 0 })).toEqual({ question: "q?", as_of: null, conversation_id: null });
  });

  it("says a conversation is gone or full in those words, only where a conversation is meant", async () => {
    expect(messageFor(404, true)).toBe(CONVERSATION_GONE);
    expect(messageFor(409, true)).toBe(CONVERSATION_FULL);
    expect(messageFor(409, true, TOO_MANY_CONVERSATIONS)).toBe(TOO_MANY_CONVERSATIONS);
    expect(messageFor(409, true, CONVERSATION_CHANGED)).toBe(CONVERSATION_CHANGED);
    expect(messageFor(409, true, "DROP TABLE; anything a server might say")).toBe(CONVERSATION_FULL); // only words this page knows
    expect(messageFor(404)).not.toBe(CONVERSATION_GONE);
    expect(messageFor(429, true)).toBe(DAILY_LIMIT);
    vi.stubGlobal("fetch", vi.fn(async () => streamOf(['event: error\ndata: {"status":404,"message":"x"}\n\n'])));
    await expect(askStream(SESSION, "q?", null, { kept: true, id: ID, seen: 2 }, () => {})).rejects.toMatchObject({ message: CONVERSATION_GONE, status: 404 });
  });

  it("tells a person's own limit from the site's, in the server's words when it knows them", async () => {
    expect(messageFor(429, true, USER_DAILY_LIMIT)).toBe(USER_DAILY_LIMIT);
    expect(messageFor(429, true, TOO_FAST)).toBe(TOO_FAST);
    expect(messageFor(429, true, "anything else")).toBe(DAILY_LIMIT);
    expect(messageFor(429)).toBe(DAILY_LIMIT);
    vi.stubGlobal("fetch", vi.fn(async () => streamOf([`event: error\ndata: ${JSON.stringify({ status: 429, message: USER_DAILY_LIMIT })}\n\n`])));
    await expect(askStream(SESSION, "q?", null, { kept: true, id: null, seen: 0 }, () => {})).rejects.toMatchObject({ message: USER_DAILY_LIMIT, status: 429 });
  });

  it("tells a refusal the server gave from a reply that never arrived", async () => {
    const place: Place = { kept: true, id: ID, seen: 2 };
    // The server said no: nothing was asked or kept, and the status says so.
    vi.stubGlobal("fetch", vi.fn(async () => streamOf([], 429)));
    await expect(askStream(SESSION, "q?", null, place, () => {})).rejects.toMatchObject({ status: 429 });
    vi.stubGlobal("fetch", vi.fn(async () => streamOf(['event: error\ndata: {"status":502,"message":"x"}\n\n'])));
    await expect(askStream(SESSION, "q?", null, place, () => {})).rejects.toMatchObject({ status: 502 });
    // Lost on the way: the answer may have been written and kept all the same.
    vi.stubGlobal("fetch", vi.fn(async () => { throw new TypeError("network"); }));
    await expect(askStream(SESSION, "q?", null, place, () => {})).rejects.toMatchObject({ status: undefined });
    vi.stubGlobal("fetch", vi.fn(async () => streamOf(['event: stage\ndata: {"stage":"writing"}\n\n'])));
    await expect(askStream(SESSION, "q?", null, place, () => {})).rejects.toMatchObject({ status: undefined });
  });

  it("sends a click with the saved answer it belongs to", async () => {
    const posted = vi.fn(async (_url: string, _init?: RequestInit) => json({ saved: true }));
    vi.stubGlobal("fetch", posted);
    expect(await rate(SESSION, null, true, ID)).toBe(true);
    expect(JSON.parse(String(posted.mock.calls[0][1]?.body))).toEqual({ helpful: true, trace_id: null, message_id: ID });
  });

  it("names a conversation in the body, never in the address, and sends no token", async () => {
    const fetched = vi.fn(async (url: string, _init?: RequestInit) =>
      url === "/conversations" ? json({ conversations: [{ id: ID, title: "T", updated_at: "2026-11-30T10:00:00Z" }] }) : json({ id: ID, title: "T", turns: [{ role: "user", at: "a", text: "q?" }] }),
    );
    vi.stubGlobal("fetch", fetched);
    expect(await listConversations()).toEqual([{ id: ID, title: "T", updated_at: "2026-11-30T10:00:00Z" }]);
    expect(await openConversation(ID)).toEqual([{ role: "user", at: "a", text: "q?" }]);
    await deleteConversation(ID);
    for (const [url, init] of fetched.mock.calls) {
      expect(url).not.toContain(ID);
      expect(JSON.stringify(init?.headers ?? {})).not.toContain("Authorization");
    }
    expect(fetched.mock.calls.map(([url]) => url)).toEqual(["/conversations", "/conversations/open", "/conversations/delete"]);
    expect(JSON.parse(String(fetched.mock.calls[2][1]?.body))).toEqual({ id: ID });
  });

  it("takes a conversation that is already gone for deleted, and any other failure for not deleted", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => json({ detail: "no such conversation" }, 404)));
    await expect(deleteConversation(ID)).resolves.toBeUndefined();
    await expect(openConversation(ID)).rejects.toThrow(CONVERSATION_GONE);
    vi.stubGlobal("fetch", vi.fn(async () => json({ detail: "not deleted" }, 500)));
    await expect(deleteConversation(ID)).rejects.toThrow("still in your account");
    vi.stubGlobal("fetch", vi.fn(async () => json({}, 401)));
    await expect(listConversations()).rejects.toMatchObject({ signedOut: true });
    vi.stubGlobal("fetch", vi.fn(async () => json({ unexpected: true })));
    expect(await listConversations()).toEqual([]);
  });
});

describe("asking without an account", () => {
  it("says so with each request, and sends neither a token nor anything about who asks", async () => {
    expect(authorization(GUEST)).toEqual({ "X-PermitNav-Guest": "1" });
    expect(GUEST.trim()).not.toBe(GUEST); // never a token: those are trimmed before they are kept
    const fetched = vi.fn(async () => streamOf([`event: answer\ndata: ${JSON.stringify({ ...ANSWER, guest_left: 4 })}\n\n`]));
    vi.stubGlobal("fetch", fetched);
    const answer = await askStream(GUEST, "q?", null, HERE, () => {});
    expect(answer.guest_left).toBe(4);
    const [, init] = fetched.mock.calls[0] as unknown as [string, RequestInit];
    expect(init.headers).toEqual({ "Content-Type": "application/json", "X-PermitNav-Guest": "1" });
    expect(JSON.parse(String(init.body))).toEqual({ question: "q?", as_of: null, history: [], conversation: HERE.kept ? "" : HERE.conversation });
  });

  it("gives the limits in the server's words, and knows them for what a sign-in gets past", async () => {
    expect(messageFor(429, false, GUEST_DAILY_LIMIT)).toBe(GUEST_DAILY_LIMIT);
    expect(messageFor(429, false, GUESTS_FULL)).toBe(GUESTS_FULL);
    expect(needsAccount(GUEST_DAILY_LIMIT) && needsAccount(GUESTS_FULL)).toBe(true);
    expect(needsAccount(DAILY_LIMIT) || needsAccount(USER_DAILY_LIMIT) || needsAccount(null)).toBe(false);
    vi.stubGlobal("fetch", vi.fn(async () => streamOf([`event: error\ndata: ${JSON.stringify({ status: 429, message: GUESTS_FULL })}\n\n`])));
    await expect(askStream(GUEST, "q?", null, HERE, () => {})).rejects.toMatchObject({ message: GUESTS_FULL, status: 429 });
  });

  it("is told when the server no longer offers it, as a way in that has closed", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response("{}", { status: 401 })));
    await expect(askStream(GUEST, "q?", null, HERE, () => {})).rejects.toMatchObject({ message: NO_GUESTS, signedOut: true });
    await expect(source(GUEST, 7)).rejects.toMatchObject({ message: NO_GUESTS, signedOut: true });
  });
});

describe("saving an answer for review", () => {
  const feedback = { question: "Q?", answer: "A.", comment: "", kind: "answered", as_of: "2026-12-18", cited: [] } as const;
  const save = (status: number, body: string, token = "t") => {
    const fetchMock = vi.fn(async () => new Response(body, { status }));
    vi.stubGlobal("fetch", fetchMock);
    return { done: saveFeedback(token, { ...feedback, cited: [] }, "c".repeat(43)), fetchMock };
  };
  afterEach(() => vi.unstubAllGlobals());

  it("says in the server's words that an account or visitor has reached its limit, and that nothing new was saved", async () => {
    await expect(save(429, '{"detail":"nothing new was saved"}').done).rejects.toThrow("nothing new was saved");
    const guest = save(429, '{"detail":"guest limit reached"}', GUEST);
    await expect(guest.done).rejects.toThrow("guest limit reached");
    const [, init] = guest.fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect((init.headers as Record<string, string>)["X-PermitNav-Guest"]).toBe("1");
  });

  it("sends the guest header on withdraw and maps 401 to NO_GUESTS", async () => {
    const fetchMock = vi.fn(async () => new Response("{}", { status: 401 }));
    vi.stubGlobal("fetch", fetchMock);
    await expect(withdrawFeedback(GUEST, "c".repeat(43))).rejects.toMatchObject({ message: NO_GUESTS, signedOut: true });
    const [, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit];
    expect((init.headers as Record<string, string>)["X-PermitNav-Guest"]).toBe("1");
  });

  it("claims nothing about a save when the refusal is not the server's own", async () => {
    for (const body of ["429 Too Many Requests", "{}", '{"detail":7}', "null"]) await expect(save(429, body).done).rejects.toThrow(SAVE_UNSURE);
    await expect(save(502, "502 Bad Gateway").done).rejects.toThrow(SAVE_UNSURE);
  });
});
