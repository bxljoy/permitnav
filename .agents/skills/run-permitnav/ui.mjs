// Drives the UI in headless Chrome over its debugging protocol. Node 22+, no packages.
// Reads one command per line from stdin (see SKILL.md) and stops at the first that fails.
import { spawn } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { join, resolve } from "node:path";

// The run folder as driver.py works it out, and the port and access token of its last `up`.
const ROOT = resolve(import.meta.dirname, "../../..");
const checkout = createHash("sha256").update(ROOT).digest("hex").slice(0, 10);
const RUN = resolve(process.env.PERMITNAV_RUN_DIR || join(homedir(), ".cache/permitnav-run", checkout));
const STATE = join(RUN, "running.json");
if (!existsSync(STATE)) throw new Error("nothing is running for this checkout; run driver.py up first");
const { api, secret } = JSON.parse(readFileSync(STATE, "utf8"));
const SITE = `http://127.0.0.1:${api}`;
const SHOTS = join(RUN, "shots");
const CHROME = [
  process.env.CHROME,
  "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
  "/usr/bin/google-chrome",
  "/usr/bin/chromium",
].find((path) => path && existsSync(path));
if (!CHROME) throw new Error("no Chrome found; set CHROME to its path");

const sleep = (ms) => new Promise((done) => setTimeout(done, ms));
async function until(what, check, ms = 15000) {
  for (const end = Date.now() + ms; Date.now() < end; await sleep(100)) {
    const got = await check();
    if (got) return got;
  }
  throw new Error(`not seen in ${ms / 1000} s: ${what}`);
}

const profile = mkdtempSync(join(tmpdir(), "permitnav-chrome-")); // never the person's own
const chrome = spawn(CHROME, [
  "--headless=new", "--remote-debugging-port=0", `--user-data-dir=${profile}`,
  "--no-first-run", "--no-default-browser-check", "--window-size=1280,900", "about:blank",
], { stdio: "ignore" });
const gone = new Promise((done) => chrome.once("exit", done));

let socket, last = 0;
const waiting = new Map(), errors = [];
let closed = false;
/** One call to the page. It ends: with a reply, after `ms`, or when the connection closes. */
function send(method, params = {}, ms = 30000) {
  return new Promise((ok, fail) => {
    if (closed) throw new Error("the connection to Chrome is closed");
    const id = ++last;
    const late = setTimeout(() => settle(id, new Error(`no reply from the page in ${ms / 1000} s`)), ms);
    waiting.set(id, { ok, fail, late });
    socket.send(JSON.stringify({ id, method, params }));
  });
}
function settle(id, error, result) {
  const call = waiting.get(id);
  if (!call) return; // it had timed out
  waiting.delete(id);
  clearTimeout(call.late);
  error ? call.fail(error) : call.ok(result);
}
async function evaluate(expression) {
  const { result, exceptionDetails } = await send("Runtime.evaluate", {
    expression, awaitPromise: true, returnByValue: true,
  });
  if (exceptionDetails) throw new Error(exceptionDetails.exception?.description ?? exceptionDetails.text);
  return result.value;
}
// `text=Ask` finds the smallest visible element with exactly that text or label (else one
// that contains it); anything else is a CSS selector.
const find = (target) => `(() => {
  const target = ${JSON.stringify(target)};
  const seen = (e) => e.getClientRects().length > 0;
  if (!target.startsWith("text=")) return [...document.querySelectorAll(target)].find(seen);
  const want = target.slice(5);
  const all = [...document.querySelectorAll("body *")].filter(seen).reverse();
  const said = (e) => [e.innerText?.trim(), e.getAttribute("aria-label")];
  return all.find((e) => said(e).includes(want)) ?? all.find((e) => said(e).some((s) => s?.includes(want)));
})()`;
const wait = (target) => until(target, () => evaluate(`!!${find(target)}`));

const commands = {
  goto: async (path) => {
    await send("Page.navigate", { url: new URL(path || "/", SITE).href });
    await until("the page", () => evaluate(`document.readyState === "complete" && !!document.querySelector("#root > *")`));
  },
  wait,
  gone: (target) => until(`${target} gone`, async () => !(await evaluate(`!!${find(target)}`))),
  click: async (target) => {
    await wait(target);
    const at = await evaluate(`(() => { const e = ${find(target)}; e.scrollIntoView({ block: "center", behavior: "instant" });
      const r = e.getBoundingClientRect(); return { x: r.x + r.width / 2, y: r.y + r.height / 2 }; })()`);
    for (const type of ["mousePressed", "mouseReleased"])
      await send("Input.dispatchMouseEvent", { type, ...at, button: "left", clickCount: 1 });
  },
  type: (text) => send("Input.insertText", { text }), // into what has the focus, as a paste
  press: async (key) => {
    const code = { Enter: 13, Escape: 27, Tab: 9 }[key];
    if (!code) throw new Error(`no such key: ${key}`);
    const at = { key, code: key, windowsVirtualKeyCode: code };
    await send("Input.dispatchKeyEvent", { type: "keyDown", ...at, ...(key === "Enter" && { text: "\r" }) });
    await send("Input.dispatchKeyEvent", { type: "keyUp", ...at });
  },
  login: async () => {
    await commands.goto("/");
    await commands.click("#token");
    await commands.type(secret);
    await commands.press("Enter");
    await wait(`textarea[aria-label="Your question"]`);
  },
  ask: async (question) => {
    const answers = `document.querySelectorAll(".answer-text").length`;
    const before = await evaluate(answers);
    await commands.click(`textarea[aria-label="Your question"]`);
    // A question that failed is put back in the box: replaced, not added to.
    await evaluate(`${find(`textarea[aria-label="Your question"]`)}.select()`);
    await commands.type(question);
    await commands.press("Enter");
    await until("an answer", async () => {
      if ((await evaluate(answers)) > before) return true;
      const alert = await evaluate(`${find("[role=alert]")}?.innerText`);
      if (alert) throw new Error(`the page says: ${alert}`);
    });
  },
  size: (size) => {
    const [width, height] = size.split("x").map(Number);
    return send("Emulation.setDeviceMetricsOverride", { width, height, deviceScaleFactor: 1, mobile: width < 600 });
  },
  dark: () => send("Emulation.setEmulatedMedia", { features: [{ name: "prefers-color-scheme", value: "dark" }] }),
  text: async (target) => console.log(await evaluate(`${find(target || "body")}?.innerText ?? "(nothing)"`)),
  eval: async (code) => console.log(JSON.stringify(await evaluate(code))),
  shot: async (name) => {
    await sleep(300); // transitions
    const { data } = await send("Page.captureScreenshot", { format: "png" }, 10000);
    mkdirSync(SHOTS, { recursive: true });
    const file = resolve(SHOTS, `${name || "shot"}.png`);
    writeFileSync(file, Buffer.from(data, "base64"));
    console.log(`shot: ${file}`);
  },
};

try {
  const ports = join(profile, "DevToolsActivePort");
  const port = await until("Chrome", () => existsSync(ports) && readFileSync(ports, "utf8").split("\n")[0]);
  const page = await until("a tab", async () =>
    (await (await fetch(`http://127.0.0.1:${port}/json`)).json()).find((t) => t.type === "page"));
  socket = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((ok, fail) => { socket.onopen = ok; socket.onerror = fail; });
  socket.onmessage = ({ data }) => {
    const { id, result, error, method, params } = JSON.parse(data);
    if (id) {
      settle(id, error && new Error(error.message), result);
    } else if (method === "Runtime.exceptionThrown") {
      errors.push(params.exceptionDetails.exception?.description ?? params.exceptionDetails.text);
    } else if (method === "Log.entryAdded" && params.entry.level === "error") {
      errors.push(`${params.entry.text} ${params.entry.url ?? ""}`);
    }
  };
  socket.onclose = () => {
    closed = true;
    for (const id of [...waiting.keys()]) settle(id, new Error("the connection to Chrome closed"));
  };
  for (const domain of ["Page", "Runtime", "Log"]) await send(`${domain}.enable`);
  for (const line of readFileSync(0, "utf8").split("\n").map((l) => l.trim())) {
    if (!line || line.startsWith("#")) continue;
    const [, name, rest] = line.match(/^(\S+)\s*(.*)$/);
    if (!Object.hasOwn(commands, name)) throw new Error(`no such command: ${name}`);
    try {
      await commands[name](rest);
    } catch (error) {
      await commands.shot("failed").catch(() => {}); // the page may be gone; the first error counts
      throw new Error(`${line}: ${error.message}`);
    }
  }
} catch (error) {
  console.error(`failed: ${error.message}`);
  process.exitCode = 1;
} finally {
  for (const error of errors) console.error(`browser error: ${error}`);
  socket?.close();
  chrome.kill();
  const stuck = setTimeout(() => chrome.kill("SIGKILL"), 5000);
  await gone;
  clearTimeout(stuck);
  rmSync(profile, { recursive: true, force: true, maxRetries: 5, retryDelay: 100 });
}
