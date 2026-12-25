// A page for looking at the answer card and the source panel without the API: made-up
// answers in the shapes the server sends. Development only (preview.html is not built).
import { StrictMode, useState } from "react";
import { createRoot } from "react-dom/client";
import type { AskResponse, Citation, Source } from "./api";
import { Answer, Composer, FeedbackForm, FinishScreen, Sidebar, SignInScreen, SourcePanel } from "./App";
import "./styles.css";

const LAW: Citation = {
  marker: "S1", unit_id: "sfs:2005:716/6ckap/2§", heading: "Utlänningslag (2005:716), 6 c kap. Tillstånd för säsongsarbete, 2 §",
  url: "https://example.org/law", authority: "law", dates: "applies from 2026-06-01", version_id: 1,
  quote: "den lön som betalas till utlänningen motsvarar minst den lägsta lön som enligt svenska kollektivavtal eller praxis inom yrket eller branschen betalas vid heltidsarbete",
  translation: "the pay is at least the lowest pay for full-time work under Swedish collective agreements or practice in the occupation or industry",
};
const RULING: Citation = {
  marker: "S2", unit_id: "mig:2024:12", heading: "MIG 2024:12 (Migrationsöverdomstolen, avgjort 2024-10-22)",
  url: "https://example.org/ruling", authority: "ruling", dates: "Migration Court of Appeal ruling, decided on 2024-10-22", version_id: 2,
  quote: "Vid prövningen av en ansökan om tillstånd för säsongsarbete ska arbetsgivarens ekonomiska förmåga att anställa säsongsarbetare bedömas.",
  translation: "When an application for a seasonal work permit is examined, the employer's financial capacity to employ seasonal workers is to be assessed.",
};
const PAGE: Citation = {
  marker: "S3", unit_id: "web:en/you-want-to-apply/work/temporary-work-in-sweden/seasonal-workers#requirements",
  heading: "Apply for a permit for seasonal work in Sweden › Requirements for being granted a permit as a seasonal worker",
  url: "https://example.org/page", authority: "web_page", dates: "Migrationsverket's web page as seen on 2026-11-28", version_id: 3,
  quote: "", translation: "",
};
const PAPER: Citation = {
  marker: "S4", unit_id: "rs:RS/084/2021/3.1.1", heading: "RS/084/2021 Särskilda krav för att beviljas permanent uppehållstillstånd, 3.1.1",
  url: "https://example.org/paper", authority: "position_paper", dates: "Migrationsverket's legal position, this part applies from 2025-07-04", version_id: 4,
  quote: "", translation: "",
};
const TEXT =
  "Possibly. A Migration Court of Appeal ruling required the employer's financial capacity to be assessed for a seasonal work permit [S2], but it applied wording of the law that was replaced on 1 June 2026 [S1].\n\n" +
  "The current law says a permit for seasonal work shall be granted if the pay is at least the lowest pay for full-time work under Swedish collective agreements or practice [S1]. Migrationsverket's page lists the same salary requirement [S3].\n\n" +
  "**What the ruling said:** the employer's financial capacity to employ seasonal workers is to be assessed [S2].\n\n" +
  "The sources do not say whether that reasoning still applies under the new wording. That is for the case officer to assess.";
const base = { citations: [LAW, RULING, PAGE, PAPER], credits: ["Riksdagen", "Migrationsverket", "Domstolsverket"], as_of: "2026-11-29",
  notice: "n", understood_as: null, situation: {} };
const CASES: Record<string, AskResponse> = {
  answered: { ...base, kind: "answered", text: TEXT.replace("Possibly. A", "Yes, it can matter. A") },
  not_settled: { ...base, kind: "not_settled", text: TEXT },
  follow_up: { ...base, kind: "follow_up", citations: [LAW], text: "Which permit do you have today: a work permit, or a permit for seasonal work?\n\nIt decides which salary rule applies [S1]." },
  no_quote: { ...base, kind: "answered", text: TEXT, citations: [LAW, RULING, PAGE, PAPER].map((c) => ({ ...c, quote: "", translation: "" })) },
  long_lead: { ...base, kind: "answered", text: "Yes. " + "The salary condition for a seasonal permit is the lowest pay for full-time work under Swedish collective agreements or practice in the occupation or industry, and the ordinary work permit's rule on the median salary does not apply to it [S1]. ".repeat(2) + "\n\nMigrationsverket's page says the same [S3]." },
};
const FULL: Record<number, string> = {
  1: "Ett tillstånd för säsongsarbete ska beviljas om\n\n1. den lön som betalas till utlänningen motsvarar minst den lägsta lön som enligt svenska kollektivavtal eller praxis inom yrket eller branschen betalas vid heltidsarbete,\n\n2. lönen, försäkringsskyddet och övriga anställningsvillkor inte är sämre än de villkor som följer av svenska kollektivavtal eller praxis inom yrket eller branschen.",
  2: "Sammanfattning: Vid prövningen av en ansökan om tillstånd för säsongsarbete ska arbetsgivarens ekonomiska förmåga att anställa säsongsarbetare bedömas.\n\nLagrum: 6 c kap. 2 § första stycket 1 utlänningslagen (2005:716)\n\n" + "CM ansökte om uppehålls- och arbetstillstånd för säsongsarbete i Sverige. Migrationsverket avslog ansökan. ".repeat(8),
  3: "You must have a salary that is at least on par with the minimum compensation for full-time work in accordance with Swedish collective agreements.",
  4: "Det är enbart inkomster från utlänningens anställning eller näringsverksamhet som kan tillgodoräknas.",
};
// The panel asks the API for a source's full text: answered here.
const realFetch = window.fetch.bind(window);
window.fetch = async (input, init) => {
  if (!String(input instanceof Request ? input.url : input).endsWith("/source")) return realFetch(input, init);
  const id = Number(JSON.parse(String(init?.body ?? "{}")).version_id);
  const c = [LAW, RULING, PAGE, PAPER].find((x) => x.version_id === id);
  if (!c) return new Response("{}", { status: 404 });
  const body: Source = { unit_id: c.unit_id, heading: c.heading, authority: c.authority, url: c.url, dates: c.dates, text: FULL[id] };
  return new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
};

const params = new URLSearchParams(location.search);
// An account's list as the sidebar shows it, for ?kept=1 (add &side=open for a phone's drawer).
const LIST = [
  { id: "a", title: "Can Migrationsverket refuse my seasonal work permit because it doubts that my employer can pay my salary?", updated_at: "2026-11-30T10:00:00" },
  { id: "b", title: "Vilket lönekrav gäller för arbetstillstånd?", updated_at: "2026-11-30T08:12:00" },
  { id: "c", title: "Can I change employer while my extension is being processed?", updated_at: "2026-11-29T17:40:00" },
  { id: "d", title: "How long is the waiting time for a first work permit?", updated_at: "2026-11-26T09:00:00" },
  { id: "e", title: "EU Blue Card: what salary threshold applies in 2026?", updated_at: "2026-11-25T14:30:00" },
  { id: "f", title: "Kan min sambo få uppehållstillstånd?", updated_at: "2026-10-02T11:00:00" },
];
const nothing = async () => {};

function Preview() {
  const screen = params.get("screen");
  if (screen === "sign-in") {
    return <SignInScreen config={{ enabled: true, google: params.get("google") !== "0", registration: params.get("closed") ? "closed" : "open", conversations: params.get("kept") !== "0", daily_questions: params.get("daily") === "0" ? undefined : Number(params.get("daily") ?? 30), operator: params.get("operator") === "0" ? undefined : { name: "Example AB (Swedish organisation number 000000-0000)" } }} message={params.get("message")} sent={params.get("sent")} />;
  }
  if (screen === "finish") return <FinishScreen code="preview-code" onSignedIn={() => {}} onGiveUp={() => {}} />;
  const response = CASES[params.get("case") ?? "answered"] ?? CASES.answered;
  const kept = params.get("kept") === "1"; // as in an account that keeps conversations
  const [rated, setRated] = useState<"helpful" | "not_helpful">();
  const [open, setOpen] = useState<Citation | null>(response.citations.find((c) => c.marker === params.get("panel")) ?? null);
  return (
    <div className={["app", open ? "with-panel" : "", kept ? "kept" : "", params.get("side") === "open" ? "drawer-open" : params.get("side") === "closed" ? "side-closed" : ""].filter(Boolean).join(" ")}>
      {kept && (
        <>
          <Sidebar list={LIST} current={LIST[0].id} answering={false} opening={false} deleting={false} email="you@example.org" hasReports={false}
            onShow={() => {}} onNew={() => {}} onDelete={async () => null} onSignOut={() => {}} now={new Date("2026-11-30T12:00:00")} />
          <div className="scrim" aria-hidden="true" />
        </>
      )}
      <header className="bar">
        <div className="brand">
          {kept && (
            <button type="button" className="quiet side-toggle" aria-label="Conversations">
              <svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" aria-hidden="true">
                <path d="M4 6h16M4 12h16M4 18h16" />
              </svg>
            </button>
          )}
          <span className="mark" aria-hidden="true">P</span>
          <span>PermitNav</span>
        </div>
        {kept && (
          <div className="bar-actions">
            <button type="button" className="quiet new-here" aria-label="New conversation">
              <span className="wide-only">New conversation</span>
              <span className="narrow-only">New</span>
            </button>
          </div>
        )}
      </header>
      <main className="thread">
        {kept && (
          <p className="ai-notice kept">
            Your questions and the answers are saved to your account, so you can come back to them. You can delete a
            conversation at any time.
          </p>
        )}
        <div className="question">
          <p>Can Migrationsverket refuse my seasonal work permit because it doubts that my employer can pay my salary?</p>
        </div>
        <Answer response={response} at="2026-11-29T10:00:00Z" question="Q?" kept={kept} unsaved={params.get("unsaved") === "1"} rated={rated} onRate={async (helpful) => setRated(helpful ? "helpful" : "not_helpful")} onReport={nothing} onWithdraw={nothing}
          onDiscard={nothing} onSignedOut={() => {}} onOpen={setOpen} active={open ?? undefined} />
        {params.get("report") === "1" && (
          <FeedbackForm question="Can Migrationsverket refuse my seasonal work permit?" response={response} kept={kept} onSave={async () => {}}
            onDiscard={async () => {}} onDone={() => {}} onSignedOut={() => {}} />
        )}
      </main>
      <Composer disabled={false} onSend={() => {}} asOf="" onAsOf={() => {}} restore={null} onRestored={() => {}} />
      {open && <SourcePanel key={open.marker} token="preview" citation={open} onClose={() => setOpen(null)} onSignedOut={() => {}} />}
    </div>
  );
}

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <Preview />
  </StrictMode>,
);
