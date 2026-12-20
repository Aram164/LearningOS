import fs from "node:fs";
import Module from "node:module";
import vm from "node:vm";

const [, , bundlePath, mode = "spawn"] = process.argv;
if (!bundlePath) {
  console.error("usage: run_patched_adapter.mjs <main.js> [spawn|stream|host|view|session|stop]");
  process.exit(2);
}

const source = fs.readFileSync(bundlePath, "utf8");
const mod = { exports: {} };
const req = Module.createRequire(import.meta.url);
const obsidianProxy = new Proxy(
  {},
  {
    get(_target, prop) {
      if (prop === "__esModule") {
        return false;
      }
      return class {};
    },
  },
);
const stubRequire = (id) => (id === "obsidian" ? obsidianProxy : req(id));

let copied;
vm.runInNewContext(
  `${source}\nmodule.exports = { GenericCliAdapter, SessionManager, ChatView };`,
  {
    module: mod,
    exports: mod.exports,
    require: stubRequire,
    process,
    Buffer,
    console,
    setTimeout,
    clearTimeout,
    setInterval,
    clearInterval,
    URL,
    crypto: globalThis.crypto,
    window: globalThis,
    document: {},
    navigator: { clipboard: { writeText(text) {
      copied = text;
      return new Promise(() => {}); // No UI feedback or system clipboard access in this probe.
    } } },
  },
);

const { GenericCliAdapter } = mod.exports;
const adapter = new GenericCliAdapter("/vault/tools/codex_obsidian.py");

if (mode === "spawn") {
  const binaryName = process.env.LEARNINGOS_TEST_BINARY || "/vault/tools/codex_obsidian.py";
  adapter.binaryName = binaryName;
  const spawned = adapter.buildSpawnArgs({
    prompt: "hi",
    context: {
      vaultPath: "/v",
      activeFilePath: "a.md",
      activeFileContent: "x",
      selection: null,
      cursorPosition: null,
    },
    cliSessionId: "5f9f9572-864a-475c-ac32-3fc083ec4e7b",
    resumeSession: true,
  });
  console.log(JSON.stringify(spawned));
} else if (mode === "stop") {
  const view = Object.create(mod.exports.ChatView.prototype);
  const session = { adapter, process: {} };
  let stops = 0, completions = 0;
  Object.assign(view, {
    adapter, sessionId: "test", isGenerating: true,
    sessionManager: {
      getSession: () => session,
      stopSession() { ++stops; session.process = null; },
    },
    onGenerationComplete() { ++completions; this.isGenerating = false; },
  });
  view.stopGeneration();
  view.stopGeneration();
  const pending = { adapter, process: null };
  view.sessionManager.getSession = () => pending;
  view.stopGeneration();
  console.log(JSON.stringify([stops, completions, view.isGenerating, pending.learningOSCancelled]));
} else if (mode === "view") {
  const view = Object.create(mod.exports.ChatView.prototype);
  const cliSessionId = "5f9f9572-864a-475c-ac32-3fc083ec4e7b";
  Object.assign(view, {
    adapter, sessionId: "test", sessionManager: { getSession: () => ({ adapter, cliSessionId }) },
    pendingImages: [{ tempPath: "fixture.png" }], inputEl: { value: "Explain this" },
    showError(message) { this.error = message; },
  });
  view.copySessionId();
  await view.sendMessage();
  console.log(JSON.stringify([copied, view.inputEl.value, view.error]));
} else if (mode === "host") {
  const cases = JSON.parse(fs.readFileSync(0, "utf8"));
  const rows = cases.map(([prompt, resumeSession, currentBuffer, stderr, binary]) => {
    const host = new mod.exports.SessionManager();
    const errors = [];
    host.emit = ({error}) => errors.push(error);
    const session = {
      sessionInitialized: resumeSession,
      messageQueue: { currentBuffer, flush() { this.currentBuffer = ""; } },
    };
    const cli = binary ? new GenericCliAdapter(binary) : adapter;
    const args = cli.buildSpawnArgs({prompt, resumeSession, context: {vaultPath: "/v"}});
    host.probe(session, args, stderr);
    return [session.sessionInitialized, errors];
  });
  console.log(JSON.stringify(rows));
} else if (mode === "stream") {
  const chunks = JSON.parse(fs.readFileSync(0, "utf8"));
  const emitted = [];
  async function* feed() {
    for (const chunk of chunks) {
      yield Buffer.from(chunk, "utf8");
    }
  }
  for await (const msg of adapter.parseOutputStream(feed())) {
    emitted.push(msg);
  }
  console.log(JSON.stringify(emitted));
} else if (mode === "session") {
  // The real 1.5.3 lifecycle: spawn, stream and close. Electron keeps the loop alive; node needs a timer.
  const keepAlive = setInterval(() => {}, 1000);
  console.debug = () => {}; // The host traces every spawn to stdout, which carries the result.
  globalThis.addEventListener ??= () => {};
  globalThis.removeEventListener ??= () => {};
  const [binary, vault, prompts] = JSON.parse(fs.readFileSync(0, "utf8"));
  const host = new mod.exports.SessionManager();
  const errors = [];
  host.onEvent((event) => { if (event.type === "error") errors.push(event.error); });
  const id = host.createSession(new GenericCliAdapter(binary));
  const rows = [];
  for (const prompt of prompts) {
    const complete = new Promise((resolve) => {
      const off = host.onEvent((event) => {
        if (event.sessionId === id && event.type === "complete") { off(); resolve(); }
      });
    });
    await host.sendPrompt(id, prompt, { vaultPath: vault });
    await complete;
    const session = host.getSession(id);
    rows.push([session.status, session.messageQueue.getMessages().map((m) => m.content).join(""), errors.splice(0)]);
    session.messageQueue.clear();
  }
  clearInterval(keepAlive);
  console.log(JSON.stringify(rows));
} else {
  console.error(`unknown mode: ${mode}`);
  process.exit(2);
}
