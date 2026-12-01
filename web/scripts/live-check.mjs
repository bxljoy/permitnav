// A check of the deployed page in a real browser: sign in, ask questions, and look at what
// a person is shown, at desktop width and as a phone. Headless Chrome over the DevTools
// protocol; no dependency beyond Node 22+ and a local Chrome.
//
//   PN_ADMIN_TOKEN=$(gcloud auth print-access-token) PN_PROJECT=<Google Cloud project> \
//   PN_OUT=<folder for screenshots> node web/scripts/live-check.mjs [question ...]
//
// On a site with accounts it signs in as a throwaway account at an example.org address,
// made for the run with the sign-in service's admin API (the link is never mailed) and
// deleted again at the end, through the page's own "delete my account". On a site without
// accounts, PN_TOKEN=<access token> instead.
//
// It asks real questions (a model call each) and they count in the site's statistics, so
// run it after a change to the page, not on a schedule. It never saves a report or a rating.
// Credentials are read from the environment and never printed. Screenshots hold the
// questions asked and their answers: keep PN_OUT out of the repository.
import { spawn } from "node:child_process";
import { writeFileSync } from "node:fs";
const TOKEN = process.env.PN_TOKEN, OUT = process.env.PN_OUT;
const ADMIN = process.env.PN_ADMIN_TOKEN, PROJECT = process.env.PN_PROJECT;
const EMAIL = `permitnav-live-check-${Math.random().toString(16).slice(2, 10)}@example.org`;
const SITE = process.env.PN_SITE ?? "https://permitnav.pixel-evolve.com/";
const CHROME = process.env.CHROME ?? "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
if (!OUT || !(TOKEN || (ADMIN && PROJECT))) {
  console.error("set PN_OUT (a folder for screenshots), and PN_ADMIN_TOKEN with PN_PROJECT (a site with accounts) or PN_TOKEN (a site without)");
  process.exit(2);
}
/** A sign-in link for the throwaway address, made by the admin API and not mailed. */
async function signInCode() {
  const reply = await fetch(`https://identitytoolkit.googleapis.com/v1/projects/${PROJECT}/accounts:sendOobCode`, {
    method: "POST",
    headers: { Authorization: `Bearer ${ADMIN}`, "x-goog-user-project": PROJECT, "Content-Type": "application/json" },
    body: JSON.stringify({ requestType: "EMAIL_SIGNIN", email: EMAIL, continueUrl: new URL("/auth/email/finish", SITE).href, canHandleCodeInApp: true, returnOobLink: true }),
  });
  const made = await reply.json();
  if (!made.oobLink) throw new Error(`no sign-in link (HTTP ${reply.status})`);
  return new URL(made.oobLink).searchParams.get("oobCode");
}
const chrome = spawn(CHROME, ["--headless=new", "--remote-debugging-port=9333", `--user-data-dir=${OUT}/profile`, "--window-size=1280,900", "about:blank"], { stdio: "ignore" });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let ws, id = 0; const waiting = new Map();
async function connect() {
  for (let i = 0; i < 40; i++) {
    try {
      const pages = await (await fetch("http://127.0.0.1:9333/json")).json();
      const page = pages.find((p) => p.type === "page");
      ws = new WebSocket(page.webSocketDebuggerUrl);
      await new Promise((ok, no) => { ws.onopen = ok; ws.onerror = no; });
      ws.onmessage = (m) => { const d = JSON.parse(m.data); if (d.id && waiting.has(d.id)) { waiting.get(d.id)(d); waiting.delete(d.id); } };
      return;
    } catch { await sleep(250); }
  }
  throw new Error("no browser");
}
const send = (method, params = {}) => new Promise((ok) => { const n = ++id; waiting.set(n, (d) => ok(d.result ?? d)); ws.send(JSON.stringify({ id: n, method, params })); });
const js = async (expression) => (await send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true })).result?.value;
const shot = async (name) => { const r = await send("Page.captureScreenshot", { format: "png", captureBeyondViewport: false }); writeFileSync(`${OUT}/${name}.png`, Buffer.from(r.data, "base64")); };
const until = async (expr, ms = 150000) => { const end = Date.now() + ms; while (Date.now() < end) { if (await js(expr)) return true; await sleep(500); } return false; };
const results = []; const check = (name, ok, detail = "") => { results.push([name, !!ok, detail]); };

await connect();
await send("Page.enable"); await send("Runtime.enable");
await send("Browser.grantPermissions", { origin: SITE, permissions: ["clipboardReadWrite", "clipboardSanitizedWrite"] });
let signedIn, made = false; // made: the throwaway account exists and must be deleted
/** The throwaway account goes again, with everything it asked; whatever else happened. */
async function cleanUp() {
  if (!made) return;
  made = false;
  const gone = await js(`fetch('/account/delete', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({confirm: ${JSON.stringify(EMAIL)}})}).then(r => r.status)`).catch(() => null);
  check("the throwaway account is deleted", gone === 200, `status ${gone}`);
  if (gone !== 200) console.log(`FAIL the throwaway account ${EMAIL} was not deleted: delete it with \`permitnav users delete ${EMAIL}\``);
}
if (TOKEN) {
  // A site without accounts: the token is put where the page keeps one, before the page
  // loads, so the browser goes straight in. It is never typed into the page.
  await send("Page.addScriptToEvaluateOnNewDocument", { source: `localStorage.setItem("permitnav.token", ${JSON.stringify(TOKEN)})` });
  await send("Page.navigate", { url: SITE });
  signedIn = await until(`!!document.querySelector('.composer textarea')`, 20000);
} else {
  // A site with accounts: the page's own sign-in, finished in this browser with the code.
  await send("Page.navigate", { url: SITE });
  await until(`!!document.querySelector('#email')`, 20000);
  const code = await signInCode();
  const status = await js(`fetch('/auth/email/finish', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({code: ${JSON.stringify(code)}, email: ${JSON.stringify(EMAIL)}})}).then(r => r.status)`);
  made = status === 200;
  check("the throwaway account signs in", status === 200, `status ${status}`);
  await send("Page.navigate", { url: SITE });
  signedIn = await until(`!!document.querySelector('.composer textarea')`, 20000);
}
check("signed in", signedIn);
if (!signedIn) {
  console.log("FAIL signed in: the token was not accepted, or the page did not load");
  await cleanUp();
  process.exit(1);
}
process.on("uncaughtException", async (error) => { console.log(`FAIL ${error.message}`); await cleanUp(); process.exit(1); });
process.on("unhandledRejection", async (error) => { console.log(`FAIL ${error}`); await cleanUp(); process.exit(1); });

async function ask(q) {
  const before = await js(`document.querySelectorAll('article.answer').length`);
  await js(`document.querySelector('.composer textarea').focus()`);
  await send("Input.insertText", { text: q });
  await sleep(200);
  await js(`document.querySelector('.send').click()`);
  const ok = await until(`document.querySelectorAll('article.answer').length > ${before}`);
  await sleep(600);
  return ok;
}
const last = `[...document.querySelectorAll('article.answer')].at(-1)`;
// One question for each kind of answer the page shows differently: usually answered, not
// confirmed, and a question back. Which kind comes back is the model's; the report says.
const DEFAULT = [
  "How long is the waiting time for a first work permit as a highly qualified worker, for a complete and for an incomplete application?",
  "I have a seasonal job offer in Sweden with a salary that meets the collective agreement, but the company is new and has little money. Can Migrationsverket refuse my seasonal work permit because it doubts the employer can pay?",
  "Can I change jobs?",
];
const asked = process.argv.slice(2).length ? process.argv.slice(2) : DEFAULT;
const QS = asked.map((q, n) => [`q${n + 1}`, q]);
/** What the server sent for each answer, as the page stored it (web/src/conversation.ts). */
const served = () => js(`JSON.parse(localStorage.getItem("permitnav.conversation.v1") ?? "[]").filter(t => t.role !== "user").map(t => ({ kind: t.response.kind, citations: t.response.citations.map(c => [c.marker, c.authority]) }))`);
const kinds = {};
for (const [name, q] of QS) {
  check(`answer arrived: ${name}`, await ask(q));
  const info = await js(`(() => { const a = ${last}; if (!a) return null; return {
    kind: [...a.classList].find(c => c.startsWith('kind-')), label: a.querySelector('.kind')?.textContent ?? '',
    conclusion: a.querySelector('.conclusion-label')?.textContent ?? '', note: a.querySelector('.conclusion-note')?.textContent ?? '',
    evidence: !!a.querySelector('.evidence'), evidenceIn: !!a.querySelector('.conclusion .evidence'),
    evidenceMarker: a.querySelector('.evidence .source-marker')?.textContent ?? '',
    leadMarkers: [...(a.querySelector('.conclusion p.lead')?.querySelectorAll('.marker') ?? [])].map(m => m.textContent),
    markers: a.querySelectorAll('.answer-text .marker').length, sources: [...a.querySelectorAll('.sources .source')].map(s => [s.querySelector('.source-marker').textContent, s.querySelector('.source-type')?.textContent ?? '', s.querySelector('.source-dates').textContent]),
    foot: !!a.querySelector('.answer-meta') && !!a.querySelector('.answer-actions'), chars: a.querySelector('.answer-text').textContent.length }; })()`);
  kinds[name] = info;
  await js(`${last}.scrollIntoView({block:'start'})`); await sleep(300); await shot(`desktop-${name}`);
}
const responses = await served();
for (const [name, i] of Object.entries(kinds)) {
  check(`${name}: kind ${i?.kind} ${i?.label ? '(' + i.label + ')' : ''}`, !!i?.kind, `conclusion="${i?.conclusion}" evidence=${i?.evidence} in-conclusion=${i?.evidenceIn} markers=${i?.markers} sources=${i?.sources.length}`);
  if (i?.evidenceIn) check(`${name}: quotation is from a source the conclusion cites`, i.leadMarkers.includes(i.evidenceMarker), `${i.evidenceMarker} in [${i.leadMarkers}]`);
  // The list shows the server's citations: the same markers, in the same order (they are
  // the markers the answer cites, so not S1, S2, S3), and a kind label for each kind known.
  const sent = responses[QS.findIndex((q) => q[0] === name)];
  const shown = (i?.sources ?? []).map((s) => s[0]);
  const wanted = (sent?.citations ?? []).map((c) => c[0]);
  check(`${name}: sources are the server's citations, in its order`, !!sent && JSON.stringify(shown) === JSON.stringify(wanted), `shown ${shown.join(" ")} | sent ${wanted.join(" ")}`);
  check(`${name}: the kind shown is the server's`, !!sent && i?.kind === `kind-${sent.kind}`, sent?.kind ?? "");
  const KNOWN = ["law", "ordinance", "web_page", "position_paper", "ruling"];
  check(`${name}: each source of a known kind is labelled`, (sent?.citations ?? []).every((c, n) => !KNOWN.includes(c[1]) || !!i.sources[n]?.[1]));
  check(`${name}: footer in two rows`, i?.foot);
}
// markers and the source panel, on an answer with a ruling if there is one
const pick = await js(`(() => { const as = [...document.querySelectorAll('article.answer')]; for (const a of as) { const r = [...a.querySelectorAll('.sources .source')].find(s => s.querySelector('.type-ruling')); if (r) { r.scrollIntoView({block:'center'}); r.click(); return r.querySelector('.source-marker').textContent; } } return null; })()`);
if (pick) {
  check("ruling panel opens from the source list", await until(`!!document.querySelector('.panel')`, 8000), pick);
  await until(`!!document.querySelector('.panel .full-text')`, 15000);
  const p = await js(`(() => { const p = document.querySelector('.panel'); return { type: p.querySelector('.source-type')?.textContent, dates: p.querySelector('.panel-dates').textContent, note: p.querySelector('.ruling-note')?.textContent ?? '', full: (p.querySelector('.full-text')?.textContent ?? '').length, marked: !!p.querySelector('.full-text mark'), quote: !!p.querySelector('blockquote') }; })()`);
  check("ruling panel: kind, date line, neutral note, full text", p.type === "Court ruling" && /decided on \d+ \w+ \d{4}/.test(p.dates) && p.note.includes("may depend on later legal changes") && p.full > 200, `${p.dates} | full text ${p.full} chars | passage marked ${p.marked}`);
  await shot("desktop-panel-ruling");
  await js(`document.querySelector('.panel-head .quiet').click()`);
  check("panel closes with Close", await until(`!document.querySelector('.panel')`, 5000));
} else check("an answer cited a ruling", false, "none did; ruling panel not exercised");
// a marker inside the text opens its own source
const viaMarker = await js(`(() => { const m = document.querySelector('article.answer .answer-text .marker'); m.scrollIntoView({block:'center'}); m.click(); return m.textContent; })()`);
check("a marker in the text opens its source", await until(`document.querySelector('.panel .source-marker')?.textContent === ${JSON.stringify(viaMarker)}`, 8000), viaMarker);
await until(`!!document.querySelector('.panel .full-text')`, 15000);
check("its full text loads", await js(`(document.querySelector('.panel .full-text')?.textContent ?? '').length > 50`));
await send("Input.dispatchKeyEvent", { type: "keyDown", key: "Escape", code: "Escape", windowsVirtualKeyCode: 27 });
check("panel closes with Escape", await until(`!document.querySelector('.panel')`, 5000));
// evidence link
const ev = await js(`(() => { const b = document.querySelector('article.answer .evidence button'); if (!b) return null; b.scrollIntoView({block:'center'}); const m = b.closest('.evidence').querySelector('.source-marker').textContent; b.click(); return m; })()`);
if (ev) { check("'See it in the source' opens that source", await until(`document.querySelector('.panel .source-marker')?.textContent === ${JSON.stringify(ev)}`, 8000), ev); await js(`document.querySelector('.panel-head .quiet').click()`); await sleep(300); }
else check("an answer showed a quotation", false, "none did; evidence link not exercised");
// copy and report on the first answer
await js(`(() => { const a = document.querySelector('article.answer'); a.querySelector('.answer-actions').scrollIntoView({block:'center'}); [...a.querySelectorAll('.answer-actions button')].find(b => b.textContent.includes('Copy')).click(); })()`);
check("Copy answer confirms", await until(`[...document.querySelector('article.answer').querySelectorAll('.answer-actions button')].some(b => b.textContent === 'Copied')`, 4000));
const copied = await js(`navigator.clipboard.readText().catch(() => '')`);
check("the copy holds the answer and its sources", copied.includes("Sources:") && copied.includes("Rules as of"), `${copied.length} chars`);
await js(`[...document.querySelector('article.answer').querySelectorAll('.answer-actions button')].find(b => b.textContent.includes('Report')).click()`);
check("Report a problem opens its form", await until(`!!document.querySelector('article.answer form.feedback')`, 4000));
await js(`[...document.querySelectorAll('form.feedback button')].find(b => /cancel/i.test(b.textContent))?.click()`);
check("the form closes on Cancel, nothing saved", await until(`!document.querySelector('form.feedback')`, 4000));

// phone
await send("Emulation.setDeviceMetricsOverride", { width: 390, height: 844, deviceScaleFactor: 2, mobile: true });
await send("Emulation.setTouchEmulationEnabled", { enabled: true });
await sleep(800);
const m = await js(`(() => { const d = document.documentElement; const a = document.querySelector('article.answer'); const mk = a.querySelector('.answer-text .marker'); const after = getComputedStyle(mk, '::after'); return { overflow: d.scrollWidth > d.clientWidth + 1, coarse: matchMedia('(pointer: coarse)').matches, afterContent: after.content, sourceRow: Math.round(a.querySelector('.sources .source').getBoundingClientRect().height), wide: [...document.querySelectorAll('.thread *')].filter(e => e.getBoundingClientRect().right > innerWidth + 1).length }; })()`);
check("phone: no sideways scroll, nothing wider than the screen", !m.overflow && m.wide === 0, `elements past the edge: ${m.wide}`);
check("phone: touch targets enlarged", m.coarse && m.afterContent !== "none" && m.sourceRow >= 44, `source row ${m.sourceRow}px`);
for (const [name] of QS) { const n = QS.findIndex((x) => x[0] === name); await js(`document.querySelectorAll('article.answer')[${n}].scrollIntoView({block:'start'})`); await sleep(300); await shot(`mobile-${name}`); }
if (pick) {
  await js(`(() => { for (const a of document.querySelectorAll('article.answer')) { const r = [...a.querySelectorAll('.sources .source')].find(s => s.querySelector('.type-ruling')); if (r) { r.click(); return; } } })()`);
  await until(`!!document.querySelector('.panel .full-text')`, 15000); await sleep(300);
  const b = await js(`(() => { const p = document.querySelector('.panel'), k = document.querySelector('.panel-back'); const r = k.getBoundingClientRect(); return { covers: Math.round(p.getBoundingClientRect().width) >= innerWidth - 1, shown: getComputedStyle(k).display !== 'none', inView: r.bottom <= innerHeight + 1 && r.top > 0, h: Math.round(k.querySelector('button').getBoundingClientRect().height) }; })()`);
  check("phone: the source covers the page with 'Back to the answer' in reach", b.covers && b.shown && b.inView && b.h >= 44, `button ${b.h}px`);
  await shot("mobile-panel-ruling");
  await js(`document.querySelector('.panel-back button').click()`);
  check("phone: 'Back to the answer' returns to the answer", await until(`!document.querySelector('.panel')`, 5000));
}
await cleanUp();
for (const [name, ok, detail] of results) console.log(`${ok ? "PASS" : "FAIL"}  ${name}${detail ? "  — " + detail : ""}`);
console.log(JSON.stringify(Object.fromEntries(Object.entries(kinds).map(([k, v]) => [k, { kind: v?.kind, conclusion: v?.conclusion, note: !!v?.note, chars: v?.chars }]))));
ws.close(); chrome.kill();
process.exit(results.every((r) => r[1]) ? 0 : 1);
