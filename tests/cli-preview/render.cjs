const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const fs = require("node:fs");

async function render() {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
  try {
    const page = await browser.newPage({ viewport: { width: 1120, height: 760 } });
    const font = fs.readFileSync(process.env.PREVIEW_FONT).toString("base64");
    await page.setContent(`<style>
      @font-face{font-family:PreviewMono;src:url(data:font/ttf;base64,${font})}
      body{margin:16px;background:#121212;color:white;font:16px PreviewMono}</style>
      <main>KS CLI preview · simulated keys and network isolation<div id="terminal"></div></main>`);
    await page.addStyleTag({ path: "node_modules/@xterm/xterm/css/xterm.css" });
    await page.addScriptTag({ path: "node_modules/@xterm/xterm/lib/xterm.js" });
    await page.evaluate(async () => {
      const fonts = await document.fonts.load("16px PreviewMono");
      if (!fonts.length) throw new Error("Preview font unavailable");
      window.term = new Terminal({ fontFamily: "PreviewMono", cols: 100, rows: 32, fontSize: 16, disableStdin: true });
      term.open(document.querySelector("#terminal"));
    });
    const frames = fs.readFileSync(process.argv[2], "utf8").split("\x1b]777;capture\x07");
    const expected = new Map([
      ["F  View fleet", "dashboard"], ["Hardware details", "details"],
      ["Hardware help", "help"], ["Both roots enrolled", "complete"], ["Cancelled.", "cancelled"],
      ["PIV PIN (Enter", "pin"], ["Generate a permanent root key", "confirm"],
      ["Wrong device", "swap"], ["Review and isolate", "isolate"],
      ["Choose root identities", "devices"],
    ]);
    const seen = new Set();
    for (const frame of frames.slice(0, -1)) {
      const screen = await page.evaluate(async data => {
        await new Promise(resolve => term.write(data, resolve));
        return Array.from({ length: term.rows }, (_, i) =>
          term.buffer.active.getLine(i)?.translateToString(true)).join("\n");
      }, frame);
      const name = [...expected].find(([text]) => screen.includes(text))?.[1];
      if (!name || seen.has(name)) continue;
      assert(!screen.includes("Traceback"));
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
