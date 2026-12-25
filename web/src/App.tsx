import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { account, ApiError, GUEST, GUEST_DAILY_LIMIT, needsAccount, CONVERSATION_CHANGED, CONVERSATION_GONE, askStream, authConfig, deleteConversation as deleteKept, finishEmailLink, listConversations, openConversation, type ConversationSummary, type Place, googleOutcome, LINK_REFUSED, linkCode, SAVE_UNSURE, SESSION, TOKEN_REFUSED, TOKEN_REFUSED_SIGN_IN, checkToken, rate, saveFeedback, signOut, source, startEmailLink, withdrawFeedback, type AskResponse, type AuthConfig, type FeedbackCase, type Citation, type Source, type Stage } from "./api";
import { asPlainText, blocks, datesLine, hasLead, KIND_LABEL, KIND_NOTE, LEAD_LABEL, LEAD_NOTE, locateQuote, previewQuote, readableDate, RULING_NOTE, sourceCaption, sourceLanguage, sourceType, type Inline } from "./answer";
import { answerKey, arrived, grouped, isOwnerKey, loadSide, saveSide, storedCount, claimConversation, conversationId, conversationOwner, historyFor, loadToken, loadTurns, ownerOf, saveToken, saveTurns, turnsFrom, withAnswered, type AssistantTurn, type Turn, type UserTurn } from "./conversation";
import {
  abandoned,
  addPending,
  addReport,
  clip,
  removePending,
  answerForReview,
  citedUnits,
  clearReports,
  identifiersIn,
  isReportsKey,
  loadReports,
  MAX_ANSWER_CHARS,
  MAX_COMMENT_CHARS,
  MAX_QUESTION_CHARS,
  newWithdrawCode,
  removeReport,
  type Reports,
} from "./feedback";

const EXAMPLES = [
  "What salary do I need to get a work permit?",
  "Jag har blivit uppsagd. Hur lång tid har jag på mig att hitta ett nytt jobb?",
  "I have a work permit. Can my spouse come to Sweden and work too?",
  "How long must I have lived in Sweden to become a Swedish citizen?",
];

// What PermitNav is, in a headline and one sentence: said on the way in and again on the
// empty page, in the same words.
const HEADLINE = "Ask about Swedish permits and citizenship";
// The way in says it for a visitor who does not know PermitNav yet.
const WELCOME_HEADLINE = "Swedish immigration answers, backed by sources.";
const WELCOME_ABOUT = "Ask about Swedish work and residence permits and Swedish citizenship in English or Swedish.";
// Left out on a phone, where the points under the sign-in say the same.
const WELCOME_MORE = "See the laws, court rulings and Migrationsverket guidance behind the answers, including the rules that applied on a date you choose.";
/** Said on the empty page to a visitor who has not signed in. */
export const TRY = (daily: number) => `No account needed to try it: you can ask up to ${daily} questions a day.`;
const ABOUT = "In English or Swedish. Answers cite the law and Migrationsverket's pages, as they apply on the date you choose.";

const SITUATION_LABEL: Record<string, string> = {
  permit: "Permit",
  permit_granted: "Permit granted",
  application_registered: "Application registered",
  employer_change: "Employer change",
  family: "Family",
  other: "Other",
};

const FINISH_PATH = "/auth/email/finish";

/** Where the person is: still finding out, at a way in, or in. */
type Gate =
  | { at: "loading" }
  | { at: "unreachable"; message: string }
  | { at: "token"; config: AuthConfig } // accounts are off: an access token is the way in
  | { at: "sign-in"; config: AuthConfig }
  | { at: "finish"; config: AuthConfig; code: string }
  | { at: "in"; token: string; config: AuthConfig; email?: string };
// `token: GUEST`: asking without an account, where the server offers that.

const OFF: AuthConfig = { enabled: false };

function linkInAddress(): string | null {
  return window.location.pathname === FINISH_PATH ? linkCode(window.location.search) : null;
}

/** The conversation in this browser is shown only to the person it belongs to. */
function enter(owner: string): void {
  if (!claimConversation(owner)) {
    saveTurns([]);
    clearReports();
  }
}

/** Whose the browser's conversation is while nobody is signed in and no token is used. */
const VISITOR = "guest";

/** Whether this tab still owns the browser's stored conversation and withdrawal codes.
 * When another tab signs into an account (or switches owners), a stale tab keeps its own
 * state in memory only, so it cannot write guest codes into the account's storage or clear
 * the account's codes. */
export function ownsBrowserReports(expectedOwner: string): boolean {
  const current = conversationOwner();
  return current === null || current === expectedOwner;
}

export const STALE_SAVE =
  "You signed in or switched accounts in another tab, so this answer cannot be saved from here. Reload the page to continue.";
export const STALE_SAVE_WITHDRAWN =
  "You signed in or switched accounts in another tab while this was being saved, so the save was withdrawn. Reload the page to continue.";
export const STALE_SAVE_PENDING =
  "You signed in or switched accounts in another tab while this was being saved, and it could not be withdrawn just now. It will be withdrawn automatically as soon as PermitNav can be reached.";

/** Thrown when another tab took over browser storage before or during a feedback save.
 * `settled`: true when nothing remains stored on the server (never sent, or already withdrawn). */
export class StaleTabError extends Error {
  constructor(
    message: string,
    readonly settled: boolean,
  ) {
    super(message);
  }
}

/** Save an answer for review while ensuring browser ownership is respected.
 * - Rejects before sending if another tab already took over storage.
 * - If another tab takes over while the save is in flight, withdraws the save and keeps its
 *   code in `STORED_PENDING` until withdrawal succeeds, without touching `STORED_REPORTS`. */
export async function submitReport(args: {
  owner: string;
  code: string;
  save: () => Promise<void>;
  discard: (code: string) => Promise<boolean>;
  isLost: () => boolean;
  onSaved: () => void;
}): Promise<void> {
  if (!ownsBrowserReports(args.owner)) {
    throw new StaleTabError(STALE_SAVE, true);
  }
  addPending(args.code); // before it leaves: the code must outlive a reload or a lost reply
  await args.save();
  if (args.isLost()) {
    await args.discard(args.code);
    return;
  }
  if (!ownsBrowserReports(args.owner)) {
    const withdrawn = await args.discard(args.code);
    throw new StaleTabError(withdrawn ? STALE_SAVE_WITHDRAWN : STALE_SAVE_PENDING, withdrawn);
  }
  args.onSaved();
  removePending(args.code); // kept with the answer now
}

/** Today's date where the server counts its days (YYYY-MM-DD). */
export function swedishDay(now = new Date()): string {
  return new Intl.DateTimeFormat("sv-SE", { timeZone: "Europe/Stockholm" }).format(now);
}

export default function App() {
  const [gate, setGate] = useState<Gate>(() => {
    const stored = loadToken();
    // A sign-in link opened here comes first, also when an access token is still stored.
    return stored && !linkInAddress() ? { at: "in", token: stored, config: OFF } : { at: "loading" };
  });
  const [notice, setNotice] = useState<string | null>(null);
  // Set when the person asked for the way in (a new sign-in link): if nobody turns out to
  // be signed in, they are shown it, also where a visitor may ask without an account.
  const wantsSignIn = useRef(false);

  useEffect(() => {
    if (gate.at !== "loading") return;
    let live = true;
    void (async () => {
      try {
        const config = await authConfig();
        if (!live) return;
        if (!config.enabled) return setGate({ at: "token", config });
        const code = linkInAddress();
        if (code) return setGate({ at: "finish", config, code });
        const problem = googleOutcome(window.location.search);
        if (window.location.search || window.location.pathname !== "/") {
          window.history.replaceState(null, "", "/"); // the outcome is read: not kept in the address
        }
        if (problem) setNotice(problem);
        const who = await account();
        if (!live) return;
        if (!who) {
          // Where the server offers it, a visitor asks straight away, without an account.
          // Not when there is something to tell them first (a sign-in that did not work,
          // a session that ended): that is said at the way in.
          // And not in a browser that holds somebody's conversation or their notes of
          // answers saved for review (an account whose session ended): entering as a
          // visitor clears those, which only the person's own choice at the way in may do.
          const nobodys = conversationOwner() === VISITOR || (loadTurns().length === 0 && Object.keys(loadReports()).length === 0);
          const asked = wantsSignIn.current;
          wantsSignIn.current = false;
          if (config.guest_questions && !problem && !notice && !asked && nobodys) {
            enter(VISITOR);
            return setGate({ at: "in", token: GUEST, config });
          }
          // A token this browser held was refused: on this page it cannot be entered again.
          setNotice((said) => (said === TOKEN_REFUSED ? TOKEN_REFUSED_SIGN_IN : said));
          return setGate({ at: "sign-in", config });
        }
        enter(ownerOf(who.email));
        saveToken(null); // signed in with an account: the access token is not used beside it
        setNotice(null);
        setGate({ at: "in", token: SESSION, config, email: who.email });
      } catch (e) {
        if (live) setGate({ at: "unreachable", message: e instanceof ApiError ? e.message : "Something went wrong." });
      }
    })();
    return () => {
      live = false;
    };
  }, [gate.at]);

  if (gate.at === "loading") return <main className="gate" aria-busy="true" />;
  if (gate.at === "unreachable") {
    return (
      <main className="gate">
        <div className="gate-card">
          <h1>PermitNav</h1>
          <p className="error" role="alert">{gate.message}</p>
          <button type="button" className="primary" onClick={() => setGate({ at: "loading" })}>
            Try again
          </button>
        </div>
      </main>
    );
  }
  if (gate.at === "token") {
    const config = gate.config;
    return (
      <TokenScreen
        message={notice}
        onToken={(t) => {
          enter(ownerOf(null));
          saveToken(t);
          setNotice(null);
          setGate({ at: "in", token: t, config });
        }}
      />
    );
  }
  if (gate.at === "sign-in") {
    const config = gate.config;
    const asGuest = () => {
      enter(VISITOR);
      setNotice(null);
      setGate({ at: "in", token: GUEST, config });
    };
    const hasReports = Object.keys(loadReports()).length > 0;
    const isGuest = conversationOwner() === VISITOR;
    return (
      <SignInScreen
        config={config}
        message={notice}
        onGuest={config.guest_questions ? asGuest : undefined}
        guestReports={hasReports && isGuest}
        accountReports={hasReports && !isGuest}
      />
    );
  }
  if (gate.at === "finish") {
    const leave = () => {
      window.history.replaceState(null, "", "/"); // the code is out of the address either way
      setNotice(null);
      setGate({ at: "loading" }); // who is signed in now is the server's to say
    };
    // Giving up is for asking a new link. Who is signed in is still the server's to say (a
    // used link opened by someone who is signed in leads back to their conversations); if
    // nobody is, the way in is shown, also where a visitor may ask without an account.
    const giveUp = () => {
      wantsSignIn.current = true;
      leave();
    };
    return <FinishScreen code={gate.code} onSignedIn={leave} onGiveUp={giveUp} />;
  }
  const { token, config } = gate;
  return (
    <Chat
      token={token}
      kept={token === SESSION && config.conversations === true}
      email={gate.email}
      guest={token === GUEST ? { daily: config.guest_questions ?? 0, account: config.daily_questions, keeps: config.conversations === true } : undefined}
      onSignIn={() => {
        setNotice(null);
        setGate({ at: "sign-in", config });
      }}
      onSignedOut={async (message, forget) => {
        if (token === SESSION && forget && !(await signOut())) {
          // Not confirmed by the server: still signed in, and nothing here is cleared.
          window.alert("Signing out did not work just now. You are still signed in. Try again.");
          return;
        }
        saveToken(null);
        if (forget) {
          saveTurns([]); // signing out on purpose: the next person sees nothing,
          clearReports(); // and cannot withdraw (or learn of) what was saved for review
        }
        setNotice(message);
        // Signed out on purpose: to the way in, without asking the server who is signed in.
        setGate(token === SESSION ? { at: "sign-in", config } : { at: "loading" });
      }}
    />
  );
}

/** To the privacy notice, in a tab of its own: what is on this page (a question being typed,
 * a sign-in under way) is not lost by reading it. */
export function PrivacyLink({ children }: { children: string }) {
  return (
    <a className="notice-link" href="/privacy" target="_blank" rel="noopener">
      {children}
    </a>
  );
}

/** To the FAQ, in a tab of its own, for the same reason as the notice. */
export function FaqLink() {
  return (
    <a className="notice-link" href="/faq" target="_blank" rel="noopener">
      Common questions
    </a>
  );
}

/** The two links under the notice above a conversation. The dot stays with the first link
 * when the line breaks. */
export function NoticeLinks() {
  return (
    <>
      <PrivacyLink>Privacy and terms</PrivacyLink>
      {"\u00a0· "}
      <FaqLink />
    </>
  );
}

/** The first page a visitor sees: what PermitNav is, and the way in. Sign in with a link
 * sent by email, or with Google when the server offers it. The page is never given a token:
 * the server keeps the session in a cookie this page cannot read. What is said about the
 * service here is said in the words the service itself uses once the person is in. */
export function SignInScreen({
  config,
  message,
  sent = null,
  onGuest,
  guestReports = false,
  accountReports = false,
}: {
  config: AuthConfig;
  message: string | null;
  sent?: string | null;
  onGuest?: () => void;
  guestReports?: boolean;
  accountReports?: boolean;
}) {
  const [email, setEmail] = useState("");
  const [error, setError] = useState<string | null>(message);
  const [busy, setBusy] = useState(false);
  const [sentTo, setSentTo] = useState<string | null>(sent); // `sent`: where the page starts (previews, tests)
  // Said only when the server says which: a first sign-in makes an account, or it does not.
  const registration = config.registration;
  const daily = config.daily_questions; // the limit the server enforces, as it says
  const operator = config.operator?.name;

  async function submit(event: FormEvent) {
    event.preventDefault();
    const address = email.trim();
    if (!address) return;
    setBusy(true);
    setError(null);
    try {
      await startEmailLink(address);
      setSentTo(address);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "Something went wrong. Try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="welcome">
      <div className="welcome-grid">
        <header className="welcome-head">
          <p className="wordmark">PermitNav</p>
          <h1>{WELCOME_HEADLINE}</h1>
          <p className="lede">
            {WELCOME_ABOUT} <span className="lede-more">{WELCOME_MORE}</span>
          </p>
        </header>

        <section className="gate-card welcome-card" aria-labelledby="sign-in-title">
          <div className="card-head">
            <h2 id="sign-in-title">{registration === "closed" ? "Sign in" : "Sign in or create an account"}</h2>
            {registration === "closed" ? (
              <p className="muted">Registration is not open yet; only invited addresses can sign in.</p>
            ) : (
              <p className="card-meta">
                {["Free to use", daily ? `Up to ${daily} questions a day` : null, "No password needed"]
                  .filter(Boolean)
                  .map((said, at) => (
                    <span key={said}>
                      {at > 0 && <span aria-hidden="true"> · </span>}
                      <span className="nowrap">{said}</span>
                    </span>
                  ))}
              </p>
            )}
          </div>
          {sentTo ? (
            <div className="sent" role="status">
              <p>
                <strong>Check your inbox.</strong> If <span className="address">{sentTo}</span> can sign in, we have sent it a link.
              </p>
              <p>Open the link in this browser, the one you are using now.</p>
              <p className="muted">Not there after a few minutes? Check your spam folder, or ask again.</p>
              <button type="button" className="quiet" onClick={() => setSentTo(null)}>
                Use another address
              </button>
            </div>
          ) : (
            <>
              {config.google && (
                <>
                  <a className="google" href="/auth/google/start">
                    Continue with Google
                  </a>
                  <p className="or" aria-hidden="true">
                    or continue with email
                  </p>
                </>
              )}
              <form className="sign-in" onSubmit={submit}>
                <label htmlFor="email">Email address</label>
                <input
                  id="email"
                  type="email"
                  autoComplete="email"
                  inputMode="email"
                  autoCapitalize="none"
                  spellCheck={false}
                  enterKeyHint="send"
                  placeholder="you@example.com"
                  value={email}
                  onChange={(e) => setEmail(e.target.value)}
                  aria-invalid={error ? true : undefined}
                  aria-describedby={error ? "email-error" : "email-note"}
                  required
                />
                {error && (
                  <p className="error" id="email-error" role="alert">
                    {error}
                  </p>
                )}
                {/* Not greyed out while the box is empty: the browser asks for the address. */}
                <button type="submit" className="primary" disabled={busy} aria-busy={busy}>
                  {busy ? "Sending…" : "Send me a sign-in link"}
                </button>
                <p className="muted" id="email-note">
                  We email you a link that signs you in.
                </p>
              </form>
            </>
          )}
          {onGuest && !sentTo && (
            <p className="guest-way">
              <button
                type="button"
                className="quiet"
                title={
                  accountReports
                    ? "Clears this browser's notes of answers saved for review, which can then no longer be withdrawn from here."
                    : undefined
                }
                onClick={onGuest}
              >
                Continue without an account
              </button>
              {config.guest_questions ? <span className="muted small"> {config.guest_questions} questions a day</span> : null}
            </p>
          )}
          {guestReports && (
            <p className="muted small" role="note">
              Signing in clears your current conversation from this browser; anything you saved for review from it can then no longer be withdrawn from here.
            </p>
          )}
          <p className="muted small card-foot">
            Signing in is handled by Google's identity service, which receives your email address.
            {config.conversations === true && " With an account, your questions and the answers are saved to it."}{" "}
            <PrivacyLink>Privacy and terms</PrivacyLink>
          </p>
        </section>

        <section className="welcome-more" aria-label="What PermitNav does">
          <ul className="points">
            <li>
              <strong>Cited legal sources<span className="sr-only">.</span></strong> Open the laws, court decisions and Migrationsverket guidance behind the answers.
            </li>
            <li>
              <strong>Rules for the date you choose<span className="sr-only">.</span></strong> Check the rules that apply today, or those that applied on a specific date.
            </li>
            <li>
              <strong>Clear when the answer is uncertain<span className="sr-only">.</span></strong> When PermitNav cannot confirm a definite answer from its sources, it tells you.
            </li>
          </ul>
          <div className="asked">
            <p className="muted small">People ask things like</p>
            <ul>
              {EXAMPLES.map((q) => (
                <li key={q} lang={/[åäö]/i.test(q) ? "sv" : undefined}>
                  {q}
                </li>
              ))}
            </ul>
          </div>
          <p className="faq-link">
            <a href="/faq">Common questions about work permits and citizenship, answered with their sources</a>
          </p>
          <p className="ai-notice">PermitNav is an AI. It is not legal advice; check with Migrationsverket before you act.</p>
        </section>
      </div>
      {operator && <footer className="welcome-foot muted small">PermitNav is run by {operator}.</footer>}
    </main>
  );
}

/** The page the emailed link opens. Nothing happens until the person presses the button:
 * a program that follows links in mail (a scanner) must not use the code up. */
export function FinishScreen({ code, onSignedIn, onGiveUp }: { code: string; onSignedIn: () => void; onGiveUp: () => void }) {
  const [needEmail, setNeedEmail] = useState(false);
  const [email, setEmail] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const outcome = await finishEmailLink(code, needEmail && email.trim() ? email.trim() : undefined);
      if (outcome === "signed-in") return onSignedIn();
      setNeedEmail(true); // let the person say which address the link was sent to
      if (outcome === "refused") setError(LINK_REFUSED);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "Something went wrong. Try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="gate">
      <form className="gate-card" onSubmit={submit}>
        <h1>Sign in to PermitNav</h1>
        {needEmail ? (
          <>
            <p className="lede">Which email address was this link sent to?</p>
            <label htmlFor="email">Email address</label>
            <input id="email" type="email" autoComplete="email" inputMode="email" value={email} onChange={(e) => setEmail(e.target.value)} autoFocus />
          </>
        ) : (
          <p className="lede">You opened a sign-in link. Confirm to sign in on this device.</p>
        )}
        {error && <p className="error" role="alert">{error}</p>}
        <button type="submit" className="primary" disabled={busy || (needEmail && !email.trim())}>
          {busy ? "Signing in…" : "Sign in"}
        </button>
        {error && (
          <button type="button" className="quiet" onClick={onGiveUp}>
            Ask for a new link
          </button>
        )}
      </form>
    </main>
  );
}

/** The way in where the server has no accounts (a deployment of one's own, or a local one):
 * one access token for whoever holds it. Not offered beside accounts. */
function TokenScreen({ message, onToken }: { message: string | null; onToken: (token: string) => void }) {
  const [value, setValue] = useState("");
  const [error, setError] = useState<string | null>(message);
  const [checking, setChecking] = useState(false);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    const candidate = value.trim();
    if (!candidate) return;
    setChecking(true);
    try {
      await checkToken(candidate);
      onToken(candidate);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "Something went wrong. Try again.");
    } finally {
      setChecking(false);
    }
  }

  return (
    <main className="gate">
      <form className="gate-card" onSubmit={submit}>
        <h1>PermitNav</h1>
        <p className="lede">Swedish work and residence permit and citizenship rules, answered from the law and Migrationsverket's pages, with sources.</p>
        <p className="muted">Enter your access token to continue; it is kept in this browser only.</p>
        <label htmlFor="token">Access token</label>
        <input id="token" type="password" autoComplete="off" value={value} onChange={(e) => setValue(e.target.value)} autoFocus />
        {error && <p className="error" role="alert">{error}</p>}
        <button type="submit" className="primary" disabled={checking || !value.trim()}>
          {checking ? "Checking…" : "Continue"}
        </button>
      </form>
    </main>
  );
}

/** `kept`: the person is signed in to an account whose conversations the server keeps. The
 * conversation shown is then one of theirs from the server, and nothing of it is kept in
 * this browser; otherwise it lives in this browser only, as before accounts. */
/** What the page says to somebody asking without an account: how many questions a day one
 * internet address has, and what an account would add (as the server states both). */
export interface GuestTerms {
  daily: number;
  account?: number; // questions a day with an account, where there is a limit
  keeps: boolean; // an account's conversations are kept on the server
}

/** How many questions are left today without an account, said under the conversation.
 * `left`: as the server counted it with the last answer; null before the first. `refused`:
 * a question was just refused at a limit, in the server's words above this note: only the
 * way on is said here. */
export function GuestNote({ terms, left, refused, hasReports, onSignIn }: { terms: GuestTerms; left: number | null; refused?: boolean; hasReports?: boolean; onSignIn: () => void }) {
  const more = terms.account ? `Sign in for up to ${terms.account} a day` : "Sign in to ask more";
  const count = refused
    ? ""
    : left === null
      ? `Without an account: up to ${terms.daily} questions a day. `
      : left === 0
        ? "That was today's last question without an account. "
        : `${left} of ${terms.daily} questions left today without an account. `;
  return (
    <p className="guest-note" role="status">
      <span>
        {count}
        {more}
        {terms.keeps ? ", and to keep your conversations." : "."}
      </span>
      <button
        type="button"
        className="primary small"
        title={
          hasReports
            ? "Signing in clears this conversation from this browser. What you saved for review can then no longer be withdrawn from here."
            : undefined
        }
        onClick={onSignIn}
      >
        Sign in
      </button>
    </p>
  );
}

function Chat({ token, kept, email, guest, onSignIn, onSignedOut }: { token: string; kept: boolean; email?: string; guest?: GuestTerms; onSignIn: () => void; onSignedOut: (message: string, forget?: boolean) => void }) {
  // The list of conversations has two ways of being there, each with its own state. Beside
  // the page, where there is room: shown unless the person put it away (remembered in this
  // browser). Over the page, where there is not (a narrow screen, or a mid-width one with a
  // source open): put away until asked for, and never remembered.
  const [beside, setBeside] = useState<"open" | "closed">(() => (kept ? (loadSide() ?? "open") : "open"));
  const [drawer, setDrawer] = useState(false);
  const [turns, setTurns] = useState<Turn[]>(() => (kept ? [] : loadTurns()));
  const [list, setList] = useState<ConversationSummary[]>([]); // the account's conversations
  const [current, setCurrent] = useState<string | null>(null); // the one shown; null: a new one
  const [opening, setOpening] = useState(kept); // the list, or a conversation, is being fetched
  const [pending, setPending] = useState<{ question: string; started: number; stages: Stage[]; followOn: boolean } | null>(null);
  const inFlight = useRef<AbortController | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [open, setOpen] = useState<{ citation: Citation; asOf: string } | null>(null);
  const [confirmDelete, setConfirmDelete] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [draftBack, setDraftBack] = useState<string | null>(null); // a question that failed, back in the box
  const [asOf, setAsOf] = useState(""); // "Rules as of": used by the box and the examples alike
  const deleted = useRef(new Set<string>()); // conversations deleted from the account in this visit
  const generation = useRef(0); // bumped by Delete: a late answer to a deleted conversation is dropped
  const end = useRef<HTMLDivElement>(null);
  const myOwner = guest ? VISITOR : ownerOf(email ?? null);
  const [stale, setStale] = useState(() => !ownsBrowserReports(myOwner));
  const [reports, setReports] = useState<Reports>(() => loadReports()); // answers saved for review
  const alive = useRef(true);
  const [recorded, setRecorded] = useState(false); // this token's questions are kept with their text
  // Without an account: questions left, as the server counted them, and the Swedish day
  // that count was for. Said only on that day: tomorrow it is no longer true.
  const [counted, setCounted] = useState<{ left: number; day: string } | null>(null);
  const left = counted && counted.day === swedishDay() ? counted.left : null;
  const setLeft = (n: number) => setCounted({ left: n, day: swedishDay() });
  useEffect(() => {
    alive.current = true;
    // Without an account there is nothing to check: nothing of it is ever recorded in full.
    if (!guest) {
      checkToken(token).then(
        (r) => alive.current && setRecorded(r.recorded === true),
        () => {}, // a wrong token shows on the first question
      );
    }
    const onStorage = (e: StorageEvent) => {
      if (isOwnerKey(e.key)) setStale(!ownsBrowserReports(myOwner));
      if (isReportsKey(e.key) && ownsBrowserReports(myOwner)) setReports(loadReports()); // another tab saved or withdrew
    };
    // Saves from an earlier visit that were never confirmed (the tab closed, the network
    // was down when Cancel was pressed): nothing shows them, so they are withdrawn.
    const giveUp = () => abandoned().forEach((code) => void discard(code));
    giveUp();
    if (kept) {
      if (loadTurns().length > 0) {
        // A conversation from before the account kept them is not left in this browser, nor
        // the notes on which of its answers were saved for review: nothing shows them now.
        saveTurns([]);
        setReports(clearReports());
      }
      void (async () => {
        try {
          const found = await listConversations();
          if (!alive.current) return;
          setList(found);
          if (found.length > 0) await show(found[0].id); // where the person left off
        } catch (e) {
          if (alive.current) failed(e);
        } finally {
          if (alive.current) setOpening(false);
        }
      })();
    }
    window.addEventListener("storage", onStorage);
    window.addEventListener("online", giveUp);
    return () => {
      alive.current = false;
      window.removeEventListener("storage", onStorage);
      window.removeEventListener("online", giveUp);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- once per sign-in
  }, []);

  function failed(e: unknown) {
    if (e instanceof ApiError && e.signedOut) return onSignedOut(e.message);
    setError(e instanceof ApiError ? e.message : "Something went wrong. Try again.");
  }

  /** Leave what is shown: an answer still on its way belongs to it and is not shown later. */
  function leave() {
    generation.current += 1;
    inFlight.current?.abort();
    setTurns([]);
    setOpen(null);
    setPending(null);
    setConfirmDelete(false);
    setError(null);
  }

  /** Whether the list lies over the page here, as styles.css has it: on a narrow screen, and
   * on a mid-width one while a source is open. */
  const over = () => window.matchMedia(open ? "(max-width: 1299px)" : "(max-width: 899px)").matches;
  /** Over the page, the list is put away once something in it is chosen. */
  const putAway = () => setDrawer(false);
  function toggleSide() {
    if (over()) return setDrawer((d) => !d);
    const next = beside === "open" ? "closed" : "open";
    setBeside(next);
    saveSide(next);
  }
  const sideShown = kept && (over() ? drawer : beside === "open");
  // Where the list is changes with the width and with a source opening: a list left over the
  // page must not reappear there unasked (a tablet turned upright, a panel opened later).
  useEffect(() => {
    if (!kept) return;
    const widths = [window.matchMedia("(max-width: 899px)"), window.matchMedia("(max-width: 1299px)")];
    const reset = () => setDrawer(false);
    widths.forEach((w) => w.addEventListener("change", reset));
    return () => widths.forEach((w) => w.removeEventListener("change", reset));
  }, [kept]);
  useEffect(() => {
    setDrawer(false);
  }, [open === null]);
  // Over the page it behaves as a dialog does: Escape puts it away wherever the focus is,
  // the focus goes into it when it comes and back to its button when it goes.
  const wasDrawer = useRef(false);
  useEffect(() => {
    if (drawer) document.querySelector<HTMLElement>("#conversations .side-new")?.focus();
    else if (wasDrawer.current) document.querySelector<HTMLElement>(".side-toggle")?.focus();
    wasDrawer.current = drawer;
    if (!drawer) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.stopPropagation(); // the list is on top: Escape is for it, not for a source open under it
      setDrawer(false);
    };
    window.addEventListener("keydown", onKey, true); // heard first, before the source panel's
    return () => window.removeEventListener("keydown", onKey, true);
  }, [drawer]);

  /** Show one of the account's conversations. */
  async function show(id: string) {
    putAway();
    leave();
    const mine = generation.current;
    setCurrent(id);
    setOpening(true);
    try {
      const stored = await openConversation(id);
      if (generation.current !== mine || !alive.current) return;
      setTurns(turnsFrom(stored));
    } catch (e) {
      if (generation.current !== mine || !alive.current) return;
      setCurrent(null);
      if (e instanceof ApiError && e.message === CONVERSATION_GONE) setList((l) => l.filter((c) => c.id !== id));
      failed(e);
    } finally {
      if (generation.current === mine && alive.current) setOpening(false);
    }
  }

  function startNew() {
    putAway();
    leave();
    setCurrent(null);
  }

  /** Withdraw a save that was sent and will not be kept. Its code stays in the browser
   * until the server confirms (also when it never stored it), so a failure is retried. */
  async function discard(code: string): Promise<boolean> {
    try {
      await withdrawFeedback(token, code);
      removePending(code);
      return true;
    } catch {
      // unreachable or signed out: tried again on the next visit or when back online
      return false;
    }
  }

  /** Save an answer for review. If the conversation is gone by the time the server has
   * replied (deleted, or signed out), or another tab took over storage, withdraw it so no
   * unwithdrawable row is left behind. */
  async function report(answerAt: string, feedback: FeedbackCase, code: string) {
    const mine = generation.current;
    const where = kept ? current : null;
    try {
      await submitReport({
        owner: myOwner,
        code,
        save: () => saveFeedback(token, feedback, code),
        discard,
        isLost: () => (where ? deleted.current.has(where) : generation.current !== mine) || !alive.current,
        onSaved: () => setReports((r) => addReport(r, answerAt, code)),
      });
    } catch (err) {
      if (err instanceof StaleTabError && alive.current) setStale(true);
      throw err;
    }
  }

  async function withdraw(answerAt: string, code: string) {
    await withdrawFeedback(token, code);
    setReports((r) => {
      if (ownsBrowserReports(myOwner)) return removeReport(r, answerAt);
      const { [answerAt]: _gone, ...rest } = r;
      return rest;
    });
  }

  // Block bodies: an effect must return nothing or a cleanup function. scrollIntoView returns a
  // Promise in current browsers, which React would later call as a cleanup and crash.
  useEffect(() => {
    if (!kept && ownsBrowserReports(myOwner)) saveTurns(turns); // an account's conversation is the server's to keep
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `kept` does not change while signed in
  }, [turns]);
  useEffect(() => {
    end.current?.scrollIntoView({ behavior: "smooth", block: "end" });
  }, [turns.length, pending?.started]); // once per question, not on every stage

  async function send(question: string) {
    const date = asOf || null;
    const history = historyFor(turns);
    const asked: Turn = { role: "user", text: question, asOf: date, at: new Date().toISOString() };
    const mine = generation.current;
    setTurns((t) => [...t, asked]);
    setError(null);
    setPending({ question, started: Date.now(), stages: [], followOn: history.length > 0 });
    const controller = new AbortController();
    inFlight.current = controller;
    try {
      const onStage = (stage: Stage) => {
        if (generation.current === mine) setPending((p) => (p ? { ...p, stages: [...p.stages, stage] } : p));
      };
      const place: Place = kept ? { kept, id: current, seen: storedCount(turns) } : { kept, history, conversation: conversationId() };
      const response = await askStream(token, question, date, place, onStage, controller.signal);
      const now = new Date().toISOString();
      const savedTo = kept ? (response.conversation_id ?? null) : null;
      // The account's list is told also when another conversation is on the screen by now.
      if (savedTo && alive.current) setList((l) => withAnswered(l, savedTo, question, now));
      // How many are left is the address's, whatever became of the conversation meanwhile.
      if (guest && typeof response.guest_left === "number" && alive.current) setLeft(response.guest_left);
      if (generation.current !== mine) return; // the conversation was deleted, or left, meanwhile
      setRecorded(response.recorded === true); // also when the check at sign-in did not get through
      if (savedTo) setCurrent(savedTo);
      setTurns((t) => [...t, { role: "assistant", response, at: now, ...(kept && !savedTo ? { unsaved: true } : {}) }]);
    } catch (e) {
      if (generation.current !== mine) return;
      // The reply was lost on the way (no word from the server): in an account, the answer may
      // have been written and saved all the same. Asking again would then save it twice.
      const unknown = !(e instanceof ApiError && e.status !== undefined);
      if (kept && unknown && (await caughtUp(question, mine))) return;
      if (generation.current !== mine) return;
      // The question was not answered: take it out of the conversation (it would otherwise be
      // saved and sent as history later) and give it back to edit.
      setTurns((t) => t.slice(0, -1));
      setDraftBack(question);
      if (e instanceof ApiError && e.signedOut) {
        if (!kept) saveTurns(turns); // what was answered before; the next sign-in continues it
        return onSignedOut(e.message);
      }
      if (kept && e instanceof ApiError && e.status === 404) {
        // Deleted elsewhere: what is on the screen is no longer in the account.
        setList((l) => l.filter((c) => c.id !== current));
        setCurrent(null);
        setTurns([]);
      }
      if (kept && current && e instanceof ApiError && e.message === CONVERSATION_CHANGED) {
        // Continued elsewhere: shown as it is now, with the question back in the box to ask.
        await show(current);
        if (!alive.current) return;
      }
      if (guest && e instanceof ApiError && e.message === GUEST_DAILY_LIMIT) setLeft(0);
      setError(e instanceof ApiError ? e.message : "Something went wrong. Try again.");
    } finally {
      if (generation.current === mine) setPending(null);
    }
  }

  /** Whether a question whose reply never arrived was answered and saved after all. If so,
   * the conversation is shown as the account has it, answer included, and true is returned. */
  async function caughtUp(question: string, mine: number): Promise<boolean> {
    try {
      const found = await listConversations();
      if (generation.current !== mine || !alive.current) return true; // the person has moved on
      // The conversation it was asked in, or for a first question one the list did not have.
      const id = current ?? found.find((c) => !list.some((known) => known.id === c.id))?.id ?? null;
      setList(found);
      if (!id) return false;
      const stored = turnsFrom(await openConversation(id));
      if (generation.current !== mine || !alive.current) return true;
      if (!arrived(stored, question, current ? storedCount(turns) : 0)) return false;
      setCurrent(id);
      setTurns(stored);
      return true;
    } catch {
      return false; // still unreachable: the question goes back in the box, as before
    }
  }

  /** A click under an answer. Kept with the answer only once the server has it. */
  async function rateAnswer(answerAt: string, response: AskResponse, helpful: boolean) {
    const mine = generation.current;
    try {
      // not counted or kept: the buttons stay
      if (!(await rate(token, response.trace_id, helpful, kept ? response.message_id : null))) return;
    } catch (e) {
      if (e instanceof ApiError && e.signedOut) onSignedOut(e.message);
      return; // not saved: the buttons stay, to try again
    }
    if (generation.current !== mine) return;
    setTurns((t) => t.map((turn) => (turn.role === "assistant" && turn.at === answerAt ? { ...turn, rated: helpful ? "helpful" : "not_helpful" } : turn)));
  }

  /** Delete the browser's own conversation (no account, or one that keeps none). */
  function deleteConversation() {
    leave(); // stop waiting for an answer nobody will see
    setReports(ownsBrowserReports(myOwner) ? clearReports() : {});
  }

  /** Delete one of the account's conversations, the one shown or another. From the account
   * first: it leaves the list and the screen only once the server has deleted it. Resolves
   * with nothing when it is gone, or with what to tell the person where they asked. */
  async function removeConversation(id: string): Promise<string | null> {
    if (deleting) return null; // one at a time
    if (id === current && pending) return null; // an answer on its way would be saved after the deletion
    setDeleting(true);
    // From now on a save for review still on its way to one of its answers is withdrawn
    // when it lands (report): nothing must be left that could no longer be withdrawn.
    deleted.current.add(id);
    try {
      // Which of its answers were saved for review, to forget those notes with it: known
      // for the one on the screen, asked for another only when there are any notes at all.
      let shown: Turn[] = [];
      if (id === current) shown = turns;
      else if (Object.keys(loadReports()).length > 0) {
        try {
          shown = turnsFrom(await openConversation(id));
        } catch (e) {
          if (!(e instanceof ApiError && e.message === CONVERSATION_GONE)) throw e; // deleted elsewhere already
        }
      }
      await deleteKept(id);
      if (!alive.current) return null;
      setList((l) => l.filter((c) => c.id !== id));
      const answers = shown.filter((t): t is AssistantTurn => t.role === "assistant");
      setReports((r) => answers.reduce((left, turn) => removeReport(left, answerKey(turn, kept)), r));
      if (id === current) startNew();
      return null;
    } catch (e) {
      deleted.current.delete(id); // still in the account
      if (!alive.current) return null;
      if (e instanceof ApiError && e.signedOut) {
        onSignedOut(e.message);
        return null;
      }
      return e instanceof ApiError ? e.message : "Something went wrong. Try again.";
    } finally {
      if (alive.current) setDeleting(false);
    }
  }

  const busy = !!pending || opening || deleting;
  const signOut = () =>
    onSignedOut(kept ? "Signed out. Your conversations are kept in your account." : "Signed out, and this conversation was deleted from this browser.", true);
  const frame = ["app", open ? "with-panel" : "", kept ? "kept" : "", kept && beside === "closed" ? "side-closed" : "", kept && drawer ? "drawer-open" : ""]
    .filter(Boolean)
    .join(" ");
  return (
    <div className={frame}>
      {kept && (
        <>
          <Sidebar
            list={list}
            current={current}
            answering={!!pending}
            opening={opening}
            deleting={deleting}
            email={email}
            hasReports={Object.keys(reports).length > 0}
            onShow={(id) => (id === current ? putAway() : show(id))}
            onNew={startNew}
            onDelete={removeConversation}
            onSignOut={signOut}
          />
          <div className="scrim" onClick={() => setDrawer(false)} aria-hidden="true" />
        </>
      )}
      <header className="bar">
        <div className="brand">
          {kept && (
            <button type="button" className="quiet side-toggle" onClick={toggleSide} aria-label="Conversations" aria-controls="conversations" aria-expanded={sideShown}>
              <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
                <path d="M4 6h16M4 12h16M4 18h16" />
              </svg>
            </button>
          )}
          <span className="mark" aria-hidden="true">P</span>
          <span>PermitNav</span>
        </div>
        {kept ? (
          <div className="bar-actions">
            {/* Shown only while the list is out of sight (styles.css): the list has its own. */}
            {(current !== null || turns.length > 0) && (
              <button type="button" className="quiet new-here" disabled={busy} onClick={startNew} aria-label="New conversation">
                <span className="wide-only">New conversation</span>
                <span className="narrow-only">New</span>
              </button>
            )}
          </div>
        ) : (
          <div className="bar-actions">
            {turns.length > 0 && !confirmDelete && (
              <button type="button" className="quiet" onClick={() => setConfirmDelete(true)} aria-label="Delete conversation">
                <span className="wide-only">Delete conversation</span>
                <span className="narrow-only">Delete</span>
              </button>
            )}
            {confirmDelete && (
              <span className="confirm" role="group" aria-label="Confirm delete">
                Delete it from this browser?
                {Object.keys(reports).length > 0 && " What you saved for review can then no longer be withdrawn from here."}
                <button type="button" className="danger" onClick={deleteConversation}>
                  Delete
                </button>
                <button type="button" className="quiet" onClick={() => setConfirmDelete(false)}>
                  Keep
                </button>
              </span>
            )}
            {token === SESSION && (
              <a className="quiet" href="/account" title="A copy of your data, and deleting your account">
                Account
              </a>
            )}
            {guest ? (
              // Not while an answer is on its way: leaving would lose it, and it is counted.
              <button
                type="button"
                className="primary small"
                disabled={!!pending}
                title={
                  Object.keys(reports).length > 0
                    ? "Signing in clears this conversation from this browser. What you saved for review can then no longer be withdrawn from here."
                    : undefined
                }
                onClick={onSignIn}
              >
                Sign in
              </button>
            ) : (
              <button
                type="button"
                className="quiet"
                title={
                  Object.keys(reports).length > 0
                    ? "Also deletes this conversation from this browser. What you saved for review can then no longer be withdrawn from here."
                    : "Also deletes this conversation from this browser"
                }
                onClick={signOut}
              >
                Sign out
              </button>
            )}
          </div>
        )}
      </header>

      <main className="thread" aria-live="polite" aria-busy={opening}>
        <p className="ai-notice">
          You are talking to an AI. PermitNav answers from Swedish law and Migrationsverket's pages and shows its sources.
          It is not legal advice; check with Migrationsverket before you act.
        </p>
        {recorded && (
          <p className="ai-notice recorded">
            You are signed in as the maintainer: your questions and the answers are recorded in full, to improve PermitNav.
          </p>
        )}
        {kept && (
          <p className="ai-notice kept">
            Your questions and the answers are saved to your account, so you can come back to them. You can delete a
            conversation at any time. <NoticeLinks />
          </p>
        )}
        {!kept && (
          <p className="ai-notice kept">
            {guest && "You are asking without an account. This conversation is kept in this browser only, and is not moved to an account if you sign in. "}
            Your questions are sent to AI model providers to be answered. <NoticeLinks />
          </p>
        )}
        {turns.length === 0 && !pending && !opening && <Empty onPick={send} guest={guest} />}
        {turns.map((turn, i) =>
          turn.role === "user" ? (
            <Question key={i} text={turn.text} asOf={turn.asOf} />
          ) : (
            <Answer
              key={i}
              response={turn.response}
              at={turn.at}
              question={turns[i - 1]?.role === "user" ? (turns[i - 1] as UserTurn).text : ""}
              reported={reports[answerKey(turn, kept)]}
              rated={turn.rated}
              kept={kept}
              unsaved={turn.unsaved}
              visitor={!!guest}
              stale={stale}
              onRate={(helpful) => rateAnswer(turn.at, turn.response, helpful)}
              onReport={(feedback, code) => report(answerKey(turn, kept), feedback, code)}
              onWithdraw={(code) => withdraw(answerKey(turn, kept), code)}
              onDiscard={discard}
              onSignedOut={onSignedOut}
              onOpen={(c) => setOpen({ citation: c, asOf: turn.response.as_of })} active={open?.citation} />
          ),
        )}
        {pending && <Pending started={pending.started} stages={pending.stages} followOn={pending.followOn} />}
        {error && <p className="error" role="alert">{error}</p>}
        {/* At a limit of asking without an account, the note below is the way on. */}
        {guest && (turns.length > 0 || needsAccount(error)) && !pending && (
          <GuestNote terms={guest} left={left} refused={needsAccount(error)} hasReports={Object.keys(reports).length > 0} onSignIn={onSignIn} />
        )}
        <div ref={end} />
      </main>

      <Composer disabled={busy} onSend={send} asOf={asOf} onAsOf={setAsOf} restore={draftBack} onRestored={() => setDraftBack(null)} />

      {open && <SourcePanel key={`${open.citation.marker}-${open.citation.version_id ?? open.citation.unit_id}`} token={token} citation={open.citation} onClose={() => setOpen(null)} onSignedOut={onSignedOut} />}
    </div>
  );
}

interface SidebarProps {
  list: ConversationSummary[];
  current: string | null; // the one shown; null: a new one, not in the list yet
  answering: boolean; // an answer is on its way in the conversation shown
  opening: boolean; // the list, or a conversation, is being fetched
  deleting: boolean; // a conversation is being deleted
  email?: string;
  hasReports: boolean; // this browser holds notes of answers saved for review
  onShow: (id: string) => void;
  onNew: () => void;
  onDelete: (id: string) => Promise<string | null>; // null: gone; else what to say in its row
  onSignOut: () => void;
  now?: Date;
}

/** The account's conversations beside the page: by first question, the most recently used
 * first, under the day they were last used. Each can be opened or deleted from its row. */
export function Sidebar({ list, current, answering, opening, deleting, email, hasReports, onShow, onNew, onDelete, onSignOut, now }: SidebarProps) {
  const [confirming, setConfirming] = useState<string | null>(null);
  const [problem, setProblem] = useState<string | null>(null); // why the one being confirmed is still there
  const busy = answering || opening || deleting; // nothing else is started meanwhile
  const ask = (id: string | null) => {
    setProblem(null);
    setConfirming(id);
  };
  return (
    <aside className="side" id="conversations" aria-label="Your conversations">
      <button type="button" className="side-new" disabled={busy} onClick={onNew}>
        <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
          <path d="M12 5v14M5 12h14" />
        </svg>
        New conversation
      </button>
      <nav className="side-list">
        {list.length === 0 && <p className="muted side-empty">Your conversations will be listed here.</p>}
        {grouped(list, now).map((group) => (
          <section key={group.label}>
            <h2>{group.label}</h2>
            <ul>
              {group.items.map((c) => {
                const title = c.title || "Untitled";
                const shown = c.id === current;
                return (
                  <li key={c.id} className={shown ? "row current" : "row"}>
                    <button type="button" className="row-open" disabled={busy && !shown} aria-current={shown ? "true" : undefined} title={title} onClick={() => onShow(c.id)}>
                      {title}
                    </button>
                    {confirming === c.id ? (
                      <span className="row-confirm" role="group" aria-label="Confirm delete">
                        <span>
                          Delete it from your account?
                          {hasReports && " If you saved an answer from it for review, that can then no longer be withdrawn from here."}
                        </span>
                        <button
                          type="button"
                          className="danger"
                          // One deletion at a time; and not this one while an answer is on its
                          // way in it, which would be saved after the deletion.
                          disabled={deleting || opening || (answering && shown)}
                          onClick={async () => {
                            const said = await onDelete(c.id);
                            if (said === null) ask(null);
                            else setProblem(said); // still there: said here, where it was asked
                          }}
                        >
                          Delete
                        </button>
                        {/* The focus goes to the harmless answer: the icon it was on is gone. */}
                        <button type="button" className="quiet" autoFocus onClick={() => ask(null)}>
                          Keep
                        </button>
                        {problem && (
                          <span className="error" role="alert">
                            {problem}
                          </span>
                        )}
                      </span>
                    ) : (
                      <button type="button" className="row-delete" aria-label={`Delete conversation: ${title}`} title="Delete" onClick={() => ask(c.id)}>
                        <svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
                          <path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3" />
                        </svg>
                      </button>
                    )}
                  </li>
                );
              })}
            </ul>
          </section>
        ))}
      </nav>
      <p className="side-notice">
        <PrivacyLink>Privacy and terms</PrivacyLink>
        <br />
        <FaqLink />
      </p>
      <div className="side-foot">
        {email && <span className="side-who" title={email}>{email}</span>}
        <a className="quiet side-account" href="/account" title="A copy of your data, and deleting your account">
          Account
        </a>
        <button
          type="button"
          className="quiet"
          title={hasReports ? "Your conversations stay in your account. What you saved for review can then no longer be withdrawn from here." : "Your conversations stay in your account"}
          onClick={onSignOut}
        >
          Sign out
        </button>
      </div>
    </aside>
  );
}

function Empty({ onPick, guest }: { onPick: (q: string) => void; guest?: GuestTerms }) {
  return (
    <section className="empty">
      <h1>{HEADLINE}</h1>
      <p className="muted">{ABOUT}</p>
      {guest && <p className="muted small">{TRY(guest.daily)}</p>}
      <div className="examples">
        {EXAMPLES.map((q) => (
          <button key={q} type="button" className="example" onClick={() => onPick(q)}>
            {q}
          </button>
        ))}
      </div>
    </section>
  );
}

function Question({ text, asOf }: { text: string; asOf: string | null }) {
  return (
    <div className="question">
      <p>{text}</p>
      {asOf && <span className="as-of">Rules as of {readableDate(asOf)}</span>}
    </div>
  );
}

const RATE_KEPT = "Saves your click with this answer in your account.";
/** What the answer never needs, about the person asking or anyone else; said where text is typed and where it is saved. */
export const LEAVE_OUT =
  "names, personal identity or case numbers, and details of health, religion, ethnicity or a criminal record";
/** Under the question box, on every screen: phones hide the keyboard hint, never this. */
export const ASK_PRIVACY = `Ask about the rule, not about a person. Leave out ${LEAVE_OUT}, yours or anyone else's.`;
export const UNSAVED_NOTE =
  "This answer could not be saved to your account. It is shown here until you leave or reload the page; your next question will not build on it.";

/** Under an answer that left the question open, or that the person marked "No". It must not
 * call the answer a failure: "not settled" can be the right answer. */
export const INVITE =
  "Not what you needed? You can share this question and answer for review, to help improve PermitNav. You can edit out personal details first, and nothing is shared until you save it.";

interface AnswerProps {
  response: AskResponse;
  at: string;
  question: string; // what was asked, for the feedback form
  reported?: string; // the withdrawal code, when this answer was saved for review
  rated?: "helpful" | "not_helpful";
  kept?: boolean; // the conversation is saved to the person's account
  unsaved?: boolean; // ... and this answer could not be
  visitor?: boolean; // asked without an account: signing in clears this conversation and its withdrawal codes
  stale?: boolean; // another tab took over browser storage (signed in or switched accounts)
  onRate: (helpful: boolean) => Promise<void>;
  onReport: (feedback: FeedbackCase, code: string) => Promise<void>;
  onWithdraw: (code: string) => Promise<void>;
  onDiscard: (code: string) => Promise<unknown>;
  onSignedOut: (message: string) => void;
  onOpen: (c: Citation) => void;
  active?: Citation;
}

export function Answer({ response, at, question, reported, rated, kept, unsaved, visitor, stale, onRate, onReport, onWithdraw, onDiscard, onSignedOut, onOpen, active }: AnswerProps) {
  const [reporting, setReporting] = useState(false);
  const [opened, setOpened] = useState(false); // the form was opened once: the invitation is not repeated
  const [saidNo, setSaidNo] = useState(false); // clicked "No" just now, whether or not the click could be recorded
  const parsed = useMemo(() => blocks(response.text, response.citations), [response]);
  const byMarker = useMemo(() => new Map(response.citations.map((c) => [c.marker, c])), [response]);
  const [copied, setCopied] = useState(false);
  const [rating, setRating] = useState(false); // a click is on its way
  const label = KIND_LABEL[response.kind];
  const situation = Object.entries(response.situation ?? {});
  const lead = hasLead(response.kind, parsed); // rule 9's conclusion, when it has that shape
  const quoted = useMemo(() => previewQuote(response, parsed, lead), [response, parsed, lead]);
  // The answer's text is shown whole and in its own order; the quotation is an addition
  // beside the conclusion (after the whole text when no conclusion is set off).
  const evidence = quoted && (
    <figure className="evidence">
      <figcaption>
        {sourceCaption(quoted.authority)} <span className="source-marker">{quoted.marker}</span>
      </figcaption>
      <blockquote lang={sourceLanguage(quoted.unit_id)}>{quoted.quote}</blockquote>
      {quoted.translation && <p className="translation" lang="en">Unofficial translation: {quoted.translation}</p>}
      <button type="button" className="quiet small" onClick={() => onOpen(quoted)}>
        See it in the source
      </button>
    </figure>
  );

  function render(parts: Inline[]) {
    return parts.map((p, i) => {
      if (p.type === "text") return <span key={i}>{p.text}</span>;
      if (p.type === "strong") return <strong key={i}>{p.text}</strong>;
      const c = byMarker.get(p.marker);
      if (!c) return null;
      return (
        <button key={i} type="button" className={active === c ? "marker on" : "marker"} onClick={() => onOpen(c)} aria-label={`Source ${p.marker}: ${c.heading}`}>
          {p.marker}
        </button>
      );
    });
  }

  const invited =
    response.kind !== "failed" && (response.kind === "not_settled" || rated === "not_helpful" || saidNo) && !reported && !opened && !stale;
  function openReport() {
    setOpened(true);
    setReporting(true);
  }

  async function copy() {
    const text = asPlainText(response, at);
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      window.prompt?.("Copy the answer:", text);
    }
  }

  return (
    <article className={`answer kind-${response.kind}`}>
      {response.understood_as && (
        <p className="understood">
          <span className="label">Understood as</span> {response.understood_as}
        </p>
      )}
      {label && <span className="kind">{label}</span>}
      {KIND_NOTE[response.kind] && <p className="kind-note">{KIND_NOTE[response.kind]}</p>}
      <div className="answer-text">
        {parsed.map((b, i) =>
          b.type === "paragraph" ? (
            i === 0 && lead ? (
              <section key={i} className="conclusion">
                <h3 className="conclusion-label">{LEAD_LABEL[response.kind]}</h3>
                {LEAD_NOTE[response.kind] && <p className="conclusion-note">{LEAD_NOTE[response.kind]}</p>}
                <p className="lead">{render(b.parts)}</p>
                {evidence}
              </section>
            ) : (
              <p key={i}>{render(b.parts)}</p>
            )
          ) : (
            <ul key={i}>
              {b.items.map((item, j) => (
                <li key={j}>{render(item)}</li>
              ))}
            </ul>
          ),
        )}
        {!lead && evidence}
      </div>
      {response.citations.length > 0 && (
        <ol className="sources">
          {response.citations.map((c) => (
            <li key={c.marker}>
              <button type="button" className={active === c ? "source on" : "source"} onClick={() => onOpen(c)}>
                <span className="source-marker">{c.marker}</span>
                <span className="source-heading">{c.heading}</span>
                <span className="source-dates">
                  {sourceType(c.authority) && <span className={`source-type type-${c.authority}`}>{sourceType(c.authority)}</span>}
                  {datesLine(c)}
                </span>
              </button>
            </li>
          ))}
        </ol>
      )}
      {situation.length > 0 && (
        <details className="situation">
          <summary>Your situation, as understood</summary>
          <dl>
            {situation.map(([k, v]) => (
              <div key={k}>
                <dt>{SITUATION_LABEL[k] ?? k}</dt>
                <dd>{v}</dd>
              </div>
            ))}
          </dl>
          <p className="muted">From what you wrote in this conversation. If something is wrong, say so in your next question.</p>
        </details>
      )}
      {unsaved && (
        <p className="unsaved" role="status">
          {UNSAVED_NOTE}
        </p>
      )}
      <footer className="answer-foot">
        <p className="answer-meta">
          <span>Rules as of {readableDate(response.as_of)}</span>
          {response.credits.length > 0 && <span>{response.credits.join(" · ")}</span>}
        </p>
        <div className="answer-actions">
        <button type="button" className="quiet small" onClick={copy}>
          {copied ? "Copied" : "Copy answer"}
        </button>
        {response.kind !== "failed" && !reported && !reporting && (
          <button
            type="button"
            className="quiet small"
            disabled={stale}
            title={stale ? STALE_SAVE : undefined}
            onClick={openReport}
          >
            Report a problem
          </button>
        )}
        {/* An answer that could not be saved to the account has nothing a click could be kept with. */}
        {response.kind !== "failed" && !unsaved && (
          <span className="rate" role="group" aria-label="Was this answer helpful?">
            {rated ? (
              <span>{rated === "helpful" ? "Marked helpful." : "Marked not helpful."}{!kept && " Only your click was saved."}</span>
            ) : (
              <>
                <span title={kept ? RATE_KEPT : "Saves only your click, with this answer's technical record. No question or answer text is saved."}>Helpful?</span>
                {[true, false].map((helpful) => (
                  <button
                    key={String(helpful)}
                    type="button"
                    className="quiet small"
                    disabled={rating}
                    title={kept ? RATE_KEPT : "Saves only your click. No question or answer text is saved."}
                    onClick={async () => {
                      setRating(true);
                      setSaidNo(!helpful);
                      await onRate(helpful);
                      setRating(false);
                    }}
                  >
                    {helpful ? "Yes" : "No"}
                  </button>
                ))}
              </>
            )}
          </span>
        )}
        </div>
      </footer>
      {invited && (
        // Announced only when a click on "No" brought it up, not with every answer that has it.
        <p className="invite" role={saidNo ? "status" : undefined}>
          {INVITE}{" "}
          <button type="button" className="quiet small" onClick={openReport}>
            Review and share
          </button>
        </p>
      )}
      {reporting && !reported && (
        <FeedbackForm
          question={question}
          response={response}
          onSave={onReport}
          onDiscard={onDiscard}
          onDone={() => setReporting(false)}
          onSignedOut={onSignedOut}
          kept={kept}
          stale={stale}
        />
      )}
      {reported && <FeedbackSaved visitor={visitor} onWithdraw={() => onWithdraw(reported)} onSignedOut={onSignedOut} />}
    </article>
  );
}

interface FeedbackFormProps {
  question: string;
  response: AskResponse;
  onSave: (feedback: FeedbackCase, code: string) => Promise<void>;
  onDiscard: (code: string) => Promise<unknown>; // withdraw a save that was sent and not kept
  onDone: () => void; // saved or cancelled: close the form
  onSignedOut: (message: string) => void;
  kept?: boolean; // the conversation itself is saved to the person's account
  stale?: boolean; // another tab took over browser storage (signed in or switched accounts)
}

/** Shows everything that would be saved; nothing is sent before "Save for review". */
export function FeedbackForm({ question, response, onSave, onDiscard, onDone, onSignedOut, kept, stale }: FeedbackFormProps) {
  const [asked, setAsked] = useState(() => clip(question, MAX_QUESTION_CHARS));
  const [answer, setAnswer] = useState(() => answerForReview(response));
  const [comment, setComment] = useState("");
  const [asOf, setAsOf] = useState(response.as_of);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [code] = useState(newWithdrawCode); // one per form: saving again replaces, never adds
  // "A save with this code may be stored": set when one is sent, cleared only when one is
  // confirmed. A later refusal says nothing about an earlier attempt whose reply was lost.
  const sent = useRef(false);
  const lastSave = useRef<Promise<unknown>>(Promise.resolve());
  const found = identifiersIn(asked, answer, comment);
  // The button that opened the form is gone: the focus would be lost with it.
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => heading.current?.focus(), []);
  const dated = /^\d{4}-\d{2}-\d{2}$/.test(asOf);
  const ready = !stale && asked.trim().length > 0 && answer.trim().length > 0 && dated && found.length === 0 && !saving;
  const kind = response.kind === "failed" ? "answered" : response.kind;

  // Leaving the form (Cancel, or the conversation deleted) with a save that may have been
  // stored: withdraw it, once the save itself has settled so the two cannot cross.
  const discard = useRef(onDiscard);
  discard.current = onDiscard;
  useEffect(
    () => () => {
      if (sent.current) void lastSave.current.then(() => discard.current(code));
    },
    [code],
  );

  async function save(e: FormEvent) {
    e.preventDefault();
    if (!ready) return;
    setSaving(true);
    setError(null);
    sent.current = true;
    const saved = onSave({ question: asked, answer, comment, kind, as_of: asOf, cited: citedUnits(response) }, code);
    lastSave.current = saved.catch(() => {});
    try {
      await saved;
      sent.current = false; // stored, and its code is kept with the answer
      onDone();
    } catch (err) {
      if (err instanceof ApiError && err.signedOut) return onSignedOut(err.message);
      if (err instanceof StaleTabError) {
        if (err.settled) sent.current = false; // never sent, or already withdrawn
        setError(err.message);
        setSaving(false);
        return;
      }
      setError(err instanceof ApiError ? err.message : SAVE_UNSURE);
      setSaving(false);
    }
  }

  return (
    <form className="feedback" onSubmit={save} aria-label="Report a problem with this answer">
      <h3 ref={heading} tabIndex={-1}>Save this question and answer to help improve the assistant?</h3>
      <p className="muted">
        {kept
          ? "This copy has not been sent. If you save, what is shown below is stored for the maintainer to review, apart from your account. Nothing else: not"
          : "Nothing has been sent. If you save, what is shown below is stored for the maintainer to review. Nothing else: not"}{" "}
        who you are, and not the rest of this conversation. Edit out anything personal first, about you or anyone else:{" "}
        dates that could identify someone, {LEAVE_OUT}.
      </p>
      <label>
        <span>The question you asked</span>
        <textarea value={asked} maxLength={MAX_QUESTION_CHARS} rows={3} onChange={(e) => setAsked(e.target.value)} />
      </label>
      <label>
        <span>The answer you got</span>
        <textarea value={answer} maxLength={MAX_ANSWER_CHARS} rows={6} onChange={(e) => setAnswer(e.target.value)} />
      </label>
      <label>
        <span>What was wrong? (optional)</span>
        <textarea value={comment} maxLength={MAX_COMMENT_CHARS} rows={2} onChange={(e) => setComment(e.target.value)} />
      </label>
      <div className="feedback-also">
        <span className="muted">Also saved with it:</span>
        <label className="inline">
          <span>The date the rules were asked for</span>
          <input type="date" value={asOf} required min="1900-01-01" max="9999-12-31" onChange={(e) => setAsOf(e.target.value)} />
        </label>
        {asOf !== todayIso() && (
          <button type="button" className="quiet small" onClick={() => setAsOf(todayIso())}>
            Use today's date instead
          </button>
        )}
        <span className="muted">Type of answer: {KIND_LABEL[response.kind] ?? "An answer"}</span>
        {response.citations.length > 0 && (
          <span className="muted">Sources it cited: {[...new Set(response.citations.map((c) => c.heading))].join("; ")}</span>
        )}
      </div>
      {found.length > 0 && (
        <p className="error" role="alert">
          The text contains {found.join(" and ")}. Remove it before saving.
        </p>
      )}
      {stale && !error && (
        <p className="error" role="alert">
          {STALE_SAVE}
        </p>
      )}
      {error && <p className="error" role="alert">{error}</p>}
      <div className="feedback-actions">
        <button type="submit" className="primary" disabled={!ready}>
          {saving ? "Saving…" : "Save for review"}
        </button>
        <button type="button" className="quiet" onClick={onDone} disabled={saving}>
          Cancel
        </button>
      </div>
    </form>
  );
}

function todayIso(): string {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
}

function FeedbackSaved({ visitor, onWithdraw, onSignedOut }: { visitor?: boolean; onWithdraw: () => Promise<void>; onSignedOut: (message: string) => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function withdraw() {
    setBusy(true);
    setError(null);
    try {
      await onWithdraw();
    } catch (err) {
      if (err instanceof ApiError && err.signedOut) return onSignedOut(err.message);
      setError(err instanceof ApiError ? err.message : "It could not be withdrawn. Try again.");
      setBusy(false);
    }
  }

  return (
    <p className="feedback-saved" role="status">
      Saved for review. Thank you.{" "}
      <button type="button" className="quiet small" onClick={withdraw} disabled={busy}>
        {busy ? "Withdrawing…" : "Withdraw it"}
      </button>
      <span className="muted"> You can withdraw it from here until you delete this conversation or {visitor ? "sign in" : "sign out"}.</span>
      {error && <span className="error"> {error}</span>}
    </p>
  );
}

const STAGE_LABEL: Record<Stage, string> = {
  understanding: "Reading your earlier questions",
  searching: "Searching the law and Migrationsverket's pages",
  checking: "Checking that the sources are enough",
  writing: "Writing the answer with its sources",
};

function Pending({ started, stages, followOn }: { started: number; stages: Stage[]; followOn: boolean }) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, []);
  // The steps this answer will take: the ones heard so far, then the ones still to come.
  const planned: Stage[] = [...(followOn ? (["understanding"] as Stage[]) : []), "searching", "writing"];
  const steps = [...stages, ...planned.filter((s) => !stages.includes(s))];
  const current = stages[stages.length - 1];
  const seconds = Math.floor((now - started) / 1000);
  return (
    <div className="pending">
      {/* Only the current step is announced; the list and the seconds are for the eye. */}
      <span className="sr-only" role="status" aria-live="polite">
        {current ? STAGE_LABEL[current] : "Preparing the answer"}
      </span>
      <ol className="steps" aria-hidden="true">
        {steps.map((step) => {
          const state = step === current ? "now" : stages.includes(step) ? "done" : "next";
          return (
            <li key={step} className={`step ${state}`}>
              <span className="step-mark" aria-hidden="true">{state === "done" ? "✓" : ""}</span>
              {STAGE_LABEL[step]}
              {state === "now" && "…"}
            </li>
          );
        })}
      </ol>
      <span className="elapsed" aria-hidden="true">{seconds} s</span>
    </div>
  );
}

export function Composer({ disabled, onSend, asOf, onAsOf, restore, onRestored }: { disabled: boolean; onSend: (q: string) => void; asOf: string; onAsOf: (d: string) => void; restore: string | null; onRestored: () => void }) {
  const [text, setText] = useState("");
  const box = useRef<HTMLTextAreaElement>(null);
  useEffect(() => {
    if (restore !== null) {
      setText(restore);
      onRestored();
    }
  }, [restore, onRestored]);
  useEffect(() => {
    // grow with the text, up to a third of the screen; then scroll inside
    const el = box.current;
    if (!el) return;
    el.style.height = "auto";
    el.style.height = `${Math.min(el.scrollHeight, window.innerHeight * 0.33)}px`;
  }, [text]);
  const tooLong = text.length > 2000;

  function submit(event?: React.FormEvent) {
    event?.preventDefault();
    const q = text.trim();
    if (!q || disabled || tooLong) return;
    onSend(q);
    setText("");
  }

  return (
    <form className="composer" onSubmit={submit}>
      <div className="composer-box">
        <textarea
          ref={box}
          id="question"
          aria-label="Your question"
          aria-describedby="question-privacy"
          rows={1}
          placeholder="Ask a question, or follow up…"
          value={text}
          onChange={(e) => setText(e.target.value)}
          onKeyDown={(e) => {
            // Not while an input method is composing (Chinese, Japanese, Korean…): that Enter commits text.
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && e.keyCode !== 229) {
              e.preventDefault();
              submit();
            }
          }}
        />
        <div className="composer-row">
          <DateChip asOf={asOf} onAsOf={onAsOf} />
          {tooLong && <span className="error small">{text.length.toLocaleString("en")} / 2,000</span>}
          <button type="submit" className="send" disabled={disabled || !text.trim() || tooLong} aria-label="Ask" title="Ask (Enter)">
            <svg viewBox="0 0 24 24" aria-hidden="true" width="18" height="18">
              <path d="M12 19V5M5 12l7-7 7 7" fill="none" stroke="currentColor" strokeWidth="2.2" strokeLinecap="round" strokeLinejoin="round" />
            </svg>
          </button>
        </div>
      </div>
      <p className="composer-privacy" id="question-privacy">{ASK_PRIVACY}</p>
      <p className="composer-hint">Enter to ask · Shift+Enter for a new line</p>
    </form>
  );
}

/** Today in the person's own time zone, as the date input writes it (YYYY-MM-DD). */
function today(): string {
  const d = new Date();
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

/** "Rules as of": today unless the person picks a date; a set date stays visible until cleared. */
function DateChip({ asOf, onAsOf }: { asOf: string; onAsOf: (d: string) => void }) {
  const [open, setOpen] = useState(false);
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const outside = (e: MouseEvent) => {
      if (root.current && !root.current.contains(e.target as Node)) setOpen(false);
    };
    const escape = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", outside);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("mousedown", outside);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);

  return (
    <div className="date-chip-wrap" ref={root}>
      <button type="button" className={asOf ? "date-chip set" : "date-chip"} aria-expanded={open} aria-haspopup="dialog" onClick={() => setOpen((o) => !o)}>
        <svg viewBox="0 0 24 24" aria-hidden="true" width="15" height="15">
          <rect x="3.5" y="5" width="17" height="15" rx="2.5" fill="none" stroke="currentColor" strokeWidth="1.8" />
          <path d="M3.5 10h17M8 3v4M16 3v4" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" />
        </svg>
        Rules as of {asOf ? readableDate(asOf) : "today"}
      </button>
      {asOf && (
        <button type="button" className="date-clear" aria-label="Back to today's rules" title="Back to today" onClick={() => onAsOf("")}>
          ×
        </button>
      )}
      {open && (
        <div className="date-pop" role="dialog" aria-label="Rules as of">
          <p>Answers use the law and Migrationsverket's pages as they applied on this date. Leave it on today unless your case depends on an earlier or a coming date, for example when your permit was granted.</p>
          <label htmlFor="as-of">Date</label>
          <input id="as-of" type="date" value={asOf || today()} min="2023-01-01" onChange={(e) => onAsOf(e.target.value === today() ? "" : e.target.value)} />
          <div className="date-pop-actions">
            {asOf && (
              <button type="button" className="quiet" onClick={() => { onAsOf(""); setOpen(false); }}>
                Back to today
              </button>
            )}
            <button type="button" className="primary small" onClick={() => setOpen(false)}>
              Done
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

/** A source's full text with the cited passage marked. No automatic scroll: the panel opens
 * on its heading, the quote and its translation; a button goes to the passage. */
function FullText({ source: full, quote }: { source: Source; quote: string }) {
  const parts = useMemo(() => (quote ? locateQuote(full.text, quote) : null), [full.text, quote]);
  const mark = useRef<HTMLElement>(null);
  return (
    <>
      {parts && (
        <button type="button" className="quiet small jump" onClick={() => mark.current?.scrollIntoView({ block: "center", behavior: "smooth" })}>
          Go to the cited passage ↓
        </button>
      )}
      <div className="full-text" lang={full.unit_id.startsWith("web:en") ? "en" : "sv"}>
        {parts ? (
          <>
            {parts[0]}
            <mark ref={mark}>{parts[1]}</mark>
            {parts[2]}
          </>
        ) : (
          full.text
        )}
      </div>
    </>
  );
}

export function SourcePanel({ token, citation, onClose, onSignedOut }: { token: string; citation: Citation; onClose: () => void; onSignedOut: (m: string) => void }) {
  const [full, setFull] = useState<Source | null>(null);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    setFull(null);
    setError(null);
    if (!citation.version_id) {
      setError("The full text is not available for answers saved before this version; open the original.");
      return;
    }
    source(token, citation.version_id).then(
      (s) => live && setFull(s),
      (e) => {
        if (!live) return;
        if (e instanceof ApiError && e.signedOut) onSignedOut(e.message);
        else setError(e instanceof ApiError ? e.message : "The source could not be loaded.");
      },
    );
    return () => {
      live = false;
    };
  }, [token, citation.version_id, onSignedOut]);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  return (
    <aside className="panel" aria-label={`Source ${citation.marker}`}>
      <header className="panel-head">
        <span className="source-marker">{citation.marker}</span>
        <h2>{citation.heading}</h2>
        <button type="button" className="quiet" onClick={onClose} aria-label="Close source">
          Close
        </button>
      </header>
      <p className="panel-dates">
        {sourceType(citation.authority) && <span className={`source-type type-${citation.authority}`}>{sourceType(citation.authority)}</span>}
        {datesLine(citation)}
      </p>
      {citation.authority === "ruling" && (
        <p className="ruling-note">
          <span className="ruling-note-label">About court rulings</span>
          {RULING_NOTE}
        </p>
      )}
      {citation.quote && (
        <blockquote lang={sourceLanguage(citation.unit_id)}>
          {citation.quote}
          {citation.translation && <span className="translation" lang="en">Unofficial translation: {citation.translation}</span>}
        </blockquote>
      )}
      <h3>Full text of the cited wording</h3>
      {error && <p className="error">{error}</p>}
      {!full && !error && <p className="muted">Loading…</p>}
      {full && <FullText source={full} quote={citation.quote} />}
      {citation.url && (
        <a className="external" href={citation.url} target="_blank" rel="noreferrer noopener">
          Open the original
        </a>
      )}
      <div className="panel-back">
        <button type="button" className="primary" onClick={onClose}>
          Back to the answer
        </button>
      </div>
    </aside>
  );
}
