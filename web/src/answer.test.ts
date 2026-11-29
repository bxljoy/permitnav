import { describe, expect, it } from "vitest";
import type { AskResponse, Citation } from "./api";
import { asPlainText, blocks, datesLine, hasLead, inline, KIND_LABEL, KIND_NOTE, LEAD_LABEL, locateQuote, previewQuote, readableDate, RULING_NOTE, sourceCaption, sourceLanguage, sourceType } from "./answer";

const cite = (marker: string): Citation => ({
  marker, unit_id: `sfs:2005:716/6kap/${marker}`, heading: `6 kap. ${marker}`, url: "https://x",
  authority: "law", dates: "applies from 2026-06-01", quote: "lönen", translation: "the salary",
});

describe("dates", () => {
  it("shows a date the way people read it, whatever the time zone", () => {
    expect(readableDate("2026-05-01")).toBe("1 May 2026");
    expect(readableDate("2026-11-24")).toBe("24 November 2026");
    expect(readableDate("not a date")).toBe("not a date");
  });
});

describe("answer text", () => {
  it("splits out markers that have a citation and leaves the rest as text", () => {
    expect(inline("At least 90 percent [S1], see [S9].", new Set(["S1"]))).toEqual([
      { type: "text", text: "At least 90 percent " },
      { type: "marker", marker: "S1" },
      { type: "text", text: ", see [S9]." },
    ]);
  });

  it("renders the model's **bold** and drops stray asterisks", () => {
    expect(inline("**Arbete:** Ja [S1]. **", new Set(["S1"]))).toEqual([
      { type: "strong", text: "Arbete:" },
      { type: "text", text: " Ja " },
      { type: "marker", marker: "S1" },
      { type: "text", text: ". " },
    ]);
  });

  it("splits an intro line from the bullets straight after it", () => {
    const out = blocks("You need:\n- an offer [S1]\n- a salary [S2]\nThat is all.", [cite("S1"), cite("S2")]);
    expect(out.map((b) => b.type)).toEqual(["paragraph", "list", "paragraph"]);
    const list = out[1];
    expect(list.type === "list" && list.items.length).toBe(2);
  });

  it("keeps paragraphs and bullet lists", () => {
    const out = blocks("First [S1].\n\n- one [S2]\n- two\n\nLast.", [cite("S1"), cite("S2")]);
    expect(out.map((b) => b.type)).toEqual(["paragraph", "list", "paragraph"]);
    const list = out[1];
    expect(list.type === "list" && list.items.length).toBe(2);
  });

  it("copies the answer with its sources, the rules' date and the notice", () => {
    const response: AskResponse = {
      kind: "answered", text: "At least 90 percent [S1].", citations: [cite("S1")], credits: [],
      as_of: "2026-11-24", notice: "Not legal advice.", understood_as: null, situation: {},
    };
    const text = asPlainText(response, "2026-11-25T10:00:00Z");
    expect(text).toContain("[S1] 6 kap. S1 (applies from 2026-06-01) https://x");
    expect(text).toContain('"lönen"');
    expect(text).toContain("Rules as of 2026-11-24; answered 2026-11-25");
    expect(text.trim().endsWith("Not legal advice.")).toBe(true);
  });
});

describe("the cited passage in a source", () => {
  it("is found across line breaks and extra spaces", () => {
    const text = "Arbetstillstånd får ges om\n\n1. lönen  minst uppgår (till) 90 procent.\nSlut.";
    expect(locateQuote(text, "lönen minst uppgår (till) 90 procent.")).toEqual([
      "Arbetstillstånd får ges om\n\n1. ", "lönen  minst uppgår (till) 90 procent.", "\nSlut.",
    ]);
  });
  it("is found whatever the letter case, as the server accepts it", () => {
    expect(locateQuote("… om arbetstillstånd får ges till …", "Arbetstillstånd får ges")?.[1]).toBe("arbetstillstånd får ges");
    expect(locateQuote("ÄNDRING ska göras", "ändring ska")?.[1]).toBe("ÄNDRING ska");
  });
  it("is not marked when it occurs more than once", () => {
    expect(locateQuote("ska ansökan avslås. … Då ska ansökan avslås.", "ska ansökan avslås")).toBeNull();
  });
  it("is null when the text does not contain it", () => {
    expect(locateQuote("annan text", "lönen")).toBeNull();
    expect(locateQuote("text", "  ")).toBeNull();
  });
});

describe("the conclusion", () => {
  const c = [cite("S1")];
  it("is set off only when it has the shape of one", () => {
    expect(hasLead("answered", blocks("Yes, if the salary is enough [S1].\n\nDetails.", c))).toBe(true);
    expect(hasLead("not_settled", blocks("The sources I have do not cover this.\n\nDetails.", c))).toBe(true);
    expect(hasLead("answered", blocks("x".repeat(400) + " [S1].\n\nDetails.", c))).toBe(true); // longer than asked for: still the conclusion
    expect(hasLead("answered", blocks("x".repeat(800) + " [S1].\n\nDetails.", c))).toBe(false); // a wall of text is not set off
    expect(hasLead("answered", blocks("You need:\n- a\n- b", c))).toBe(false); // an intro line before a list
    expect(hasLead("answered", blocks("Only one paragraph [S1].", c))).toBe(false);
    expect(hasLead("follow_up", blocks("Which permit?\n\nIt matters because…", c))).toBe(false);
  });
  it("copies bold labels without the asterisks", () => {
    const response = { kind: "answered" as const, text: "Yes [S1].\n\n**What to do:** Apply.", citations: c, credits: [],
      as_of: "2026-11-25", notice: "n", understood_as: null, situation: {} };
    expect(asPlainText(response, "2026-11-25T10:00:00Z")).toContain("What to do: Apply.");
    expect(asPlainText(response, "2026-11-25T10:00:00Z")).not.toContain("**");
  });
});

describe("the kind of answer", () => {
  it("names an unconfirmed answer by what PermitNav found, with a sentence that explains it", () => {
    expect(KIND_LABEL.not_settled).toBe("Answer not confirmed");
    expect(KIND_NOTE.not_settled).toContain("verify it with Migrationsverket");
    expect(KIND_LABEL.answered).toBeNull();
    for (const kind of ["answered", "follow_up", "out_of_scope", "failed"] as const) {
      expect(KIND_NOTE[kind]).toBeUndefined();
    }
  });

  it("keeps the caveat when an unconfirmed answer is copied", () => {
    const response = { kind: "not_settled" as const, text: "The sources are silent.", citations: [], credits: [],
      as_of: "2026-11-25", notice: "n", understood_as: null, situation: {} };
    const copied = asPlainText(response, "2026-11-25T10:00:00Z");
    expect(copied.startsWith("Answer not confirmed: PermitNav couldn't confirm")).toBe(true);
    expect(asPlainText({ ...response, kind: "answered" }, "2026-11-25T10:00:00Z").startsWith("The sources are silent.")).toBe(true);
  });
});

describe("what kind of source", () => {
  it("names the kinds the API sends and shows nothing for one it does not know", () => {
    expect(sourceType("law")).toBe("Law");
    expect(sourceType("ordinance")).toBe("Ordinance");
    expect(sourceType("web_page")).toBe("Migrationsverket guidance");
    expect(sourceType("position_paper")).toBe("Migrationsverket legal position");
    expect(sourceType("ruling")).toBe("Court ruling");
    for (const missing of ["", "something_new", undefined, null]) expect(sourceType(missing)).toBeNull();
  });
  it("keeps a ruling's date line as the server wrote it, with the date as people read one", () => {
    expect(datesLine({ authority: "ruling", dates: "Migration Court of Appeal ruling, decided on 2024-10-22" }))
      .toBe("Migration Court of Appeal ruling, decided on 22 October 2024"); // the court stays named
    expect(datesLine({ authority: "ruling", dates: "" })).toBe("");
    expect(datesLine({ authority: "ruling", dates: undefined as unknown as string })).toBe("");
    expect(datesLine({ authority: "law", dates: "decided on 2024-10-22" })).toBe("decided on 2024-10-22"); // only a ruling's
  });
  it("is not fooled by a kind named like something every object has", () => {
    for (const odd of ["constructor", "toString", "__proto__"]) {
      expect(sourceType(odd)).toBeNull();
      expect(sourceCaption(odd)).toBe("From a source");
    }
    expect(sourceCaption("web_page")).toBe("From Migrationsverket's guidance"); // the name keeps its capital
    expect(sourceCaption("ruling")).toBe("From a court ruling");
    expect(sourceLanguage(undefined)).toBe("sv"); // a saved citation without an id does not break the page
    expect(sourceLanguage("web:en/x")).toBe("en");
  });
  it("says what a ruling is without calling it outdated", () => {
    expect(RULING_NOTE).toContain("may depend on later legal changes");
    expect(RULING_NOTE).not.toMatch(/obsolete|outdated|no longer|current law/i);
  });
});

describe("the quotation beside the conclusion", () => {
  const base = { credits: [], as_of: "2026-11-25", notice: "n", understood_as: null, situation: {} };
  const s1 = { ...cite("S1"), quote: "" };
  const s2 = { ...cite("S2"), quote: "andra citatet" };
  const s3 = { ...cite("S3"), quote: "tredje citatet" };
  const pick = (kind: AskResponse["kind"], text: string, citations: Citation[], lead = true) =>
    previewQuote({ ...base, kind, text, citations }, blocks(text, citations), lead);
  it("is one the server sent, from the first source the conclusion cites that came with one", () => {
    expect(pick("answered", "Yes [S1][S3].\n\nMore [S2].", [s1, s2, s3])?.marker).toBe("S3");
    expect(pick("answered", "Yes [S3], and [S2].\n\nMore.", [s1, s2, s3])?.marker).toBe("S3"); // the one cited first
  });
  it("never puts a quotation from elsewhere in the answer under the conclusion", () => {
    // The conclusion's own source came without a quotation; S2's belongs to a later paragraph.
    expect(pick("not_settled", "No [S1].\n\nThe older wording said otherwise [S2].", [s1, s2, s3])).toBeNull();
    expect(pick("answered", "Yes.\n\nMore [S2].", [s2])).toBeNull(); // a conclusion that cites nothing
  });
  it("after an answer with no conclusion block, is the first there is", () => {
    expect(pick("answered", "One paragraph [S1], see [S2].", [s1, s2, s3], false)?.marker).toBe("S2");
    expect(pick("answered", "One paragraph.", [s1, s3], false)?.marker).toBe("S3");
  });
  it("is nothing when the answer came with no quotation, or is not an answer", () => {
    expect(pick("answered", "Yes [S1].\n\nMore.", [s1])).toBeNull();
    expect(pick("answered", "Yes.\n\nMore.", [], false)).toBeNull();
    expect(pick("answered", "Yes [S1].", [{ ...s1, quote: "   " }], false)).toBeNull();
    expect(pick("follow_up", "Which permit? [S2]", [s2], false)).toBeNull();
    expect(pick("out_of_scope", "Not covered.", [s2], false)).toBeNull();
  });
  it("labels the conclusion by what it is", () => {
    expect(LEAD_LABEL.answered).toBe("Short answer");
    expect(LEAD_LABEL.not_settled).toBe("What the sources say");
    expect(LEAD_LABEL.follow_up).toBeUndefined();
  });
});
