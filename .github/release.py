#!/usr/bin/env python3
"""Nightly test releases of treehouse, and draft notes for the stable ones made by hand.

  release.py nightly-plan          (.github/workflows/nightly.yml) the commit tonight's nightly is made of: main, when
                                   it moved since the newest release (stable or nightly) and its quick checks passed.
                                   The VM tests then run on it
  release.py nightly SHA [--dry-run]   make vX.Y.Z-nightly.YYYYMMDD.N, a GitHub pre-release, of that tested commit.
                                   X.Y.Z is the next minor after the newest stable release.
  release.py notes [TARGET]        print a draft of notes for a stable release of TARGET (default origin/main):
                                   every pull request since the newest stable release. A person rewrites it for
                                   people (CONTRIBUTING.md, "Releases") as share/whatsnew/X.Y.Z.md, before the release
  release.py ready X.Y.Z TARGET    may TARGET be released as X.Y.Z? It has its share/whatsnew/X.Y.Z.md, a version after
                                   every other stable one, and packages at least as new

  release.py security-plan         (.github/workflows/security.yml) does the newest stable NixOS release need today's
                                   nixpkgs? Its new flake.lock, nothing when it doesn't
  release.py security-commit       TAG, LOCK and WHY of the plan (environment) as a commit on SECURITY_BRANCH, to test
  release.py security-publish TAG SHA   the tests passed: release that commit as TAG ([nixos-]vX.Y.Z+1)

  release.py image-files ISO DIR SHA   (image.yml) the USB installer image of commit SHA as files for a release: the image, in
                                   parts when it is over GitHub's limit for one file, treehouse-stick, and a description
                                   with every checksum
  release.py image-check DIR SHA256    those files are complete and are exactly the image that was tested
  release.py image-copy TAG        (release-image.yml) give the stable release TAG the image of the nightly made of the same
                                   commit: that file passed the installation test. Without one: need=build
  release.py image-attach TAG DIR SHA256
  release.py withdraw TAG "WHY" [--publish]   take a bad release back: machines skip it, those on it go to the best other
                                   one, and what that is gets printed. WHY is one sentence for the people who read it on
                                   their dashboard. Nothing is made without --publish, and nothing takes it back after

Machines install only stable releases unless UPDATE_FOLLOW=nightly. Stdlib only; uses git and gh.

Release lines (RELEASE_LINE at the repo root): main is the NixOS line, tagged nixos-vX.Y.Z (and
nixos-vX.Y.Z-nightly...). The older Debian/Ubuntu line (branch release/2.4) had plain vX.Y.Z tags. Updaters before the
NixOS line only look at plain vX.Y.Z tags, so a Debian/Ubuntu machine never even sees a NixOS-only release and
stays on its line; the NixOS updater only looks at nixos- tags.
"""
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def release_line(root=HERE):
    try:
        with open(os.path.join(root, "RELEASE_LINE")) as f:
            return f.read().strip()
    except OSError:
        return ""


def use_line(prefix):
    """Tags of the release line with PREFIX ("" = Debian/Ubuntu's vX.Y.Z, "nixos-" = the NixOS line)."""
    global PREFIX, STABLE_RE, NIGHTLY_RE
    PREFIX = prefix
    STABLE_RE = re.compile(r"^" + re.escape(PREFIX) + r"v(\d+)\.(\d+)\.(\d+)$")
    NIGHTLY_RE = re.compile(r"^" + re.escape(PREFIX) + r"v(\d+)\.(\d+)\.(\d+)-nightly\.(\d{8})\.(\d+)$")


use_line("nixos-" if release_line() == "nixos" else "")
PLAIN_STABLE_RE = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
PR_RE = re.compile(r"\(#(\d+)\)\s*$|^Merge pull request #(\d+)\b")
CHECKS_WORKFLOW = "checks.yml"


def version_key(tag):
    """Sort key: a stable X.Y.Z comes after every X.Y.Z-nightly; None for any other tag."""
    m = STABLE_RE.match(tag)
    if m:
        return tuple(map(int, m.groups())) + (1, 0, 0)
    m = NIGHTLY_RE.match(tag)
    if m:
        a, b, c, day, n = map(int, m.groups())
        return (a, b, c, 0, day, n)
    return None


WITHDRAWN = "-withdrawn"   # the tag that takes a release back, on the same commit (lib/sharedbox-update)


def commit_of(ref):
    return sh("git", "rev-parse", "--verify", "-q", f"{ref}^{{commit}}", check=False)


def withdrawn(tags):
    """The releases among TAGS that were taken back, as the machines see it: only a tag on the release's own commit counts."""
    return {t for t in tags if version_key(t) and t + WITHDRAWN in tags and commit_of(t) == commit_of(t + WITHDRAWN)}


def floor_of(tag):
    """The lowest version a machine that ran TAG may go back to, as a version key; None when it names none."""
    return version_key(f"{PREFIX}v" + sh("git", "show", f"{tag}:share/update-floor", check=False).strip())


def newest(tags, stable_only=False):
    pick = [t for t in tags if version_key(t) and (not stable_only or STABLE_RE.match(t))]
    return max(pick, key=version_key) if pick else ""


def nightly_tag(stable, day, run, line_start=""):
    """The nightly after STABLE ([nixos-]vX.Y.Z): the next minor version, dated DAY (YYYYMMDD), run number RUN.
    A line with no stable release yet starts at the next major after LINE_START (the newest plain vX.Y.Z)."""
    if stable:
        a, b, _ = map(int, STABLE_RE.match(stable).groups())
        return f"{PREFIX}v{a}.{b + 1}.0-nightly.{day}.{run}"
    if PREFIX and line_start:
        a = int(PLAIN_STABLE_RE.match(line_start).group(1))
        return f"{PREFIX}v{a + 1}.0.0-nightly.{day}.{run}"
    return f"{PREFIX}v0.1.0-nightly.{day}.{run}"


def pr_numbers(subjects):
    """Pull request numbers in SUBJECTS (squash "... (#N)" or "Merge pull request #N ..."), oldest first, once."""
    seen = []
    for s in subjects:
        m = PR_RE.search(s)
        n = int(m.group(1) or m.group(2)) if m else None
        if n and n not in seen:
            seen.append(n)
    return seen


def clean_title(title):
    return re.sub(r"\s*\(#\d+\)\s*$", "", title).strip()


def release_note(body):
    """The text under a "Release note(s)" heading in a pull request body, or ''."""
    m = re.search(r"^#{1,4}\s*Release notes?\s*$(.*?)(?=^#{1,4}\s|\Z)", body or "", re.M | re.S | re.I)
    return m.group(1).strip() if m else ""


def render(items):
    """Markdown list, one line (or the PR's own release note) per item: dicts with number, title, body."""
    out = []
    for it in items:
        ref = f" (#{it['number']})" if it.get("number") else ""
        note = release_note(it.get("body", ""))
        if note:
            first, *rest = note.splitlines()
            out.append(f"- {first.lstrip('- ').strip()}{ref}")
            out.extend("  " + line if line.strip() else "" for line in rest)
        else:
            out.append(f"- {clean_title(it['title'])}{ref}")
    return "\n".join(out)


def sh(*args, check=True):
    r = subprocess.run(args, capture_output=True, text=True)
    if check and r.returncode:
        sys.exit(f"{' '.join(args[:3])} failed: {r.stderr.strip()[-400:]}")
    return r.stdout.strip()


def tags():
    return sh("git", "tag", "--list", f"{PREFIX}v*").splitlines()


def plain_stable():
    plain = [t for t in sh("git", "tag", "--list", "v*").splitlines() if PLAIN_STABLE_RE.match(t)]
    return max(plain, key=lambda t: tuple(map(int, PLAIN_STABLE_RE.match(t).groups()))) if plain else ""


def changes(since, target):
    """[{number, title, body}] for every change on TARGET's first-parent line after SINCE."""
    rng = f"{since}..{target}" if since else target
    subjects = sh("git", "log", "--first-parent", "--reverse", "--format=%s", rng).splitlines()
    items, done = [], set()
    for s in subjects:
        nums = pr_numbers([s])
        if not nums:
            items.append({"number": None, "title": s, "body": ""})
            continue
        if nums[0] in done:
            continue
        done.add(nums[0])
        raw = sh("gh", "pr", "view", str(nums[0]), "--json", "number,title,body", check=False)
        items.append(json.loads(raw) if raw else {"number": nums[0], "title": s, "body": ""})
    return items


def checks_passed(sha):
    """'yes', 'no' or 'pending' for main's checks on SHA."""
    raw = sh("gh", "run", "list", "--workflow", CHECKS_WORKFLOW, "--commit", sha, "--json", "status,conclusion",
             check=False)
    runs = json.loads(raw or "[]")
    if any(r.get("conclusion") == "success" for r in runs):
        return "yes"
    if not runs or any(r.get("status") != "completed" for r in runs):
        return "pending"
    return "no"


def nightly_plan():
    target = sh("git", "rev-parse", "origin/main^{commit}")
    last = newest(tags())
    if last and sh("git", "rev-parse", f"{last}^{{commit}}") == target:
        print(f"nothing new on main since {last}")
        return 0
    passed = checks_passed(target)
    if passed != "yes":
        print(f"main ({target[:12]}) checks: {passed}; no nightly tonight")
        return 1 if passed == "no" else 0
    print(f"testing {target} for tonight's nightly")
    output(sha=target)
    return 0


def nightly(sha, dry_run):
    """The release of the commit that was tested, also when main has moved on since, with the installer image that was tested."""
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        print("nightly needs the full commit that was tested")
        return 2
    target = sh("git", "rev-parse", f"{sha}^{{commit}}")
    all_tags = tags()
    last = newest(all_tags)
    tag = nightly_tag(newest(all_tags, stable_only=True), time.strftime("%Y%m%d", time.gmtime()),
                      os.environ.get("GITHUB_RUN_NUMBER", "0"), plain_stable())
    body = (f"Nightly test release of main. Only machines set to follow nightly releases install it.\n\n"
            f"## Since {last or 'the start'}\n\n{render(changes(last, target))}\n")
    print(tag)
    print(body)
    if dry_run:
        return 0
    notes = os.path.join(os.environ.get("RUNNER_TEMP", "/tmp"), "nightly-notes.md")
    with open(notes, "w") as f:
        f.write(body)
    sh("gh", "release", "create", tag, "--target", target, "--prerelease", "--latest=false",
       "--title", f"treehouse {tag[len(PREFIX) + 1:]}" + (" for NixOS" if PREFIX else ""), "--notes-file", notes, *tested_image())
    return 0


# ---------- security releases ----------

SECURITY_BRANCH = "security-candidate"
SECURITY_DAYS = 7      # a release at least this often, as long as nixpkgs moves
# what a stranger or another account can reach first: a change in one of these doesn't wait for the week to end
URGENT = {"Linux": "linuxPackages.kernel", "OpenSSH": "openssh", "OpenSSL": "openssl", "systemd": "systemd", "sudo": "sudo",
          "glibc": "glibc", "Tailscale": "tailscale", "Docker": "docker", "runc": "runc", "containerd": "containerd",
          "Nix": "nix", "cloudflared": "cloudflared", "curl": "curl", "git": "git"}
NIX = ("nix", "--extra-experimental-features", "nix-command flakes")


def nixpkgs_lock(text):
    """(rev, date) of the nixpkgs a flake.lock pins; ("", 0) when it has none."""
    lk = (json.loads(text or "{}").get("nodes", {}).get("nixpkgs") or {}).get("locked") or {}
    return lk.get("rev", ""), int(lk.get("lastModified") or 0)


def security_tag(stable):
    a, b, c = map(int, STABLE_RE.match(stable).groups())
    return f"{PREFIX}v{a}.{b}.{c + 1}"


def security_from():
    """(the release a security release is built on, its tag): the newest stable one that stands, numbered after every one
    there is, the withdrawn ones too. ("", "") when that would take machines back below what a withdrawn one requires: they'd
    install it as a newer version."""
    every = tags()
    gone = withdrawn(every)
    base = newest([t for t in every if t not in gone], stable_only=True)
    if not base:
        return "", ""
    for t in gone:
        if STABLE_RE.match(t) and version_key(t) > version_key(base) and (floor_of(t) or version_key(t)) > version_key(base):
            print(f"{t} was withdrawn and machines on it can't go back to {base}: this needs a new release made by hand")
            return "", ""
    return base, security_tag(newest(every, stable_only=True))


def package_versions(rev):
    """{name: version and patches} of URGENT in that nixpkgs. Fixes often come as a patch to the same version."""
    want = "; ".join(f'"{k}" = d p.{v}' for k, v in URGENT.items())
    expr = (f'let p = (builtins.getFlake "github:NixOS/nixpkgs/{rev}").legacyPackages.x86_64-linux; '
            "d = x: [ (x.version or \"\") (map (y: baseNameOf (toString y)) (x.patches or [ ])) ]; in { " + want + "; }")
    return json.loads(sh(*NIX, "eval", "--impure", "--json", "--expr", expr))


def security_why(old, new, changed):
    """Why tonight's nixpkgs is worth a release: OLD and NEW are (rev, date); CHANGED(old rev, new rev) names packages.
    '' when it isn't."""
    if not new[0] or new[0] == old[0] or new[1] <= old[1]:
        return ""
    names = changed(old[0], new[0])
    if names:
        return "New versions of " + ", ".join(names) + "."
    if new[1] - old[1] >= SECURITY_DAYS * 86400:
        return "A week of package updates."
    return ""


def changed_packages(old, new):
    a, b = package_versions(old), package_versions(new)
    return [k for k in URGENT if a.get(k) != b.get(k)]


def output(**kw):
    with open(os.environ.get("GITHUB_OUTPUT", "/dev/stdout"), "a") as f:
        f.writelines(f"{k}={v}\n" for k, v in kw.items())


def security_plan():
    """Whether tonight's nixpkgs is worth a release, and the new flake.lock. Changes nothing: this job may not write."""
    base, tag = security_from()
    if not base:
        print("no stable release of this line to refresh")
        return 0
    tree = os.path.join(tempfile.mkdtemp(), "tree")
    sh("git", "worktree", "add", "--detach", tree, base)
    path = os.path.join(tree, "flake.lock")
    with open(path) as f:
        old = nixpkgs_lock(f.read())
    sh(*NIX, "flake", "update", "nixpkgs", "--flake", tree)
    with open(path) as f:
        text = f.read()
    new = nixpkgs_lock(text)
    why = security_why(old, new, changed_packages)
    if not why:
        print(f"{base} is fresh enough (nixpkgs {old[0][:12]}, newest {new[0][:12]})")
        return 0
    checks = json.loads(sh(*NIX, "eval", "--json", f"{tree}#checks.x86_64-linux", "--apply", "builtins.attrNames"))
    print(f"{tag}: {why}")
    output(tag=tag, why=why, lock=base64.b64encode(text.encode()).decode(), tests=json.dumps(checks))
    return 0


def lock_is_nixpkgs_only(old, new):
    """The new flake.lock differs from the old one only in which NixOS/nixpkgs commit it pins."""
    a, b = json.loads(old), json.loads(new)
    lk = b["nodes"]["nixpkgs"]["locked"]
    if (lk.get("owner"), lk.get("repo"), lk.get("type")) != ("NixOS", "nixpkgs", "github"):
        return False
    a["nodes"]["nixpkgs"]["locked"] = lk
    return a == b


def on_nixos_channel(lock):
    """The pinned commit is on NixOS's own channel branch. Asked separately: GitHub also serves commits of forks under
    the original's name, and only the channel has been through NixOS's tests."""
    node = json.loads(lock)["nodes"]["nixpkgs"]
    ref = str((node.get("original") or {}).get("ref") or "")
    if not re.fullmatch(r"nixos-\d\d\.\d\d", ref):
        return False
    return sh("gh", "api", f"repos/NixOS/nixpkgs/compare/{node['locked']['rev']}...{ref}", "--jq", ".status",
              check=False) in ("ahead", "identical")


# GitHub refuses the workflow's own token a tag or release on a commit whose workflow files differ from the default
# branch's. So a security release carries main's workflows; machines never run them.
WORKFLOWS = ".github/workflows"


def security_commit(tag, lock, why):
    """The commit to test and release: the newest stable release with the planned flake.lock, on SECURITY_BRANCH."""
    base, now = security_from()
    if not base or now != tag:
        print(f"another release came out or was withdrawn meanwhile; nothing to do for {tag}")
        return 0
    if not lock_is_nixpkgs_only(sh("git", "show", f"{base}:flake.lock"), lock):
        sys.exit("the planned flake.lock changes more than NixOS's nixpkgs")
    if not on_nixos_channel(lock):
        sys.exit("the planned nixpkgs isn't on NixOS's channel branch")
    tree = os.path.join(tempfile.mkdtemp(), "tree")
    git = ("git", "-C", tree, "-c", "user.name=github-actions[bot]",
           "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com")
    sh("git", "worktree", "add", "--detach", tree, base)
    with open(os.path.join(tree, "flake.lock"), "w") as f:
        f.write(lock)
    sh(*git, "rm", "-rq", "--ignore-unmatch", WORKFLOWS)
    sh(*git, "checkout", "origin/main", "--", WORKFLOWS)
    sh(*git, "add", "-A")
    sh(*git, "commit", "-qm", f"flake: nixpkgs {time.strftime('%Y-%m-%d', time.gmtime(nixpkgs_lock(lock)[1]))}\n\n{why}")
    sha = sh(*git, "rev-parse", "HEAD")
    sh(*git, "push", "--force", "origin", f"{sha}:refs/heads/{SECURITY_BRANCH}")
    output(sha=sha)
    return 0


def security_publish(tag, sha):
    base, now = security_from()
    if not base or now != tag:
        print(f"another release came out or was withdrawn meanwhile; not releasing {tag}")
        return 0
    sh("git", "fetch", "-q", "origin", SECURITY_BRANCH)
    changed = [f for f in sh("git", "diff", "--name-only", base, sha).splitlines() if not f.startswith(WORKFLOWS + "/")]
    if sh("git", "rev-parse", f"{sha}^") != sh("git", "rev-parse", f"{base}^{{commit}}") or changed != ["flake.lock"] or \
            not lock_is_nixpkgs_only(sh("git", "show", f"{base}:flake.lock"), sh("git", "show", f"{sha}:flake.lock")):
        sys.exit(f"{sha} isn't {base} with a new nixpkgs")
    if sh("git", "diff", "--name-only", sha, "origin/main", "--", WORKFLOWS):
        sys.exit("main's workflows changed during the tests, so GitHub would refuse this release: again tomorrow night")
    why = sh("git", "log", "-1", "--format=%b", sha)
    body = f"Security and bug fixes for the system's packages; treehouse itself is the same as {base}.\n\n{why}\n"
    sh("gh", "release", "create", tag, "--target", sha, "--title", f"treehouse {tag[len(PREFIX) + 1:]} for NixOS",
       "--notes", body, *tested_image())
    return 0


# ---------- the USB installer image ----------
# GitHub takes files under 2 GiB. One part is a complete image that any other program can write too, so there are more only when
# there have to be.
PART_MAX = 2_000_000_000
IMAGE, IMAGE_INFO, STICK = "treehouse-installer.iso", "treehouse-installer.json", "treehouse-stick.py"


def file_sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while b := f.read(1 << 22):
            h.update(b)
    return h.hexdigest()


def image_files(iso, out, sha):
    import zoneinfo
    os.makedirs(out)
    size, parts, whole = os.path.getsize(iso), [], hashlib.sha256()
    count = -(-size // PART_MAX)
    with open(iso, "rb") as f:
        for i in range(count):
            name = IMAGE if count == 1 else f"{IMAGE}.part{i + 1}"
            h, left = hashlib.sha256(), PART_MAX
            with open(os.path.join(out, name), "wb") as p:
                while left and (b := f.read(min(1 << 22, left))):
                    for x in (h, whole):
                        x.update(b)
                    p.write(b)
                    left -= len(b)
            parts.append({"name": name, "size": os.path.getsize(os.path.join(out, name)), "sha256": h.hexdigest()})
    shutil.copyfile(os.path.join(HERE, "nix", "tools", "treehouse-stick"), os.path.join(out, STICK))
    with open(os.path.join(out, IMAGE + ".sha256"), "w") as f:
        f.writelines(f"{p['sha256']}  {p['name']}\n" for p in parts)
    with open(os.path.join(out, IMAGE_INFO), "w") as f:
        json.dump({"answers": 1, "hotspot": True, "start_app": True, "commit": sha, "size": size, "sha256": whole.hexdigest(), "parts": parts,
                   "zones": sorted(zoneinfo.available_timezones())}, f, indent=1)
    output(sha256=whole.hexdigest())
    return 0


def image_check(d, sha256):
    """The files to attach, the description last: treehouse-stick only takes a release that has it."""
    with open(os.path.join(d, IMAGE_INFO)) as f:
        info = json.load(f)
    whole = hashlib.sha256()
    for p in info["parts"]:
        path = os.path.join(d, os.path.basename(p["name"]))
        if os.path.getsize(path) != p["size"] or file_sha(path) != p["sha256"]:
            sys.exit(f"{p['name']} isn't the file that was described")
        with open(path, "rb") as f:
            while b := f.read(1 << 22):
                whole.update(b)
    if not whole.hexdigest() == info["sha256"] == sha256:
        sys.exit("this isn't the image that was tested")
    names = [*(p["name"] for p in info["parts"]), IMAGE + ".sha256", STICK, IMAGE_INFO]
    return [os.path.join(d, n) for n in names]


def tested_image():
    """The files of the image job, when this version has an installer image (IMAGE_SHA256 is what the test was given)."""
    return image_check(os.environ["IMAGE_DIR"], os.environ["IMAGE_SHA256"]) if os.environ.get("IMAGE_SHA256") else []


def image_attach(tag, d, sha256):
    for path in image_check(d, sha256):
        sh("gh", "release", "upload", tag, path, "--clobber")
    return 0


def same_commit_nightly(tag, releases, commit_of):
    """The newest nightly with an image, made of the commit TAG is."""
    want = commit_of(tag)
    fits = [r["tag_name"] for r in releases if NIGHTLY_RE.match(r["tag_name"]) and not r.get("draft")
            and any(a["name"] == IMAGE_INFO for a in r.get("assets", [])) and commit_of(r["tag_name"]) == want]
    return max(fits, key=version_key) if fits else ""


def image_copy(tag):
    if not STABLE_RE.match(tag):
        print(f"{tag} isn't a stable release of this line")
        return 0
    releases = json.loads(sh("gh", "api", "repos/{owner}/{repo}/releases?per_page=100"))
    if any(r["tag_name"] == tag and any(a["name"] == IMAGE_INFO for a in r["assets"]) for r in releases):
        print(f"{tag} has its image")
        return 0
    commit = sh("git", "rev-parse", f"{tag}^{{commit}}")
    found = same_commit_nightly(tag, releases, lambda t: sh("git", "rev-parse", "-q", "--verify", f"{t}^{{commit}}", check=False))
    if not found:
        has = sh("git", "cat-file", "-t", f"{commit}:nix/tests/install-vm.py", check=False) == "blob"
        print(f"no nightly of {commit[:12]} has an image" + ("" if has else ", and this version has no installer test: no image"))
        output(**({"need": "build", "sha": commit} if has else {}))
        return 0
    d = tempfile.mkdtemp(dir=os.environ.get("RUNNER_TEMP"))
    sh("gh", "release", "download", found, "--dir", d)
    with open(os.path.join(d, IMAGE_INFO)) as f:
        info = json.load(f)
    if info["commit"] != commit:
        sys.exit(f"the image of {found} is of another commit")
    print(f"the image of {found}")
    return image_attach(tag, d, info["sha256"])


def withdraw(tag, why, publish):
    """A second tag instead of touching the first: release tags are protected against being moved or deleted, and so is this
    one (same prefix), so nobody can take a withdrawal back or make one silently disappear either."""
    every = tags()
    gone = withdrawn(every)
    why = " ".join(why.split())
    if not version_key(tag) or tag not in every:
        sys.exit(f"{tag} isn't a release of this line")
    if tag in gone:
        sys.exit(f"{tag} is withdrawn already")
    if tag + WITHDRAWN in every:
        sys.exit(f"{tag + WITHDRAWN} exists on another commit, so machines ignore it; release a newer version instead")
    if not 15 <= len(why) <= 300:
        sys.exit("say why in one sentence of 15 to 300 characters: people read it on their dashboard")
    stable = bool(STABLE_RE.match(tag))
    stand = [t for t in every if t not in gone and t != tag and version_key(t) and (STABLE_RE.match(t) or not stable)]
    low = floor_of(tag)
    ahead = [t for t in stand if version_key(t) > version_key(tag)]
    to = newest(ahead) or newest([t for t in stand if low and low <= version_key(t)])
    print(f"machines that don't have {tag} skip it: they stay on, or take, {newest(stand) or 'what they have'}")
    print(f"machines that run {tag} " + (f"go {'on' if ahead else 'back'} to {to} the next night" if to else
          "stay on it: it allows no older version. Release a fixed one soon; that is what helps them"))
    if not publish:
        print("nothing was made. The same with --publish withdraws it, for good")
        return 0
    sh("git", "tag", "-a", tag + WITHDRAWN, "-m", why, commit_of(tag))
    sh("git", "push", "origin", f"refs/tags/{tag + WITHDRAWN}")      # what machines go by; the rest is for readers
    sh("gh", "release", "edit", tag, "--prerelease", "--title", f"treehouse {tag[len(PREFIX) + 1:]} (withdrawn)")
    if stable and newest(stand, stable_only=True):
        sh("gh", "release", "edit", newest(stand, stable_only=True), "--latest")
    print(f"{tag} is withdrawn")
    return 0


def older_packages(target):
    """Why a stable release of TARGET would take security fixes away again, or ''."""
    base = newest(tags(), stable_only=True)
    if not base:
        return ""
    was, now = (nixpkgs_lock(sh("git", "show", f"{r}:flake.lock", check=False)) for r in (base, target))
    return "" if now[1] >= was[1] else (f"{target} has older packages than {base}: on main, run "
                                        "`nix flake update nixpkgs`, merge that, and release after it")


def notes(target):
    every = tags()
    since = newest([t for t in every if t not in withdrawn(every)], stable_only=True)
    if older_packages(target):
        print(older_packages(target), file=sys.stderr)
        return 1
    print(f"<!-- draft: changes from {since or 'the start'} to {target}; rewrite for people before release -->")
    print(render(changes(since, target)))
    return 0


def ready(version, target):
    """The last look before a stable release made by hand. The machines show share/whatsnew/X.Y.Z.md from the release itself,
    so it has to be in the commit: a text written on GitHub afterwards reaches no dashboard."""
    tag, bad = f"{PREFIX}v{version}", []
    if not STABLE_RE.match(tag):
        bad.append(f"{version} isn't a version like 3.1.0")
    elif newest(tags(), stable_only=True) and version_key(tag) <= version_key(newest(tags(), stable_only=True)):
        bad.append(f"{tag} doesn't come after {newest(tags(), stable_only=True)}")
    if not re.search(r"^- ", sh("git", "show", f"{target}:share/whatsnew/{version}.md", check=False), re.M):
        bad.append(f"{target} has no share/whatsnew/{version}.md that says what changed")
    if older_packages(target):
        bad.append(older_packages(target))
    print("\n".join(bad) or f"ready: gh release create {tag} --target {sh('git', 'rev-parse', target + '^{commit}')} "
          f"--title 'treehouse {version} for NixOS' --notes-file share/whatsnew/{version}.md")
    return 1 if bad else 0


def main(argv):
    if argv == ["nightly-plan"]:
        return nightly_plan()
    if argv[:1] == ["nightly"] and len(argv) > 1:
        return nightly(argv[1], "--dry-run" in argv)
    if argv[:1] == ["notes"]:
        return notes(argv[1] if len(argv) > 1 else "origin/main")
    if argv[:1] == ["image-files"] and len(argv) == 4:
        return image_files(*argv[1:])
    if argv[:1] == ["image-check"] and len(argv) == 3:
        return 0 if image_check(*argv[1:]) else 1
    if argv[:1] == ["image-copy"] and len(argv) == 2:
        return image_copy(argv[1])
    if argv[:1] == ["image-attach"] and len(argv) == 4:
        return image_attach(*argv[1:])
    if argv[:1] == ["ready"] and len(argv) == 3:
        return ready(*argv[1:])
    if argv == ["security-plan"]:
        return security_plan()
    if argv == ["security-commit"]:
        return security_commit(os.environ["TAG"], base64.b64decode(os.environ["LOCK"]).decode(), os.environ["WHY"])
    if argv[:1] == ["security-publish"] and len(argv) == 3:
        return security_publish(*argv[1:])
    if argv[:1] == ["withdraw"] and len([a for a in argv if a != "--publish"]) == 3:
        return withdraw(*[a for a in argv[1:] if a != "--publish"], "--publish" in argv)
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
