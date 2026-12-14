"""Known security holes in what the machine itself runs: the coding agents and T3 treehouse installs, the machine's
global npm/Python/Go tools, and each account's own global tools (npm -g, uv tools, pipx, Go and Cargo binaries).
Never the projects themselves: their dependencies change hourly and belong to their own repos' checks (GitHub's
alerts and Dependabot); here it's the software every agent session on the machine runs.

Two free sources, no keys:
- OSV.dev (api.osv.dev): which installed package versions have a published advisory (npm, PyPI, Go, crates.io).
- CISA's Known Exploited Vulnerabilities list: the small set being exploited right now. A finding whose CVE is on
  it is "exploited" and alerts at once, unless CISA's entry is about another maker's program: one CVE can cover the
  original library and an independent port (Google's C Brotli and a Go rewrite), and attacks on the first say
  nothing about the second. A package with an owner in its name (a Go module's GitHub account, an npm scope, a
  Maven group) counts as exploited only when that owner matches CISA's vendor or product; otherwise the finding
  keeps its own severity and notes `exploited_elsewhere`.

Advisory databases lag: an exploited CVE can be on CISA's list before any advisory names the package (OSV may only
have the CVE record, with the fixed versions as text). So every recent KEV entry whose product is the name of an
installed package is also checked against the CVE's own version ranges, and flagged when the installed version is
in one.

Runs as root after the nightly `sharedbox-tools update` (so it reports what the updates didn't fix), writes
/var/lib/sharedbox/vulns.json; `box vulns` reads it; the hourly health check alerts the owner about exploited and
critical ones. Read-only: it never changes anything it scans. Stdlib only."""

import glob
import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.request

OSV_BATCH = "https://api.osv.dev/v1/querybatch"
OSV_VULN = "https://api.osv.dev/v1/vulns/"
KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
KEV_RECENT_DAYS = 730      # name matching only for KEV entries added in the last two years (older ones have advisories)
BATCH = 1000               # OSV's limit per querybatch
UA = "treehouse-vulns"


# ---------- versions ----------

def vkey(v):
    """A comparable key for a version like 1.2.3, v1.2.3-rc.1, 1.2: numbers first; a pre-release sorts before the
    release."""
    v = str(v or "").strip().lstrip("vV")
    main, _, pre = v.partition("-")
    nums = [int(x) for x in re.findall(r"\d+", main)[:4]]
    nums += [0] * (4 - len(nums))
    return tuple(nums) + ((0, pre) if pre else (1, ""))


def in_ranges(version, ranges):
    """True when version is in any [introduced, fixed) range ({'introduced': x, 'fixed': y}, either may be missing)."""
    k = vkey(version)
    for r in ranges:
        lo, hi = r.get("introduced"), r.get("fixed")
        if (lo in (None, "", "0") or k >= vkey(lo)) and (not hi or k < vkey(hi)):
            if lo is None and not hi:
                continue
            return True
    return False


# ---------- what's installed ----------

def npm_tree(root):
    """(name, version) of every package under a folder of npm installs: node_modules, nested node_modules, scoped
    @org/ packages and pnpm's .pnpm store. Symlinks are not followed (pnpm's links point into the same store), and
    inside a package only its own node_modules is entered (not src/, dist/ or test fixtures)."""
    out = set()
    if not os.path.isdir(root):
        return out
    for d, dirs, files in os.walk(root):
        base, parent = os.path.basename(d), os.path.basename(os.path.dirname(d))
        in_nm = parent == "node_modules" or (parent.startswith("@") and
                                             os.path.basename(os.path.dirname(os.path.dirname(d))) == "node_modules")
        if "package.json" in files and in_nm and not base.startswith("."):
            try:
                with open(os.path.join(d, "package.json"), encoding="utf-8") as f:
                    pj = json.load(f)
                if isinstance(pj.get("name"), str) and isinstance(pj.get("version"), str):
                    out.add((pj["name"], pj["version"]))
            except (OSError, ValueError, AttributeError):
                pass
        if base == "node_modules" or base == ".pnpm" or (base.startswith("@") and parent == "node_modules"):
            continue                       # a folder of packages: enter every one
        dirs[:] = [x for x in dirs if x == "node_modules"]   # a package (or a .pnpm entry): only its node_modules
    return out


def npm_globals(root):
    """{top-level package: its (name, version) set} for an `npm -g` folder: each global tool with everything it
    brought, so a hole deep inside one is reported against the tool a person would update."""
    out = {}
    try:
        entries = sorted(os.listdir(root))
    except OSError:
        return out
    for e in entries:
        if e.startswith("."):
            continue
        dirs = [os.path.join(root, e)]
        if e.startswith("@"):
            try:
                dirs = [os.path.join(root, e, x) for x in sorted(os.listdir(os.path.join(root, e)))]
            except OSError:
                continue
        for d in dirs:
            pkgs = set()
            try:
                with open(os.path.join(d, "package.json"), encoding="utf-8") as f:
                    pj = json.load(f)
                top = pj.get("name") or os.path.relpath(d, root)
                if isinstance(pj.get("version"), str):
                    pkgs.add((top, pj["version"]))
            except (OSError, ValueError, AttributeError):
                continue
            pkgs |= npm_tree(os.path.join(d, "node_modules"))
            out[str(top)] = pkgs
    return out


def py_tree(root):
    """(name, version) of every installed Python distribution under root (any site-packages)."""
    out = set()
    for meta in glob.glob(os.path.join(root, "**", "site-packages", "*.dist-info", "METADATA"), recursive=True):
        name = ver = None
        try:
            with open(meta, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if line.startswith("Name:"):
                        name = line.split(":", 1)[1].strip()
                    elif line.startswith("Version:"):
                        ver = line.split(":", 1)[1].strip()
                    elif not line.strip():
                        break
        except OSError:
            continue
        if name and ver:
            out.add((re.sub(r"[-_.]+", "-", name).lower(), ver))
    return out


def go_bin(path, go):
    """Go modules (incl. the Go standard library as 'stdlib') a Go binary was built with, from `go version -m`."""
    out = set()
    try:
        r = subprocess.run([go, "version", "-m", path], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return out
    if r.returncode != 0:
        return out
    for i, line in enumerate(r.stdout.splitlines()):
        parts = line.split()
        if i == 0 and len(parts) >= 2 and parts[1].startswith("go1"):
            out.add(("stdlib", parts[1][2:]))
        elif len(parts) >= 3 and parts[0] in ("mod", "dep") and parts[2].startswith("v"):
            out.add((parts[1], parts[2]))
    return out


def go_bins(dirs, go):
    out = {}
    if not go:
        return out
    for d in dirs:
        for p in sorted(glob.glob(os.path.join(d, "*"))):
            try:
                if os.path.islink(p) or not os.path.isfile(p) or os.path.getsize(p) > 400 << 20:
                    continue
                with open(p, "rb") as f:
                    if f.read(4) != b"\x7fELF":
                        continue
            except OSError:
                continue
            mods = go_bin(p, go)
            if mods:
                out[p] = mods
    return out


def cargo_installs(home):
    """(crate, version) of `cargo install`ed binaries (their own version; Cargo keeps no record of their deps)."""
    try:
        with open(os.path.join(home, ".cargo", ".crates2.json")) as f:
            installs = json.load(f).get("installs") or {}
    except (OSError, ValueError, AttributeError):
        return set()
    out = set()
    for k in installs:
        parts = str(k).split()
        if len(parts) >= 2:
            out.add((parts[0], parts[1]))
    return out


def find_go():
    for p in ("/opt/sharedbox/go/bin/go", "/usr/local/go/bin/go"):
        if os.access(p, os.X_OK):
            return p
    return shutil.which("go")


def inventory(homes, agents_dir="/opt/sharedbox/agents", opt="/opt/sharedbox", go=None):
    """{(ecosystem, name, version): [(owner, tool), ...]}. owner = "machine" or an account name; tool = what a person
    would update to get rid of it (an agent, "npm -g", a uv tool, a Go binary...). homes = {account: home}."""
    go = go or find_go()
    inv = {}

    def add(eco, pkgs, owner, tool):
        for name, ver in pkgs:
            inv.setdefault((eco, name, ver), set()).add((owner, tool))

    for d in sorted(glob.glob(os.path.join(agents_dir, "*", "current"))):
        tool = os.path.basename(os.path.dirname(d)).replace("+", "/")
        add("npm", npm_tree(os.path.realpath(d)), "machine", tool)
    for nm in ("/usr/local/lib/node_modules", "/usr/lib/node_modules", os.path.join(opt, "node", "lib", "node_modules")):
        for top, pkgs in npm_globals(nm).items():
            add("npm", pkgs, "machine", "npm -g " + top)
    for t in sorted(glob.glob(os.path.join(opt, "uv-tools", "*"))):
        if os.path.isdir(t):
            add("PyPI", py_tree(t), "machine", "uv tool " + os.path.basename(t))
    bins = [os.path.join(opt, "gh", "bin"), "/usr/local/bin"]
    for p, mods in go_bins(bins, go).items():
        add("Go", mods, "machine", os.path.basename(p))
    for user, home in sorted(homes.items()):
        for top, pkgs in npm_globals(os.path.join(home, ".local", "lib", "node_modules")).items():
            add("npm", pkgs, user, "npm -g " + top)
        for t in sorted(glob.glob(os.path.join(home, ".t3", "runtime", "versions", "*", "node_modules"))):
            add("npm", npm_tree(t), user, "T3 " + os.path.basename(os.path.dirname(t)))
        for t in sorted(glob.glob(os.path.join(home, ".local", "share", "uv", "tools", "*"))):
            add("PyPI", py_tree(t), user, "uv tool " + os.path.basename(t))
        for t in sorted(glob.glob(os.path.join(home, ".local", "share", "pipx", "venvs", "*"))):
            add("PyPI", py_tree(t), user, "pipx " + os.path.basename(t))
        for p, mods in go_bins([os.path.join(home, "go", "bin")], go).items():
            add("Go", mods, user, "go install " + os.path.basename(p))
        add("crates.io", cargo_installs(home), user, "cargo install")
    return {k: sorted(v) for k, v in inv.items()}


# ---------- the two sources ----------

def http_json(url, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.load(r)


def osv_batch(keys, fetch=http_json):
    """{(eco, name, ver): [(vuln id, modified), ...]} for every key with at least one advisory."""
    out = {}
    keys = list(keys)
    for i in range(0, len(keys), BATCH):
        chunk = keys[i:i + BATCH]
        q = [{"package": {"ecosystem": e, "name": n}, "version": v} for e, n, v in chunk]
        res = fetch(OSV_BATCH, {"queries": q}).get("results") or []
        for k, r in zip(chunk, res):
            vs = [(x["id"], x.get("modified", "")) for x in (r or {}).get("vulns") or [] if x.get("id")]
            if vs:
                out[k] = vs
    return out


def osv_vuln(vid, modified, cache_dir, fetch=http_json):
    """The full OSV record, cached on disk until OSV says it changed."""
    path = os.path.join(cache_dir, re.sub(r"[^\w.-]", "_", vid) + ".json")
    try:
        with open(path) as f:
            rec = json.load(f)
        if not modified or rec.get("modified") == modified:
            return rec
    except (OSError, ValueError):
        pass
    rec = fetch(OSV_VULN + vid)
    os.makedirs(cache_dir, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(rec, f)
    os.replace(tmp, path)
    return rec


def kev_load(cache_path, fetch=http_json, max_age=20 * 3600):
    """CISA's list ({cve: entry}), refreshed at most every ~day; the cached copy when the download fails."""
    try:
        fresh = time.time() - os.path.getmtime(cache_path) < max_age
    except OSError:
        fresh = False
    data, failed = None, None
    if not fresh:
        try:
            data = fetch(KEV_URL)
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            with open(cache_path + ".tmp", "w") as f:
                json.dump(data, f)
            os.replace(cache_path + ".tmp", cache_path)
        except (OSError, ValueError, urllib.error.URLError) as e:
            data, failed = None, e
    if data is None:
        try:
            with open(cache_path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            if failed:
                raise failed from None   # say why the download failed, not that there's no older copy
            raise
    return {v["cveID"]: v for v in data.get("vulnerabilities") or [] if v.get("cveID")}, data.get("catalogVersion", "")


# ---------- findings ----------

def severity(rec):
    s = str((rec.get("database_specific") or {}).get("severity") or "").upper()
    return {"MODERATE": "MEDIUM"}.get(s, s) or "UNKNOWN"


def fixed_for(rec, eco, name, version=None):
    """Versions that fix it for this package; with version, only the ones newer than it (the nearest first)."""
    out = []
    for a in rec.get("affected") or []:
        p = a.get("package") or {}
        if p.get("ecosystem") == eco and p.get("name") == name:
            for r in a.get("ranges") or []:
                out += [e["fixed"] for e in r.get("events") or [] if e.get("fixed")]
    out = sorted(set(out), key=vkey)
    return [v for v in out if vkey(v) > vkey(version)] if version else out


def text_ranges(rec):
    """Version ranges OSV pulled out of a CVE's own text when no package is named (database_specific)."""
    out = []
    for a in rec.get("affected") or []:
        for r in a.get("ranges") or []:
            for ev in (r.get("database_specific") or {}).get("extracted_events") or []:
                if ev.get("strategy") == "StringRangeExpression":
                    lo = hi = None
                    for x in ev.get("range") or []:
                        lo = x.get("introduced", lo)
                        hi = x.get("fixed", hi)
                    out.append({"introduced": lo, "fixed": hi})
    return out


def norm(s):
    return re.sub(r"[^a-z0-9]+", "", str(s).lower())


CODE_HOSTS = {"github.com", "gitlab.com", "bitbucket.org", "codeberg.org", "git.sr.ht"}


def pkg_owner(eco, name):
    """Who publishes a package, when its name says so: a Go module's account or domain, an npm scope, a Maven group.
    None for names without an owner (most npm, PyPI and crates packages)."""
    if eco == "Go" and "/" in name:
        parts = name.split("/")
        if parts[0] in CODE_HOSTS and len(parts) > 1:
            return parts[1]
        labels = parts[0].split(".")
        return labels[-2] if len(labels) >= 2 else None
    if eco == "npm" and name.startswith("@") and "/" in name:
        return name[1:].split("/")[0]
    if eco == "Maven" and ":" in name:
        return name.split(":")[0]
    return None


def kev_applies(entry, eco, name):
    """Whether CISA's exploited entry is about this package rather than another maker's program with the same bug
    (see the module doc). Without an owner in the package's name, or without a vendor in the entry: yes."""
    owner = norm(pkg_owner(eco, name) or "")
    vendor, product = norm(entry.get("vendorProject") or ""), norm(entry.get("product") or "")
    if not owner or not vendor:
        return True
    return vendor in owner or owner in vendor or bool(product) and product in owner


def scan(inv, kev, cache_dir, fetch=http_json, now=None):
    """Findings, most urgent first: [{eco, name, version, id, aliases, severity, exploited, summary, fixed,
    used_by: [[owner, tool], ...]}]."""
    now = now or time.time()
    findings, seen = [], set()
    for key, vs in osv_batch(inv.keys(), fetch).items():
        eco, name, ver = key
        for vid, mod in vs:
            rec = osv_vuln(vid, mod, cache_dir, fetch)
            ids = {vid, *(rec.get("aliases") or [])}
            cves = sorted(i for i in ids if i.startswith("CVE-"))
            seen.update((c, eco, name, ver) for c in cves)
            listed = [kev[c] for c in cves if c in kev]
            here = [e for e in listed if kev_applies(e, eco, name)]
            f = {"eco": eco, "name": name, "version": ver, "id": vid, "aliases": sorted(ids - {vid}),
                 "severity": severity(rec), "exploited": bool(here),
                 "summary": (rec.get("summary") or rec.get("details") or "")[:200],
                 "fixed": fixed_for(rec, eco, name, ver), "used_by": inv[key]}
            if listed and not here:
                e = listed[0]
                f["exploited_elsewhere"] = " ".join(x for x in (e.get("vendorProject"), e.get("product")) if x)
            findings.append(f)
    # exploited CVEs no advisory ties to a package yet: the KEV product is an installed package's name
    by_name = {}
    for k in inv:
        by_name.setdefault(norm(k[1].split("/")[-1]), []).append(k)
    cutoff = time.strftime("%Y-%m-%d", time.gmtime(now - KEV_RECENT_DAYS * 86400))
    for cve, e in kev.items():
        if str(e.get("dateAdded") or "") < cutoff:
            continue
        keys = by_name.get(norm(e.get("product"))) or []
        keys = [k for k in keys if (cve, *k) not in seen and kev_applies(e, k[0], k[1])]
        if not keys:
            continue
        try:
            rec = osv_vuln(cve, "", cache_dir, fetch)
        except (OSError, ValueError, urllib.error.URLError):
            continue
        ranges = text_ranges(rec)
        for k in keys:
            if ranges and in_ranges(k[2], ranges):
                findings.append({"eco": k[0], "name": k[1], "version": k[2], "id": cve,
                                 "aliases": sorted(rec.get("aliases") or []), "severity": "CRITICAL",
                                 "exploited": True, "summary": (e.get("vulnerabilityName") or "")[:200],
                                 "fixed": sorted({r["fixed"] for r in ranges if r.get("fixed")
                                                   and vkey(r["fixed"]) > vkey(k[2])}, key=vkey),
                                 "used_by": inv[k], "matched_by": "CISA product name + the CVE's version ranges"})
    rank = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "UNKNOWN": 4}
    findings.sort(key=lambda f: (not f["exploited"], rank.get(f["severity"], 4), f["name"]))
    return findings


def fix_hint(f, owner, tool):
    """What to run (or wait for) to get rid of one finding in one place."""
    to = f" (fixed in {', '.join(f['fixed'][:3])})" if f["fixed"] else ""
    if owner == "machine" and tool.startswith("npm -g "):
        return f"a machine-wide tool: `box request` an update of {tool[7:]}{to}"
    if owner == "machine":
        return f"part of {tool}; treehouse updates it every night, so its newest release still has it{to}"
    if tool.startswith("npm -g "):
        top = tool[7:]
        return f"npm i -g {top}@latest" + (to if top == f["name"] else f" (it brings {f['name']}{to})")
    if tool.startswith("uv tool "):
        return f"uv tool upgrade {tool[8:]}" + to
    if tool.startswith("pipx "):
        return f"pipx upgrade {tool[5:]}" + to
    if tool.startswith("go install "):
        return f"reinstall {tool[11:]} with `go install ...@latest`" + to
    if tool == "cargo install":
        return f"cargo install {f['name']}" + to
    return to.strip()


def run(homes, state_dir, fetch=http_json, agents_dir="/opt/sharedbox/agents", opt="/opt/sharedbox"):
    """Scan, write <state_dir>/vulns.json (world-readable: package names only), return the report."""
    t0 = time.time()
    rep = {"checked": int(t0), "ok": True, "error": ""}
    try:
        inv = inventory(homes, agents_dir, opt)
        kev, kev_version = kev_load(os.path.join(state_dir, "vulns-cache", "kev.json"), fetch)
        findings = scan(inv, kev, os.path.join(state_dir, "vulns-cache"), fetch)
        rep.update(packages=len(inv), kev_version=kev_version, findings=findings,
                   exploited=sum(1 for f in findings if f["exploited"]),
                   critical=sum(1 for f in findings if f["severity"] == "CRITICAL"))
    except (OSError, ValueError, urllib.error.URLError) as e:
        old = {}
        try:
            with open(os.path.join(state_dir, "vulns.json")) as f:
                old = json.load(f)
        except (OSError, ValueError):
            pass
        rep = dict(old, ok=False, error=f"{type(e).__name__}: {e}"[:300], tried=int(t0))
    rep["seconds"] = round(time.time() - t0, 1)
    path = os.path.join(state_dir, "vulns.json")
    with open(path + ".tmp", "w") as f:
        json.dump(rep, f)
    os.chmod(path + ".tmp", 0o644)
    os.replace(path + ".tmp", path)
    return rep
