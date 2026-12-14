// A person's own account (/account): a copy of everything kept about them, deleting all
// their conversations, and deleting the account itself. Only for someone signed in: an
// access token is nobody in particular and has nothing here. Each thing said on this page
// about what deleting does is what the server does (src/permitnav/account.py), and the
// privacy notice says the same at more length.
import { useEffect, useRef, useState, type FormEvent } from "react";
import { account as whoAmI, ApiError, authConfig, deleteAccount, deleteAllConversations, exportAccount } from "./api";
import { forgetAccount, saveTurns } from "./conversation";
import { clearReports, loadReports } from "./feedback";

/** What the page knows of who is signed in. "loading" and "failed" are not "nobody". */
export type Who = "loading" | "failed" | "signed-out" | "perhaps-deleted" | { email: string; conversations: boolean; open: boolean };

/** What the page can ask of the server; given as a prop so that it can be shown without one. */
export interface Doing {
  download: () => Promise<void>;
  deleteConversations: () => Promise<number>;
  deleteAccount: (confirm: string) => Promise<void>;
}

const said = (e: unknown, otherwise: string) => (e instanceof ApiError ? e.message : otherwise);

function Download({ doing }: { doing: Doing }) {
  const [state, setState] = useState<"idle" | "busy" | "done">("idle");
  const [error, setError] = useState<string | null>(null);
  const fetchIt = async () => {
    setState("busy");
    setError(null);
    try {
      await doing.download();
      setState("done");
    } catch (e) {
      setError(said(e, "The copy could not be made just now. Try again in a moment."));
      setState("idle");
    }
  };
  return (
    <section>
      <h2>A copy of your data</h2>
      <p>
        Everything in PermitNav's database about you, as one file: your account, your conversations with their
        answers, the sources each answer quoted and the result of its automatic check, how many questions you asked
        each day, and when the operator read any of your conversations and for which purpose. The file is in JSON, a
        format other programs can read.
      </p>
      <p className="muted">
        Not in it: the full text of the laws and web pages an answer was built from (it is public, and named in the
        file); answers you saved for review, which are stored without your account; and records kept outside the
        database, which are not filed under your account: the web server's log and the technical records of each
        question.
      </p>
      <p>
        <button type="button" className="primary" onClick={fetchIt} disabled={state === "busy"}>
          {state === "busy" ? "Preparing…" : "Download my data"}
        </button>
        {state === "done" && <span className="account-done" role="status"> Downloaded.</span>}
      </p>
      {error && <p className="error" role="alert">{error}</p>}
    </section>
  );
}

/** `start`: the state it is first shown in (the question is otherwise shown after a click). */
export function DeleteConversations({ doing, reports, start = "idle" }: { doing: Doing; reports: boolean; start?: "idle" | "asking" }) {
  const [state, setState] = useState<"idle" | "asking" | "busy">(start);
  const [done, setDone] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const remove = async () => {
    setState("busy");
    setError(null);
    try {
      setDone(await doing.deleteConversations());
    } catch (e) {
      setError(said(e, "Your conversations could not be deleted just now. They are still in your account. Try again."));
    }
    setState("idle");
  };
  return (
    <section>
      <h2>Delete all conversations</h2>
      <p>
        Empties your account and keeps it. Every conversation goes, with its questions and answers; your account
        stays, you stay signed in and you can go on asking. To remove the account itself, use "Delete your account"
        below. Deleted conversations cannot be brought back.
      </p>
      {state === "idle" ? (
        <p>
          <button type="button" className="outline-danger" onClick={() => { setDone(null); setState("asking"); }}>
            Delete all conversations
          </button>
          {done !== null && (
            <span className="account-done" role="status">
              {" "}
              {done === 0 ? "There were none to delete." : done === 1 ? "1 conversation deleted." : `${done} conversations deleted.`}
            </span>
          )}
        </p>
      ) : (
        <p className="confirm">
          <span>
            Delete every conversation in your account?
            {reports && " What you saved for review can then no longer be withdrawn from here."}
          </span>
          <button type="button" className="danger" onClick={remove} disabled={state === "busy"}>
            {state === "busy" ? "Deleting…" : "Delete them all"}
          </button>
          <button type="button" className="quiet" onClick={() => setState("idle")} disabled={state === "busy"}>
            Keep
          </button>
        </p>
      )}
      {error && <p className="error" role="alert">{error}</p>}
    </section>
  );
}

function DeleteAccount({ email, conversations, open, doing, onDeleted, onPerhaps }: { email: string; conversations: boolean; open: boolean; doing: Doing; onDeleted: () => void; onPerhaps: () => void }) {
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const unsure = useRef(false); // a deletion was asked for and its reply never arrived
  const matches = typed.trim().toLowerCase() === email.trim().toLowerCase();
  const remove = async (event: FormEvent) => {
    event.preventDefault();
    if (!matches || busy) return;
    setBusy(true);
    setError(null);
    try {
      await doing.deleteAccount(typed);
      onDeleted();
    } catch (e) {
      // Asked before without learning what the server did, and now there is no session:
      // the deletion probably went through, but a session can end for other reasons too.
      // Said as what is known: signed out, and how to find out. Nothing here is cleared.
      if (e instanceof ApiError && e.signedOut && unsure.current) return onPerhaps();
      // No status: the reply was lost or said nothing of what the server did. An answer
      // from the server itself settles it again.
      unsure.current = e instanceof ApiError && e.status === undefined;
      setError(said(e, "Your account could not be deleted just now. Try again later."));
      setBusy(false);
    }
  };
  return (
    <section>
      <h2>Delete your account</h2>
      <p>
        <strong>This one is permanent.</strong>{" "}
        {conversations ? "It removes the account itself, not only what is in it, and it cannot be undone." : "It removes the account itself, and it cannot be undone."}
        {open && " You can sign in again afterwards, which makes a new, empty account."}
      </p>
      <h3>Removed at once</h3>
      <ul>
        <li>Your account here: your email address, your sign-in identifier and your signed-in browsers.</li>
        {conversations && <li>Every conversation in it, with its questions, answers and what each answer was built from.</li>}
        <li>
          Your account at Google's sign-in service, which holds your email address. Both are removed, or neither is;
          if that cannot be completed at once, this page says so and the server completes it by itself.
        </li>
      </ul>
      <h3>Kept for a limited time, then removed</h3>
      <ul>
        <li>Nightly backups made before now: about 40 days.</li>
        <li>How many questions you asked each day, under a key that does not name you: 35 days. It is kept so that a new account does not start a new daily limit.</li>
        <li>The web server's log (the internet address, path and time of each request, never what you typed): at most 30 days.</li>
        <li>
          Google's own records of sign-ins: Google states, for Firebase Authentication, which runs on Identity
          Platform, the service we use, that it keeps the internet addresses of sign-ins for a few weeks, and that
          once an account is deleted it is removed from Google's live and backup systems within 180 days.
          These are Google's statements; we cannot check them. If you sign in with Google, your own Google Account may
          also keep a record of signing in to this site, under Google's own terms, which we do not control.
        </li>
        <li>
          Technical records of each question at Langfuse (timings, cost, which passages were found; no text, and
          nothing in them says whose they were):{" "}
          {conversations
            ? "those of the questions in your conversations are deleted with them, usually within half an hour; any others the night after they are 21 days old."
            : "deleted the night after they are 21 days old."}
        </li>
        {conversations && <li>If the operator read one of your conversations, the record of that reading (which conversation, when and why): one year.</li>}
      </ul>
      <h3>Not removed</h3>
      <ul>
        <li>
          Our application's log (the path and result of each request, and errors; no internet address):
          it is replaced only when a new version of the service is installed, so there is no fixed period. An
          unexpected error is logged with its technical message, which can rarely repeat part of what you typed or
          were answered.
        </li>
        <li>Answers you saved for review: they are stored without your account. Withdraw them first, from the answer, if you want them gone.</li>
        <li>A note that an account was deleted (an identifier and the time), and the public legal text answers were built from.</li>
      </ul>
      <form className="account-delete" onSubmit={remove}>
        <label htmlFor="confirm-address">To confirm, type the address of this account ({email}):</label>
        <input
          id="confirm-address"
          type="email"
          autoComplete="off"
          spellCheck={false}
          value={typed}
          onChange={(e) => setTyped(e.target.value)}
          disabled={busy}
        />
        <button type="submit" className="danger" disabled={!matches || busy}>
          {busy ? "Deleting…" : "Delete my account"}
        </button>
      </form>
      {error && <p className="error" role="alert">{error}</p>}
    </section>
  );
}

export function Account({ who, doing, deleted = false, reports = false, onDeleted = () => {}, onPerhaps = () => {} }: { who: Who; doing: Doing; deleted?: boolean; reports?: boolean; onDeleted?: () => void; onPerhaps?: () => void }) {
  return (
    <main className="notice account">
      <article>
        <p className="notice-back">
          <a href="/">← PermitNav</a>
        </p>
        <h1>Your account</h1>
        {deleted ? (
          <>
            <p role="status">
              <strong>Your account has been deleted</strong>, with everything in it, and you are signed out. What this
              browser kept for the account has been cleared too.
            </p>
            <p>
              <a href="/privacy">Privacy and terms</a> says what remains in backups and for how long.
            </p>
          </>
        ) : who === "loading" ? (
          <p className="muted" aria-busy="true">
            …
          </p>
        ) : who === "failed" ? (
          <p className="notice-gap">Your account could not be loaded just now. Reload the page to try again.</p>
        ) : who === "perhaps-deleted" ? (
          <p role="status">
            You are signed out. The deletion you asked for probably went through, but this page did not get the
            server's answer. <a href="/">Sign in</a> to find out: if your conversations are gone, the account was
            deleted and signing in has made a new, empty one; if they are still there, it was not, and you can ask
            again.
          </p>
        ) : who === "signed-out" ? (
          <p>
            You are not signed in. <a href="/">Sign in</a> to see your account.
          </p>
        ) : (
          <>
            <p className="muted">Signed in as {who.email}</p>
            <Download doing={doing} />
            {who.conversations && <DeleteConversations doing={doing} reports={reports} />}
            <DeleteAccount email={who.email} conversations={who.conversations} open={who.open} doing={doing} onDeleted={onDeleted} onPerhaps={onPerhaps} />
            <p className="muted">
              More about what is kept and who receives it: <a href="/privacy">Privacy and terms</a>.
            </p>
          </>
        )}
      </article>
    </main>
  );
}

/** Hand a file to the browser to save, without leaving the page. */
function save(blob: Blob, name: string): void {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = name;
  document.body.appendChild(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
}

const SERVER: Doing = {
  download: async () => {
    const { blob, name } = await exportAccount();
    save(blob, name);
  },
  deleteConversations: async () => {
    const gone = await deleteAllConversations();
    // The answers are gone: so are this browser's notes of which of them were saved for
    // review, which could withdraw nothing any more.
    clearReports();
    return gone;
  },
  deleteAccount,
};

/** The page at /account. */
export default function AccountPage() {
  const [who, setWho] = useState<Who>("loading");
  const [deleted, setDeleted] = useState(false);
  useEffect(() => {
    document.title = "Your account · PermitNav";
    Promise.all([whoAmI(), authConfig()]).then(
      ([me, config]) =>
        setWho(me === null ? "signed-out" : { email: me.email, conversations: config.conversations === true, open: config.registration === "open" }),
      () => setWho("failed"),
    );
  }, []);
  return (
    <Account
      who={who}
      doing={SERVER}
      deleted={deleted}
      reports={Object.keys(loadReports()).length > 0}
      onPerhaps={() => setWho("perhaps-deleted")}
      onDeleted={() => {
        // The account is gone: nothing of it stays in this browser either.
        saveTurns([]);
        clearReports();
        forgetAccount();
        setDeleted(true);
      }}
    />
  );
}
