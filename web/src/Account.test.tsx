// The account page: what a signed-in person is offered and told before they delete anything,
// and that nobody else is offered it.
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { Account, DeleteConversations, type Doing, type Who } from "./Account";
import { DELETION_UNKNOWN, EXPORT_TOO_OFTEN, NOT_DELETED, NOT_FINISHED, WRONG_CONFIRMATION } from "./api";

const doing: Doing = { download: async () => {}, deleteConversations: async () => 0, deleteAccount: async () => {} };
const text = (html: string) => html.replace(/<[^>]+>/g, " ").replace(/&#x27;/g, "'").replace(/&quot;/g, '"').replace(/\s+/g, " ");
const page = (who: Who, deleted = false) => renderToStaticMarkup(<Account who={who} doing={doing} deleted={deleted} />);
const anna: Who = { email: "anna@example.org", conversations: true, open: true };

describe("the account page", () => {
  const html = page(anna);
  const words = text(html);

  it("offers a copy of the data, and says what is and is not in it", () => {
    expect(words).toContain("Signed in as anna@example.org");
    expect(html).toContain("Download my data");
    expect(words).toContain("Everything in PermitNav's database about you, as one file");
    expect(words).toContain("your account, your conversations with their answers");
    expect(words).toContain("when the operator read any of your conversations and for which purpose");
    expect(words).toContain("records kept outside the database, which are not filed under your account: the web server's log and the technical records");
    expect(words).toContain("Not in it: the full text of the laws and web pages");
    expect(words).toContain("answers you saved for review, which are stored without your account");
  });

  it("says what deleting the account removes at once, what stays for a time and what is not removed, before anything is pressed", () => {
    expect(words).toContain("This one is permanent.");
    expect(words).toContain("cannot be undone");
    expect(words).toContain("You can sign in again afterwards, which makes a new, empty account.");
    for (const said of [
      "Removed at once",
      "Your account here: your email address, your sign-in identifier and your signed-in browsers",
      "Every conversation in it",
      "Your account at Google's sign-in service, which holds your email address. Both are removed, or neither is; if that cannot be completed at once, this page says so and the server completes it by itself.",
      "Kept for a limited time, then removed",
      "Nightly backups made before now: about 40 days",
      "under a key that does not name you: 35 days",
      "The web server's log (the internet address, path and time of each request, never what you typed): at most 30 days",
      "keeps the internet addresses of sign-ins for a few weeks",
      "removed from Google's live and backup systems within 180 days. These are Google's statements; we cannot check them.",
      "Our application's log (the path and result of each request, and errors; no internet address): it is replaced only when a new version of the service is installed, so there is no fixed period. An unexpected error is logged with its technical message, which can rarely repeat part of what you typed or were answered.",
      "If you sign in with Google, your own Google Account may also keep a record of signing in to this site, under Google's own terms, which we do not control.",
      "the record of that reading (which conversation, when and why): one year",
      "Not removed",
      "Answers you saved for review: they are stored without your account. Withdraw them first",
      "Technical records of each question at Langfuse",
      "those of the questions in your conversations are deleted with them, usually within half an hour; any others the night after they are 21 days old.",
      "A note that an account was deleted (an identifier and the time)",
    ]) {
      expect(words).toContain(said);
    }
    // It does not say that everything is gone everywhere at once.
    expect(words).not.toMatch(/(everything|all (of )?your data) (is|will be) (deleted|removed|erased) (immediately|at once|everywhere)/i);
    // The address must be typed: the button cannot be pressed until it has been.
    expect(html).toMatch(/<button type="submit" class="danger" disabled="">Delete my account<\/button>/);
    expect(words).toContain("type the address of this account (anna@example.org)");
  });

  it("tells deleting conversations apart from deleting the account", () => {
    expect(words).toContain("Empties your account and keeps it.");
    expect(words).toContain("your account stays, you stay signed in and you can go on asking");
    expect(words).toContain('To remove the account itself, use "Delete your account" below.');
    expect(words).toContain("It removes the account itself, not only what is in it");
  });

  it("offers deleting all conversations only where conversations are kept", () => {
    expect(html).toContain("Delete all conversations");
    const off = text(page({ email: "anna@example.org", conversations: false, open: false }));
    expect(off).not.toContain("Delete all conversations");
    expect(off).not.toContain("Google's to decide"); // the notice's figures, the same on both pages
    expect(off).toContain("It removes the account itself, and it cannot be undone.");
    expect(off).not.toContain("Every conversation in it");
    expect(off).not.toContain("not only what is in it");
    // Where new accounts are not being made, it does not say one can be.
    expect(off).not.toContain("makes a new, empty account");
  });

  it("warns before deleting all conversations when answers were saved for review, as the list does", () => {
    const asking = (reports: boolean) => text(renderToStaticMarkup(<DeleteConversations doing={doing} reports={reports} start="asking" />));
    expect(asking(true)).toContain("Delete every conversation in your account? What you saved for review can then no longer be withdrawn from here.");
    expect(asking(false)).toContain("Delete every conversation in your account?");
    expect(asking(false)).not.toContain("saved for review");
    expect(asking(false)).toContain("Delete them all");
    expect(asking(false)).toContain("Keep");
  });

  it("offers nothing to someone who is not signed in, or not known yet", () => {
    for (const who of ["loading", "failed", "signed-out", "perhaps-deleted"] as const) {
      const shown = page(who);
      for (const offered of ["Download my data", "Delete my account", "Delete all conversations"]) {
        expect(shown).not.toContain(offered);
      }
    }
    expect(text(page("signed-out"))).toContain("You are not signed in");
    expect(text(page("signed-out"))).not.toContain("With an access token there is no account");
    expect(text(page("failed"))).toContain("could not be loaded just now");
    // Not known yet is not "nobody": it does not say the person is signed out.
    expect(text(page("loading"))).not.toContain("not signed in");
  });

  it("does not say the account is deleted when it only knows the person is signed out", () => {
    const perhaps = text(page("perhaps-deleted"));
    expect(perhaps).toContain("You are signed out. The deletion you asked for probably went through");
    expect(perhaps).toContain("Sign in to find out");
    expect(perhaps).not.toContain("Your account has been deleted");
  });

  it("says so when the account is gone, and offers nothing more", () => {
    const gone = page(anna, true);
    expect(text(gone)).toContain("Your account has been deleted");
    expect(gone).not.toContain("Delete my account");
    expect(gone).toContain('href="/privacy"');
    expect(gone).toContain('<a href="/">');
  });

  it("uses the server's own words for what can go wrong", () => {
    expect(WRONG_CONFIRMATION).toContain("Nothing was deleted");
    expect(NOT_DELETED).toContain("Nothing was deleted");
    // A deletion that may be half done is not said to have deleted nothing.
    expect(NOT_FINISHED).not.toContain("Nothing was deleted");
    expect(NOT_FINISHED).toContain("completed automatically");
    // Not knowing is said as not knowing: neither "deleted" nor "nothing was deleted".
    expect(DELETION_UNKNOWN).toContain("could not tell");
    expect(DELETION_UNKNOWN).not.toContain("Nothing was deleted");
    expect(EXPORT_TOO_OFTEN).toContain("this hour");
  });
});
