// The privacy notice: that it says the things a person must be told, in so many words, and
// claims nothing the system does not do.
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import type { Operator } from "./api";
import { Privacy, SOURCE_URL, UPDATED, type Told } from "./Privacy";

const page = (told: Told) => renderToStaticMarkup(<Privacy told={told} />);
const by = (operator: Operator | null, conversations = true): Told => ({ operator, conversations });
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
      expect(text(page(by(half)))).toContain("run by its operator, who decides");
    }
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
      "Google's Gemini",
      "outside the EU, including in the United States",
      "Google Cloud Identity Platform",
      "processes data in the United States",
      "The server and its database are in Stockholm",
      "Langfuse",
      "which passages of law and web pages were found for it",
      'your click on "Helpful?". No question or answer text',
      "Nobody else receives your data",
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
    // Nothing writes a record of the operator's readings yet: the notice must not say one is kept.
    expect(words).not.toMatch(/reading is recorded|record(ed)? of (each|every|such) reading/i);
    // The server's log holds more than an address: the browser's description of itself too.
    expect(words).toContain("what your browser says about itself");
  });

  it("says what is kept, for how long, and what deleting does and does not do", () => {
    expect(words).toContain("Conversations are kept until you delete them");
    expect(words).toContain("kept for 30 days and can be recovered for 7 days after that");
    expect(words).toContain("remains in backups for up to about 40 days");
    expect(words).toContain("What stays is that it was deleted (an identifier and the time, with no content)");
    expect(words).toContain("Nothing you type is stored on our server"); // with an access token
    expect(words).toContain("The operator can also read a stored conversation");
    expect(words).toContain("derived from your email address"); // in the browser's own storage
  });

  it("says nothing is kept on the server where the server keeps no conversations", () => {
    const off = text(page(by({ name: "Example AB" }, false)));
    expect(off).toContain("Our server keeps nothing you type: a conversation is kept in your own browser.");
    expect(off).toContain("with an account or with an access token");
    for (const untrue of ["saved on our server", "Conversations are kept until you delete them", "The operator can also read", "When you delete a conversation"]) {
      expect(off).not.toContain(untrue);
    }
    expect(off).toContain("Each backup is kept for 30 days"); // the account itself is in them
    // Not told yet: described as kept, which tells a person more, never less.
    expect(text(page("loading"))).toContain("saved on our server in Sweden");
  });

  it("says how to exercise one's rights, and what the service is not", () => {
    expect(words).toContain("Integritetsskyddsmyndigheten");
    expect(words).toContain("To delete your account with everything in it, or to get a copy");
    expect(words).toContain("not legal advice");
    expect(html).toContain(`href="${SOURCE_URL}"`);
    expect(html).toContain('<a href="/">'); // a way back
  });
});
