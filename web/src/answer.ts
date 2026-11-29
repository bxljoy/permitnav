// Turning an answer's text into blocks with clickable source markers, and into plain text to copy.

import type { AskResponse, Citation, Kind } from "./api";

export type Inline =
  | { type: "text"; text: string }
  | { type: "strong"; text: string }
  | { type: "marker"; marker: string };
export type Block = { type: "paragraph"; parts: Inline[] } | { type: "list"; items: Inline[][] };

const MARKER = /\[(S\d+)\]/g;
const STRONG = /\*\*(.+?)\*\*/g;

/** Plain text with the model's **bold** marked up; stray asterisk pairs are dropped. */
function emphasis(text: string): Inline[] {
  const parts: Inline[] = [];
  let last = 0;
  for (const match of text.matchAll(STRONG)) {
    const at = match.index ?? 0;
    if (at > last) parts.push({ type: "text", text: text.slice(last, at) });
    parts.push({ type: "strong", text: match[1] });
    last = at + match[0].length;
  }
  if (last < text.length) parts.push({ type: "text", text: text.slice(last).replace(/\*\*/g, "") });
  return parts;
}
const BULLET = /^\s*(?:[-•*]|\d+[.)])\s+/;

/** Text with [S1]-style markers split out; a marker without a citation stays as text. */
export function inline(text: string, known: Set<string>): Inline[] {
  const parts: Inline[] = [];
  let last = 0;
  for (const match of text.matchAll(MARKER)) {
    const at = match.index ?? 0;
    if (!known.has(match[1])) continue;
    if (at > last) parts.push(...emphasis(text.slice(last, at)));
    parts.push({ type: "marker", marker: match[1] });
    last = at + match[0].length;
  }
  if (last < text.length) parts.push(...emphasis(text.slice(last)));
  return parts;
}

/** Paragraphs (blank lines) and bullet lists ("- ", "1. ") of an answer. */
export function blocks(text: string, citations: Citation[]): Block[] {
  const known = new Set(citations.map((c) => c.marker));
  const out: Block[] = [];
  for (const chunk of text.split(/\n\s*\n/)) {
    // Runs of bullet lines become lists, runs of other lines paragraphs: an intro line
    // straight before its bullets ("You need:\n- …") is both.
    let run: string[] = [];
    let bullets = false;
    const flush = () => {
      if (!run.length) return;
      if (bullets) out.push({ type: "list", items: run.map((l) => inline(l.replace(BULLET, ""), known)) });
      else out.push({ type: "paragraph", parts: inline(run.join(" "), known) });
      run = [];
    };
    for (const line of chunk.split("\n").filter((l) => l.trim())) {
      const isBullet = BULLET.test(line);
      if (run.length && isBullet !== bullets) flush();
      bullets = isBullet;
      run.push(line);
    }
    flush();
  }
  return out;
}

export const KIND_LABEL: Record<Kind, string | null> = {
  answered: null,
  follow_up: "A question back",
  // About what PermitNav found, not about the law: the rules may leave it to the individual
  // case, or the search may have missed the rule that decides it.
  not_settled: "Answer not confirmed",
  out_of_scope: "Outside what PermitNav covers",
  failed: "No answer",
};

/** A sentence under the label, for a kind whose label needs explaining. */
export const KIND_NOTE: Partial<Record<Kind, string>> = {
  not_settled:
    "PermitNav couldn't confirm a definite answer from the sources it found. The information below may still help, but please verify it with Migrationsverket before relying on it.",
};

/** The answer with its sources and dates, for copying or saving. */
export function asPlainText(response: AskResponse, answeredAt: string): string {
  const lines: string[] = [];
  const note = KIND_NOTE[response.kind];
  if (note) lines.push(`${KIND_LABEL[response.kind]}: ${note}`, ""); // the caveat travels with a copy
  lines.push(response.text.trim().replace(/\*\*/g, ""), ""); // bold labels: plain text has none
  if (response.citations.length) {
    lines.push("Sources:");
    for (const c of response.citations) {
      lines.push(`[${c.marker}] ${c.heading} (${c.dates}) ${c.url}`);
      if (c.quote) lines.push(`    "${c.quote}"`);
    }
    lines.push("");
  }
  lines.push(`Rules as of ${response.as_of}; answered ${answeredAt.slice(0, 10)} by PermitNav.`);
  lines.push(response.notice);
  return lines.join("\n");
}

/** "2026-05-01" -> "1 May 2026": how people read a date; the ISO form stays in the API. */
export function readableDate(iso: string): string {
  const [y, m, d] = iso.split("-").map(Number);
  if (!y || !m || !d) return iso;
  return new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "long", year: "numeric", timeZone: "UTC" })
    .format(new Date(Date.UTC(y, m - 1, d)));
}

/** The cited quote inside a source's full text, as [before, quote, after], whatever the line
 * breaks, spacing and letter case (the server accepts quotes on the same terms); null when it
 * is not there, or is there more than once: marking the first of several could show a passage
 * the answer did not rely on. */
export function locateQuote(text: string, quote: string): [string, string, string] | null {
  const words = quote.trim().split(/\s+/).filter(Boolean);
  if (!words.length) return null;
  const escaped = words.map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, "\\$&"));
  const matches = [...text.matchAll(new RegExp(escaped.join("\\s+"), "giu"))];
  if (matches.length !== 1) return null;
  const [match] = matches;
  const at = match.index ?? 0;
  return [text.slice(0, at), match[0], text.slice(at + match[0].length)];
}

/** The longest first paragraph still set off as the conclusion. The answer model is asked
 * for 350 characters (the eval's LEAD_MAX_CHARS); a conclusion that ran over is still the
 * conclusion, and is shown whole either way. */
export const LEAD_SHOWN_MAX_CHARS = 700;

/** What stands above the conclusion. For an answer PermitNav could not confirm it must not
 * read as a settled outcome. */
export const LEAD_LABEL: Partial<Record<Kind, string>> = {
  answered: "Short answer",
  not_settled: "What the sources say",
};

/** Under the label of a conclusion PermitNav could not confirm, inside the block itself, so
 * that the summary is never read as a definite answer even when the note above has scrolled
 * out of view. */
export const LEAD_NOTE: Partial<Record<Kind, string>> = {
  not_settled: "A summary of what the sources say. It is not a confirmed answer for your situation.",
};

/** What kind of source this is, in words (the API's `authority`); null when the API gave
 * none or one this page does not know, and then nothing is shown. */
export function sourceType(authority: string | null | undefined): string | null {
  const key = authority ?? "";
  return Object.hasOwn(SOURCE_TYPE, key) ? SOURCE_TYPE[key] : null;
}

/** How a quotation's source is named above it ("From the law S1"). */
export function sourceCaption(authority: string | null | undefined): string {
  const key = authority ?? "";
  return Object.hasOwn(SOURCE_CAPTION, key) ? SOURCE_CAPTION[key] : "From a source";
}
const SOURCE_CAPTION: Record<string, string> = {
  law: "From the law",
  ordinance: "From the ordinance",
  web_page: "From Migrationsverket's guidance",
  position_paper: "From Migrationsverket's legal position",
  ruling: "From a court ruling",
};
const SOURCE_TYPE: Record<string, string> = {
  law: "Law",
  ordinance: "Ordinance",
  web_page: "Migrationsverket guidance",
  position_paper: "Migrationsverket legal position",
  ruling: "Court ruling",
};

/** Shown with every court ruling. It says what a ruling is, not that this one is outdated. */
export const RULING_NOTE =
  "This ruling reflects the law and circumstances considered in that case. Its relevance to your situation may depend on later legal changes.";

/** A citation's date line as the server wrote it, with a ruling's decision date the way
 * people read a date ("Migration Court of Appeal ruling, decided on 22 October 2024"): the
 * court stays named. "" when the server sent none. */
export function datesLine(citation: Pick<Citation, "authority" | "dates">): string {
  const dates = citation.dates ?? "";
  if (citation.authority !== "ruling") return dates;
  return dates.replace(/decided on (\d{4}-\d{2}-\d{2})/, (_, day: string) => `decided on ${readableDate(day)}`);
}

/** The quotation to show with the answer: one the server sent (it sends only quotations it
 * found word for word in the source). Inside a conclusion block (`lead`) only one from a
 * source the conclusion itself cites, the first it cites that came with one: a quotation
 * from elsewhere in the answer could read as evidence for a conclusion it does not support.
 * Without a conclusion block it stands after the whole text, and is then the first there
 * is. Never made up here; null when there is none to show. */
export function previewQuote(response: AskResponse, parsed: Block[], lead: boolean): Citation | null {
  if (response.kind !== "answered" && response.kind !== "not_settled") return null;
  const quoted = response.citations.filter((c) => (c.quote ?? "").trim());
  if (!quoted.length) return null;
  const first = parsed[0];
  // In the order the conclusion cites them: its first source that came with a quotation.
  const inLead = first?.type === "paragraph" ? first.parts.flatMap((p) => (p.type === "marker" ? [p.marker] : [])) : [];
  for (const marker of inLead) {
    const cited = quoted.find((c) => c.marker === marker);
    if (cited) return cited;
  }
  return lead ? null : quoted[0];
}

/** The language of a source's own words, for the browser and screen readers. */
export function sourceLanguage(unitId: string | null | undefined): "en" | "sv" {
  return (unitId ?? "").startsWith("web:en") ? "en" : "sv";
}

/** Whether an answer opens with a conclusion worth setting off: a first paragraph of up to
 * LEAD_SHOWN_MAX_CHARS with details after it (the maintainer's decision, 2026-11-29: a
 * conclusion somewhat longer than asked for is still set off). A longer opening, a single
 * paragraph, or an intro line before a list keeps the plain look. */
export function hasLead(kind: Kind, parsed: Block[]): boolean {
  if (kind !== "answered" && kind !== "not_settled") return false;
  const [first, second] = parsed;
  if (!first || !second || first.type !== "paragraph" || second.type === "list") return false;
  const length = first.parts.reduce((n, p) => n + (p.type === "marker" ? p.marker.length + 2 : p.text.length), 0);
  return length <= LEAD_SHOWN_MAX_CHARS;
}
