// The privacy notice: that it says the things a person must be told, in so many words, and
// claims nothing the system does not do.
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { Operator } from "./api";
import { Privacy, SOURCE_URL, UPDATED, type Told } from "./Privacy";

const page = (told: Told) => renderToStaticMarkup(<Privacy told={told} />);
// A server that, unless a test says otherwise, also lets people in with an access token.
const by = (operator: Operator | null, conversations = true, tokens = true): Told => ({ operator, conversations, tokens, maintainerToken: tokens });
const text = (html: string) => html.replace(/<[^>]+>/g, " ").replace(/&#x27;/g, "'").replace(/&quot;/g, '"').replace(/\s+/g, " ");

describe("the privacy notice", () => {
  const html = page(by({ name: "Example AB", contact: "privacy@example.org" }));
  const words = text(html);

  it("says who runs the site and how to reach them, as the server states it", () => {
    expect(words).toContain("PermitNav is run by Example AB");
    expect(html).toContain('<a href="mailto:privacy@example.org">privacy@example.org</a>');
    expect(words).toContain(`Last updated ${UPDATED}`);
  });

  it("says so plainly when the operator's details are not set, and still shows everything else", () => {
    for (const none of [null, {}, { name: " ", contact: "" }]) {
      const bare = text(page(by(none)));
      expect(bare).toContain("have not been set on this server yet");
      expect(bare).toContain("write to the operator");
      expect(bare).toContain("Who receives what you type");
    }
    for (const half of [{ contact: "privacy@example.org" }, { name: " ", contact: "privacy@example.org" }]) {
      expect(text(page(by(half)))).toContain("run by its operator, the data controller");
    }
  });

  it("marks a missing contact address even when the operator is named", () => {
    const named = text(page(by({ name: "Example AB" })));
    expect(named).toContain("PermitNav is run by Example AB");
    expect(named).toContain("No contact address has been set on this server yet.");
    expect(words).not.toContain("No contact address has been set");
  });

  it("points to the operator's own general policy when they state one, and says which applies here", () => {
    expect(words).not.toContain("general privacy policy"); // none stated: nothing said of one
    const both = page(by({ name: "Example AB", contact: "privacy@example.org", policy: "https://example.org/privacy/" }));
    expect(both).toContain('<a href="https://example.org/privacy/" rel="noopener noreferrer">example.org/privacy/</a>');
    expect(text(both)).toContain("where the two differ about PermitNav, this page applies");
    for (const odd of ["javascript:alert(1)", "http://example.org/privacy", "see our site"]) {
      const made = page(by({ name: "Example AB", policy: odd }));
      expect(made).not.toContain("general privacy policy");
      expect(made).not.toContain(`href="${odd}`);
    }
  });

  it("says why the data is used and on what legal basis", () => {
    expect(words).toContain("(GDPR Article 6(1)(b))");
    expect(words).toContain("our legitimate interest in running a reliable and safe service (Article 6(1)(f))");
    expect(words).toContain("You can object to this use");
    expect(words).toContain("It makes no decisions about you");
  });

  it("tells training, retention by the providers and its own storage apart", () => {
    expect(words).toContain("Training. We do not allow your questions or answers to be used to train AI models");
    expect(words).toContain("set to refuse every provider that trains on what it is sent");
    expect(words).toContain("Retention by the providers. This is separate from training, and it can happen");
    expect(words).toContain("We rely on these companies' own statements and cannot check them ourselves");
    expect(words).toContain("Storage by PermitNav. Separate from both: we keep your conversations ourselves");
    // A guarantee about what happens downstream is not ours to give.
    expect(words).not.toMatch(/(is|are|will) never (be )?(used|kept|stored|retained)/i);
    expect(words).not.toMatch(/guarantee(s|d)? that/i);
  });

  it("names the safeguard relied on for each transfer out of the EU", () => {
    expect(words).toContain("the EU's standard contractual clauses, which are part of OpenRouter's terms");
    expect(words).toContain("Google's certification under the EU–US Data Privacy Framework");
  });

  it("does not report as missing what it has not been told yet, or could not be told", () => {
    for (const told of ["loading", "failed"] as const) {
      const waiting = text(page(told));
      expect(waiting).not.toContain("have not been set on this server");
      expect(waiting).toContain("Who receives what you type"); // the rest is there to read
    }
    expect(text(page("failed"))).toContain("could not be loaded just now");
  });

  it("makes a link of a contact only when it is an address to write to or an https page", () => {
    expect(page(by({ contact: "https://example.org/contact" }))).toContain('<a href="https://example.org/contact" rel="noopener noreferrer">');
    for (const odd of ["javascript:alert(1)", "http://example.org", "see the door", "a@b.c onclick=x"]) {
      const made = page(by({ contact: odd }));
      expect(made).not.toContain(`href="${odd}`);
      expect(made).not.toContain("mailto:");
    }
  });

  it("names everyone who receives what a person types, and where", () => {
    for (const said of [
      "OpenRouter",
      "Anthropic's Claude",
      "the question, the earlier questions, the answer and the passages are sent to a second model",
      "Google's Gemini",
      "outside the EU, including in the United States",
      "Google Cloud Identity Platform",
      "processes data in the United States",
      "The server and its database are in Stockholm",
      "Langfuse",
      "which passages of law and web pages were found for it",
      'your click on "Helpful?". No question or answer text',
      "stored in the EU, in Ireland",
      "Nobody else receives your data, unless a law obliges us",
    ]) {
      expect(words).toContain(said);
    }
  });

  it("does not claim more than is true", () => {
    expect(words).toContain("up to 90 days");
    expect(words).toContain('This is not "zero retention"');
    expect(words).not.toMatch(/all processing (takes place|is) in the EU/i);
    expect(words).not.toMatch(/never leaves? the EU/i);
    expect(words).not.toMatch(/we (do not|don't) (keep|store) (anything|your (questions|conversations))/i);
    // What the reading tool does, and the one way around it: said as it is, without
    // claiming that every reading whatsoever is recorded.
    expect(words).toContain("writes that down, with the conversation and the time, before it shows anything");
    expect(words).toContain("it refuses a review for quality");
    expect(words).toContain("someone reading it directly would go around that tool and its record");
    expect(words).toContain("lists each of these for your account: when, and for which purpose");
    expect(words).toContain("or makes a copy of an account's data for a person who wrote in");
    expect(words).toContain("A record is kept for one year");
    expect(words).toContain("The record of a reading by the operator , if one of your conversations was read: one year");
    expect(words).toContain("so that a reading cannot be made to disappear by deleting what was read");
    expect(words).not.toMatch(/every (reading|access) is (recorded|logged|audited)|all (readings|access) (is|are) (recorded|logged|audited)/i);
    expect(words).not.toContain("does not yet limit these readings");
    // What Langfuse's 30 days are: how long the records can be viewed, not when they go.
    expect(words).toContain("Langfuse does not remove these records by itself, so we delete them");
    expect(words).toContain("those of this site that are more than 21 days old");
    expect(words).toContain("so a record is normally gone within 22 days");
    expect(words).toContain(
      "When you delete a conversation, or your account with the conversations in it, we ask Langfuse within about ten minutes to delete the records of the questions asked in those conversations, and try again every ten minutes",
    );
    expect(words).toContain("The record of a question that was not accepted into a saved conversation (a first question that failed or was declined, or one we refused because");
    expect(words).toContain("Whether Langfuse keeps the made-up label itself");
    expect(words).toContain(
      "The technical records at Langfuse: deleted the night after they are 21 days old; those of a conversation you delete go with it, usually within half an hour.",
    );
    expect(words).toContain("our database holds the identifiers of its questions' records, which is how we find them to delete them");
    expect(words).toContain("records made on the operator's own computer while developing and testing");
    expect(words).toContain("Not deleted: the records of one test of the automatic check");
    expect(words).not.toContain("we do not remove them ourselves yet");
    expect(words).not.toMatch(/(deleted|removed|gone) after 30 days/i);
    // The logs have no removal time: the notice says that, not a number.
    expect(words).toContain("each is removed within 30 days");
    expect(words).not.toContain("not yet removed after a fixed time");
    // The server's log holds more than an address: the browser's description of itself too.
    expect(words).toContain("what your browser says about itself");
  });

  it("says what is kept, for how long, and what deleting does and does not do", () => {
    expect(words).toContain("Conversations are kept until you delete them");
    // Everything a stored conversation and an account hold, not a selection.
    for (const held of [
      "with its time",
      "a title made from your first question",
      "a rewording of it",
      "a short summary of what you said about your situation",
      "when the account was made",
    ]) {
      expect(words).toContain(held);
    }
    expect(words).toContain("removed 30 days after it is made and can still be recovered for 7 days after that");
    expect(words).toContain("a deleted conversation or account remains in backups for about 40 days");
    expect(words).toContain("what was deleted after that backup was made would come back with it");
    expect(words).toContain("is not in use on this server");
    // The four things the notice keeps apart about deleting.
    for (const heading of [
      "Removed at once from our database",
      "Kept for a limited time, then removed",
      "Still in backups for about 40 days",
      "Not removed",
    ]) {
      expect(html).toContain(`<h3>${heading}</h3>`);
    }
    expect(words).toContain("either both are removed or neither is");
    expect(words).toContain("where it was left half done our server completes it by itself");
    expect(words).toContain("The count of your questions per day: 35 days");
    // The at-limit counts (docs/DESIGN.md, "Accounts at their limit"): kept without an end
    // date, so named under "Not removed", and honest that a one can point to a person.
    // Every measure of `stats.MEASURES` is named, and the count that once was an address's
    // stays named after the server stops offering it: those rows have no end date.
    for (const said of [
      "Daily statistics: numbers only, for each day: how many questions were answered and of which kind",
      "in which language, whether they followed earlier questions, what the automatic check of answers found",
      "how many ratings of each kind were given under answers, technical counts of how answering went",
      "how many times an account or an internet address reached its daily limit, asked again after reaching it, or was turned away because the day's questions without an account had run out",
      "They hold no text, and no account, address or key",
      "a count of one on a day can still point to one person, and say for example that someone asked in English that day",
    ]) {
      expect(words).toContain(said);
    }
    expect(words).not.toContain("say nothing about what was asked");
    expect(words).toContain("The web server's log: at most 30 days");
    expect(words).toContain("A note that something was deleted: an identifier and the time, with no content and no address");
    expect(words).toContain("Public legal text: the passages of law and of Migrationsverket's pages");
    expect(words).toContain("are public, and say nothing about you");
    expect(words).not.toMatch(/(everything|all (of )?your data) (is|will be) (deleted|removed|erased) (immediately|at once|everywhere)/i);
    // With an access token nothing typed is kept, but for a report the person saves.
    expect(words).toContain("our server keeps nothing you type, unless you save an answer for review");
    expect(words).toContain("Nothing you type is stored on our server, unless you save an answer for review");
    expect(words).toContain("stored without your account or your address");
    expect(words).toContain("someone who can read both could connect the two");
    expect(words).not.toContain("anything else that ties them to you");
    expect(words).toContain("the one exception is what the operator asks from their own maintainer account or token");
    expect(words).toContain("The operator can also read a stored conversation, and does so only for one of these reasons");
    expect(words).toContain("Conversations are not browsed as a routine");
    expect(words).toContain("that would need your agreement first");
    expect(words).toContain("derived from your email address"); // in the browser's own storage
    // So are the times of saves for review: in memory, for a day, and past a deleted account.
    expect(words).toContain("How often you save an answer for review, or withdraw one: the times of those requests");
    expect(words).toContain("never with what you saved, and are forgotten after about 24 hours");
    expect(words).toContain("The times at which you saved answers for review or withdrew them: about 24 hours");
    // The day's count of questions: kept apart from the account, on purpose, and said so.
    expect(words).toContain("so that deleting an account does not start a new count");
    expect(words).toContain("removed after 35 days");
  });

  it("claims the safeguard against a restore only where the server says it has it", () => {
    const safe = text(page({ operator: { name: "Example AB" }, conversations: true, replayed: true }));
    expect(safe).toContain("each deletion of a conversation or an account is also written to a list kept outside the database");
    expect(safe).toContain("until it has done so nobody's account is served");
    expect(safe).toContain("If the list cannot be reached, no account is served until it can.");
    expect(safe).toContain("or was last written to more than two hours before the service starts, no account is served until the operator has looked into it");
    expect(safe).toContain("The loss of the list's last two hours would not be noticed.");
    expect(safe).toContain("the operator can only accept that loss, and what was deleted on that part would then be back");
    // What it cannot promise is said with it.
    expect(safe).toContain("a deletion that had not reached it when the database was lost");
    expect(safe).toContain("or that was asked for and had not finished");
    expect(safe).toContain("a saved answer you withdrew, which is not on the list");
    expect(safe).toContain("one that the service or the operator completes, within ten minutes");
    expect(safe).toContain("kept some weeks longer than any backup that could still hold what was deleted");
    expect(safe).not.toContain("is not in use on this server");
    // The server said it has none: the limit, as before.
    expect(words).toContain("is not in use on this server");
    expect(words).not.toContain("written to a list kept outside the database");
    // Not told yet, or could not be told: neither claimed nor denied.
    for (const unknown of [text(page("loading")), text(page("failed"))]) {
      expect(unknown).toContain("could not be loaded just now. Reload the page to see it.");
      expect(unknown).not.toContain("is not in use on this server");
      expect(unknown).not.toContain("written to a list kept outside the database");
    }
  });

  it("speaks of access tokens only where the server lets people in with one", () => {
    const accountsOnly = text(page(by({ name: "Example AB" }, true, false)));
    expect(accountsOnly.toLowerCase()).not.toContain("access token");
    expect(accountsOnly).not.toContain("maintainer account or token");
    expect(accountsOnly).toContain("the one exception is what the operator asks from their own maintainer account, which is recorded in full");
    expect(accountsOnly).toContain("With an account, your conversations are saved on our server in Sweden until you delete them.");
    expect(accountsOnly).toContain("In your browser's storage the page keeps: the conversation when it is not saved to an account");
    const withTokens = text(page(by({ name: "Example AB" }, true, true)));
    expect(withTokens).toContain("Without an account (with an access token), our server keeps nothing you type");
    expect(withTokens).toContain("What we keep when you use an access token");
    expect(withTokens).toContain("an access token if you use one;");
    // A token beside accounts that is not the maintainer's: nothing of it is recorded in full.
    const plainToken = text(page({ operator: null, conversations: true, tokens: true, maintainerToken: false }));
    expect(plainToken).toContain("What we keep when you use an access token");
    expect(plainToken).not.toContain("maintainer account or token");
    // Not known yet: described as it does, the case that tells a person more.
    expect(text(page("loading"))).toContain("What we keep when you use an access token");
  });

  it("speaks of asking without an account only where the server offers it, and says what is counted", () => {
    const offered = text(page({ ...(by({ name: "Example AB" }, true, false) as object), guests: true } as Told));
    expect(offered).toContain("What we keep when you ask without an account");
    expect(offered).toContain("If you ask without an account, our server keeps nothing you type, unless you save an answer for review. It counts how many questions come from your internet address that day.");
    expect(offered).toContain("Nothing you type is stored on our server, unless you save an answer for review");
    expect(offered).toContain("with a secret that only our server holds; the address itself is not stored with it");
    expect(offered).toContain("for an IPv6 address, from the network it belongs to");
    expect(offered).toContain("It is removed shortly after the day ends, Swedish time.");
    expect(offered).toContain("An internet address can be shared");
    expect(offered).toContain("it is not moved to an account if you sign in later");
    expect(offered).toContain("your browser keeps the code to withdraw it until you delete the conversation or sign in");
    expect(offered).not.toContain("Saving an answer for review needs an account.");
    expect(offered).toContain("How often answers are saved for review or withdrawn from your internet address: the times of those requests");
    expect(offered).toContain("The times at which answers were saved for review or withdrawn from an internet address without an account: about 24 hours");
    // Not claimed to be gone at once everywhere: the night's backup holds the day's count.
    expect(offered).toContain("The same goes for the day's counts of questions, including the one kept for an internet address");
    expect(offered).toContain("Without an account, a smaller number can be asked from one internet address each day.");
    expect(offered).toContain("The count of questions asked from an internet address without an account: until shortly after the day ends");
    // The questions still go where everybody's go, and that is said in the same section.
    expect(offered).toContain("Your questions are still sent to the AI model providers below to be answered, and a technical record without any text is made of each");
    const closed = text(page(by({ name: "Example AB" }, true, false)));
    // Not tied to the offer: an address's counts of earlier days are still kept.
    expect(closed).toContain("how many times an account or an internet address reached its daily limit");
    for (const unsaid of [
      "ask without an account",
      "asked from an internet address",
      "withdrawn from your internet address",
      "withdrawn from an internet address without an account",
      "the one kept for an internet address",
      "a smaller number can be asked",
    ]) {
      expect(closed).not.toContain(unsaid);
    }
    // Not known yet: described as offered, the case that tells a person more.
    expect(text(page("loading"))).toContain("What we keep when you ask without an account");
  });

  it("speaks of connecting an AI assistant only where the server offers it", () => {
    const offered = text(page({ ...(by({ name: "Example AB" }) as object), mcp: true } as Told));
    expect(offered).toContain("If you connect an AI assistant");
    expect(offered).toContain("once you allow it on a page of ours while signed in");
    expect(offered).toContain("counts against your questions for the day");
    expect(offered).toContain("Nothing it asks is saved with your conversations.");
    expect(offered).toContain("Our server stores nothing for the connection");
    expect(offered).toContain("Signing out in that browser, signing out everywhere or deleting your account ends its access");
    expect(offered).toContain("not under this notice");
    expect(text(page(by({ name: "Example AB" })))).not.toContain("If you connect an AI assistant");
    // Not known yet: described as offered, the case that tells a person more.
    expect(text(page("loading"))).toContain("If you connect an AI assistant");
  });

  it("says nothing is kept on the server where the server keeps no conversations", () => {
    const off = text(page(by({ name: "Example AB" }, false)));
    expect(off).toContain(
      "Our server keeps nothing you type, unless you save an answer for review: a conversation is kept in your own browser.",
    );
    expect(off).not.toContain("could connect the two"); // no stored conversation to match
    expect(off).toContain("with an account or with an access token");
    expect(off).toContain("on this server there is none: your conversations are not kept by us");
    expect(off).toContain("The technical records at Langfuse: deleted the night after they are 21 days old. They hold no text, and nothing in them says whose they were");
    expect(off).not.toContain("we ask Langfuse within about ten minutes");
    expect(off).not.toContain("our database holds the identifiers");
    for (const untrue of [
      "saved on our server",
      "Conversations are kept until you delete them",
      "The operator can also read",
      "A conversation, or all of them",
      "we keep your conversations ourselves",
      "keeping your conversations so that you can come back",
    ]) {
      expect(off).not.toContain(untrue);
    }
    expect(off).toContain("Each backup is removed 30 days after it is made"); // the account itself is in them
    expect(off).toContain("a deleted account remains in backups for about 40 days");
    expect(off).toContain("You can delete your account.");
    // Not told yet: described as kept, which tells a person more, never less.
    expect(text(page("loading"))).toContain("saved on our server in Sweden");
  });

  it("says how to exercise one's rights, and what the service is not", () => {
    expect(words).toContain("Integritetsskyddsmyndigheten");
    expect(words).toContain("Deleting your account is under Account when you are signed in");
    expect(words).toContain("Your account at Google's sign-in service, which holds your email address, is removed in the same step");
    // Google's own figures, attributed to Google, never "Google's to decide" (firebase.google.com/support/privacy)
    expect(words).toContain("keeps the internet addresses of sign-ins for a few weeks");
    expect(words).toContain("removed from Google's live and backup systems within 180 days");
    expect(words).toContain("These are Google's statements; we cannot check them.");
    expect(words).toContain("your own Google Account may also keep a record of signing in to this site, under Google's own terms");
    expect(words).not.toContain("Google's to decide");
    // The containers' logs are bounded by size (deploy/compose.prod.yml), errors logged without
    // their text (api.textless_errors; Postgres terse, no statement): a stated period, not "none"
    expect(words).toContain("Our application's log: kept up to a fixed size, then removed oldest first: at most about a month, less when the service is busier.");
    expect(words).toContain("It holds no internet address (only that of our own web server)");
    expect(words).toContain("We remove the messages of errors from it, logging only their kind and where in the code they happened; a third-party component could, rarely, still write part of one.");
    expect(words).toContain("Our database's own log records only its starting, stopping and maintenance, nothing from requests.");
    expect(words).not.toContain("so there is no fixed period");
    expect(words).not.toContain("An unexpected error is logged with its technical message");
    expect(words).toContain("Everything in our database about you can be downloaded as one file, under Account");
    expect(words).toContain("It does not hold the records kept outside the database");
    expect(words).toContain("If you cannot sign in, write to privacy@example.org");
    expect(html).toContain('<a href="/account">Account</a>');
    expect(words).not.toContain("cannot do either for you yet");
    expect(words).toContain("under a key made from your email address that cannot be turned back into it");
    expect(words).toContain("not legal advice");
    expect(html).toContain(`href="${SOURCE_URL}"`);
    expect(html).toContain('<a href="/">'); // a way back
  });
});
