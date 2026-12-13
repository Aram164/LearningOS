import fs from "node:fs";
import Module from "node:module";
import vm from "node:vm";

const [, , bundlePath, mode = "spawn"] = process.argv;
if (!bundlePath) {
  console.error("usage: run_patched_adapter.mjs <main.js> [spawn|stream]");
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

vm.runInNewContext(
  `${source}\nmodule.exports = { GenericCliAdapter };`,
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
    window: globalThis,
    document: {},
  },
);

const { GenericCliAdapter } = mod.exports;
const adapter = new GenericCliAdapter("codex", "/vault/.obsidian/plugins/codex_obsidian.py");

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
} else {
  console.error(`unknown mode: ${mode}`);
  process.exit(2);
}
