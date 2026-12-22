// Loaded into a test command's Node processes (NODE_OPTIONS, set by sharedbox-route-shim): a headless Chromium that
// Playwright or Puppeteer starts over a debugging pipe goes to sharedbox-browser instead, which may run it on another
// machine (lib/sbbrowser.py). Every other program starts as always.
"use strict";
const cp = require("node:child_process");
const path = require("node:path");
const fs = require("node:fs");
const { spawn } = cp;
const START = path.join(__dirname, "sharedbox-browser");
const BROWSER = /^(chrome|chromium|chromium-browser|chrome-headless-shell|headless_shell|google-chrome(-stable)?)$/;

cp.spawn = function (file, args, options) {
    if (
        typeof file === "string" && path.isAbsolute(file) && BROWSER.test(path.basename(file)) && Array.isArray(args) &&
        args.includes("--remote-debugging-pipe") && args.some((a) => /^--headless(=|$)/.test(a)) &&
        !options?.shell && Array.isArray(options?.stdio) && options.stdio.length === 5 && fs.existsSync(START)
    ) {
        const child = spawn.call(this, START, ["start", file, ...args], options);
        // Playwright keeps the browser's own output to itself; why a test lost its browser belongs in the test's output
        let rest = "";
        child.stderr?.on("data", (b) => {
            const lines = (rest + b).split("\n");
            rest = lines.pop().slice(0, 4096);
            for (const l of lines) if (l.startsWith("[treehouse] ")) process.stderr.write(l + "\n");
        });
        return child;
    }
    return spawn.apply(this, arguments);
};
require("node:module").syncBuiltinESMExports();
