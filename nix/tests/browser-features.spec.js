// What a page can do and see, written to $OUT as one JSON object. nix/tests/browsers.nix runs it with the browser here and with the
// browser on the other machine and compares every value. A value that differs is fixed or listed in docs/multibox.md, "Differences".
// PUBLIC: a public address of this machine, OWN: its private one, NAMED: a name only its hosts file knows.
const { test } = require("@playwright/test");
const crypto = require("crypto"), fs = require("fs"), http = require("http"), https = require("https"), net = require("net"), os = require("os"), path = require("path");

const md5 = (b) => crypto.createHash("md5").update(b).digest("hex");
const listen = (s, port, host) => new Promise((ok, no) => s.once("error", no).listen(port, host, () => ok(s.address().port)));
const PAGE = `<!doctype html><title>t</title><style>body{font:16px sans-serif}</style><h1>é 日本 😀</h1><a href=/file>dl</a>
<input type=file id=one multiple><input type=file id=dir webkitdirectory><canvas id=c width=200 height=60></canvas>`;

function app(req, res) {
    const cors = { "access-control-allow-origin": req.headers.origin || "*", "access-control-allow-credentials": "true" };
    if (req.url === "/reset") return req.socket.resetAndDestroy();
    if (req.url === "/empty") return req.socket.destroy();
    if (req.url === "/file") return res.writeHead(200, { "content-disposition": 'attachment; filename="report 1.csv"' }).end("a,b\n".repeat(1000));
    if (req.url === "/up") {
        const h = crypto.createHash("md5");
        return req.on("data", (b) => h.update(b)).on("end", () => res.writeHead(200, cors).end(h.digest("hex")));
    }
    if (req.url === "/slow") return setTimeout(() => res.writeHead(200, cors).end("late"), 6000);
    if (req.url === "/big") return res.writeHead(200, cors).end(Buffer.alloc(20e6, 7));
    if (req.url.startsWith("/to?")) return res.writeHead(302, { location: decodeURIComponent(req.url.slice(4)), ...cors }).end();
    if (req.url === "/events") return res.writeHead(200, { "content-type": "text/event-stream", ...cors }).write("data: one\n\ndata: two\n\n");
    if (req.url === "/sw.js") return res.writeHead(200, { "content-type": "text/javascript" }).end("onfetch=e=>{if(e.request.url.endsWith('/from-sw'))e.respondWith(new Response('sw'))};oninstall=()=>skipWaiting();onactivate=()=>clients.claim()");
    if (req.url === "/who") return res.writeHead(200, cors).end(JSON.stringify({ host: req.headers.host, cookie: req.headers.cookie, lang: req.headers["accept-language"], ua: req.headers["user-agent"], enc: req.headers["accept-encoding"] }));
    res.writeHead(200, { "content-type": "text/html", "set-cookie": ["a=1; HttpOnly; SameSite=Lax", "b=2; SameSite=Strict"] }).end(PAGE);
}
function upgrade(req, socket) {
    const key = crypto.createHash("sha1").update(req.headers["sec-websocket-key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest("base64");
    socket.on("error", () => {});
    socket.write(`HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: ${key}\r\n\r\n`);
    socket.write(Buffer.from([0x81, 2, 0x68, 0x69]));
}

test("features", async ({ playwright }) => {
    test.setTimeout(100000);
    const out = {}, dir = fs.mkdtempSync(path.join(os.tmpdir(), "features-"));
    const note = async (name, get) => {
        let v;
        try {
            v = await Promise.race([get(), new Promise((_, no) => setTimeout(() => no(new Error("no answer in 15 s")), 15000))]);
        } catch (e) {
            v = "error: " + e.message.split("\n")[0];
        }
        out[name] = v === undefined ? null : v;
    };
    const servers = [http.createServer(app), http.createServer(app), http.createServer(app), http.createServer(app)];
    servers.forEach((s) => s.on("upgrade", upgrade).on("clientError", () => {}));
    const [every, v4, v6, late] = servers;
    const P = await listen(every, 0, "0.0.0.0"), P4 = await listen(v4, 0, "127.0.0.1"), P6 = await listen(v6, 0, "::1").catch(() => 0);
    const sum = { ports: [P, P4, P6] };
    // the ports are other ones each time
    const fixed = (v) => typeof v === "string" ? sum.ports.reduce((t, p, i) => (p ? t.replaceAll(String(p), "<P" + i + ">") : t), v)
        : typeof v === "number" ? (sum.ports.includes(v) ? "<P" + sum.ports.indexOf(v) + ">" : v)
        : Array.isArray(v) ? v.map(fixed) : v && typeof v === "object" ? Object.fromEntries(Object.entries(v).map(([k, x]) => [k, fixed(x)])) : v;

    const args = process.env.CHROME ? { executablePath: process.env.CHROME } : { channel: "chromium" };
    const browser = await playwright.chromium.launch(args);
    const ctx = await browser.newContext({ acceptDownloads: true }), page = await ctx.newPage();
    const url = `http://localhost:${P}`, at = (f, ...a) => page.evaluate(f, ...a);
    const getting = (p, u, o) => p.evaluate(([u, o]) => fetch(u, o).then((r) => r.text().then((t) => r.status + " " + t.length + (r.redirected ? " redirected" : "")), (e) => e.name + " " + e.message), [u, o]);
    const going = (u) => async () => { const p = await ctx.newPage(); try { return (await p.goto(u)).status() + " " + (await p.title()); } catch (e) { return e.message.split("\n")[0]; } finally { await p.close(); } };

    await note("version", () => browser.version());
    await note("page", async () => (await page.goto(url)).status());
    // a network that changes stops what is loading; the browser has just started, so this is when it would
    await note("a request that takes 6 s", () => getting(page, "/slow"));
    // what the browser says about itself and where it is
    for (const e of ["navigator.onLine", "navigator.userAgent", "navigator.languages", "navigator.platform", "navigator.cookieEnabled", "navigator.webdriver",
        "navigator.maxTouchPoints", "navigator.pdfViewerEnabled", "navigator.hardwareConcurrency", "navigator.deviceMemory", "navigator.connection.effectiveType",
        "isSecureContext", "crossOriginIsolated", "origin", "[screen.width,screen.height,screen.colorDepth,devicePixelRatio]", "[innerWidth,innerHeight]",
        "Intl.DateTimeFormat().resolvedOptions()", "new Date(2026,6,1,0,30).toString()", "new Date(Date.UTC(2026,0,1)).toLocaleString()", "(1234567.891).toLocaleString()",
        "matchMedia('(prefers-color-scheme: dark)').matches", "matchMedia('(prefers-reduced-motion: reduce)').matches", "matchMedia('(pointer: fine)').matches",
        "Notification.permission", "document.createElement('video').canPlayType('video/mp4; codecs=avc1.42E01E')", "document.createElement('video').canPlayType('video/webm; codecs=vp9')",
        "new AudioContext().sampleRate", "Object.getOwnPropertyNames(window).sort().join().length", "history.length", "performance.timeOrigin>1e12"]) await note(e, () => at(e));
    await note("same clock", () => at((n) => Math.abs(Date.now() - n) < 1000, Date.now()));
    await note("storage quota", () => at(async () => Math.round((await navigator.storage.estimate()).quota / 1e9)));
    await note("media devices", () => at(async () => (await navigator.mediaDevices.enumerateDevices()).map((d) => d.kind).sort()));
    await note("camera", () => at(() => navigator.mediaDevices.getUserMedia({ video: true }).then(() => "ok", (e) => e.name)));
    await note("voices", () => at(async () => (speechSynthesis.getVoices(), await new Promise((f) => setTimeout(f, 300)), speechSynthesis.getVoices().length)));
    await note("position", () => at(() => new Promise((f) => navigator.geolocation.getCurrentPosition(() => f("ok"), (e) => f(e.code)))));
    // drawing
    await note("canvas", () => at(() => { const c = document.querySelector("canvas"), x = c.getContext("2d"); x.font = "20px serif"; x.fillText("é日本😀 fi", 5, 30); return c.toDataURL(); }).then(md5));
    // (asked again when there is none: on a small busy machine the graphics process isn't up at the first question)
    await note("webgl", () => at(async () => { let why = ""; for (let i = 0; i < 4; i++) { const c = document.createElement("canvas"); c.addEventListener("webglcontextcreationerror", (e) => (why = e.statusMessage)); const g = c.getContext("webgl"), e = g?.getExtension("WEBGL_debug_renderer_info"); if (e) return g.getParameter(e.UNMASKED_RENDERER_WEBGL); await new Promise((f) => setTimeout(f, 800)); } return "none: " + why; }));
    await note("webgpu", () => at(async () => !!(await navigator.gpu?.requestAdapter())));
    await note("fonts", () => at(() => ["serif", "sans-serif", "monospace", "system-ui", "Arial", "Times New Roman", "emoji", "DejaVu Sans"].map((f) => { const s = document.createElement("span"); s.style.cssText = "position:absolute;font:40px " + f; s.textContent = "mwi日😀"; document.body.append(s); const w = s.getBoundingClientRect().width; s.remove(); return w; })));
    await note("screenshot", () => page.screenshot({ fullPage: true }).then(md5));
    await note("element screenshot", () => page.locator("h1").screenshot().then(md5));
    // storage and workers
    await note("cookies", async () => (await ctx.cookies()).map((c) => [c.name, c.domain, c.sameSite, c.httpOnly]));
    await note("storage", () => at(async () => { localStorage.x = 1; const c = await caches.open("c"); await c.put("/x", new Response("y")); const r = await (await caches.match("/x")).text(); const d = await new Promise((f, n) => { const q = indexedDB.open("d", 1); q.onsuccess = () => f(q.result.name); q.onerror = n; }); const o = await navigator.storage.getDirectory(); await o.getFileHandle("f", { create: true }); return [localStorage.x, r, d]; }));
    await note("service worker", () => at(async () => { await navigator.serviceWorker.register("/sw.js"); await navigator.serviceWorker.ready; if (!navigator.serviceWorker.controller) await new Promise((f) => (navigator.serviceWorker.oncontrollerchange = f)); return (await fetch("/from-sw")).text(); }));
    await note("worker", () => at(() => new Promise((f) => { const w = new Worker(URL.createObjectURL(new Blob(["fetch('" + origin + "/who').then(r=>r.status).then(postMessage)"]))); w.onmessage = (e) => f(e.data); })));
    await note("wasm and crypto", () => at(async () => [WebAssembly.validate(new Uint8Array([0, 97, 115, 109, 1, 0, 0, 0])), (await crypto.subtle.digest("SHA-1", new Uint8Array(3))).byteLength]));
    // the app on this machine
    await note("request", () => at(() => fetch("/who").then((r) => r.json())));
    await note("server address", async () => (await page.request.get(url), (await (await page.goto(url)).serverAddr())));
    await note("20 MB", () => getting(page, "/big"));
    await note("post 3 MB", () => at(async () => (await (await fetch("/up", { method: "POST", body: new Uint8Array(3e6).fill(5) })).text())));
    await note("redirect to another port", () => getting(page, `/to?${encodeURIComponent(`http://localhost:${P4}/who`)}`));
    await note("events", () => at(() => new Promise((f) => { const g = [], s = new EventSource("/events"); s.onmessage = (e) => { g.push(e.data); if (g.length === 2) { s.close(); f(g); } }; })));
    await note("websocket", () => at(() => new Promise((f) => { const w = new WebSocket(origin.replace("http", "ws")); w.onmessage = (e) => f(e.data); w.onerror = () => f("error"); })));
    await note("120 websockets", () => at(async () => (await Promise.all(Array.from({ length: 120 }, () => new Promise((f) => { const w = new WebSocket(origin.replace("http", "ws")); w.onmessage = () => f(1); w.onerror = () => f(0); })))).reduce((a, b) => a + b)));
    await note("websocket refused", () => at(() => new Promise((f) => { const w = new WebSocket("ws://localhost:9"); w.onclose = (e) => f(e.code); })));
    // addresses
    await note("127.0.0.1", going(`http://127.0.0.1:${P}/`));
    await note("127.0.0.1 only", going(`http://localhost:${P4}/`));
    await note("::1 only", P6 ? going(`http://localhost:${P6}/`) : () => null);
    await note("[::1]", P6 ? going(`http://[::1]:${P6}/`) : () => null);
    await note("a name under localhost", going(`http://shop.localhost:${P}/`));
    await note("0.0.0.0", going(`http://0.0.0.0:${P}/`));
    await note("own address", process.env.OWN ? going(`http://${process.env.OWN}:${P}/`) : () => null);
    await note("own address, not open there", process.env.OWN ? going(`http://${process.env.OWN}:${P4}/`) : () => null);
    await note("name in the hosts file", process.env.NAMED ? going(`http://${process.env.NAMED}:${P}/`) : () => null);
    await note("no such name", going("http://nope.invalid/"));
    await note("refused", going("http://localhost:9999/"));
    await note("reset", going(`${url}/reset`));
    await note("empty", going(`${url}/empty`));
    await note("fetch refused", () => getting(page, "http://localhost:9999/"));
    await note("why a request failed", async () => { const f = page.waitForEvent("requestfailed"); await getting(page, "http://127.0.0.1:9999/"); return (await f).failure().errorText; });
    // the check that keeps public pages from local servers, and the ones around it
    if (process.env.PUBLIC) {
        const pub = await ctx.newPage(), U = `http://${process.env.PUBLIC}:${P}`;
        await note("public page", async () => (await pub.goto(U)).status());
        for (const [n, u] of [["itself", U], ["localhost", url], ["127.0.0.1", `http://127.0.0.1:${P}`], ["the private address", `http://${process.env.OWN}:${P}`]]) {
            await note(`public page asks ${n}`, () => getting(pub, u + "/who"));
            await note(`public page sends to ${n}`, () => getting(pub, u + "/up", { method: "POST", mode: "no-cors", body: "x" }));
        }
        await note("public page, websocket to localhost", () => pub.evaluate((u) => new Promise((f) => { const w = new WebSocket(u); w.onmessage = (e) => f(e.data); w.onerror = () => f("error"); }), url.replace("http", "ws")));
        await note("public page, image from localhost", () => pub.evaluate((u) => new Promise((f) => { const i = new Image(); i.onload = () => f("load"); i.onerror = () => f("error"); i.src = u + "/file"; }), url));
        await note("public page is secure", () => pub.evaluate("isSecureContext"));
        await note("local page asks the public address", () => getting(page, U + "/who"));
        await note("private page asks localhost", async () => { await pub.goto(`http://${process.env.OWN}:${P}/`); return getting(pub, url + "/who"); });
    }
    // WebRTC between two peers of a page
    await note("webrtc", () => at(async () => {
        const a = new RTCPeerConnection(), b = new RTCPeerConnection(), seen = [];
        a.onicecandidate = (e) => { if (e.candidate) { seen.push(e.candidate.type + " " + e.candidate.protocol); b.addIceCandidate(e.candidate); } };
        b.onicecandidate = (e) => e.candidate && a.addIceCandidate(e.candidate);
        const c = a.createDataChannel("x"), open = new Promise((f) => (c.onopen = () => f("open")));
        await a.setLocalDescription(); await b.setRemoteDescription(a.localDescription); await b.setLocalDescription(); await a.setRemoteDescription(b.localDescription);
        return [await Promise.race([open, new Promise((f) => setTimeout(() => f("never"), 5000))]), [...new Set(seen)]];
    }));
    // a server that starts and stops during the test
    await note("a server just started", async () => { const p = await listen(late, 0, "127.0.0.1"); sum.ports.push(p); return getting(page, `http://localhost:${p}/who`); });
    await note("a server just stopped", async () => { late.closeAllConnections(); await new Promise((f) => late.close(f)); return getting(page, `http://localhost:${sum.ports[3]}/who`); });
    // files
    await note("upload", async () => { const f = path.join(dir, "a b.txt"); fs.writeFileSync(f, "x".repeat(300000)); fs.utimesSync(f, 1.7e9, 1.7e9); await page.setInputFiles("#one", [f, "/etc/hostname"]); return at(async () => { const i = document.querySelector("#one"); return [i.value, await Promise.all([...i.files].map(async (f) => [f.name, f.size, f.lastModified > 1e12 && f.name === "a b.txt" ? f.lastModified : 0, f.type, (await f.text()).length]))]; }); });
    await note("upload a folder", async () => { fs.mkdirSync(path.join(dir, "d/sub"), { recursive: true }); for (const n of ["d/1.txt", "d/sub/2.txt"]) fs.writeFileSync(path.join(dir, n), n); await page.setInputFiles("#dir", path.join(dir, "d")); return at(async () => (await Promise.all([...document.querySelector("#dir").files].map(async (f) => [f.webkitRelativePath, await f.text()]))).sort()); });
    await note("download", async () => { const w = page.waitForEvent("download"); await page.click("a"); const d = await w; await d.saveAs(path.join(dir, "got")); return [d.suggestedFilename(), md5(fs.readFileSync(path.join(dir, "got"))), await d.failure()]; });
    await note("pdf pages", async () => (await page.pdf()).toString("latin1").split("/Type /Page\n").length);
    await note("dialog", async () => { page.once("dialog", (d) => d.accept("yes")); return at(() => prompt("?")); });
    await note("popup", async () => { const w = page.waitForEvent("popup"); await at(() => void window.open("/who")); const p = await w; await p.waitForLoadState(); return p.url(); });
    // certificates
    if (process.env.CERT) {
        const tls = https.createServer({ key: fs.readFileSync(process.env.CERT + ".key"), cert: fs.readFileSync(process.env.CERT + ".pem") }, app), p = await listen(tls, 0, "127.0.0.1");
        sum.ports.push(p);
        await note("unknown certificate", going(`https://localhost:${p}/`));
        await note("unknown certificate allowed", async () => { const c = await browser.newContext({ ignoreHTTPSErrors: true }), q = await c.newPage(); return [(await q.goto(`https://localhost:${p}/`)).status(), await q.evaluate("isSecureContext")]; });
        tls.closeAllConnections(); tls.close();
    }
    // a proxy of the test's own, for one context
    await note("proxy", async () => {
        const seen = [], px = http.createServer((q, r) => { seen.push(new URL(q.url).hostname); r.end("<title>via proxy</title>"); }), p = await listen(px, 0, "127.0.0.1");
        const c = await browser.newContext({ proxy: { server: `http://localhost:${p}` } }), q = await c.newPage();
        await q.goto("http://nope.invalid/"); await c.close(); px.closeAllConnections(); px.close();
        return [await Promise.resolve(seen[0])];
    });
    await browser.close();
    servers.forEach((s) => { s.closeAllConnections(); s.close(); });
    fs.rmSync(dir, { recursive: true });
    fs.writeFileSync(process.env.OUT, JSON.stringify(fixed(out), null, 1));
});
