// The privacy notice and terms (/privacy): what happens to what a person types, who receives
// it and what they can do about it. Every statement here describes what the system does
// (docs/DESIGN.md, "The privacy notice"); when the system changes, this page changes with
// it, and UPDATED with it. Who runs the site and how to reach them come from the server
// (OPERATOR_NAME, OPERATOR_CONTACT, OPERATOR_POLICY): they are the operator's to state, not
// the code's.
import { useEffect, useState } from "react";
import { authConfig, type Operator } from "./api";

/** What the page knows of the server: who runs it (`null`: the server did not say) and
 * whether it keeps the conversations of signed-in people. "loading" and "failed" are not
 * "the server did not say": the page must not report as missing what it has not been told. */
export type Told =
  | "loading"
  | "failed"
  | { operator: Operator | null; conversations: boolean; replayed?: boolean; tokens?: boolean; maintainerToken?: boolean; guests?: boolean; mcp?: boolean };

export const UPDATED = "25 December 2026";
export const SOURCE_URL = "https://github.com/bxljoy/permitnav";

/** A contact as a link: an address to write to, or a page to open. Anything else is shown
 * as plain text, never made into a link. */
function Contact({ contact }: { contact: string }) {
  if (/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(contact)) return <a href={`mailto:${contact}`}>{contact}</a>;
  if (/^https:\/\/\S+$/.test(contact)) {
    return (
      <a href={contact} rel="noopener noreferrer">
        {contact}
      </a>
    );
  }
  return <>{contact}</>;
}

export function Privacy({ told }: { told: Told }) {
  const known = typeof told === "object" ? told : null;
  const name = known?.operator?.name?.trim() || undefined;
  const contact = known?.operator?.contact?.trim() || undefined;
  const reach = contact ? <Contact contact={contact} /> : "the operator";
  // The operator's own general policy, if they have one: shown only as an https link.
  const said = known?.operator?.policy?.trim() ?? "";
  const policy = /^https:\/\/\S+$/.test(said) ? said : undefined;
  // Whether signed-in people's conversations are kept on this server. Not known (still
  // loading, or unreachable): described as kept, the case that tells a person more.
  const kept = known ? known.conversations : true;
  // Whether this server lists deletions outside its database and applies them again after
  // a restore: yes, no, or not known (still loading, or unreachable), which is neither
  // claimed nor denied.
  const replayed = known ? known.replayed === true : null;
  // Whether this server also lets people in with an access token, without an account. Not
  // known: described as it does, the case that tells a person more.
  const tokens = known ? known.tokens === true : true;
  // Whether the operator's own token, whose questions are recorded in full, is set. Not
  // known: described as it is.
  const maintainerToken = known ? known.maintainerToken === true : true;
  // Whether a visitor may ask here without an account. Not known: described as they may,
  // the case that tells a person more.
  const guests = known ? known.guests === true : true;
  // Whether an AI assistant may be connected to PermitNav over MCP, signed in as you. Not
  // known: described as it may, the case that tells a person more.
  const mcp = known ? known.mcp === true : true;
  return (
    <main className="notice">
      <article>
        <p className="notice-back">
          <a href="/">← PermitNav</a>
        </p>
        <h1>Privacy and terms</h1>
        <p className="muted">Last updated {UPDATED}</p>
        <p>
          PermitNav answers questions about Swedish work and residence permits and Swedish citizenship from published
          law and Migrationsverket's pages. This page says what happens to what you type, who receives it and what you
          can do about it, and sets out the terms for using the service.
        </p>

        <h2>Who is responsible</h2>
        {told === "loading" ? (
          <p className="muted" aria-busy="true">
            …
          </p>
        ) : told === "failed" ? (
          <p className="notice-gap">Who runs this site could not be loaded just now. Reload the page to see it.</p>
        ) : name || contact ? (
          <p>
            PermitNav is run by {name ?? "its operator"}, the data controller for everything this page describes.
            {contact && <> For anything on this page, write to {reach}.</>}
            {policy && (
              <>
                {" "}
                The operator also has a general privacy policy at{" "}
                <a href={policy} rel="noopener noreferrer">
                  {policy.replace("https://", "")}
                </a>
                . This page describes PermitNav; where the two differ about PermitNav, this page applies.
              </>
            )}
          </p>
        ) : (
          <p className="notice-gap">The operator's name and contact address have not been set on this server yet.</p>
        )}
        {known && name && !contact && <p className="notice-gap">No contact address has been set on this server yet.</p>}

        <h2>In short</h2>
        <ul>
          <li>Your questions are sent to AI model providers outside the EU so that they can be answered.</li>
          {kept ? (
            <>
              <li>With an account, your conversations are saved on our server in Sweden until you delete them.</li>
              {tokens && (
                <li>
                  Without an account (with an access token), our server keeps nothing you type, unless you save an
                  answer for review.
                </li>
              )}
            </>
          ) : (
            <li>
              Our server keeps nothing you type, unless you save an answer for review: a conversation is kept in your
              own browser.
            </li>
          )}
          {guests && (
            <li>
              If you ask without an account, our server keeps nothing you type, unless you save an answer for review. It
              counts how many questions come from your internet address that day.
            </li>
          )}
          <li>
            We do not allow your questions or answers to be used to train AI models. The providers that answer can keep
            them for a limited time to detect abuse.
          </li>
          <li>We do not sell your data, show advertising or use trackers.</li>
          <li>
            Do not type names, personal identity numbers, case numbers, details of your health, or details of any
            crime or conviction: the answer does not need them. To ask about a rule, such as the conduct requirement for
            citizenship, describe the situation in general terms.
          </li>
        </ul>

        <h2>Why we use your data, and on what legal basis</h2>
        <ul>
          <li>
            <strong>To give you the service you asked for:</strong> signing you in, answering your questions
            {kept ? ", and keeping your conversations so that you can come back to them" : ""}. The basis is our
            agreement with you to provide the service (GDPR Article 6(1)(b)).
          </li>
          <li>
            <strong>To keep the service working, safe and honest:</strong> checking each answer automatically against
            its sources and looking into answers that went wrong, technical records of how the service performs, limits
            on use, server logs, and backups. The basis is our legitimate interest in running a reliable and safe
            service (Article 6(1)(f)). You can object to this use: see "Your rights".
          </li>
          <li>
            <strong>To improve answers from what you choose to tell us:</strong> your click on "Helpful?" and anything
            you save for review. The basis is the same legitimate interest; nothing is sent unless you press the button.
          </li>
        </ul>
        <p>
          PermitNav does not ask for sensitive details such as your health, criminal record, religion or whether you
          have protection status, and does not need them. It makes no decisions about you: it answers questions.
        </p>

        <h2>What we keep when you have an account</h2>
        <ul>
          <li>
            <strong>Your account:</strong> your email address, the identifier the sign-in service gives you, when the
            account was made and when you last signed in. We never see or keep a password.
          </li>
          <li>
            <strong>Your signed-in browser:</strong> a cookie that scripts on the page cannot read. Our server keeps
            only a fingerprint of it. It ends after a week without use, and after thirty days at most.
          </li>
          <li>
            <strong>How much you ask:</strong> the number of questions you ask each day, to keep to the daily limit. It
            is kept apart from your account, under a key made from your email address that cannot be turned back into
            it, so that deleting an account does not start a new count. It says nothing about what you asked and is
            removed after 35 days.
          </li>
          <li>
            <strong>How often you save an answer for review, or withdraw one:</strong> the times of those requests,
            to keep to a limit that stops one person from filling the list. They are held only in our server's
            working memory, under a key of the same kind, never with what you saved, and are forgotten after about
            24 hours.
          </li>
          {kept && (
            <li>
              <strong>Your conversations:</strong> each question and answer with its time, a title made from your
              first question, the date you asked about, how the question was understood in order to find the right
              rules (a rewording of it, and a short summary of what you said about your situation), the passages of
              law and web pages the answer was built from, the result of an automatic check of the answer against
              those passages (with its reasons), and your click on "Helpful?" if you make one.
            </li>
          )}
        </ul>
        {kept ? (
          <p>
            Conversations are kept until you delete them. Nothing removes them by age today. You can delete any
            conversation from the list beside it, or all of them at once under <a href="/account">Account</a>.
          </p>
        ) : (
          <p>Your conversations are not stored on our server: see the next section.</p>
        )}

        {guests && (
          <>
            <h2>What we keep when you ask without an account</h2>
            <p>
              Nothing you type is stored on our server, unless you save an answer for review (see "If you report a
              problem with an answer" below). The conversation is kept in your browser's own storage on your device, and
              "Delete conversation" removes it; it is not moved to an account if you sign in later. If you save an
              answer for review, your browser keeps the code to withdraw it until you delete the conversation or sign
              in. Your questions are still sent to the AI model providers below to be answered, and a technical record
              without any text is made of each, as described under "Who receives what you type".
            </p>
            <p>
              <strong>How much is asked from your internet address:</strong> asking without an account is limited to a
              few questions a day for each internet address, so our server counts them. The count is kept under a key
              made from the address (for an IPv6 address, from the network it belongs to) with a secret that only our
              server holds; the address itself is not stored with it, and the count says nothing about what was asked.
              It is removed shortly after the day ends, Swedish time. An internet address can be shared, by a
              workplace or a mobile network: the count is then shared too. Our server also keeps how many questions
              were asked without an account by everyone together each day, for 35 days; that number says nothing about
              who asked.
            </p>
            <p>
              <strong>How often answers are saved for review or withdrawn from your internet address:</strong> the times
              of those requests, to keep to limits per internet address and for all visitors without an account
              together. They are held only in our server's working memory, under a key of the same kind, never with
              what you saved, and are forgotten after about 24 hours.
            </p>
          </>
        )}

        {(!kept || tokens) && (
          <>
            <h2>{kept ? "What we keep when you use an access token" : "Your conversations"}</h2>
            <p>
              {kept
                ? "Nothing you type is stored on our server"
                : tokens
                  ? "Nothing you type is stored on our server, with an account or with an access token"
                  : "Nothing you type is stored on our server"}
              , unless you save an answer for review (the next section). The conversation is kept in your browser's own
              storage on your device, and "Delete conversation" or "Sign out" removes it. Your questions are still sent
              to the AI model providers below to be answered.
            </p>
          </>
        )}

        {mcp && (
          <>
            <h2>If you connect an AI assistant</h2>
            <p>
              You can connect an AI assistant (such as Claude or ChatGPT) to PermitNav with your account, once you
              allow it on a page of ours while signed in. It can then search PermitNav's sources and ask PermitNav
              questions for you. What it asks is treated like a question on this site: a question is answered by the AI
              model providers below and counts against your questions for the day, and a technical record without any
              text is made of each question and search. A search is sent to a provider only to translate an English
              search into Swedish. Nothing it asks is saved with your conversations.
            </p>
            <p>
              Our server stores nothing for the connection: the assistant holds a signed token that names the sign-in
              you allowed it from. Signing out in that browser, signing out everywhere or deleting your account ends
              its access; otherwise it ends at the latest 30 days after that sign-in. The assistant is another
              company's service: what you type to it, and what PermitNav sends back to it, is handled by its provider
              under its own terms, not under this notice.
            </p>
          </>
        )}

        <h2>If you report a problem with an answer</h2>
        <p>
          Only when you press "Save for review": the question and answer as you edited them and your comment are stored
          for the operator to read, with the kind of answer it was, the date asked about, which passages were cited and
          the day. They are stored without your account or your address, and you can withdraw them from the same
          browser.
          {kept && " Their text can be the same as a conversation saved in your account, so someone who can read both could connect the two."}
        </p>

        <h2>Who receives what you type</h2>
        <ul>
          <li>
            <strong>AI model providers, through OpenRouter</strong> (a company in the United States). To write an
            answer, your question, the earlier questions of the same conversation and passages of legal text are sent
            to an AI model (at present Anthropic's Claude). To check the answer, the question, the earlier questions, the
            answer and the passages are sent to a second model (at present Google's Gemini). They do not receive your email address or
            anything about your account. This processing takes place outside the EU, including in the United States;
            the safeguard we rely on for the transfer is the EU's standard contractual clauses, which are part of
            OpenRouter's terms. Three things are worth telling apart:
            <ul>
              <li>
                <strong>Training.</strong> We do not allow your questions or answers to be used to train AI models. Our
                OpenRouter account is set to refuse every provider that trains on what it is sent, and OpenRouter
                states that it then does not route to such providers. Our server sends nothing with a request that
                would loosen that setting.
              </li>
              <li>
                <strong>Retention by the providers.</strong> This is separate from training, and it can happen.
                Providers can keep what they are sent for a limited time to detect abuse: according to OpenRouter's
                documentation, Google does not keep prompts by default but can keep ones its safety systems flag for up
                to 90 days. OpenRouter states that it does not store questions or answers itself unless an account opts
                into its logging, which ours has not, except where the law requires it or to deal with misuse. We rely
                on these companies' own statements and cannot check them ourselves. This is not "zero retention".
              </li>
              <li>
                <strong>Storage by PermitNav.</strong>{" "}
                {kept
                  ? "Separate from both: we keep your conversations ourselves, on our own server in Sweden, so that your account has its history. See \"What we keep when you have an account\"."
                  : "Separate from both, and on this server there is none: your conversations are not kept by us."}
              </li>
            </ul>
          </li>
          <li>
            <strong>Google, for signing in</strong> (Google Cloud Identity Platform). It receives your email address,
            sends the sign-in email, and records sign-ins with the internet address they came from. Google states that
            this service processes data in the United States; the safeguard we rely on for the transfer is Google's
            certification under the EU–US Data Privacy Framework.
          </li>
          <li>
            <strong>Google Cloud, for hosting.</strong> The server and its database are in Stockholm. Backups are kept
            in Google Cloud storage within the EU.
          </li>
          <li>
            <strong>Langfuse, for technical records</strong> (stored in the EU, in Ireland). For each question: timings, which models were
            used, sizes and cost, which passages of law and web pages were found for it (their identifiers, which show
            what a question was about), one word for its subject, such as "family" or "citizenship", worked out from
            those identifiers, what kind of answer it was, the result of the automatic check, a made-up label
            that groups the questions of one conversation, and your click on "Helpful?". No question or answer text,
            and no email address; the one exception is what the operator asks from their own maintainer account
            {maintainerToken ? " or token" : ""}, which is recorded in full. Langfuse does not remove these records by itself, so we delete them: every
            night, those of this site that are more than 21 days old, so a record is normally gone within 22 days.{" "}
            {kept &&
              "When you delete a conversation, or your account with the conversations in it, we ask Langfuse within about ten minutes to delete the records of the questions asked in those conversations, and try again every ten minutes if Langfuse cannot be reached. Langfuse then carries that out, usually within a quarter of an hour. The record of a question that was not accepted into a saved conversation (a first question that failed or was declined, or one we refused because the conversation had changed, was full or could not be opened) is not found this way and is deleted by age. "}
            Whether Langfuse keeps the made-up label itself (a random-looking name) once the records under it are
            deleted, we cannot check, and it offers no way to delete it.{" "}
            Not deleted: the records of one test of the automatic check, made in November 2026 from the operator's
            own questions, and records made on the operator's own computer while developing and testing, which hold
            no question asked on this site.
          </li>
        </ul>
        <p>Nobody else receives your data, unless a law obliges us to hand something over.</p>

        {kept && (
          <>
            <h2>Who can read your conversations</h2>
            <p>
              You, when you are signed in. The operator can also read a stored conversation, and does so only for one
              of these reasons: to look into a problem with an answer that you tell us about or that the automatic
              check flagged, to find the cause of a technical fault, or to investigate misuse or a security problem.
            </p>
            <p>
              Conversations are not browsed as a routine, and none are picked out for a person to review for quality:
              that would need your agreement first, and there is no way to give it yet. A real question is turned into a test question only after it has
              been rewritten so that it cannot identify anyone.
            </p>
            <p>
              A conversation is read with a tool that asks who is reading, for which of these purposes and why, and
              writes that down, with the conversation and the time, before it shows anything. It refuses a reading
              without a purpose, and it refuses a review for quality. "The check flagged it" opens only an answer the
              check did flag. The same record is made when the operator looks up which conversations an account has,
              or makes a copy of an account's data for a person who wrote in. The copy of your data, under{" "}
              <a href="/account">Account</a>, lists each of these for your account: when, and for which purpose. A
              record is kept for one year.
            </p>
            <p>
              One limit: the operator also looks after the database itself, and someone reading it directly would go
              around that tool and its record. The operator's rule is that this is not done.
            </p>
          </>
        )}

        <h2>Server logs</h2>
        <p>
          Our web server records, for each request, the internet address it came from, its path, the time, and what
          your browser says about itself (such as its type and language). It never records what you typed or were
          answered. The addresses of sign-in links are left out of these logs. A new log file is started every night
          and each is removed within 30 days.
        </p>
        <p>
          Behind it, our application keeps its own log on the same server: the path and result of each request,
          and errors. It holds no internet address (only that of our own web server). We remove the messages of
          errors from it, logging only their kind and where in the code they happened; a third-party component
          could, rarely, still write part of one. The log is kept up to a fixed size and then
          removed, oldest first: at most about a month, less when the service is busier. Our database's own log
          records only its starting, stopping and maintenance, nothing from requests.
        </p>

        <h2>Deleting: what goes at once, and what does not</h2>
        <p>
          {kept
            ? "You can delete one conversation, all of them, or your account. "
            : "You can delete your account. "}
          Deleting your account is under <a href="/account">Account</a> when you are signed in, and asks you to type
          the account's address first. Deleting does not reach every place at the same moment, so here is each place
          in turn.
        </p>

        <h3>Removed at once from our database</h3>
        <ul>
          {kept && (
            <li>
              <strong>A conversation, or all of them:</strong> the questions and answers, the quotations shown, the
              record of what each answer was built from and the automatic check's result. Your account stays.
            </li>
          )}
          <li>
            <strong>Your account:</strong> your email address, the sign-in identifier and your signed-in browsers
            {kept ? ", with every conversation in it" : ""}. Your account at Google's sign-in service, which holds
            your email address, is removed in the same step: either both are removed or neither is. If that step
            cannot be completed, the page says so, and where it was left half done our server completes it by itself.
          </li>
        </ul>

        <h3>Kept for a limited time, then removed</h3>
        <ul>
          <li>
            <strong>The count of your questions per day:</strong> 35 days, under the key described above, which is made
            from your email address and cannot be turned back into it. It outlasts a deleted account so that a new
            account for the same address does not start a new daily limit.
          </li>
          <li>
            <strong>The times at which you saved answers for review or withdrew them:</strong> about 24 hours, in our
            server's working memory only, under a key made from your email address in the same way. They outlast a
            deleted account for the same reason.
          </li>
          {guests && (
            <>
              <li>
                <strong>The count of questions asked from an internet address without an account:</strong> until
                shortly after the day ends, Swedish time, under the key described above.
              </li>
              <li>
                <strong>
                  The times at which answers were saved for review or withdrawn from an internet address without an
                  account:
                </strong>{" "}
                about 24 hours, in our server's working memory only, under a key of the same kind.
              </li>
            </>
          )}
          <li>
            <strong>The web server's log:</strong> at most 30 days. It holds the internet address, path and time of
            each request, never what you typed.
          </li>
          <li>
            <strong>Our application's log:</strong> kept up to a fixed size, then removed oldest first: at most
            about a month, less when the service is busier. It holds no internet address, and error messages are removed; see
            "Server logs".
          </li>
          <li>
            <strong>Google's own records of sign-ins:</strong> Google states, for Firebase Authentication,
            which runs on Identity Platform, the service we use, that it keeps the internet addresses of
            sign-ins for a few weeks, and that once an account is deleted it is removed from Google's live and backup
            systems within 180 days. These are Google's statements; we cannot check them. If you sign in with Google,
            your own Google Account may also keep a record of signing in to this site, under Google's own terms, which
            we do not control.
          </li>
          <li>
            <strong>The technical records at Langfuse:</strong>{" "}
            {kept
              ? "deleted the night after they are 21 days old; those of a conversation you delete go with it, usually within half an hour."
              : "deleted the night after they are 21 days old."}{" "}
            They hold no text, and nothing in them says whose they were
            {kept &&
              "; while a conversation is saved in your account, our database holds the identifiers of its questions' records, which is how we find them to delete them"}
            .
          </li>
          {kept && (
            <li>
              <strong>The record of a reading by the operator</strong>, if one of your conversations was read: one
              year. It holds which conversation, when, for which purpose, and the operator's note of why. It outlasts
              the conversation and the account, so that a reading cannot be made to disappear by deleting what was
              read.
            </li>
          )}
        </ul>

        <h3>Still in backups for about 40 days</h3>
        <p>
          A backup of the database is made every night and stored within the EU. Each backup is removed 30 days after
          it is made and can still be recovered for 7 days after that. Google carries out the removal on its own
          schedule, without a guaranteed time
          {kept ? ", so a deleted conversation or account remains in backups for about 40 days before it is gone for good" : ", so a deleted account remains in backups for about 40 days before it is gone for good"}.
          {guests && " The same goes for the day's counts of questions, including the one kept for an internet address: the backup made that night holds it."}
        </p>
        {replayed === null ? (
          <p className="notice-gap">
            Whether this server keeps a list of deletions outside its database, and applies it again after a restore,
            could not be loaded just now. Reload the page to see it.
          </p>
        ) : replayed ? (
          <p>
            If the database ever had to be restored from a backup, the backup would hold what was deleted after it was
            made. So that it does not stay, each deletion of a conversation or an account is also written to a list
            kept outside the database: an identifier and a time, with no content and no address. Each time the service
            starts, it removes from the database everything on that list, and until it has done so nobody's account is
            served. If the list cannot be reached, no account is served until it can. If it cannot be read in full,
            does not hold what this database knows it should, or was last written to more than two hours before the
            service starts, no account is served until the operator has looked into it. If a part of the list is lost
            and cannot be recovered, the operator can only accept that loss, and what was deleted on that part would
            then be back. A deletion you make here is written to the list right after it is made, and one that the service
            or the operator completes, within ten minutes; if writing fails, it is tried again every ten minutes. What
            the list does not cover: a deletion that had not reached it when the database was lost, or that was asked
            for and had not finished, would come back with the backup; and so would a saved answer you withdrew, which
            is not on the list. The loss of the list's last two hours would not be noticed. A restore also signs
            everyone out.
          </p>
        ) : (
          <p>
            One limit to know about: if the database ever had to be restored from a backup, what was deleted after
            that backup was made would come back with it. The safeguard against this, a list of deletions kept
            outside the database and applied again after a restore, is not in use on this server.
          </p>
        )}

        <h3>Not removed</h3>
        <ul>
          <li>
            <strong>A note that something was deleted:</strong> an identifier and the time, with no content and no
            address{replayed ? ", in the database and on the list described above (where it is kept some weeks longer than any backup that could still hold what was deleted)" : ""}.
          </li>
          <li>
            <strong>Daily statistics:</strong> numbers only, for each day: how many questions were answered and of
            which kind (answered, outside what the service covers, and so on), in which language, whether they
            followed earlier questions, what the automatic check of answers found, how many ratings of each kind were
            given under answers, technical counts of how answering went, and how many times an account or an internet
            address reached its daily limit, asked again after reaching it, or was turned away because the day's
            questions without an account had run out. They hold no text, and no account, address or key. While few
            people use the service, a count of one on a day can still point to one person, and say for example that
            someone asked in English that day.
          </li>
          <li>
            <strong>Public legal text:</strong> the passages of law and of Migrationsverket's pages that answers were
            shown. They are kept once for everyone's answers, are public, and say nothing about you.
          </li>
          <li>
            <strong>Answers you saved for review:</strong> they are stored without your account, so deleting it does
            not find them. Withdraw them first, from the answer, if you want them gone.
          </li>
        </ul>

        <h3>A copy of your data</h3>
        <p>
          Everything in our database about you can be downloaded as one file, under <a href="/account">Account</a>:
          your account, your conversations and your daily counts. It does not hold the records kept outside the
          database, which are not filed under your account (the web server's log and the technical records at
          Langfuse). If you cannot sign in, write to {reach} and we will delete the account or send you the copy.
        </p>

        <h2>Cookies and your browser's storage</h2>
        <p>
          The only cookies are the ones that sign you in: one for your session, and two short-lived ones while a
          sign-in is under way. There are no analytics, advertising or third-party scripts. In your browser's storage
          the page keeps: {tokens ? "an access token if you use one; " : ""}the conversation when it is not saved to an account, with a
          random identifier for it; a marker of whose conversation that is, derived from your email address when you
          are signed in, so that another person signing in on the same browser is not shown it; which answers you saved for review, with the
          codes that let you withdraw them; and whether you put the list of conversations away.
        </p>

        <h2>Your rights</h2>
        <p>
          Under EU data protection law (the GDPR) you can ask for a copy of your data, have it corrected or deleted,
          object to or restrict its use, and take it with you in a form another service can read. The copy and the
          deletion you can do yourself under <a href="/account">Account</a>; for anything else, write to {reach}.
          You can also complain to the Swedish Authority for Privacy Protection (Integritetsskyddsmyndigheten, imy.se).
        </p>

        <h2>Terms of use</h2>
        <ul>
          <li>
            <strong>You are talking to an AI, and it can be wrong.</strong> PermitNav is not legal advice and is not
            Migrationsverket. Read the sources it shows, and check with Migrationsverket or a lawyer before you act. You
            use the answers at your own risk.
          </li>
          <li>
            <strong>Fair use.</strong> An account can ask a limited number of questions each day, and the service as a
            whole has a daily limit.{guests && " Without an account, a smaller number can be asked from one internet address each day."} Do not use it in bulk by automated means, try to
            get around its limits or security, or use it to harm others. An account used that way can be closed.
          </li>
          <li>
            <strong>No guarantee of service.</strong> PermitNav can change, be unavailable or stop.
          </li>
          <li>
            <strong>Open source.</strong> The code that runs this site is public under the AGPL licence at{" "}
            <a href={SOURCE_URL} rel="noopener noreferrer">
              {SOURCE_URL.replace("https://", "")}
            </a>
            .
          </li>
          <li>
            <strong>Changes.</strong> When this page changes, the date at its top changes with it.
          </li>
        </ul>
      </article>
    </main>
  );
}

/** The page at /privacy: open to everyone, signed in or not. */
export default function PrivacyPage() {
  const [told, setTold] = useState<Told>("loading");
  useEffect(() => {
    document.title = "Privacy and terms · PermitNav";
    authConfig().then(
      (config) =>
        setTold({
          operator: config.operator ?? null,
          conversations: config.conversations === true,
          replayed: config.deletions_replayed === true,
          // Without accounts, a token is the only way in; beside them, only where the server says.
          tokens: !config.enabled || config.tokens === true,
          maintainerToken: config.maintainer_token === true,
          guests: typeof config.guest_questions === "number" && config.guest_questions > 0,
          mcp: config.mcp === true,
        }),
      () => setTold("failed"), // the rest of the page is still worth reading
    );
  }, []);
  return <Privacy told={told} />;
}
