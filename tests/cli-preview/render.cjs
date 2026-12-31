const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");

const DEFAULT_EXPECTED = [
  ["F  View fleet", "dashboard"],
  ["Hardware details", "details"],
  ["Hardware help", "help"],
  ["Both roots enrolled", "complete"],
  ["Cancelled.", "cancelled"],
  ["PIV PIN (Enter", "pin"],
  ["Generate a permanent root key", "confirm"],
  ["Wrong device", "swap"],
  ["Review and isolate", "isolate"],
  ["Choose root identities", "devices"],
];

async function render() {
  const specPath = process.argv[4];
  const spec = specPath ? JSON.parse(fs.readFileSync(specPath, "utf8")) : {};
  const title = spec.title || "KS CLI preview · simulated keys and network isolation";
  const expectedEntries = spec.expected || DEFAULT_EXPECTED;
  const forbidden = spec.forbidden || [];
  const matchByIndex = Boolean(spec.matchByIndex);

  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
  try {
    const page = await browser.newPage({ viewport: { width: 1120, height: 760 } });
    const font = fs.readFileSync(process.env.PREVIEW_FONT).toString("base64");
    await page.setContent(`<style>
      @font-face{font-family:PreviewMono;src:url(data:font/ttf;base64,${font})}
      body{margin:16px;background:#121212;color:white;font:16px PreviewMono}</style>
      <main>${title}<div id="terminal"></div></main>`);
    await page.addStyleTag({ path: "node_modules/@xterm/xterm/css/xterm.css" });
    await page.addScriptTag({ path: "node_modules/@xterm/xterm/lib/xterm.js" });
    await page.evaluate(async () => {
      const fonts = await document.fonts.load("16px PreviewMono");
      if (!fonts.length) throw new Error("Preview font unavailable");
      window.term = new Terminal({ fontFamily: "PreviewMono", cols: 100, rows: 32, fontSize: 16, disableStdin: true });
      term.open(document.querySelector("#terminal"));
    });
    const rawFrames = fs.readFileSync(process.argv[2], "utf8").split("\x1b]777;capture\x07").slice(0, -1);
    if (matchByIndex) {
      assert.equal(
        rawFrames.length,
        expectedEntries.length,
        `Expected exactly ${expectedEntries.length} captured frames, got ${rawFrames.length}`,
      );
    }
    const expected = new Map(expectedEntries);
    const seen = new Set();
    let idx = 0;
    for (const frame of rawFrames) {
      const screen = await page.evaluate(async data => {
        await new Promise(resolve => term.write(data, resolve));
        return Array.from({ length: term.rows }, (_, i) =>
          term.buffer.active.getLine(i)?.translateToString(true)).join("\n");
      }, frame);
      assert(!screen.includes("Traceback"), "Unexpected Python Traceback in terminal frame");
      for (let sIdx = 0; sIdx < forbidden.length; sIdx += 1) {
        assert(!screen.includes(forbidden[sIdx]), `Forbidden secret #${sIdx + 1} leaked into rendered screen`);
      }
      let name;
      if (matchByIndex) {
        const entry = expectedEntries[idx];
        idx += 1;
        if (!entry) continue;
        const [needle, outName] = entry;
        assert(
          screen.includes(needle),
          `Frame ${idx} (${outName}) missing expected text ${JSON.stringify(needle)}.\nScreen:\n${screen}`,
        );
        name = outName;
      } else {
        name = [...expected].find(([text]) => screen.includes(text))?.[1];
        if (!name || seen.has(name)) continue;
      }
      const terminal = await page.locator(".xterm-screen").boundingBox();
      const main = await page.locator("main").boundingBox();
      assert(terminal.width > 0 && terminal.x + terminal.width <= main.x + main.width,
        "Terminal would be clipped in " + name);
      await page.locator("main").screenshot({ path: process.argv[3] + "/" + name + ".png" });
      seen.add(name);
    }
    assert.deepEqual(seen, new Set(expected.values()));
  } finally {
    await browser.close();
  }
}
render().catch(error => { console.error(error); process.exitCode = 1; });
