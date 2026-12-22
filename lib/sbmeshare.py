"""`box me share`: agent sessions the person picked, as one local file for somebody else. Never uploads.

~/me hides secrets already (lib/sbsecrets.py). For a stranger more has to go, and no filter knows every kind of personal data. So this
starts from what is allowed, not from what is forbidden: the file holds the conversation (prompts and replies) and, of each tool call,
its name, how long it took and whether it failed. A tool's output never goes in: it is files, databases, mail and customers' data in
forms without end. Commands go in only with --with-commands, reasoning only with --with-thinking.

Quoted material (code blocks, tables, pasted blocks) is left out too unless --with-quotes: agents repeat a tool's output in their answers.

From what is left, everything recognised as personal is replaced (Scrub), with JSON escapes undone first, so `\\n/home/ada` is seen. The
finished files are then searched plainly, by other code than the one that cleaned them, for every name known. The person reads a preview
and says yes before the files count as ready (`ready`), and what was marked private by then counts. What nobody can recognise stays in,
and every text here says so."""

import collections
import contextlib
import hashlib
import html
import ipaddress
import json
import os
import pwd
import re
import subprocess
import time
import unicodedata

import sbme
import sbsecrets

try:
    import fcntl
except ImportError:
    fcntl = None

PRIVATE_FILE = ".never-shared.json"
SHARED_DIR = "sessions-to-share"
KINDS = ("sessions", "projects", "words")
LEFT_OUT = "[left out: someone else's data]"
_NAMEY = r"[^\W\d_](?:[^\W\d_]|['\u2019\-](?=[^\W\d_]))"
_DOMAIN_OK = set("""github.com gitlab.com npmjs.com npmjs.org registry.npmjs.org pypi.org python.org docs.python.org nodejs.org developer.mozilla.org
w3.org stackoverflow.com wikipedia.org en.wikipedia.org google.com googleapis.com fonts.googleapis.com anthropic.com claude.ai openai.com
docker.com hub.docker.com cloudflare.com vercel.com nextjs.org react.dev tailwindcss.com typescriptlang.org sqlite.org kernel.org
debian.org ubuntu.com nixos.org crates.io docs.rs rust-lang.org go.dev pkg.go.dev example.com example.net example.org localhost.com""".split())
_TLD = "com|net|org|io|app|dev|co|ca|uk|de|fr|es|it|nl|eu|us|ai|me|info|biz|xyz|site|online|shop|store|tech|cloud|edu|gov|ch|at|be|se|no|dk|pl|in|au|jp|br|gg|tv"
_MONTH = "jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec"
_STREET = "street|st|road|rd|avenue|ave|lane|ln|drive|dr|boulevard|blvd|court|ct|way|place|pl|crescent|cres|terrace|square|highway|hwy"
_NOT_SAID = ("not|wrong|incorrect|invalid|required|hidden|too|set|stored|missing|empty|optional|never|always|being|reset|sent|saved|asked|kept|read|now|also|only|what|"
             "in|on|for|from|a|an|the|used|shown|needed|unset|null|none|undefined|string|field|\\[")


def _real_ip(s):
    try:
        a = ipaddress.ip_address(s)
    except ValueError:
        return False
    return not (a.is_loopback or a.is_unspecified)


def _luhn(s):
    d = [int(c) for c in s if c.isdigit()][::-1]
    return 13 <= len(d) <= 19 and len(set(d)) > 1 and (sum(d[::2]) + sum(sum(divmod(2 * x, 10)) for x in d[1::2])) % 10 == 0


def _iban(s):
    s = re.sub(r"\s", "", s)
    return 15 <= len(s) <= 34 and int("".join(str(int(c, 36)) for c in s[4:] + s[:4])) % 97 == 1


def _random(v):
    return sbsecrets.randomish(v, 20) and "/" not in v or sbsecrets.entropy(v) > 4.6 and sbsecrets.randomish(v, 32)


# (kind, expression, test of what it found). Group "v" is what goes, or the whole match.
_WHAT = [(k, re.compile(rx), ok) for k, rx, ok in (
    ("public-key", r"\b(?:ssh-(?:rsa|ed25519)|ecdsa-sha2-\S+) AAAA[A-Za-z0-9+/=]+(?: [^\s\"'\\]+)?", None),
    ("email", r"(?<![\w.%+\-])[\w.%+\-]++@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}", None),
    ("machine", r"(?i)(?<![\w.\-])[\w\-]++(?:\.[\w\-]++)*?\.ts\.net\b|\bip-\d{1,3}(?:-\d{1,3}){3}\b", None),
    ("machine", r"(?<![\w.%+\-/])[a-z_][\w\-]{1,30}@(?P<v>[A-Za-z][\w\-]{2,}(?:\.[\w\-]+)*)", None),
    ("machine", r"(?m)(?:^|[\s;&|`(\"'])(?:ssh|mosh|scp|rsync)\s+(?:-\S+\s+(?:[^\s\-]\S*=\S+\s+)?)*(?P<v>[a-z][\w\-]{2,})(?=[\s:;\"'`)]|$)", None),
    ("password", r"(?i)\b(?:password|passphrase|passcode|passwd|pwd|pw|secret)\b(?:\s+(?:is|was|to|set to))?[^\w\n]{1,6}(?P<v>\"[^\"\n]{4,80}\"|'[^'\n]{4,80}')", None),
    ("password", r"(?i)\b(?:password|passphrase|passcode|pw|pin)\b(?:\s+(?:is|was)|\s*[:=])\s+(?!(?:" + _NOT_SAID + r")\b)(?P<v>[^\s,.;:!?\"'`\[]+(?: [^\s,.;:!?\"'`\[]+){0,5})", None),
    ("key-end", r"(?i)(?:sk-|ghp_|key|token|secret|password)[^\n]{0,24}?(?:\.{3}|…|\*{3,}|•{3,})(?P<v>[A-Za-z0-9]{3,8})\b", None),
    ("hardware-address", r"(?<![0-9A-Za-z:])(?:[0-9a-fA-F]{2}[:\-]){5}[0-9a-fA-F]{2}(?![0-9A-Za-z:])", None),
    ("connected-tool", r"mcp__\w[\w\-]*", None),
    ("ip", r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d]|\.\d)", _real_ip),
    ("ip", r"(?<![0-9A-Za-z:.])[0-9a-fA-F]{0,4}(?::[0-9a-fA-F]{0,4}){2,7}(?![0-9A-Za-z:])", _real_ip),
    ("id", r"(?<![0-9A-Za-z])[0-9a-fA-F]{8}-(?:[0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}(?![0-9A-Za-z])|(?<![0-9A-Za-z])[0-9a-fA-F]{32,}(?![0-9A-Za-z])", None),
    ("card", r"(?<![\w.\-])\d(?:[ \-]?\d){12,18}(?![\w\-]|\.\d)", _luhn),
    ("bank-account", r"(?<![A-Za-z0-9])[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,3})?(?![A-Za-z0-9])", _iban),
    ("phone", r"(?<![\w.+\-/])(?:\+\d{1,3}[ .\-]?(?:\(?\d{1,4}\)?[ .\-]?){2,5}\d{2,4}|\(\d{3}\) ?\d{3}[ .\-]\d{4}|\d{3}[.\-]\d{3}[.\-]\d{4}"
              r"|[2-9]\d{2}[2-9]\d{6}|0\d{2,4}[ /\-]\d{3,4}[ \-]?\d{3,4})(?![\w\-]|\.\d)", None),
    ("person-number", r"(?<![\w\-])\d{3}-\d{2}-\d{4}(?![\w\-])|(?i:\b(?:student|employee|customer|patient|member|account|passport|licen[cs]e|insurance|tax|sin|ssn)"
                      r"\b[ \-]?(?:number|no\.?|id|#)?\s*(?:is|:|=|#)?\s*)(?P<v>[A-Z]{0,3}\d{5,12})\b", None),
    ("birth-date", r"(?i)\b(?:born|birth(?:day|date)?|dob|date of birth)\b[^\n\d]{0,20}(?P<v>\d{1,4}[./\-]\d{1,2}[./\-]\d{1,4}|\d{1,2}\.? (?:" + _MONTH
                   + r")[a-z]* \d{4}|(?:" + _MONTH + r")[a-z]* \d{1,2}(?:st|nd|rd|th)?,? \d{4})", None),
    ("address", r"(?<![\w.])\d{1,5}[A-Za-z]? (?:[A-Z][\w'’\-]+ ){1,3}(?i:" + _STREET + r")\b\.?(?:[ ,]+(?:apt|unit|suite|#)\.? ?\w+)?", None),
    ("address", r"\b[A-ZÄÖÜ][\wäöüß\-]*(?:stra(?:ß|ss)e|str\.|weg|gasse|platz|allee) \d{1,4}[a-z]?\b", None),
    ("address", r"(?<![\w\-])[ABCEGHJ-NPRSTVXY]\d[A-Z] ?\d[A-Z]\d(?![\w\-])|(?<![\w\-])[A-Z]{1,2}\d[A-Z\d]? \d[ABD-HJLNP-UW-Z]{2}(?![\w\-])", None),
    ("repository", r"(?i)\b(?:github|gitlab|bitbucket)\.(?:com|org)[:/](?P<v>[\w.\-]+(?:/[\w.\-]+)?)", None),
    ("domain", r"(?i)(?<![\w.@/\-])(?:https?://)?(?P<v>[a-z0-9][a-z0-9\-]*(?:\.[a-z0-9\-]+)*\.(?:" + _TLD + r"))(?![\w\-]|\.\w|\()",
     lambda v: v.lower() not in _DOMAIN_OK and v.lower().removeprefix("www.") not in _DOMAIN_OK),
    ("domain", r"(?i)://(?P<v>[a-z0-9][a-z0-9\-]*(?:\.[a-z0-9\-]+)*\.[a-z]{2,})(?![\w\-]|\.\w)",
     lambda v: v.lower() not in _DOMAIN_OK and v.lower().removeprefix("www.") not in _DOMAIN_OK),
    ("random-text", r"(?<![A-Za-z0-9+/=_\-])(?<!/nix/store/)[A-Za-z0-9+/=_\-]{20,}", _random),
)]
_HOME = re.compile(r"(?P<b>(?<![\w.)\]}*@~\-])/(?:home|Users)/|[A-Za-z]:\\+Users\\+|(?<![A-Za-z0-9])-(?:home|Users)-)(?P<n>[\w.]+)")   # not app/home/page.tsx
_OTHERS = re.compile(r"\bbox\s+(?:msg|friends|invite|where|teammates|team|ask|requests)\b|/_box/(?:friends|people|owner)")
_TOKEN = re.compile(rf"{_NAMEY}+|[^\S\n]|.|\n")
_WORD = re.compile(r"(?<![\w@.])[A-Za-z][a-z]{2,19}(?![\w@])")
# names that are also ordinary words: taking them out would wreck the text and tell nobody anything
# the agents' own tools; any other name was given by whoever connected the tool, and can be a customer's
_TOOLS = set("""bash read write edit multiedit notebookedit glob grep ls exec exec_command shell command wait sleep apply_patch update_plan view_image write_stdin
agent task taskcreate taskupdate tasklist taskget taskstop taskoutput todowrite todoread webfetch websearch web_search web_fetch toolsearch skill monitor workflow
askuserquestion enterplanmode exitplanmode enterworktree exitworktree sendmessage send_message spawn_agent structuredoutput schedulewakeup lsp artifact
file_change file_search subagent list patch bashoutput killshell killbash croncreate crondelete cronlist reportfindings""".split())
_AGENTS = {"claude", "claude-sub", "codex", "opencode", "antigravity", "gemini", "cursor", "grok", "t3"}
_MODEL = re.compile(r"^(?:claude|gpt|gemini|grok|o\d|codex|llama|mistral|deepseek|qwen|kimi|glm)[\w.\-]{0,40}$", re.I)
_PLAIN = set("""root user users home admin test tests guest git nobody postgres mysql redis docker nginx www daemon backup backups build runner ubuntu node app apps
web api server servers main work dev prod shared public default demo local localhost linux box claude codex agent agents the and code project projects site website
docs data tools scripts config index client mobile desktop extension extensions library package template templates example examples notes resume blog store page
hello info contact support noreply reply sales billing security service account accounts notifications notify github gitlab anthropic openai google system owner
person someone anyone employee parent student teacher instructor alice jane email mailer team next react python service services""".split())


# ---------- what is private, on every machine ----------
# One entry per mark, {"kind", "what", "on", "at"}: the newest says whether it counts, so lists from several machines merge by themselves.

def _entries(home):
    try:
        with open(os.path.join(sbme.me_dir(home), PRIVATE_FILE), encoding="utf-8") as f:
            d = json.load(f)
    except FileNotFoundError:
        return []
    except (OSError, ValueError) as e:
        raise RuntimeError("the list of what is private can't be read") from e     # never share as if nothing were marked
    if isinstance(d, dict) and "marks" not in d:                                  # the first version: plain lists
        return [{"kind": k, "what": w, "on": True, "at": 0} for k in KINDS for w in d.get(k) or []]
    return d["marks"]


def merge_private(home, *lists):
    """Merge marks from other machines and homes into this one's. Returns all entries."""
    for more in lists:
        if not isinstance(more, list) or not all(isinstance(e, dict) and e.get("kind") in KINDS and isinstance(e.get("what"), str)
                                                 and isinstance(e.get("on"), bool) and isinstance(e.get("at"), (int, float)) for e in more):
            raise ValueError("not a list of marks")
    with _marks_lock(home):
        return _merge(home, *lists)


@contextlib.contextmanager
def _marks_lock(home):
    """One at a time: two marks made at the same moment are both kept."""
    os.makedirs(sbme.me_dir(home), mode=0o700, exist_ok=True)
    with open(os.path.join(sbme.me_dir(home), PRIVATE_FILE + ".lock"), "a") as f:
        if fcntl:
            fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _merge(home, *lists):
    best = {}
    had = _entries(home)
    for e in [*had, *(x for more in lists for x in more)]:
        if isinstance(e, dict) and e.get("kind") in KINDS and isinstance(e.get("what"), str) and isinstance(e.get("at"), (int, float)):
            k = (e["kind"], e["what"])
            if k not in best or (e["at"], bool(e.get("on"))) > (best[k]["at"], best[k]["on"]):
                best[k] = {"kind": e["kind"], "what": e["what"], "on": bool(e.get("on")), "at": e["at"]}
    out = sorted(best.values(), key=lambda e: (e["kind"], e["what"]))
    if out != had:
        p = os.path.join(sbme.me_dir(home), PRIVATE_FILE)
        fd = os.open(p + ".sbme-tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"marks": out}, f, indent=1, ensure_ascii=False)
        os.replace(p + ".sbme-tmp", p)
    return out


def private_set(home, kind, what, on=True):
    """Mark, or unmark. Always later than the last mark for the same thing, also when that came from a clock running ahead."""
    with _marks_lock(home):
        last = max((e["at"] for e in _entries(home) if (e["kind"], e["what"]) == (kind, what)), default=0)
        return _merge(home, [{"kind": kind, "what": what, "on": on, "at": max(time.time(), last + 1)}])


def private_list(home):
    return {k: [e["what"] for e in _entries(home) if e["kind"] == k and e["on"]] for k in KINDS}


def _parts(path):
    """A folder as its project has it, whoever's home and whichever machine it is in: /home/ada/shop/web, /home/adaq/Shop/web/ and
    ~/.t3/worktrees/shop/t3-1/web all start with "shop"."""
    parts = [x for x in re.split(r"[/\\]+", path.strip().casefold()) if x and x != "."]
    if parts and re.fullmatch(r"[a-z]:", parts[0]):
        parts = parts[1:]
    if parts and parts[0] in ("home", "users") and re.match(r"(?i)^(?:/|[a-z]:)", path.strip()):
        parts = parts[2:]
    elif parts and parts[0] in ("~", "$home"):
        parts = parts[1:]
    if parts[:2] == [".t3", "worktrees"]:
        parts = parts[2:3] + parts[4:]
    return parts


def _in_project(mark, cwd):
    """A name matches a folder of that name anywhere in the path, and one that starts with it (shop-wt, shop.old). A path matches itself,
    what is under it, and its last part as a name: a worktree or another home doesn't have the folders above. Rather too private than
    not private enough."""
    m, c = _parts(mark), _parts(cwd)
    if not m or not c:
        return False
    return any(x == m[-1] or x.startswith((m[-1] + "-", m[-1] + "_", m[-1] + ".")) for x in c) or c[:len(m)] == m


def private_sessions(mine, rows):
    """The ids of private rows: marked themselves, in a private folder, or started by a private one, however many helpers down."""
    bad = {r["id"] for r in rows if {r["id"], r["session"]} & set(mine["sessions"]) or any(_in_project(p, r["cwd"] or "") for p in mine["projects"])}
    names = {r["session"] for r in rows if r["id"] in bad} | set(mine["sessions"])
    while more := [r for r in rows if r["id"] not in bad and r["parent"] in names]:
        bad |= {r["id"] for r in more}
        names |= {r["session"] for r in more}
    return bad


def covers(home, con):
    """[(kind, mark, how many sessions it covers)] of everything marked private; 0 is probably a typing mistake."""
    mine, rows = private_list(home), all_rows(con)
    out = [(k, w, len(private_sessions({**dict.fromkeys(KINDS, []), k: [w]}, rows))) for k in ("sessions", "projects") for w in mine[k]]
    for w in mine["words"]:
        like = "%" + re.sub(r"([%_\\])", r"\\\1", w) + "%"
        out.append(("words", w, con.execute("SELECT count(*) FROM (SELECT sid FROM messages WHERE text LIKE ?1 ESCAPE '\\' UNION SELECT id FROM sessions "
                                            "WHERE title LIKE ?1 ESCAPE '\\')", (like,)).fetchone()[0]))
    return out


def all_rows(con):
    return [dict(zip(sbme.SESSION_COLS, r)) for r in con.execute("SELECT * FROM sessions")]


# ---------- names this account can know of ----------

def _git(home, *args):
    try:
        return subprocess.run(["git", *args], capture_output=True, text=True, timeout=10, env={**os.environ, "HOME": home}).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def known_names(home, con, machines=(), domains=()):
    """{"person", "machine", "repository", "domain": names to take out}, other people's home folders on this machine, and the names that
    are known but too short or too ordinary to take out: the person looks at those."""
    out = {k: set() for k in ("person", "machine", "repository", "domain")}
    others = set()
    for p in pwd.getpwall():
        if not (1000 <= p.pw_uid < 60000 and p.pw_dir.startswith("/home/")) and p.pw_dir != home:
            continue
        full = p.pw_gecos.split(",")[0]
        out["person"] |= {p.pw_name, full, *full.split()}
        if p.pw_dir != home:
            others.add(p.pw_dir.rstrip("/"))
    name, email = _git(home, "config", "--global", "user.name"), _git(home, "config", "--global", "user.email")
    out["person"] |= {name, *name.split(), email.split("@")[0], *re.split(r"[\W\d_]+", name), *re.split(r"[\W\d_]+", email.split("@")[0])}
    out["machine"] |= {b for b, in con.execute("SELECT DISTINCT box FROM sessions") if b} | set(machines) | {os.uname().nodename.split(".")[0]}
    try:
        with open(os.path.join(home, ".ssh", "config")) as f:
            out["machine"] |= {w for line in f if line.strip().lower().startswith("host ") for w in line.split()[1:] if re.fullmatch(r"[\w\-]+", w)}
    except OSError:
        pass
    out["domain"] |= {d for d in domains if d}
    for d in sorted(os.listdir(home)):
        try:
            with open(os.path.join(home, d, ".git", "config")) as f:
                m = re.search(r"url = \S+[:/]([\w.\-]+)/([\w.\-]+?)(?:\.git)?\s", f.read())
        except OSError:
            continue
        if m:
            out["person"].add(m[1])
            out["repository"].add(m[2])
    use = {k: {x for x in v if len(x) >= 3 and x.lower() not in _PLAIN and re.search(r"[^\W\d_]", x)} for k, v in out.items()}
    plain = {x for k, v in out.items() for x in v - use[k] if len(x) >= 2 and re.search(r"[^\W\d_]", x)}
    plain |= {p[0] for c, in con.execute("SELECT DISTINCT cwd FROM sessions WHERE cwd IS NOT NULL") if (p := _parts(c)) and not p[0].startswith(".")}
    return use, others, plain - {"root"}


def own_homes(home, con):
    """The account names this history was made under, on any machine: an agent's transcript lies in its own person's home."""
    out = {os.path.basename(home.rstrip("/"))}
    for p, in con.execute("SELECT DISTINCT path FROM sessions WHERE path LIKE '/home/%' OR path LIKE '/Users/%'"):
        out.add(p.split("/")[2])
    return out


def _loose(name):
    """oak-box is also found as oakbox's cousins: oak box, oak_box, oak.box."""
    return r"[\W_]{1,3}".join(re.escape(w) for w in re.split(r"[\W_]+", name) if w) or re.escape(name)


def _bare(t):
    """Without accents, invisible characters and other ways to write the same letters."""
    t = unicodedata.normalize("NFKD", t)
    return "".join(c for c in t if unicodedata.category(c) not in ("Mn", "Cf"))


def _forms(name):
    return {unicodedata.normalize("NFC", name), unicodedata.normalize("NFD", name), _bare(name)}


def _tidy(t):
    """What nobody sees when reading goes, so a name can't hide behind it: invisible characters, *marks* inside a word, &eacute;."""
    if not t.isascii():
        t = "".join(chr(ord(c) - 0xfee0) if "\uff01" <= c <= "\uff5e" else c for c in t if unicodedata.category(c) != "Cf")       # full-width letters
    t = re.sub(r"(?<=[^\W\d_])[*`~]{1,3}(?=[^\W\d_])", "", t)
    return re.sub(r"&[A-Za-z]{3,8};", lambda m: u if (u := html.unescape(m[0])).isalpha() else m[0], t)


_FENCE = re.compile(r"(?ms)(?:(?<=[^`\n])(?=`)|^[ \t]*)(`{3,}|~{3,})[^`\n]*\n.*?(?:^[ \t]*\1[`~]*[ \t]*$|\Z)")
_PASTED = re.compile(r"(?s)<(pasted_content|table|pre|code|file|document|log)\b[^>]*>.*?(?:</\1\s*>|\Z)")
_QUOTED_LINE = re.compile(r"^(?:\s*\||\s*>|(?: {4}|\t)\S|\s*[\[{\]}],?\s*$|\s*\"[^\"\n]+\"\s*:|[^|\n]+\|[^|\n]*\|)")


def unquote(text):
    """Without quoted material: code blocks, pasted blocks, tables, quoted and indented lines, JSON."""
    left = lambda t: f"[left out: {n} line{'s' * (n != 1)} of quoted text]" if (n := t.strip("\n").count("\n") + 1) else ""  # noqa: E731
    text = _PASTED.sub(lambda m: left(m[0]), text)
    text = _FENCE.sub(lambda m: left(m[0]), text)
    out, run = [], []

    def flush():
        if len(run) > 1 or run and run[0].lstrip()[:1] in "|>":
            out.append(left("\n".join(run)))
        else:
            out.extend(run)
        run.clear()
    for line in text.split("\n"):
        if _QUOTED_LINE.match(line) and not re.match(r"^\s*(?:[-*+]|\d+[.)])\s", line):
            run.append(line)
        else:
            flush()
            out.append(line)
    flush()
    return "\n".join(out)


class Scrub:
    """Takes who and where out of texts. The same thing gets the same number throughout one file."""

    def __init__(self, hider, names, words):
        self.h, self.count, self.ids = hider, collections.Counter(), {}
        self.names = {"word": set(words), **{k: set(v) for k, v in names.items()}}
        self.maybe, self.seen = set(), collections.Counter()
        self.build()

    def build(self):
        # campus.jobs@ is no person: a word from an address is a name when the texts write it with a capital
        self.names["person"] |= {w for w in self.maybe if self.seen[w.capitalize()] and self.seen[w.capitalize()] >= self.seen[w]}
        self.rx = []
        for kind, names in self.names.items():
            # from five letters on also inside longer words (Falconry); a word the person marked always
            inside = [f for n in names if len(n) >= 5 or kind == "word" for f in _forms(n)]
            whole = [f for n in names if len(n) < 5 and kind != "word" for f in _forms(n)]
            for ns, inner in ((inside, True), (whole, False)):
                if ns:
                    rx = "(?:" + "|".join(_loose(n) for n in sorted(ns, key=len, reverse=True)) + ")"
                    self.rx.append((kind, re.compile("(?i)" + (rx if inner else rf"(?<![^\W_]){rx}(?![^\W_])")), inner))

    def learn(self, text):
        """Names that only the texts themselves give away: home folders and first.last in email addresses."""
        for t in views(text):
            for m in _HOME.finditer(t):
                n = m["n"].strip(".")
                if len(n) >= 3 and n.lower() not in _PLAIN:
                    self.names["person"].add(n)
            for m in _WHAT[1][1].finditer(t):
                parts = [w.lower() for w in re.split(r"[\W\d_]+", m[0].split("@")[0]) if len(w) >= 3]
                if len(parts) == 2:
                    self.maybe |= set(parts) - _PLAIN
        for w in _WORD.findall(text):
            self.seen[w] += 1

    def spans(self, text):
        out = []
        view = sbsecrets._View(text)
        for _ in range(sbsecrets.MAX_PEEL):
            t = view.text
            for kind, rx, ok in _WHAT:
                for m in rx.finditer(t):
                    a, b = m.span("v") if "v" in rx.groupindex and m["v"] is not None else m.span()
                    if ok is None or ok(t[a:b]):
                        out.append((view.at(a), view.to(b), kind, t[a:b]))
            out += [(view.at(m.start("n")), view.to(m.end("n")), "home", m["n"]) for m in _HOME.finditer(t)]
            for kind, rx, inner in self.rx:
                for m in rx.finditer(t):
                    a, b = m.span()
                    while inner and a and m.start() - a < 40 and (t[a - 1].isalnum() or t[a - 1] in "_-"):       # the whole word it stands in
                        a -= 1
                    while inner and b < len(t) and b - m.end() < 40 and t[b].isalnum():
                        b += 1
                    out.append((view.at(a), view.to(b), kind, t[a:b]))
            nxt = sbsecrets._rebuild(view, [(m.start(), m.end(), sbsecrets._unesc(m[0])) for m in sbsecrets._ESC.finditer(t)])
            if nxt is None or nxt.text == t:
                break
            view = nxt
        return out

    def __call__(self, text):
        if not isinstance(text, str) or not text:
            return text
        t = self.h.hide(_tidy(text))
        marks = [m.span() for m in sbsecrets.MARK.finditer(t)]
        done = []
        for a, b, kind, v in sorted((s for s in self.spans(t) if s[0] < s[1] and not any(s[0] < y and s[1] > x for x, y in marks)), key=lambda s: (s[0], -s[1])):
            if done and a < done[-1][1]:
                done[-1][1] = max(b, done[-1][1])
            else:
                done.append([a, b, kind, v])
        out, pos = [], 0
        for a, b, kind, v in done:
            out += (t[pos:a], "user" if kind == "home" and t[a:b] == v else self.mark(kind, v))
            pos = b
        t = "".join([*out, t[pos:]])
        # the tags are the same in every file this account shares: number them for this one only
        return sbsecrets.MARK.sub(lambda m: self.mark("secret", m[2]), t)

    def mark(self, kind, v):
        ids = self.ids.setdefault(kind, {})
        self.count[kind] += 1
        return f"[removed:{kind}:{ids.setdefault(v.lower(), len(ids) + 1)}]"


def views(text):
    """The text, and the text with one more layer of escapes undone each time."""
    out = [text]
    while len(out) < sbsecrets.MAX_PEEL:
        t = sbsecrets._ESC.sub(lambda m: sbsecrets._unesc(m[0]), out[-1])
        if t == out[-1]:
            break
        out.append(t)
    return out


# ---------- choosing ----------

def pick(con, projects=(), days=None, words=None):
    """Session rows to choose from, newest first: by project folder, age or search words."""
    rows = [dict(zip(sbme.SESSION_COLS, r)) for r in con.execute("SELECT * FROM sessions ORDER BY started DESC")]
    found = {r[0] for r in con.execute("SELECT DISTINCT m.sid FROM messages_fts f JOIN messages m ON m.id=f.rowid WHERE messages_fts MATCH ?", (words,))} if words else None
    return [r for r in rows if (not projects or any(_in_project(p, r["cwd"] or "") for p in projects))
            and (not days or (r["started"] or 0) >= time.time() - days * 86400) and (found is None or r["id"] in found)]


def by_id(con, ids):
    """The rows of these session ids, in this order; ValueError names one that doesn't exist."""
    out = []
    for i in ids:
        got = con.execute("SELECT * FROM sessions WHERE id=? OR session=?", (i, i)).fetchall()
        if not got:
            raise ValueError(f"there is no session {i}")
        out += [dict(zip(sbme.SESSION_COLS, r)) for r in got]
    return out


# ---------- writing ----------

def draft(home, chosen, con, machines=(), domains=(), commands=False, thinking=False, quotes=False, one_file=False):
    """Write the chosen session rows as a draft in ~/me/sessions-to-share/NAME: one chat-N.draft.jsonl each (or all in one) and
    preview.txt. Returns the summary; raises RuntimeError, with all of it deleted, when the search of the finished files finds anything."""
    if not sbme.cleaned(con):
        raise RuntimeError("the saved history hasn't been cleaned with today's rules yet, so passwords could still be in it: run box me clean first")
    mine = private_list(home)
    known, others, plain = known_names(home, con, machines, domains)
    scrub = Scrub(sbme.hider(home), known, mine["words"])
    own = own_homes(home, con)
    private = private_sessions(mine, all_rows(con))
    theirs = re.compile("|".join([re.escape(o) + r"(?![\w.\-])" for o in others] + [_OTHERS.pattern]))

    def foreign(text):
        """Somebody else's: an account of this machine, a home this history wasn't made in, or treehouse's messages and friends."""
        return any(theirs.search(t) or any(m["n"].strip(".") not in own and m["n"].strip(".").lower() not in _PLAIN for m in _HOME.finditer(t)) for t in views(text))
    rep = {"private": 0, "others": 0, "calls": 0, "commands_left_out": 0, "quotes_left_out": 0}
    rows = []
    for r in chosen:
        if r["id"] in private:
            rep["private"] += 1
        elif foreign((r["cwd"] or "") + "/"):
            rep["others"] += 1
        else:
            rows.append(r)
    if not rows:
        raise RuntimeError("nothing is left to share: all of it is private or somebody else's")
    for r in rows:
        for part in sbme._load(con, r["id"])[1:]:
            for x in part:
                scrub.learn("\n".join(v for v in x if isinstance(v, str)))
    scrub.build()

    def said(t):
        if quotes:
            return scrub(t)
        t = unquote(t)
        rep["quotes_left_out"] += len(re.findall(r"\[left out: \d+ lines? of quoted text\]", t))
        return scrub(t)
    chats, titles, read, texts = [], [], [], []
    for n, r in enumerate(rows, 1):
        if not one_file:
            scrub.ids = {}              # numbers count anew in every file, so two files can't be put together by them
        _, msgs, tools, blobs = sbme._load(con, r["id"])
        full, t0 = {b[0]: b for b in blobs}, r["started"] or 0
        items = [{"seq": m[1], "t": round((m[2] or t0) - t0), "role": m[3], "text": said(m[4] or "")} for m in msgs if thinking or m[3] != "thinking"]
        for t in tools:
            name = t[3] if (t[3] or "").lower() in _TOOLS else "connected tool"
            x = {"seq": t[1], "t": round((t[2] or t0) - t0), "tool": name, "seconds": t[6], "failed": bool(t[7])}
            rep["calls"] += 1
            if commands:
                a = full.get(t[1], (None,) * 5)[3] or t[4] or ""
                rep["commands_left_out"] += foreign(a)
                x["command"] = LEFT_OUT if foreign(a) else scrub(a)
            items.append(x)
        items.sort(key=lambda x: x["seq"])
        d = {"session": n if one_file else 1, "agent": r["agent"] if r["agent"] in _AGENTS else "other", "model": r["model"] if _MODEL.match(r["model"] or "") else None,
             "title": scrub(r["title"]), "active_seconds": r["active_s"], "steps": items}
        titles.append(d["title"] or "(no title)")
        chats.append(json.dumps(d, ensure_ascii=False) + "\n")
        texts.append(d["title"] or "")
        read.append(f"\n{'=' * 78}\n{n}. {titles[-1]}\n{'=' * 78}")
        for x in items:
            texts += [views(t)[-1] for t in (x.get("text"), x.get("command")) if t]
            who = {"user": "YOU", "assistant": "AGENT", "thinking": "AGENT, THINKING"}.get(x.get("role"), "OTHER") if "role" in x else None
            read.append(f"\n{who}:\n{x['text']}" if who else f"  - {x['tool']}, {x['seconds'] or 0:g} s{', failed' if x['failed'] else ''}"
                        + (f": {x['command']}" if x.get("command") else ""))
    names = look_at(texts, plain)
    size = sum(len(x) for x in read)
    pages, minutes = max(1, round(size / 2500)), max(1, round(size / 1200))
    head = (f"This is what the other side will be able to read: everything you and your agent wrote in {'this chat' if len(rows) == 1 else f'these {len(rows)} chats'}, about "
            f"{pages} page{'s' * (pages != 1)}, about {minutes} minute{'s' * (minutes != 1)} to read. The {'file also says' if one_file or len(rows) == 1 else 'files also say'} which agent and model it was and how long each step took.\n\n"
            "We removed the names, addresses and passwords we recognised. Some are always missed. Someone who knows you, or who searches for your\n"
            "projects, may still work out who you are. Don't share work for customers or a company this way: what it is about says whose it is.\n"
            "Once you send it, you can't take it back.\n\n"
            + ("Look at these first. They are still in it and may be people, companies or projects, the rarest first:\n  " + "\n  ".join(names) + "\n" if names else
               "We found nothing in it that looks like a name. That doesn't mean there is none.\n"))
    base = os.path.join(sbme.ensure_dir(home), SHARED_DIR)
    os.makedirs(base, mode=0o700, exist_ok=True)
    name = stem = f"sessions-{time.strftime('%Y%m%d-%H%M%S')}"
    n = 1
    while os.path.lexists(os.path.join(base, name)):
        n += 1
        name = f"{stem}-{n}"
    folder = os.path.join(base, name)
    os.mkdir(folder, 0o700)
    files = {"chats.draft.jsonl": "".join(chats)} if one_file else {f"chat-{i}.draft.jsonl": c for i, c in enumerate(chats, 1)}
    try:
        for f, text in {**files, PREVIEW: head + "\n".join(read) + "\n"}.items():
            _put(folder, f, text)
        left = collections.Counter()
        for f in files:
            left.update(check(os.path.join(folder, f), scrub))
        if left:
            raise RuntimeError("the finished file still had " + ", ".join(f"{n} {k}" for k, n in left.items()) + ", so it was deleted")
        _put(folder, ABOUT, json.dumps({"sessions": [r["id"] for r in rows], "ready": False, "sha": {f: _sha(os.path.join(folder, f)) for f in [*files, PREVIEW]}}))
    except BaseException:
        drop(home, name)
        raise
    rep.update(name=name, folder=folder, preview=os.path.join(folder, PREVIEW), files=sorted(files), sessions=len(rows), pages=pages, minutes=minutes,
               removed=dict(scrub.count), titles=titles, look_at=names)
    return rep


PREVIEW, ABOUT = "preview.txt", ".about.json"
_OURS = re.compile(r"chats?(?:-\d+)?(?:\.draft)?\.jsonl|preview\.txt|\.about\.json")


def _put(folder, name, text):
    fd = os.open(os.path.join(folder, name), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)


def _folder(home, name):
    if not re.fullmatch(r"sessions-[\d\-]+", name):
        raise RuntimeError(f"there is no draft called {name}")
    return os.path.join(sbme.me_dir(home), SHARED_DIR, name)


def _about(folder):
    with open(os.path.join(folder, ABOUT), encoding="utf-8") as f:
        return json.load(f)


def drop(home, name):
    """Delete a draft, or files that were ready: only what was made here, and the folder if nothing else is in it. Returns whether they
    were ready."""
    folder = _folder(home, name)
    done = os.path.exists(os.path.join(folder, ABOUT)) and _about(folder)["ready"]
    for f in os.listdir(folder) if os.path.isdir(folder) else ():
        if _OURS.fullmatch(f):
            os.unlink(os.path.join(folder, f))
    with contextlib.suppress(OSError):
        os.rmdir(folder)
    return done


def holds_private(home, con, only=None):
    """[(name, ready, why)] of drafts and finished files that hold something marked private by now."""
    base = os.path.join(sbme.me_dir(home), SHARED_DIR)
    mine, out = private_list(home), []
    private = private_sessions(mine, all_rows(con))
    for name in sorted(os.listdir(base)) if os.path.isdir(base) else ():
        folder = os.path.join(base, name)
        if only and name != only or not os.path.exists(os.path.join(folder, ABOUT)):
            continue
        a = _about(folder)
        why = ["a private session"] if private & set(a["sessions"]) else []
        for f in os.listdir(folder):
            if f.endswith(".jsonl") and mine["words"]:
                with open(os.path.join(folder, f), encoding="utf-8") as g:
                    flat = _flat(g.read())
                why += [f"the word {w}" for w in mine["words"] if any(x and x in t for t in flat for x in _words(w))]
        if why:
            out.append((name, a["ready"], ", ".join(dict.fromkeys(why))))
    return out


def ready(home, name, con):
    """The person read the preview and said yes: the drafts become the files. The caller has just fetched the marks of all machines.
    Refuses when anything is marked private by now, and when a draft or its preview changed."""
    folder = _folder(home, name)
    try:
        about = _about(folder)
    except FileNotFoundError:
        raise RuntimeError(f"there is no draft called {name}") from None
    if about["ready"]:
        raise RuntimeError(f"{name} is ready already")
    have = {r["id"] for r in all_rows(con)}
    if not set(about["sessions"]) <= have:
        raise RuntimeError("a session in it is gone from the history, so nobody can check it: make a new draft")
    if bad := holds_private(home, con, name):
        raise RuntimeError(f"it holds {bad[0][2]}, marked private since: make a new draft")
    for f, sha in about["sha"].items():
        if not os.path.exists(os.path.join(folder, f)) or _sha(os.path.join(folder, f)) != sha:
            raise RuntimeError("the draft or its preview changed after it was made: make a new one")
    out = []
    for f in about["sha"]:
        if f != PREVIEW:
            out.append(os.path.join(folder, f.replace(".draft.", ".")))
            os.replace(os.path.join(folder, f), out[-1])
    os.unlink(os.path.join(folder, PREVIEW))
    os.unlink(os.path.join(folder, ABOUT))
    _put(folder, ABOUT, json.dumps({"sessions": about["sessions"], "ready": True}))
    return out


def look_at(texts, plain):
    """What may be a name and is still in these cleaned texts, the rarest first: words with a capital side by side, a single one in the
    middle of a sentence that is never written small, every word in another script, and the known names that were not taken out."""
    found, small = collections.Counter(), set()
    texts = [re.sub(r"\[(?:removed:[a-z\-]+:\d+|left out: [^\]]*)\]", ".", t) for t in texts]
    for t in texts:
        small.update(re.findall(r"\b[a-z]{3,}\b", t))
    for t in texts:
        run, start = [], True
        for w in [*(m[0] for m in _TOKEN.finditer(t)), "."]:
            if w == " ":
                continue
            word = len(w) > 1 and w[0].isalpha()
            if word and w[0].isupper():
                run.append((w, start))
                start = False
                continue
            if 2 <= len(run) <= 5:
                found[" ".join(x for x, _ in run)] += 1
            elif len(run) == 1 and not run[0][1] and not run[0][0].isupper() and run[0][0].lower() not in small:
                found[run[0][0]] += 1
            run = []
            if word and ord(w[0]) > 0x24f:
                found[w] += 1
            start = not word and w not in ",'’\"(-/"
    whole = " ".join(texts).casefold()
    for n in plain:
        if k := len(re.findall(rf"(?<![^\W_]){re.escape(n.casefold())}(?![^\W_])", whole)):
            found[n] = k
    return [w for w, _ in sorted(found.items(), key=lambda x: (x[1], x[0].casefold()))]


def _sha(p):
    with open(p, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _words(name):
    """A name as the plain search looks for it: with its accents and without."""
    return {re.sub(r"[^\w]+|_", " ", x.casefold()).strip() for x in (unicodedata.normalize("NFC", name), _bare(name))} - {""}


def _flat(text):
    """A finished file as plain words, in three readings: as it is, without accents and invisible characters, and with Markdown's marks
    closed up. Every escape, however deep, is a gap between words; a shell's \\( is the bracket."""
    text = re.sub(r"\[removed:[a-z\-]+:\d+\]", "[removed]", text)
    flat = re.sub(r"\\+(?:u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|([^\w\s\"'/\\])|.)", lambda m: m[1] or " ", text)
    out = []
    for t in dict.fromkeys((unicodedata.normalize("NFC", flat), _bare(flat), re.sub(r"[*`~]", "", _bare(flat)))):
        out.append(" " + re.sub(r"[^\w]+|_", " ", t.casefold()) + " ")
    return [re.sub(r" +", " ", t) for t in out]


def check(path, scrub):
    """A second look at the finished file by plain search, not with the expressions that cleaned it. {kind: how many}."""
    left = collections.Counter()
    with open(path, encoding="utf-8") as f:
        text = f.read()
    flat = _flat(text)
    for kind, names in scrub.names.items():
        for n in names:
            left[kind] += max((t.count(w) if len(n) >= 5 or kind == "word" else t.count(f" {w} ") for t in flat for w in _words(n)), default=0)
    text = re.sub(r"\[removed:[a-z\-]+:\d+\]", "[removed]", text)
    for line in text.splitlines():
        for _, _, kind, _ in scrub.h.find(line):
            left[kind] += 1
    plain = re.sub(r"\\+(?:u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|([^\w\s\"'/\\])|.)", lambda m: m[1] or " ", text)
    left["connected tool"] += text.count("mcp__")
    left["email"] += len(re.findall(r"\w@[A-Za-z][\w\-]*\.[A-Za-z]{2}", plain))
    after = (re.match(r"[\w.]+", p) for p in re.split(r"(?<![\w.)\]}*@~\-])/(?:home|Users)/", plain)[1:])
    left["home folder"] += sum(m is not None and m[0].strip(".") != "user" for m in after)
    return {k: n for k, n in left.items() if n}
