// The answer card and the source panel, rendered to markup: what a person is shown for each
// kind of answer, and that nothing is shown that the server did not send.
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it, vi } from "vitest";
import type { AskResponse, Citation } from "./api";
import { Answer, ASK_PRIVACY, Composer, FeedbackForm, FinishScreen, LEAVE_OUT, GuestNote, INVITE, NoticeLinks, ownsBrowserReports, Sidebar, SignInScreen, SourcePanel, STALE_SAVE, STALE_SAVE_PENDING, STALE_SAVE_WITHDRAWN, StaleTabError, submitReport, swedishDay, TRY, UNSAVED_NOTE } from "./App";
import type { AuthConfig } from "./api";
import { claimConversation, isOwnerKey, ownerOf } from "./conversation";
import { loadPending, loadReports, removePending } from "./feedback";

const LAW: Citation = {
  marker: "S1", unit_id: "sfs:2005:716/6ckap/2§", heading: "6 c kap. 2 §", url: "https://lagen.example/2",
  authority: "law", dates: "applies from 2026-06-01", version_id: 11,
  quote: "Ett tillstånd för säsongsarbete ska beviljas om", translation: "A permit for seasonal work shall be granted if",
};
const RULING: Citation = {
  marker: "S2", unit_id: "mig:2024:12", heading: "MIG 2024:12", url: "https://domstol.example/mig",
  authority: "ruling", dates: "Migration Court of Appeal ruling, decided on 2024-10-22", version_id: 12,
  quote: "ska arbetsgivarens ekonomiska förmåga att anställa säsongsarbetare bedömas", translation: "",
};
const PAGE: Citation = {
  marker: "S3", unit_id: "web:en/contact-us/waiting-times#work", heading: "Waiting times › Work", url: "https://mv.example/w",
  authority: "web_page", dates: "Migrationsverket's web page as seen on 2026-11-20", version_id: 13, quote: "", translation: "",
};
const TEXT = "Possibly: the court required the employer's finances to be assessed [S2].\n\nThe law now reads differently [S1]. See also [S3].\n\nThe sources do not say more.";

function response(more: Partial<AskResponse> = {}): AskResponse {
  return { kind: "answered", text: TEXT, citations: [LAW, RULING, PAGE], credits: ["Riksdagen"], as_of: "2026-11-29",
    notice: "n", understood_as: null, situation: {}, ...more };
}
const nothing = async () => {};
function card(r: AskResponse): string {
  return renderToStaticMarkup(
    <Answer response={r} at="2026-11-29T10:00:00Z" question="Q?" onRate={nothing} onReport={nothing} onWithdraw={nothing}
      onDiscard={nothing} onSignedOut={() => {}} onOpen={() => {}} />,
  );
}
const panel = (c: Citation) =>
  renderToStaticMarkup(<SourcePanel token="t" citation={c} onClose={() => {}} onSignedOut={() => {}} />);
/** The words a person reads, without tags. */
const words = (html: string) => html.replace(/<[^>]+>/g, " ").replace(/&#x27;/g, "'").replace(/&amp;/g, "&").replace(/\s+/g, " ");

describe("an answered question", () => {
  const html = card(response());
  it("opens with the answer's own first paragraph, whole, under a label", () => {
    expect(html).toContain('<h3 class="conclusion-label">Short answer</h3>');
    expect(words(html)).toContain("Possibly: the court required the employer's finances to be assessed S2 ");
  });
  it("shows every word of the answer, in its order, with nothing cut or added to it", () => {
    const read = words(html);
    const pieces = ["Possibly: the court required", "The law now reads differently", "See also", "The sources do not say more."];
    const at = pieces.map((p) => read.indexOf(p));
    expect(at.every((i) => i >= 0)).toBe(true);
    expect([...at].sort((a, b) => a - b)).toEqual(at);
    expect(html).not.toContain("…");
  });
  it("leaves a caveat paragraph looking like any other: nothing is inferred from its words", () => {
    expect(html).toContain("<p><span>The sources do not say more.</span></p>");
  });
  it("shows a quotation the server sent, from the source the conclusion cites, with its translation labelled as before", () => {
    expect(html).toContain('<blockquote lang="sv">ska arbetsgivarens ekonomiska förmåga att anställa säsongsarbetare bedömas</blockquote>');
    expect(words(html)).toContain("From a court ruling S2");
    expect(html).toContain("See it in the source");
    expect(html).not.toContain("Unofficial translation"); // this quotation came with none
    const law = card(response({ text: "Yes [S1].\n\nMore [S2]." }));
    expect(law).toContain('<p class="translation" lang="en">Unofficial translation: A permit for seasonal work shall be granted if');
    // A conclusion whose own source came without a quotation shows none: S2's is not its evidence.
    const other = card(response({ text: "See the guidance [S3].\n\nThe court said more [S2]." }));
    expect(other).toContain("Short answer");
    expect(other).not.toContain("evidence");
  });
  it("lists the sources in the order and under the markers the server gave, each with its kind", () => {
    const list = html.slice(html.indexOf('<ol class="sources">'));
    expect([...list.matchAll(/<span class="source-marker">(S\d)<\/span>/g)].map((m) => m[1])).toEqual(["S1", "S2", "S3"]);
    expect(list).toContain('<span class="source-type type-law">Law</span>applies from 2026-06-01');
    expect(list).toContain('<span class="source-type type-ruling">Court ruling</span>Migration Court of Appeal ruling, decided on 22 October 2024');
    expect(list).toContain('<span class="source-type type-web_page">Migrationsverket guidance</span>');
  });
  it("keeps the footer in two rows: what the answer rests on, and what can be done with it", () => {
    expect(html).toMatch(/<p class="answer-meta"><span>Rules as of 29 November 2026<\/span><span>Riksdagen<\/span><\/p><div class="answer-actions">/);
  });
});

describe("an answer that could not be confirmed", () => {
  const html = card(response({ kind: "not_settled" }));
  it("is labelled as what the sources say, never as the short answer", () => {
    expect(html).toContain('class="answer kind-not_settled"');
    expect(html).toContain("Answer not confirmed");
    expect(html).toContain('<h3 class="conclusion-label">What the sources say</h3>');
    expect(html).not.toContain("Short answer");
  });
  it("says so twice: above the card's text, and inside the block itself", () => {
    expect(words(html)).toContain("PermitNav couldn't confirm a definite answer");
    expect(html).toContain('<p class="conclusion-note">A summary of what the sources say. It is not a confirmed answer for your situation.</p>');
    expect(card(response())).not.toContain("conclusion-note"); // an answered question has no such line
  });
});

describe("a question back", () => {
  const html = card(response({ kind: "follow_up", text: "Which permit do you have?\n\nIt decides which rule applies [S1]." }));
  it("has no conclusion block and no quotation", () => {
    expect(html).toContain("A question back");
    expect(html).not.toContain("conclusion");
    expect(html).not.toContain("evidence");
    expect(words(html)).toContain("Which permit do you have?");
  });
});

describe("fields the server left out", () => {
  it("shows no quotation when the answer came with none", () => {
    const html = card(response({ citations: [{ ...LAW, quote: "" }, { ...RULING, quote: "" }, PAGE] }));
    expect(html).not.toContain("evidence");
    expect(html).toContain("Short answer");
  });
  it("puts the quotation after the text when no conclusion is set off", () => {
    const html = card(response({ text: "Only one paragraph [S1]." }));
    expect(html).not.toContain("conclusion");
    expect(html.indexOf("Only one paragraph")).toBeLessThan(html.indexOf('class="evidence"'));
  });
  it("shows a source without a kind, a date or a link as far as it goes", () => {
    const bare = { ...PAGE, authority: "", dates: "", url: "" };
    const html = card(response({ citations: [bare], text: "See [S3].\n\nMore." }));
    expect(html).not.toContain("source-type");
    expect(html).toContain('<span class="source-dates"></span>');
    const unknown = card(response({ citations: [{ ...PAGE, authority: "treaty" }], text: "See [S3].\n\nMore." }));
    expect(unknown).not.toContain("source-type");
    expect(panel(bare)).not.toContain("Open the original");
    const undated = panel({ ...RULING, dates: "" });
    expect(undated).toContain("Court ruling");
    expect(undated).not.toContain("decided");
  });
});

describe("the source panel", () => {
  it("says what a ruling is, with the day it was decided, and does not call it outdated", () => {
    const html = panel(RULING);
    expect(html).toContain('<span class="source-type type-ruling">Court ruling</span>Migration Court of Appeal ruling, decided on 22 October 2024');
    expect(html).toContain("This ruling reflects the law and circumstances considered in that case. Its relevance to your situation may depend on later legal changes.");
    expect(html).toContain('<span class="ruling-note-label">About court rulings</span>');
    expect(words(html)).not.toMatch(/obsolete|outdated|current law/i);
  });
  it("shows no such note for a law or a web page", () => {
    expect(panel(LAW)).not.toContain("ruling-note");
    expect(panel(LAW)).toContain('<span class="source-type type-law">Law</span>applies from 2026-06-01');
    expect(panel(PAGE)).not.toContain("ruling-note");
  });
  it("keeps the quotation in its own language with the translation labelled unofficial", () => {
    expect(panel(LAW)).toContain('<blockquote lang="sv">Ett tillstånd för säsongsarbete ska beviljas om<span class="translation" lang="en">Unofficial translation: A permit');
    expect(panel({ ...PAGE, quote: "You must apply" })).toContain('<blockquote lang="en">You must apply</blockquote>');
  });
  it("has a way back to the answer for a phone, where the source covers the page", () => {
    const html = panel(LAW);
    expect(html).toContain('<div class="panel-back"><button type="button" class="primary">Back to the answer</button></div>');
    expect(html).toContain('aria-label="Close source"');
  });
});

describe("the sign-in screen", () => {
  const screen = (config: AuthConfig, message: string | null = null) =>
    renderToStaticMarkup(<SignInScreen config={config} message={message} />);
  it("asks for an email address and offers no password field", () => {
    const html = screen({ enabled: true, google: false, registration: "open" });
    expect(html).toContain('type="email"');
    expect(html).toContain("Send me a sign-in link");
    expect(html).not.toContain('type="password"');
    expect(html).not.toContain("Continue with Google"); // only when the server offers it
    expect(html).not.toContain("Registration is not open yet");
  });
  it("offers Google as a link the server handles, when it is set up", () => {
    const html = screen({ enabled: true, google: true, registration: "open" });
    expect(html).toContain('<a class="google" href="/auth/google/start">Continue with Google</a>');
  });
  it("says so while registration is closed, and shows a problem it was handed", () => {
    expect(words(screen({ enabled: true, registration: "closed" }))).toContain("only invited addresses can sign in");
    expect(screen({ enabled: true, registration: "closed" }, "Registration is not open yet.")).toContain('<p class="error" id="email-error" role="alert">Registration is not open yet.</p>');
  });
  it("says who receives the address, and offers no access token beside accounts", () => {
    const html = screen({ enabled: true });
    expect(words(html)).toContain("Google's identity service, which receives your email address");
    expect(words(html).toLowerCase()).not.toContain("access token");
    expect(html).not.toContain('type="password"');
  });

  it("says what PermitNav is, plainly, and that it is not legal advice", () => {
    const html = words(screen({ enabled: true, google: true, registration: "open" }));
    expect(html).toContain("Swedish immigration answers, backed by sources.");
    expect(html).toContain("Ask about Swedish work and residence permits and Swedish citizenship in English or Swedish.");
    expect(html).toContain("including the rules that applied on a date you choose");
    for (const point of ["Cited legal sources", "Rules for the date you choose", "Clear when the answer is uncertain"]) expect(html).toContain(point);
    expect(html).toContain("When PermitNav cannot confirm a definite answer from its sources, it tells you.");
    expect(html).toContain("PermitNav is an AI. It is not legal advice; check with Migrationsverket before you act.");
    expect(html).toContain("Jag har blivit uppsagd."); // a question in Swedish among the examples
    for (const promise of ["accurate", "guarantee", "lawyer", "Premium", " plan", "subscription"]) expect(html).not.toContain(promise);
  });

  it("marks the Swedish example as Swedish, and asks for the address without a greyed-out button", () => {
    const html = screen({ enabled: true, google: true, registration: "open" });
    expect(html).toContain('<li lang="sv">Jag har blivit uppsagd.');
    expect(html.match(/<li lang="sv">/g)).toHaveLength(1);
    expect(html).toMatch(/<input[^>]*id="email"[^>]*required/);
    expect(html).not.toContain("disabled");
  });

  it("offers Google first, then email, and does not put the keyboard up on its own", () => {
    const html = screen({ enabled: true, google: true, registration: "open" });
    expect(html.indexOf("Continue with Google")).toBeLessThan(html.indexOf("or continue with email"));
    expect(html.indexOf("or continue with email")).toBeLessThan(html.indexOf('id="email"'));
    expect(html).not.toContain("autofocus"); // a phone would open its keyboard over the Google button
    expect(html).toMatch(/<input[^>]*inputMode="email"[^>]*autoCapitalize="none"/i);
    const emailOnly = screen({ enabled: true, google: false, registration: "open" });
    expect(emailOnly).not.toContain("or continue with email"); // nothing to be "or" to
    expect(emailOnly).toContain("Send me a sign-in link");
  });

  it("says it is free and how many questions a day, as the server enforces it", () => {
    const html = words(screen({ enabled: true, google: true, registration: "open", daily_questions: 30 }));
    expect(html).toContain("Sign in or create an account");
    expect(html).toContain("Free to use · Up to 30 questions a day · No password needed");
    expect(words(screen({ enabled: true, registration: "open", daily_questions: 12 }))).toContain("Up to 12 questions a day");
    // A server with no daily limit: no number is made up.
    const unlimited = words(screen({ enabled: true, registration: "open" }));
    expect(unlimited).toContain("Free to use · No password needed");
    expect(unlimited).not.toContain("questions a day");
  });

  it("offers to create an account only while registration is open", () => {
    const closed = words(screen({ enabled: true, registration: "closed", daily_questions: 30 }));
    expect(closed).not.toContain("create an account");
    expect(closed).not.toContain("Free to use");
    expect(closed).toContain("only invited addresses can sign in");
  });

  it("names who runs the site where the server says, and nobody where it does not", () => {
    const named = { enabled: true, operator: { name: "Example AB" } };
    expect(words(renderToStaticMarkup(<SignInScreen config={named} message={null} />))).toContain("PermitNav is run by Example AB.");
    expect(words(screen({ enabled: true }))).not.toContain("is run by");
  });

  it("after a link was asked for, says where it went and offers no second way in beside it", () => {
    const html = renderToStaticMarkup(<SignInScreen config={{ enabled: true, google: true }} message={null} sent="anna@example.org" />);
    expect(words(html)).toContain("Check your inbox. If anna@example.org can sign in, we have sent it a link.");
    expect(words(html)).toContain("Open the link in this browser, the one you are using now.");
    expect(words(html)).toContain("Not there after a few minutes? Check your spam folder, or ask again.");
    expect(html).not.toContain("Continue with Google");
    expect(html).not.toContain('type="email"');
  });

  it("says before signing in that an account saves what is asked, only where it does, with the way to the notice", () => {
    const html = screen({ enabled: true, conversations: true });
    expect(words(html)).toContain("With an account, your questions and the answers are saved to it.");
    expect(html).toContain('<a class="notice-link" href="/privacy" target="_blank" rel="noopener">Privacy and terms</a>');
    const off = screen({ enabled: true }); // accounts without the store: nothing is saved to them
    expect(words(off)).not.toContain("saved to it");
    expect(off).toContain('href="/privacy"');
  });
});

describe("the page a sign-in link opens", () => {
  it("waits for the person to confirm, and never shows the code", () => {
    const html = renderToStaticMarkup(<FinishScreen code="THE-ONE-TIME-CODE" onSignedIn={() => {}} onGiveUp={() => {}} />);
    expect(html).toContain('<button type="submit" class="primary">Sign in</button>');
    expect(html).toContain("Confirm to sign in on this device");
    expect(html).not.toContain("THE-ONE-TIME-CODE");
    expect(html).not.toContain('type="email"'); // asked only when the link was opened elsewhere
  });
});

describe("a conversation kept in an account", () => {
  const NOW = new Date("2026-11-30T12:00:00");
  const list = [
    { id: "a", title: "Lönekrav för arbetstillstånd?", updated_at: "2026-11-30T10:00:00" },
    { id: "b", title: "", updated_at: "2026-11-29T10:00:00" },
    { id: "c", title: "<b>Äldre</b> fråga", updated_at: "2026-09-01T10:00:00" },
  ];
  const side = (more: Record<string, unknown> = {}) =>
    renderToStaticMarkup(
      <Sidebar list={list} current="a" answering={false} opening={false} deleting={false} email="anna@example.org" hasReports={false} onShow={() => {}} onNew={() => {}} onDelete={async () => null} onSignOut={() => {}} now={NOW} {...more} />,
    );
  const kept = (more: Record<string, unknown> = {}) =>
    renderToStaticMarkup(
      <Answer response={response()} at="2026-11-29T10:00:00Z" question="Q?" kept onRate={nothing} onReport={nothing} onWithdraw={nothing} onDiscard={nothing} onSignedOut={() => {}} onOpen={() => {}} {...more} />,
    );

  it("lists the account's conversations by first question, under the day they were last used", () => {
    const html = side();
    expect(html.indexOf("Today")).toBeLessThan(html.indexOf("Lönekrav för arbetstillstånd?"));
    expect(html.indexOf("Lönekrav för arbetstillstånd?")).toBeLessThan(html.indexOf("Yesterday"));
    expect(html.indexOf("Yesterday")).toBeLessThan(html.indexOf("Untitled"));
    expect(html.indexOf("Untitled")).toBeLessThan(html.indexOf("Older"));
    expect(html).toContain("&lt;b&gt;Äldre&lt;/b&gt; fråga"); // a title is a person's words: shown as text
  });

  it("marks the one that is shown, and gives every one its own way to be deleted", () => {
    const html = side();
    expect(html.match(/aria-current="true"/g)).toHaveLength(1);
    expect(html).toMatch(/<li class="row current"><button[^>]*aria-current="true"[^>]*>Lönekrav för arbetstillstånd\?<\/button>/);
    expect(html).toContain('aria-label="Delete conversation: Lönekrav för arbetstillstånd?"');
    expect(html).toContain('aria-label="Delete conversation: Untitled"');
    expect(html.match(/class="row-delete"/g)).toHaveLength(3);
  });

  it("offers a new conversation, says who is signed in, and that signing out keeps them", () => {
    const html = side();
    expect(html).toContain('href="/privacy"'); // the notice is one step away, wherever one is
    // and so are the common questions, in a tab of their own beside it, here and in the notice
    // above a conversation (with an account and without), where the dot stays with the first
    expect(renderToStaticMarkup(<NoticeLinks />)).toBe(
      '<a class="notice-link" href="/privacy" target="_blank" rel="noopener">Privacy and terms</a>\u00a0· <a class="notice-link" href="/faq" target="_blank" rel="noopener">Common questions</a>',
    );
    expect(html).toContain('Privacy and terms</a><br/><a class="notice-link" href="/faq" target="_blank" rel="noopener">Common questions</a>');
    expect(html).toContain("New conversation</button>");
    expect(html).toContain("anna@example.org");
    expect(html).toContain('title="Your conversations stay in your account"');
    expect(side({ hasReports: true })).toContain("can then no longer be withdrawn from here");
  });

  it("starts nothing else while something is under way, but leaves the one shown as it is", () => {
    const html = side({ answering: true });
    expect(html).toMatch(/class="side-new" disabled=""/);
    expect(html).toMatch(/<li class="row current"><button type="button" class="row-open" aria-current/); // not disabled
    expect(html.match(/class="row-open" disabled=""/g)).toHaveLength(2);
  });

  it("says where the list will be, before there is a conversation", () => {
    const html = side({ list: [], current: null });
    expect(html).toContain("Your conversations will be listed here.");
    expect(html).not.toContain("<h2>");
  });

  it("does not claim that no text is saved, where the conversation is", () => {
    const html = kept();
    expect(html).not.toContain("No question or answer text is saved");
    expect(html).toContain("Saves your click with this answer in your account.");
    expect(kept({ rated: "helpful" })).not.toContain("Only your click was saved");
    expect(card(response())).toContain("No question or answer text is saved"); // in a browser's own, as before
  });

  it("says so under an answer that could not be saved to the account", () => {
    expect(kept({ unsaved: true })).toContain(UNSAVED_NOTE);
    expect(kept()).not.toContain("could not be saved");
    // A click is kept with a saved answer or not at all: no buttons that could do nothing.
    expect(kept({ unsaved: true })).not.toContain("Helpful?");
    expect(kept()).toContain("Helpful?");
  });
});

describe("asking without an account", () => {
  const guest = (config: AuthConfig, offered = true) =>
    words(renderToStaticMarkup(<SignInScreen config={config} message={null} onGuest={offered ? () => {} : undefined} />));
  const note = (left: number | null, account?: number, keeps = true) =>
    words(renderToStaticMarkup(<GuestNote terms={{ daily: 5, account, keeps }} left={left} onSignIn={() => {}} />));

  it("is offered at the way in only where the server offers it, with how much", () => {
    const open = { enabled: true, registration: "open" as const, daily_questions: 30, guest_questions: 5 };
    expect(guest(open)).toContain("Continue without an account 5 questions a day");
    expect(guest({ ...open, guest_questions: undefined }, false)).not.toContain("without an account");
    // Once a link is on its way, the page says where it went and nothing else.
    const sent = words(renderToStaticMarkup(<SignInScreen config={open} message={null} sent="anna@example.org" onGuest={() => {}} />));
    expect(sent).not.toContain("Continue without an account");
  });

  it("says how many questions are left as the server counted them, and what an account adds", () => {
    expect(note(null, 30)).toContain("Without an account: up to 5 questions a day. Sign in for up to 30 a day, and to keep your conversations.");
    expect(note(3, 30)).toContain("3 of 5 questions left today without an account. Sign in for up to 30 a day");
    expect(note(0, 30)).toContain("That was today's last question without an account.");
    // No number is made up where accounts have no daily limit, and nothing is promised to be kept where it is not.
    const plain = note(2, undefined, false);
    expect(plain).toContain("2 of 5 questions left today without an account. Sign in to ask more.");
    expect(plain).not.toContain("keep your conversations");
    expect(note(1)).toContain("Sign in");
    // After a refusal, said in the server's words above it, only the way on is said here.
    const after = words(renderToStaticMarkup(<GuestNote terms={{ daily: 5, account: 30, keeps: true }} left={0} refused onSignIn={() => {}} />));
    expect(after).toContain("Sign in for up to 30 a day, and to keep your conversations.");
    expect(after).not.toContain("last question");
    expect(TRY(5)).toBe("No account needed to try it: you can ask up to 5 questions a day.");
  });

  it("knows the day the server counts by, so that yesterday's count is not said today", () => {
    expect(swedishDay(new Date("2026-12-04T22:59:00Z"))).toBe("2026-12-04"); // 23:59 in Stockholm
    expect(swedishDay(new Date("2026-12-04T23:01:00Z"))).toBe("2026-12-05"); // past midnight there
    expect(swedishDay(new Date("2026-06-30T21:59:00Z"))).toBe("2026-06-30"); // summer time
    expect(swedishDay(new Date("2026-06-30T22:01:00Z"))).toBe("2026-07-01");
  });

  it("allows saving an answer for review without an account and says withdrawal lasts until delete or sign in", () => {
    const html = renderToStaticMarkup(
      <Answer response={response()} at="2026-11-29T10:00:00Z" question="Q?" visitor onRate={nothing} onReport={nothing} onWithdraw={nothing}
        onDiscard={nothing} onSignedOut={() => {}} onOpen={() => {}} />,
    );
    expect(html).toContain("Report a problem");
    expect(html).toContain("Helpful?");
    expect(html).toContain("Copy answer");
    const savedGuest = words(
      renderToStaticMarkup(
        <Answer response={response()} at="2026-11-29T10:00:00Z" question="Q?" visitor reported="code-1" onRate={nothing} onReport={nothing} onWithdraw={nothing}
          onDiscard={nothing} onSignedOut={() => {}} onOpen={() => {}} />,
      ),
    );
    expect(savedGuest).toContain("You can withdraw it from here until you delete this conversation or sign in.");
    const savedAccount = words(
      renderToStaticMarkup(
        <Answer response={response()} at="2026-11-29T10:00:00Z" question="Q?" reported="code-1" onRate={nothing} onReport={nothing} onWithdraw={nothing}
          onDiscard={nothing} onSignedOut={() => {}} onOpen={() => {}} />,
      ),
    );
    expect(savedAccount).toContain("You can withdraw it from here until you delete this conversation or sign out.");
  });

  it("warns before signing in or continuing as a guest would clear saved-for-review withdrawal codes", () => {
    const open = { enabled: true, registration: "open" as const, daily_questions: 30, guest_questions: 5 };
    const plain = renderToStaticMarkup(<SignInScreen config={open} message={null} onGuest={() => {}} />);
    expect(plain).not.toContain("no longer be withdrawn from here");
    const withGuestReports = words(renderToStaticMarkup(<SignInScreen config={open} message={null} onGuest={() => {}} guestReports />));
    expect(withGuestReports).toContain("Signing in clears your current conversation from this browser; anything you saved for review from it can then no longer be withdrawn from here.");
    const withAccountReports = renderToStaticMarkup(<SignInScreen config={open} message={null} onGuest={() => {}} accountReports />);
    expect(withAccountReports).toContain("Clears this browser&#x27;s notes of answers saved for review, which can then no longer be withdrawn from here.");
    const noteWithReports = renderToStaticMarkup(<GuestNote terms={{ daily: 5, account: 30, keeps: true }} left={3} hasReports onSignIn={() => {}} />);
    expect(noteWithReports).toContain("Signing in clears this conversation from this browser. What you saved for review can then no longer be withdrawn from here.");
  });

  it("stops writing to shared browser storage once another tab claims it for an account", () => {
    const kept = new Map<string, string>();
    vi.stubGlobal("window", {
      localStorage: {
        getItem: (k: string) => kept.get(k) ?? null,
        setItem: (k: string, v: string) => void kept.set(k, v),
        removeItem: (k: string) => void kept.delete(k),
      },
    });
    try {
      expect(ownsBrowserReports("guest")).toBe(true); // no owner yet
      claimConversation("guest");
      expect(ownsBrowserReports("guest")).toBe(true);
      const anna = ownerOf("anna@example.org");
      claimConversation(anna); // another tab signed into Anna's account
      expect(ownsBrowserReports("guest")).toBe(false);
      expect(ownsBrowserReports(anna)).toBe(true);
      expect(isOwnerKey("permitnav.conversation.owner")).toBe(true);
      expect(isOwnerKey(null)).toBe(true);
      expect(isOwnerKey("permitnav.reports.v1")).toBe(false);
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("invalidates open feedback forms and Report a problem buttons when another tab signs in", () => {
    const staleForm = renderToStaticMarkup(
      <FeedbackForm question="Q?" response={response()} stale onSave={async () => {}} onDiscard={async () => {}} onDone={() => {}} onSignedOut={() => {}} />,
    );
    expect(staleForm).toContain(STALE_SAVE);
    expect(staleForm).toMatch(/<button type="submit" class="primary" disabled=""/);
    const staleAnswer = renderToStaticMarkup(
      <Answer response={response()} at="2026-11-29T10:00:00Z" question="Q?" visitor stale onRate={nothing} onReport={nothing} onWithdraw={nothing}
        onDiscard={nothing} onSignedOut={() => {}} onOpen={() => {}} />,
    );
    expect(staleAnswer).toMatch(/disabled=""[^>]*>Report a problem<\/button>/);
  });

  it("refuses pre-submission saves from a stale guest tab and keeps pending codes for in-flight sign-in races until withdrawal succeeds", async () => {
    const kept = new Map<string, string>();
    vi.stubGlobal("window", {
      localStorage: {
        getItem: (k: string) => kept.get(k) ?? null,
        setItem: (k: string, v: string) => void kept.set(k, v),
        removeItem: (k: string) => void kept.delete(k),
      },
    });
    try {
      const anna = ownerOf("anna@example.org");
      // Case 1: another tab already signed into Anna's account before submission.
      claimConversation(anna);
      const saveStale = vi.fn(async () => {});
      const discardStale = vi.fn(async () => true);
      const onSavedStale = vi.fn();
      await expect(
        submitReport({
          owner: "guest",
          code: "code-stale",
          save: saveStale,
          discard: discardStale,
          isLost: () => false,
          onSaved: onSavedStale,
        }),
      ).rejects.toMatchObject({ message: STALE_SAVE, settled: true });
      expect(saveStale).not.toHaveBeenCalled();
      expect(discardStale).not.toHaveBeenCalled();
      expect(onSavedStale).not.toHaveBeenCalled();
      expect(loadReports()).toEqual({});
      expect(loadPending()).toEqual({});

      // Case 2: another tab signs in while the guest save is in flight; withdrawal succeeds.
      claimConversation("guest");
      const discardOk = vi.fn(async (c: string) => {
        removePending(c);
        return true;
      });
      const onSavedOk = vi.fn();
      await expect(
        submitReport({
          owner: "guest",
          code: "code-race-ok",
          save: async () => {
            claimConversation(anna); // Tab 2 signs in mid-request
          },
          discard: discardOk,
          isLost: () => false,
          onSaved: onSavedOk,
        }),
      ).rejects.toSatisfy((e: unknown) => e instanceof StaleTabError && e.message === STALE_SAVE_WITHDRAWN && e.settled);
      expect(discardOk).toHaveBeenCalledWith("code-race-ok");
      expect(onSavedOk).not.toHaveBeenCalled();
      expect(loadReports()).toEqual({});
      expect(loadPending()).toEqual({});

      // Case 3: another tab signs in mid-request and withdrawal fails (offline); pending code stays.
      claimConversation("guest");
      const discardFail = vi.fn(async () => false);
      const onSavedFail = vi.fn();
      await expect(
        submitReport({
          owner: "guest",
          code: "code-race-pending",
          save: async () => {
            claimConversation(anna); // Tab 2 signs in mid-request
          },
          discard: discardFail,
          isLost: () => false,
          onSaved: onSavedFail,
        }),
      ).rejects.toSatisfy((e: unknown) => e instanceof StaleTabError && e.message === STALE_SAVE_PENDING && !e.settled);
      expect(discardFail).toHaveBeenCalledWith("code-race-pending");
      expect(onSavedFail).not.toHaveBeenCalled();
      expect(loadReports()).toEqual({}); // never pollutes Anna's STORED_REPORTS
      expect(Object.keys(loadPending())).toEqual(["code-race-pending"]); // kept until withdrawal succeeds
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe("the invitation to share an answer for review", () => {
  type Props = Partial<Parameters<typeof Answer>[0]>;
  const shown = (r: AskResponse, more: Props = {}) =>
    words(
      renderToStaticMarkup(
        <Answer response={r} at="2026-11-29T10:00:00Z" question="Q?" onRate={nothing} onReport={nothing} onWithdraw={nothing}
          onDiscard={nothing} onSignedOut={() => {}} onOpen={() => {}} {...more} />,
      ),
    );
  const times = (text: string) => text.split(INVITE).length - 1;
  const open = response({ kind: "not_settled" });

  it.each<[string, Props]>([["a guest", { visitor: true }], ["an account", { kept: true }]])(
    "is shown to %s once, under an unsettled answer or one marked not helpful",
    (_, who) => {
      expect(times(shown(open, who))).toBe(1);
      expect(times(shown(response(), { ...who, rated: "not_helpful" }))).toBe(1);
      expect(times(shown(open, { ...who, rated: "not_helpful" }))).toBe(1);
      expect(shown(open, who)).toContain("Review and share");
    },
  );

  it("is not shown under other answers, nor once saved, nor in a tab that can no longer save", () => {
    expect(times(shown(response()))).toBe(0);
    expect(times(shown(response(), { rated: "helpful" }))).toBe(0);
    expect(times(shown(response({ kind: "follow_up" })))).toBe(0);
    expect(times(shown(response({ kind: "failed" }), { rated: "not_helpful" }))).toBe(0);
    expect(times(shown(open, { reported: "code-1" }))).toBe(0);
    expect(times(shown(open, { stale: true }))).toBe(0);
  });

  it("comes without the form, and says nothing is shared before saving", () => {
    expect(shown(open)).not.toContain("Save for review");
    expect(INVITE).toContain("edit out personal details");
    expect(INVITE).toContain("nothing is shared until you save it");
  });
});

describe("what to leave out of a question", () => {
  const SENSITIVE = ["names", "personal identity", "case numbers", "health", "religion", "ethnicity", "criminal record"];

  it("is said under the question box, about the asker and anyone else, and read out with it", () => {
    const html = renderToStaticMarkup(
      <Composer disabled={false} onSend={() => {}} asOf="" onAsOf={() => {}} restore={null} onRestored={() => {}} />,
    );
    for (const word of SENSITIVE) expect(ASK_PRIVACY).toContain(word);
    expect(ASK_PRIVACY).toContain("yours or anyone else's");
    expect(html).toContain(`<p class="composer-privacy" id="question-privacy">${ASK_PRIVACY.replaceAll("'", "&#x27;")}</p>`);
    expect(html).toContain('aria-describedby="question-privacy"');
  });

  it("is said again, in full, before a question and answer are saved for review", () => {
    const html = renderToStaticMarkup(
      <FeedbackForm question="Q?" response={response()} onSave={async () => {}} onDiscard={async () => {}} onDone={() => {}} onSignedOut={() => {}} />,
    );
    for (const word of SENSITIVE) expect(LEAVE_OUT).toContain(word);
    expect(html).toContain(`Edit out anything personal first, about you or anyone else: dates that could identify someone, ${LEAVE_OUT}.`);
  });
});
