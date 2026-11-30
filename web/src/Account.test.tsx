// The account page: what a signed-in person is offered and told before they delete anything,
// and that nobody else is offered it.
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { Account, DeleteConversations, type Doing, type Who } from "./Account";
import { EXPORT_TOO_OFTEN, NOT_DELETED, NOT_FINISHED, WRONG_CONFIRMATION } from "./api";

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
    expect(words).toContain("your account, your conversations with their answers");
    expect(words).toContain("Not in it: the full text of the laws and web pages");
    expect(words).toContain("answers you saved for review, which are stored without your account");
  });

  it("says what deleting the account does and what it does not remove, before anything is pressed", () => {
    expect(words).toContain("Removes your account, every conversation in it, and your account at the sign-in service");
    expect(words).toContain("cannot be undone");
    expect(words).toContain("You can sign in again afterwards: that makes a new, empty account.");
    for (const stays of [
      "Nightly backups made before today, which are gone for good after about 40 days",
      "How many questions you asked on each of the last 35 days",
      "Answers you saved for review: they are stored without your account. Withdraw them first",
      "Technical records of each question",
    ]) {
      expect(words).toContain(stays);
    }
    // The address must be typed: the button cannot be pressed until it has been.
    expect(html).toMatch(/<button type="submit" class="danger" disabled="">Delete my account<\/button>/);
    expect(words).toContain("type the address of this account (anna@example.org)");
  });

  it("offers deleting all conversations only where conversations are kept", () => {
    expect(html).toContain("Delete all conversations");
    const off = text(page({ email: "anna@example.org", conversations: false, open: false }));
    expect(off).not.toContain("Delete all conversations");
    expect(off).toContain("Removes your account and your account at the sign-in service");
    expect(off).not.toContain("every conversation in it");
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
    for (const who of ["loading", "failed", "signed-out"] as const) {
      const shown = page(who);
      for (const offered of ["Download my data", "Delete my account", "Delete all conversations"]) {
        expect(shown).not.toContain(offered);
      }
    }
    expect(text(page("signed-out"))).toContain("You are not signed in");
    expect(text(page("signed-out"))).toContain("With an access token there is no account");
    expect(text(page("failed"))).toContain("could not be loaded just now");
    // Not known yet is not "nobody": it does not say the person is signed out.
    expect(text(page("loading"))).not.toContain("not signed in");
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
    expect(NOT_FINISHED).toContain("Try again");
    expect(EXPORT_TOO_OFTEN).toContain("this hour");
  });
});
