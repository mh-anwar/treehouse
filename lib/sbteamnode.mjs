// A reporter for Node's own test runner with a result for machines: how many tests passed and how many failed. The merge queue
// (lib/sbteamchecks.py) starts it beside the usual output. It reads the runner's events, because the JUnit file leaves out, in most
// versions, what tells an empty file from a test.

const [major, minor] = process.versions.node.split(".").map(Number);
if (major < 18 || (major === 18 && minor < 17) || major === 19) throw new Error("The merge queue reads the results of Node 18.17 and newer.");

// A file without any test is an event like a test that passed. No test stands where it does: at the very start of the file, before
// anything could be imported, or, in the first releases of Node 20, in no file at all.
const wholeFile = (d) => d.nesting === 0 && (d.file == null || (d.line === 1 && d.column === 1));
const on = (v) => v !== undefined && v !== null && v !== false; // `skip` and `todo` are true, a reason, or an empty text

export default async function* results(source) {
  const depth = new Map(); // per file: how deep the event before this one was. Tests come right after the ones inside them
  let passed = 0;
  let failed = 0;
  for await (const { type, data: d } of source) {
    if (type !== "test:pass" && type !== "test:fail") continue;
    const parent = (depth.get(d.file) ?? 0) > d.nesting;
    depth.set(d.file, d.nesting);
    if (on(d.skip) || on(d.todo)) continue;
    if (type === "test:fail") failed += 1;
    else if (!parent && !wholeFile(d) && d.details?.type !== "suite" && !on(d.expectFailure)) passed += 1;
  }
  yield JSON.stringify({ passed, failed });
}
