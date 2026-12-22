"""Hide passwords, keys and tokens in text before `~/me` keeps or sends it (lib/sbme.py). Stdlib only, no network, and
nothing here ever prints or stores a secret. `box me kit` ships this file inside the laptop's copy of sbme.py.

A secret becomes `[hidden:KIND:TAG]`, e.g. `[hidden:github-token:3fa9c1d2]`. TAG is the start of an HMAC of the secret
under a random key only this account holds (~/me/.hide-key, 0600): the same secret always gets the same tag, and
without the key nobody can test guesses against it, which a plain hash of a short password would allow. The marker has
no quotes, spaces or backslashes, so JSON stays JSON and a shell line stays readable.

Layers, all run on every text (Hider.find):
1. formats: keys that say what they are (`ghp_`, `sk-ant-`, `AKIA`, JWTs, private key blocks, ...). The formats follow
   the providers' documentation and the gitleaks rule set (MIT, https://github.com/gitleaks/gitleaks); rewritten for
   Python because the laptop has no gitleaks and its 200+ expressions are far slower here.
2. places: passwords in URLs, Authorization and Cookie headers, passwords given to commands, "the password is ...".
3. names: NAME=value, JSON, YAML and TOML fields whose name says secret, when the value looks like one.
4. held: the exact values in this account's own .env and credential files, read at run time, compared in memory.
5. learned: a value found once by 1-3 in a session is hidden everywhere else in it, also where nothing marks it.
Every layer also reads the text with JSON escapes, %XX, HTML entities and terminal colours undone (up to MAX_PEEL
times: JSON in JSON in JSON, as an agent that reads other agents' transcripts stores it), with a key broken over lines joined, and inside base64 text.
"""

import base64
import bisect
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import time

RULES_VERSION = 3       # bump when the rules catch more: `box me clean` then goes over saved history again
MAX_PEEL = 12           # readings of one text, each with one more layer of escapes undone; it stops when nothing is left to undo
B64_MAX = 4 << 20       # base64 text longer than this is not opened
LONG_RUN = 6000         # an unbroken run this long is a picture or an encrypted block, not a place where names stand
KEY_FILE = ".hide-key"
MARK = re.compile(r"\[hidden:([a-z0-9-]+):([0-9a-f]{8})\]")

# ---------- layer 1: formats ----------
# (kind, literal texts one of which must be there (lowercase; a cheap gate), expression). Group "v" is the secret, or the whole match.
_L = r"(?<![A-Za-z0-9])"
_R = r"(?![A-Za-z0-9])"
_FORMATS = [
    ("anthropic-key", ("sk-ant-",), _L + r"sk-ant-[a-z0-9]{2,12}-[\w\-]{20,}"),
    ("openrouter-key", ("sk-or-",), _L + r"sk-or-(?:v\d-)?[A-Za-z0-9]{20,}"),
    ("openai-key", ("sk-",), _L + r"sk-(?:proj|svcacct|admin|None)-[\w\-]{20,}"),
    ("openai-key", ("sk-",), _L + r"sk-(?=[a-zA-Z\-_]*\d)[A-Za-z0-9]{20,}" + _R),
    ("ai-key", ("sk-lf-", "sk-lit"), _L + r"sk-(?:lf-[0-9a-f\-]{30,}|litellm-[\w\-]{12,})"),
    ("google-key", ("aiza",), _L + r"AIza[\w\-]{30,}"),
    ("google-key", ("aq.",), _L + r"AQ\.A[\w\-]{40,}"),
    ("google-oauth", ("ya29.", "gocspx-", "1//0"), _L + r"(?:ya29\.[\w\-.]{20,}|GOCSPX-[\w\-]{20,}|1//0[\w\-]{30,})"),
    ("xai-key", ("xai-",), _L + r"xai-[A-Za-z0-9]{40,}"),
    ("ai-key", ("gsk_", "hf_", "r8_", "pplx-", "tvly-", "fw_", "csk-", "nvapi-", "fc-", "jina_", "exa-", "tgp_v"),
     _L + r"(?:gsk_[A-Za-z0-9]{40,}|hf_[A-Za-z0-9]{30,}|r8_[A-Za-z0-9]{30,}|pplx-[A-Za-z0-9]{40,}"
          r"|tvly-[\w\-]{20,}|fw_[A-Za-z0-9]{20,}|csk-[a-z0-9]{40,}|nvapi-[\w\-]{40,}|fc-[0-9a-f]{32}"
          r"|jina_[\w\-]{40,}|tgp_v\d_[\w\-]{30,})"),
    ("github-token", ("ghp_", "gho_", "ghu_", "ghs_", "ghr_"), _L + r"gh[pousr]_(?:[A-Za-z0-9]{36,}|[A-Za-z0-9]+_eyJ[\w\-.]{20,})"),
    ("github-token", ("github_pat_",), _L + r"github_pat_[A-Za-z0-9_]{40,}"),
    ("gitlab-token", ("glpat-", "gldt-", "glrt-", "glcbt-", "glptt-", "glft-", "glsoat-", "gloas-", "glagent-", "glimt-", "gr1348941"),
     _L + r"(?:gl(?:pat|dt|rt|cbt|ptt|ft|soat|oas|agent|imt)-[\w\-.]{20,}|GR1348941[\w\-]{20,})"),
    ("slack-token", ("xox", "xapp-", "xwfp-"), _L + r"(?:xox[a-z](?:\.xox[a-z])?-[\w\-]{10,}|xapp-\d-[\w\-]{20,}|xwfp-[\w\-]{20,})"),
    ("webhook-link", ("hooks.slack.com", "/api/webhooks/", "webhook.office.com"),
     r"(?:hooks\.slack\.com/(?:services|workflows|triggers)/(?P<v>[\w/+\-]{20,})"
     r"|discord(?:app)?\.com/api/webhooks/\d+/(?P<v2>[\w\-]{40,})"
     r"|webhook\.office\.com/(?P<v3>[\w@/\-]{40,}))"),
    ("stripe-key", ("sk_live_", "sk_test_", "rk_live_", "rk_test_", "whsec_", "sk_org_"),
     _L + r"(?:(?:sk|rk)_(?:live|test|org|prod)_[\w\-]{16,}|whsec_[A-Za-z0-9+/=]{24,})"),
    ("aws-key-id", ("akia", "asia", "abia", "acca"), _L + r"(?:AKIA|ASIA|ABIA|ACCA)[A-Z2-7]{16}" + _R),
    ("aws-key", ("absk",), _L + r"ABSK[A-Za-z0-9+/]{60,}={0,2}"),
    ("tailscale-key", ("tskey-",), _L + r"tskey-[a-z]+-[\w\-]{12,}"),
    ("cloudflare-token", ("cfut_", "cfat_", "cfk_", "v1.0-"), _L + r"(?:cf(?:ut|at|k)_[\w\-]{30,}|v1\.0-[a-f0-9]{24}-[a-f0-9]{100,})"),
    ("npm-token", ("npm_",), _L + r"npm_[A-Za-z0-9]{36}" + _R),
    ("pypi-token", ("pypi-ageichlwas",), r"pypi-AgEIcHlwaS[\w\-]{40,}"),
    ("package-token", ("rubygems_", "dckr_", "cio", "oy2"),
     _L + r"(?:rubygems_[0-9a-f]{40,}|dckr_(?:pat|oat)_[\w\-]{20,}|cio[A-Za-z0-9]{32}" + _R + r"|oy2[a-z0-9]{43}" + _R + ")"),
    ("hosting-token", ("dop_v1_", "doo_v1_", "dor_v1_", "fm1", "fm2_", "fo1_", "vcp_", "vci_", "vca_", "vck_", "sbp_",
                       "sb_secret_", "pscale_", "napi_", "nfp_", "hcaptcha", "rnd_", "railway"),
     _L + r"(?:do[opr]_v1_[0-9a-f]{40,}|fm(?:1[ar]|2)_[\w+/=]{60,}|fo1_[\w\-]{40,}|vc[pick a]_[A-Za-z0-9]{24,}|sbp_[0-9a-f]{40,}"
          r"|sb_secret_[\w\-]{20,}|pscale_(?:tkn|pw|oauth)_[\w\-.]{20,}|napi_[a-z0-9]{40,}|nfp_[A-Za-z0-9]{30,}|rnd_[A-Za-z0-9]{24,})"),
    ("mail-key", ("sg.", "xkeysib-", "mailgun", "key-", "re_"),
     _L + r"(?:SG\.[\w\-]{16,}\.[\w\-]{30,}|xkeysib-[0-9a-f]{40,}[\w\-]*|key-[0-9a-f]{32}|re_[A-Za-z0-9]{6,12}_[A-Za-z0-9]{16,})" + _R),
    ("telegram-token", (":aa",), _L + r"\d{8,10}:AA[\w\-]{32,34}(?![\w\-])"),
    ("discord-token", (".",), _L + r"[MNO][A-Za-z\d]{23,27}\.[\w\-]{6}\.[\w\-]{27,40}(?![\w\-])"),
    ("service-token", ("lin_api_", "lin_oauth_", "ntn_", "secret_", "sntrys_", "sntryu_", "pmak-", "shpat_", "shpca_", "shppa_",
                       "shpss_", "sq0", "eaaa", "glsa_", "glc_", "nrak-", "nrjs-", "dapi", "figd_", "figo_", "sl.", "pat-na",
                       "sk.eyj", "phx_", "phc_", "pul-", "dp.", "ops_eyj", "a3-", "akcp", "atatt3", "atctt3", "bkua_",
                       "st.", "hvs.", "hvb.", "hvr.", "atlasv1", "lsv2_", "sgp_"),
     _L + r"(?:lin_(?:api|oauth)_[A-Za-z0-9]{32,}|ntn_[A-Za-z0-9]{40,}|secret_[A-Za-z0-9]{43}" + _R +
     r"|sntrys_[\w+/=]{40,}|sntryu_[0-9a-f]{64}|PMAK-[0-9a-f\-]{50,}|shp(?:at|ca|pa|ss)_[0-9a-fA-F]{32}"
     r"|sq0[a-z]{3}-[\w\-]{22,}|glsa_[A-Za-z0-9]{32}_[0-9a-f]{8}|glc_[\w+/=]{40,}|NRAK-[A-Z0-9]{27}|NRJS-[0-9a-f]{19}"
     r"|dapi[0-9a-f]{32}(?:-\d)?|fig[do]_[\w\-]{30,}|sl\.[A-Za-z0-9][\w\-]{100,}|pat-(?:na|eu)\d-[0-9a-f\-]{36}"
     r"|sk\.eyJ[\w\-]{20,}\.[\w\-]{16,}|phx_[A-Za-z0-9]{40,}|pul-[0-9a-f]{40}|dp\.(?:pt|st|ct|sa|scim|audit)\.[\w\-.]{40,}"
     r"|ops_eyJ[\w+/=]{100,}|A3-[A-Z0-9]{6}-[A-Z0-9\-]{20,}|AKCp[A-Za-z0-9]{60,}|AT[AC]TT3[\w\-=]{60,}|bkua_[0-9a-z]{40}"
     r"|st\.[0-9a-f\-]{20,}\.[0-9a-f]{16,}\.[0-9a-f]{16,}|hv[sbr]\.[\w\-]{24,}|[A-Za-z0-9]{14}\.atlasv1\.[\w\-=]{60,}"
     r"|lsv2_(?:pt|sk)_[0-9a-f]{32}_[0-9a-f]{10}|sgp_(?:[0-9a-f]{16}_|local_)?[0-9a-f]{40})"),
    ("jwt", ("eyj",), _L + r"eyJ[\w\-]{8,}\.(?:eyJ[\w\-]{8,}\.[\w\-]{10,}|[\w\-]*\.[\w\-]{8,}\.[\w\-]{16,}\.[\w\-]{16,})"),
    ("age-key", ("age-secret-key-", "age-plugin-"), r"AGE-SECRET-KEY-(?:PQ-)?1[A-Za-z0-9]{40,}"),
    ("signing-key", ("==",), _L + r"(?!sha\d|integrity)[\w.\-]+:(?P<v>[A-Za-z0-9+/]{86}==)"),
    ("password-hash", ("$2", "$5$", "$6$", "$y$", "$7$", "$argon2", "$scrypt", "pbkdf2_", "$apr1$", "scrypt:", "pbkdf2:"),
     r"(?:\$2[abxy]\$\d\d\$[./A-Za-z0-9]{53}|\$(?:5|6|y|7|gy|apr1)\$[./A-Za-z0-9$=,]{8,60}\$[./A-Za-z0-9]{20,}"
     r"|\$argon2(?:id|i|d)\$[\w$=,+/.\-]{30,}|\$scrypt\$[\w$=,+/.\-]{30,}|pbkdf2_sha\d+\$\d+\$[\w+/=$]{30,}"
     r"|(?:scrypt|pbkdf2):[\w:]+\$[\w+/=]+\$[0-9a-f]{40,})"),
]
_PEM = re.compile(r"-----BEGIN[ \w]{0,40}PRIVATE KEY(?: BLOCK)?-----(?:(?!-----BEGIN)[\s\S]){0,20000}?"
                  r"(?:-----END[ \w]{0,40}PRIVATE KEY(?: BLOCK)?-----|\Z)")
_PEM_CUT = re.compile(r"-----BEGIN[ \w]{0,40}PRIVATE KEY(?: BLOCK)?-----[A-Za-z0-9+/=\s\\:,>|→+\-]{40,20000}")
_PEM_END = re.compile(r"-----END[ \w]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PEM_LINES = re.compile(r"[A-Za-z0-9+/=\s\\|→]*\Z")
_PEM_BODY = re.compile(r"[A-Za-z0-9+/]{16,}")
_SSH_BODY = re.compile(r"b3BlbnNzaC1rZXktdjE[A-Za-z0-9+/=]*(?:(?:\\r|\\n|\s)+[A-Za-z0-9+/=]{16,})*")
_PUTTY = re.compile(r"Private-Lines: \d+\s+(?P<v>(?:[A-Za-z0-9+/=]{20,}\s*)+)")
# a key the 500-character cut (or an agent's own "...") left without its end
_CUT = re.compile(_L + r"(?:sk-ant-[a-z0-9]{2,12}-|sk-(?:proj|svcacct|or-v1)-|gh[pousr]_|github_pat_|gl(?:pat|rt)-|xox[a-z]-|tskey-[a-z]+-"
                  r"|AIza|npm_|(?:sk|rk)_live_|whsec_|hf_|gsk_|xai-|AKIA|eyJ[\w\-]{10,}\.)[\w\-]{6,}+(?=\.{3}|…|\Z)")

# ---------- layer 2: places ----------
_V = r"""(?:"(?P<dq>[^"\r\n]{1,300})"|'(?P<sq>[^'\r\n]{1,300})'|(?P<v>[^\s"'`<>|&;\\][^\s"'`|;\\]{0,300}))"""     # a shell word
_URL_USER = re.compile(r"\b([a-z][a-z0-9+.\-]{1,30})://(?P<u>[^\s/:@\"'<>\\`]{0,200}):(?P<v>(?!\d{2,5}/|//)[^\s\"'<>\\`]{1,300}?)"
                       r"@(?=\[?[\w.\-:]+\]?(?:[/?#\s\"'\\,;)`<>&|]|$)|[\w.\-]*[$%{<])", re.I)
_URL_TOKEN = re.compile(r"\bhttps?://(?P<v>[\w.\-]{16,300})@(?=[\w.\-]+)", re.I)
_QUERY = re.compile(r"[?&#;](?P<n>[\w\-.%\[\]]{0,40}(?:token|key|sig|signature|secret|password|passwd|pwd|auth|code|session|ticket|credential|otp|jwt|sas))"
                    r"=(?P<v>[^\s&#\"'<>\\`;)\],]{8,2000})", re.I)
_AUTH = re.compile(r"authorization[\"'\]]{0,2}[ \t]{0,3}[:=,][ \t]{0,3}[\"'`]?[ \t]?(?:(?:bearer|basic|token|digest|apikey|api-key|negotiate|bot|key)\s+)?"
                   r"(?P<v>[\w.~+/=:\-]{8,4000})", re.I)
_BEARER = re.compile(r"\b(?:bearer|basic)[ \t]+(?P<v>[\w.~+/=:\-]{12,4000})", re.I)
_COOKIE = re.compile(r"(?:\b(?:set-)?cookie[\"'\]]{0,2}\s{0,3}[:=,]\s{0,3}|\s(?:-b|--cookie)[ =])[\"'`]?(?P<all>[\w.\-]+=[^\"'`\r\n\\]{4,8000})", re.I)
_COOKIE_PAIR = re.compile(r"(?:^|;)\s*(?P<n>[\w.\-]+)=(?P<v>[^;\s]{8,})")
_COOKIE_PLAIN = {"path", "domain", "expires", "max-age", "samesite", "version", "secure", "httponly", "priority"}
_COMMANDS = [
    (("sshpass",), re.compile(r"\bsshpass\s+-p\s*" + _V)),
    (("mysql", "mariadb"), re.compile(r"\b(?:mysql|mysqldump|mysqladmin|mariadb|mariadb-dump|mysqlimport)\b[^\n|;]{0,200}?\s-p" + _V)),
    (("curl", "wget", "http "), re.compile(r"\b(?:curl|wget|https?|xh)\b[^\n]{0,400}?\s(?:-u|--user|--proxy-user|-a)[ =]?[\"']?[\w.@+\-\\]*:(?P<v>[^\s\"'`|;]{1,300})")),
    (("--",), re.compile(r"(?<![\w\-])--?[\w\-]{0,30}(?:password|passwd|passphrase|passwort|token|secret|api-?key|auth-?key|access-?key|secret-?key|credential)"
                         r"(?![\w\-]*(?:-file|-stdin|-env|-id|-name|-path|-type|-ttl|-command|-ref|s\b))[\w\-]{0,12}(?:=|[ \t]+)" + _V, re.I)),
    (("redis-cli",), re.compile(r"\bredis-cli\b[^\n|;]{0,200}?\s-a\s+" + _V)),
    (("pass:",), re.compile(r"-(?:pass|passin|passout|ks-pass|key-pass)[ =]+[\"']?pass:(?P<v>[^\s\"'`]{3,300})")),
    (("docker", "podman", "helm", "skopeo", "az login", "htpasswd", "ldap"),
     re.compile(r"\b(?:(?:docker|podman|helm\s+registry|skopeo)\s+login|az\s+login|ldap(?:search|add|modify|whoami))\b[^\n|;]{0,300}?\s-[pwP]\s+" + _V)),
    (("htpasswd",), re.compile(r"\bhtpasswd\s+(?:-[a-zA-Z]*b[a-zA-Z]*)\s+(?:-\S+\s+)*(?:[^\s\-]\S*\s+){1,2}" + _V)),
    (("zip", "7z"), re.compile(r"\b(?:(?:un)?zip\b[^\n|;]{0,200}?\s-P\s*|7z[a-z]?\s+[^\n|;]{0,200}?\s-p)" + _V)),
    (("smb", "cifs", "rpcclient"), re.compile(r"\b(?:smbclient|rpcclient|smbmap|mount\.cifs|net)\b[^\n|;]{0,200}?-U\s*[\"']?[\w.\\/\-]+%(?P<v>[^\s\"'`]{1,200})")),
    (("alias set", "config host add"), re.compile(r"\bmc\s+(?:alias\s+set|config\s+host\s+add)\s+\S+\s+\S+\s+\S+\s+" + _V)),
    (("echo", "printf"), re.compile(r"\b(?:echo|printf)\s+(?:-[neE]+\s+)?(?:[\"']%s(?:\\n)?[\"']\s+)?" + _V +
                                    r"\s*\|\s*(?:\w+=\S+\s+)*(?:sudo\b[^|\n]*\s-S\b|[^|\n]*(?:--password-stdin|--with-token|passphrase-fd|cryptsetup|(?:^|\s)passwd\b"
                                    r"|secret\s+(?:put|set|create)|secrets?\s+(?:put|set|create|add)|vault\s|login\b))")),
    (("chpasswd",), re.compile(r"\b(?:echo|printf)\s+(?:-[neE]+\s+)?[\"']?[\w.\-]+:(?P<v>[^\s\"'|\\]{1,200})(?:\\n)?[\"']?\s*\|\s*(?:sudo\s+)?chpasswd")),
    (("<<<",), re.compile(r"(?:-S\b|--password-stdin|--with-token|passwd|secret\s+(?:put|set)|login)[^\n|;]{0,120}<<<\s*" + _V)),
    (("expect",), re.compile(r"assword[\s\S]{0,120}?\bsend(?:line)?\s*\(?\s*(?:--\s+)?[\"'](?P<v>[^\"'\\\r\n$]{3,200})(?:\\+r|[\"']\))")),
    (("machine", "login"), re.compile(r"\b(?:machine\s+\S+|default)\s+login\s+\S+\s+password\s+" + _V)),
    (("iwctl", "nmcli", "wpa_"), re.compile(r"\b(?:nmcli\b[^\n|;]{0,200}?\s(?:password|wifi-sec\.psk|802-11-wireless-security\.psk)\s+|wpa_passphrase\s+(?:\"[^\"]+\"|\S+)\s+)" + _V)),
]
_XML = re.compile(r"<(?P<n>[\w:.\-]*(?:password|passwd|secret|token|apikey|api_key|privatekey)[\w:.\-]*)(?:\s[^<>]{0,200})?>(?P<v>[^<>\s]{4,2000})</", re.I)
_PGPASS = re.compile(r"(?m)^(?:[\w.\-*]+):(?:\d{2,5}|\*):[\w.\-*]+:[\w.\-*]+:(?P<v>\S{3,200})$")
_NAME_VALUE = re.compile(r"[\"'](?:name|key|variable|env)[\"']\s*:\s*[\"'](?P<n>[\w.\-]{2,80})[\"']\s*,\s*[\"'](?:value|val|secret)[\"']\s*:\s*[\"'](?P<v>[^\"'\\\r\n]{3,4000})", re.I)
_SAID = re.compile(r"\b(?:password|passphrase|passcode|passwort|passwd|pwd|pw)\b(?:\s+(?:for|to|of|on|fuer|für)\s+[\w.@'\-]+(?:\s+[\w.@'\-]+){0,4}?)?\s*"
                   r"(?:\s(?:is|was|ist|set\s+to|changed\s+to|will\s+be|to)\b\s*:?|=|:)\s*(?P<q>[\"'`]?)(?P<v>[^\s\"'`<>]{4,100})", re.I)
_PIN = re.compile(r"\b(?:pin|passcode|pincode|otp|unlock\s+code|one-time\s+code|verification\s+code|2fa\s+code)(?:\s+code)?\s*(?:is|was|:|=)\s*[\"'`]?(?P<v>\d{4,8})\b(?![.:]\d)", re.I)
_PAIR = re.compile(r"\b(?:[Tt]oken|[Cc]ode|[Pp]air\w*(?: code| token)?)[\"'`]{0,2}\s*(?:is|[:=])\s*[\"'`]{0,2}(?P<v>[A-Z0-9]{12})(?![\w\-])")
_SAID_KEY = re.compile(r"\b(?:api[ _\-]?key|access[ _\-]?key|secret(?:[ _\-]?key)?|auth[ _\-]?key|token|credentials?|private[ _\-]?key|license[ _\-]?key)\b[*_\"'`]{0,3}"
                       r"(?:\s?(?:is|are|here|below|for|from|to|the|my|this|use|with|it's|its)\b[^\n]{0,40}?)?[:\s=]{1,4}[\"'`]?(?P<v>[A-Za-z0-9_+/\-]{20,500}+={0,2})(?![\w.=(])", re.I)
# a label and its value as a web page's copied text has them: "JWT secret / 9f8a...", on two lines, in two table cells
_LABEL = re.compile(r"\b(?:(?:jwt|client|api|app|shared|webhook|signing)[ _\-]?)?(?:secret(?:[ _\-]?key)?|api[ _\-]?key|(?:access|auth|bearer|refresh)[ _\-]?token|private[ _\-]?key)\b"
                    r"[ \t]*(?:[/|>\u2192\u2013\u2014-]{1,2}|\r?\n)[ \t]*\r?\n?[ \t]*[\"'`]?(?P<v>[A-Za-z0-9_+/=.~\-]{20,500}+)(?![\w(])", re.I)
_SEED = re.compile(r"\b(?:seed\s+phrase|mnemonic|recovery\s+phrase|wallet\s+seed)\b[^\n]{0,40}?[:=\s]\s*[\"'`]?(?P<v>(?:[a-z]{3,8}\s+){11,23}[a-z]{3,8})\b", re.I)

# ---------- layer 3: names ----------
_CORE = re.compile(r"passw(?:or)?d|passwd|passphrase|passcode|passwort|kennwort|pwd|secret|token|credential|apikey|api[_\- ]key"
                   r"|(?:access|auth|secret|private|encryption|encrypt|signing|sign|master|app|application|license|licence|deploy"
                   r"|service|session|service_role|jwt|hmac|cookie|admin|account|shared|storage|webhook|client|age|ssh"
                   r"|wireguard|preshared|pre_shared|anon|bearer|bot|server|priv|enc)[_\-]?key(?!word)"
                   r"|_key\b|(?<=[\"'])key(?=\\*[\"'])|(?<![a-z])(?:psk|pass|pw|pin|auth|jwt|otp|dsn|bearer|totp)(?![a-z])")
_RHS = re.compile(r"(?P<rest>[\w.\-]{0,40})(?P<q1>\\*[\"'`]?)\]?[ \t]{0,20}(?P<sep>=>|:=|\?=|={1,2}(?!=)|:(?!:)|,(?=\s?[\"']))(?P<gap>\s{0,20})"
                  r"(?:[fbru]{1,2}(?=[\"']))?(?:(?P<bs>\\*)(?P<q>\"{3}|'{3}|[\"'`]))?")
_RHS_GAP = re.compile(r"(?P<rest>[\w\-]{0,40})(?:\s{1,40}|\s*[│|┃]\s*)(?P<v>[A-Za-z0-9_+/=.\-]{16,400})(?=\s|$|[│|┃])")
_LEFT = re.compile(r"[\w.\-]*\Z")
_CALLISH = re.compile(r"^(?:await\s+|new\s+|!|\()?[A-Za-z_$][\w$]*(?:(?:\?\.|\.|::|->)[A-Za-z_$][\w$]*)*[(\[{<]")
_DOTTED = re.compile(r"^[A-Za-z_$][A-Za-z_$]*(?:(?:\?\.|\.|::|->)[A-Za-z_$][\w$]*)+[;,)?!]*$")
_VARIABLE = re.compile(r"^(?:\$\{[^}]*\}?|\$[A-Za-z_]\w*|\$\(.*|\$\{\{.*|%[A-Za-z_]\w*%?|%[sdrv]|\{\{?.*|<[^>]*>?|@[\w.]+@?|&\w+|\.{2,}.*|…+|[*•xX#._\-=]{3,}"
                       r"|\[.*|env[:.(].*|file:.*|op://.*|process\.env.*|os\.environ.*|/run/secrets.*|secrets?\..*|vars?\..*|config\..*|args?\..*|self\..*|this\..*)$")
# values that are words about secrets, not secrets
_WORDS = set("""string str bytes number bool boolean int integer float any unknown optional required object array list dict map text hidden
password passwords passwd pass passphrase secret secrets token tokens key keys apikey api_key none null nil undefined true false yes no on off
bearer basic default example test testing dummy fake placeholder changeme change-me change_me changeit redacted removed masked empty missing
invalid incorrect wrong expired valid set unset not-set not_set present absent stdin prompt ask env file user username admin root login
your-password yourpassword your_password your-token your_token your-secret your-api-key your_api_key mypassword secretstr securestring varchar
encrypted plaintext plain manual auto never always read write all public private internal ok okay error failed denied accepted enter reset forgot
new old current confirm same see the that this and not for with from was were has have are can must should will would only also then when where which
value values field input output type name data result response request header headers cookie cookies session sessions auth oauth oauth2 jwt
unknown disabled enabled require requires needed saved stored rotated leaked exposed found used unused generated random strong weak
amd64 arm64 i386 armhf x86_64 x64""".split())
_BAD_TAIL = re.compile(r"(?:ids?|issuer|audience|aud|names?|count|counts|urls?|uri|paths?|files?|filename|dir|types?|hash|hashes|sha\d*|digest|length|len|limit|limits|expir\w*|ttl"
                       r"|at|age|field|env|ref|refs|regex|re|pattern|header|label|labels|placeholder|title|text|hint|help|error|errors|usage|budget|size|total|cost"
                       r"|price|used|left|remaining|max|min|per\w*|index|format|version|source|sources|provider|status|state|valid|exists?|present|required|enabled"
                       r"|visible|visibility|strength|policy|rules?|input|output|prompt|manager|store|storage|service|class|kind|scopes?|endpoint|host|location|mode"
                       r"|command|cmd|helper|algorithm|alg|algo|row|rows|list|map|set|table|column|cols?|schema|model|event|events|stats|icon|color|view|page|form"
                       r"|button|test|tests|spec|md|js|jsx|ts|tsx|py|sh|go|rs|json|yaml|yml|toml|nix|html|css|sql|txt|log|lock|last4|prefix|suffix|preview|fingerprint)$", re.I)
_SAFE_NAME = re.compile(r"public|publishable|tokeniz|_tokens$|^tokens|tokens?_?(?:in|out|per|count)|csrf_?(?:field|param)|keyword|key(?:board|down|up|press|frames?|path|ring)"
                        r"|foreign|primary|cache|sort|partition|idempot|dedup|group|passe[ds]|bypass|compass|passthrough|passive|cancellation|continuation"
                        r"|cachedinput|input_?token|output_?token|design_?token|react|storage_?key$|object_?key|row_?key|query_?key|project_?key$|user_?key$"
                        r"|session_?key$|account_?key_?name", re.I)
_HEX = re.compile(r"^[0-9a-fA-F]+$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_SLUG = re.compile(r"^[A-Za-z]+(?:[_\-./: ][A-Za-z]+)*[_\-./]?\d{0,4}$")
_CAMEL = re.compile(r"^(?:[A-Z]?[a-z]{2,}|[A-Z]{2,5})(?:[A-Z][a-z]+|[A-Z]{2,4}+|\d{1,2}+)*+$")
_PATHY = re.compile(r"^(?:~|\.{1,2})?/|^[A-Za-z]:\\|^[a-z][a-z0-9+.\-]*://|\.(?:json|ya?ml|toml|env|txt|pem|key|pub|py|tsx?|jsx?|sh|nix|md|sqlite|db)$|^/nix/store")
_DATE = re.compile(r"^\d{4}-\d\d-\d\d(?:[T ][\d:.Z+\-]*)?$")
_PUBKEY = re.compile(r"^(?:MIIBI|MIICI|MIGf|MFkw|phc_|ssh-(?:rsa|ed25519)|ecdsa-|age1|sha\d+[-:]|SHA256:|AAAA[BCE]3)")


def entropy(s):
    n = len(s)
    return -sum(c / n * math.log2(c / n) for c in (s.count(x) for x in set(s))) if n else 0.0


def _classes(v):
    return (any(c.islower() for c in v), any(c.isupper() for c in v), any(c.isdigit() for c in v),
            any(not c.isalnum() and not c.isspace() for c in v))


def _word_like(v):
    """Words, identifiers, paths, dates: what stands next to a secret-like name in code and prose without being one."""
    if len(v) > 300:
        return bool(_PATHY.search(v[:300]))
    return bool(v.lower().strip(".,;:!?") in _WORDS or _SLUG.match(v) or _CAMEL.match(v) or _PATHY.search(v) or _DATE.match(v) or _PUBKEY.match(v))


_NOT_VALUE = re.compile(r"^#[0-9a-fA-F]{3,8}$|^v?\d+(?:\.\d+)+%?$|^[\^~>=]*\d+\.\d+\.\d+|^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$|\[\w+[*^$~|]?=|\[\^|\.\*|\(\?|\\[wdsb][+*{]")
_TOKEN_CHARS = re.compile(r"^[\w+/=.:~%\-]+$")


def _wordy(v):
    """Mostly words and numbers joined by - _ . : and the like (some-long-name-2026-v2)."""
    parts = [p for p in re.split(r"[_\-./:+=%~]+", v) if p]
    words = sum(len(p) for p in parts if p.isalpha() and (p.islower() or p.isupper() or p.istitle()) and len(p) < 16)
    return len(parts) > 2 and words > 0.55 * sum(map(len, parts))


def randomish(v, least=16):
    """Looks machine-made: long enough, letters and digits mixed, few repeats, not words joined by - or _."""
    if len(v) < least or _word_like(v) or v.isdigit():
        return False
    low, up, dig, _ = _classes(v)
    if not (dig and (low or up)) and not (low and up and len(v) >= 24 and entropy(v) > 4.0):
        return False
    if _wordy(v):
        return False
    return entropy(v) >= (2.8 if _HEX.match(v) else 3.0)


def _placeholder(v):
    low = v.lower()
    return bool(MARK.search(v) or _VARIABLE.match(v) or low.strip(".,;:!?*") in _WORDS
                or re.match(r"(?:your|my|the|some|insert|replace|enter|example|sample|dummy|fake|placeholder|redacted)[-_ .]", low)
                or re.search(r"\.\.\.$|…$|x{4,}|\*{3,}|example|placeholder|redacted|1234567890abcdef|abcdefghijkl", low)
                or len(set(v)) < 3)


def _name_class(name):
    """"password" (weak values count too), "token" (the value must look machine-made), or None."""
    if _SAFE_NAME.search(name):
        return None
    tail = re.split(r"[_.\-]|(?<=[a-z0-9])(?=[A-Z])", name)[-1]
    if _BAD_TAIL.match(tail):
        return None
    low = name.lower()
    if re.search(r"passw|passphrase|passcode|passwort|kennwort|pwd|(?:^|[_.\-])(?:pass|pw|psk)$|[a-z]Pass$|(?:db|root|user|admin|sql|redis|smtp|mail)pass$", name) \
            or re.search(r"passw|passphrase|pwd|_pass$", low):
        return "password"
    return "token"


def _secret_value(name, v, quoted, env, alone):
    """Whether v, standing as the value of `name`, is a secret."""
    if _placeholder(v) or len(v) < 3 or "${" in v or re.match(r"^[A-Z_][A-Z0-9_]*=", v) or re.search(r"\{[a-z_][\w.]*\}", v):
        return False
    cls = _name_class(name)
    if cls is None:
        return False
    if not quoted and (_CALLISH.match(v) or _DOTTED.match(v)):
        return False
    if _PATHY.search(v) or _PUBKEY.match(v) or _DATE.match(v) or _NOT_VALUE.search(v):
        return False
    low, up, dig, sym = _classes(v)
    if re.search(r"(?:^|[_.\-])(?:pin|otp)$", name, re.I):
        return 4 <= len(v) <= 8 and v.isdigit() and (quoted or env)
    if name in ("PWD", "OLDPWD") or name.lower() in ("pass", "pw", "pwd") and _word_like(v) or re.match(r"^0o?[0-7]{3,4}$", v):
        return False
    if cls == "password":
        if any(c.isspace() for c in v) or not re.search(r"[A-Za-z0-9]", re.sub(r"\\+u[0-9a-fA-F]{4}", "", v)):        # a label in another script
            return False
        if name.lower() == "pass" and not (quoted or env or alone) or name.lower() == "passwd" and v.isalpha():       # "the last pass: 7f3a", {"passwd": "shadow"}
            return False
        if v.isdigit():
            return len(v) >= 4 and (quoted or env) and not re.search(r"min|max|len", name, re.I)
        if env:
            return True
        if quoted:
            return len(v) >= 4 and not (v[0].isupper() and v.isalpha() and len(v) < 16) and not re.match(r"^[a-z]+(?:[._\-][a-z]+)+$", v)
        if len(v) >= 6 and dig and (low or up):
            return True
        if len(v) >= 6 and re.search(r"[!@#$%^&*?+~].", v) and (low or up) and not re.search(r"[(){}\[\]=>|]", v):
            return True
        return alone and len(v) >= 4 and v.isalnum() and v[0].islower() and not _CAMEL.match(v[0].upper() + v[1:] if up else "0")
    if not _TOKEN_CHARS.match(v) or _wordy(v):
        return False
    if env and len(v) >= 8 and dig and (low or up) and not _word_like(v) and entropy(v) >= 2.5:
        return True
    return randomish(v, 12 if quoted or env else 16)


# ---------- undoing escapes, keeping track of where every character came from ----------
_ESC = re.compile(r"\\(?:[\"'\\/bfnrt]|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2})|%[0-9A-Fa-f]{2}|&(?:quot|amp|lt|gt|apos|#x?[0-9a-fA-F]{2,4});|\x1b\[[0-9;?]*[A-Za-z]")
_ESC1 = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f"}
_ENT = {"quot": '"', "amp": "&", "lt": "<", "gt": ">", "apos": "'"}


def _unesc(e):
    c = e[0]
    if c == "\\":
        return chr(int(e[2:], 16)) if e[1] in "ux" else _ESC1.get(e[1], e[1])
    if c == "%":
        n = int(e[1:], 16)
        return chr(n) if n < 128 else e
    if c == "&":
        b = e[1:-1]
        if b[0] != "#":
            return _ENT[b]
        return chr(int(b[2:], 16) if b[1] in "xX" else int(b[1:]) if b[1:].isdigit() else 32)
    return ""


class _View:
    """A reading of a text: `text`, and at(i) / to(i) = where its i-th character starts / its (i-1)-th ends in the original."""
    __slots__ = ("text", "new", "old", "ends", "up")

    def __init__(self, text, new=None, old=None, ends=None, up=None):
        self.text, self.new, self.old, self.ends, self.up = text, new, old, ends, up

    def at(self, i):
        if self.up is None:
            return i
        k = bisect.bisect_right(self.new, i) - 1
        return self.up.at(self.old[k] + (i - self.new[k] if not self.ends[k] else 0))

    def to(self, i):
        if self.up is None:
            return i
        k = bisect.bisect_right(self.new, i - 1) - 1
        return self.up.to(self.ends[k] or self.old[k] + (i - self.new[k]))


def _rebuild(view, pieces):
    """pieces: (start, end, replacement) in view.text, in order -> the view with them replaced, or None if there are none."""
    text, out, new, old, ends = view.text, [], [0], [0], [0]
    pos = n = 0
    any_ = False
    for a, b, r in pieces:
        any_ = True
        if a > pos:
            out.append(text[pos:a])
            new.append(n); old.append(pos); ends.append(0)
            n += a - pos
        if r:
            out.append(r)
            new.append(n); old.append(a); ends.append(b)
            n += len(r)
        pos = b
    if not any_:
        return None
    out.append(text[pos:])
    new.append(n); old.append(pos); ends.append(0)
    return _View("".join(out), new, old, ends, view)


_WRAPPED = re.compile(r"(?<![A-Za-z0-9_\-+/=.])[A-Za-z0-9_\-+/=.]{12,}+(?:[ \t]*\r?\n[ \t|>│]*[A-Za-z0-9_\-+/=.]{2,})+")
_WRAP_AT = re.compile(r"[ \t]*\r?\n[ \t|>│]*")
_B64 = re.compile(r"(?<![A-Za-z0-9+/_\-])(?:(?:[A-Za-z0-9+/]{76}\r?\n|[A-Za-z0-9+/]{64}\r?\n)+[A-Za-z0-9+/]{1,76}|[A-Za-z0-9+/_\-]{24,})={0,2}")
_B64_PLAIN = bytes(range(32, 127)) + b"\t\r\n"
_WORD_RUN = re.compile(r"[A-Za-z0-9]{4,}")
_LONG = re.compile(r"[A-Za-z0-9+/=_\-]{%d,}" % LONG_RUN)
_BITS = re.compile(r"(?<![A-Za-z0-9_\-+/=])[A-Za-z0-9_\-+/=]{8,}+(?=\.{2}|…|\*{3}|\Z)")
_FORMAT_HEAD = re.compile(r"^(?:sk-(?:ant-)?(?:[a-z0-9]{2,12}-)?|gh[pousr]_|github_pat_|[a-z]{2,8}[_\-](?:live_|test_)?|eyJ[\w\-]*\.|tskey-[a-z]+-|AIza|AKIA)")


class Values:
    """Exact secret values, looked up in a text through their longest letters-and-digits run: one pass over the text however
    many values there are. In memory only."""

    def __init__(self):
        self.runs, self.all = {}, {}

    def add(self, v, kind):
        if v in self.all or not 6 <= len(v) <= 20000:
            return
        if len(v) > 200 and "\n" in v:      # a key file: its lines are what shows up
            return
        runs = _WORD_RUN.findall(v)
        if not runs:
            return
        self.all[v] = kind
        self.runs.setdefault(max(runs, key=len), []).append(v)

    def maybe(self, text):
        """Cheap: whether any of them could stand in this text."""
        return any(r in text for r in self.runs) if len(self.runs) < 60 else bool(self.runs.keys() & set(_WORD_RUN.findall(text)))

    def spans(self, text, glued=False):
        """`glued`: text stands right against its neighbours (joined lines), so look inside words too."""
        out = []
        if not self.all or len(text) < 6:
            return out
        for run in [r for r in self.runs if r in text] if glued else self.runs.keys() & set(_WORD_RUN.findall(text)):
            for v in self.runs[run]:
                a = text.find(v)
                while a >= 0:
                    b = a + len(v)
                    # a short value counts only as a whole word
                    if len(v) >= 16 or not ((a and text[a - 1].isalnum() and v[0].isalnum())
                                            or (b < len(text) and text[b].isalnum() and v[-1].isalnum())):
                        out.append((a, b, self.all[v], v))
                    a = text.find(v, b)
        for m in _BITS.finditer(text):         # "abcd1234..." or cut at the end: the start of one of them
            p = m[0]
            head = _FORMAT_HEAD.match(p)
            if len(p) - (head.end() if head else 0) < 6 or _word_like(p):
                continue
            for v in self.all:
                if len(v) > len(p) and v.startswith(p):
                    out.append((m.start(), m.end(), self.all[v], v))
                    break
        return out


_TOKEN = re.compile(r"[^\s\"'`\\,;()<>\[\]{}|]{8,300}")


class Tagged:
    """Secrets known only by the tags of their markers: a word whose tag is among them is that secret. Finds one that was hidden where
    it was named and now arrives where nothing names it, without its value having been kept."""

    def __init__(self, hider, tags):
        self.h, self.all = hider, tags

    def spans(self, text, glued=False):
        out = []
        for m in _TOKEN.finditer(text) if self.all and not glued else ():
            a, b = _trim(text, *m.span())
            for x, y in {(a, b), (text.rfind("=", a, b) + 1 or a, b), (text.rfind(":", a, b) + 1 or a, b)}:
                v = text[x:y]
                kind = self.all.get(self.h.tag(v)) if y - x >= 8 else None
                if kind and teachable(kind, v):
                    out.append((x, y, kind, v))
        return out


_FMT = [(k, g, re.compile(e)) for k, g, e in _FORMATS]


def _grp(m):
    """(start, end) of the secret in a match: the first of its value groups that took part, else all of it."""
    for g in ("v", "dq", "sq", "v2", "v3"):
        if g in m.re.groupindex and m.start(g) >= 0:
            return m.span(g)
    return m.span()


def _trim(text, a, b):
    while b > a and text[b - 1] in ",;:)]}.\"'`":
        b -= 1
    return a, b


def _closing(t, q, i, bs):
    """Where the string opened by `bs` backslashes and q ends: at a q with as many (JSON in JSON has \\" around its strings)."""
    j = t.find(q, i)
    while j >= 0:
        n = 0
        while j - n > i and t[j - n - 1] == "\\":
            n += 1
        if n <= bs if bs else n % 2 == 0:
            return j - n if bs else j
        j = t.find(q, j + 1)
    return -1


class Hider:
    """Finds and hides secrets. `key`: this account's random tag key; `held`: a Values of the secrets it really has."""

    def __init__(self, key, held=None):
        self.key = key
        self.held = held or Values()

    def tag(self, v):
        return hmac.new(self.key, v.encode("utf-8", "replace"), hashlib.sha256).hexdigest()[:8]

    def marker(self, kind, v):
        return f"[hidden:{kind}:{self.tag(v)}]"

    # -- finding --

    def _formats(self, t, low):
        out = []
        if "private key" in low:
            for m in _PEM_END.finditer(t):      # the end of a key whose start was cut off
                a = _PEM_LINES.search(t, max(0, m.start() - 6000), m.start()).start()
                k = _PEM_BODY.search(t, a, m.start())
                if k:
                    out.append((k.start(), m.end(), "private-key", t[k.start():m.end()]))
            for rx in (_PEM, _PEM_CUT):
                for m in rx.finditer(t):
                    if rx is not _PEM or "-----END" in m[0]:
                        if _PEM_BODY.search(m[0]) and not MARK.search(m[0]):
                            out.append((*m.span(), "private-key", m[0]))
        if "b3blbnnzac1rzxktdje" in low:
            out += [(*m.span(), "private-key", m[0]) for m in _SSH_BODY.finditer(t)]
        if "private-lines:" in low:
            out += [(*m.span("v"), "private-key", m["v"]) for m in _PUTTY.finditer(t)]
        for kind, gate, rx in _FMT:
            if any(g in low for g in gate):
                for m in rx.finditer(t):
                    a, b = _grp(m)
                    v = t[a:b]
                    if kind != "password-hash" and re.search(r"x{6,}|\.\.\.|example|abcdefghij|1234567890", v.lower()) and entropy(v) < 4.2:
                        continue
                    if kind == "discord-token" and not (any(c.isdigit() for c in v) and any(c.isupper() for c in v)):
                        continue
                    if kind in ("openai-key", "ai-key", "service-token", "hosting-token", "openrouter-key") and not any(c.isdigit() for c in v):
                        continue
                    out.append((a, b, kind, v))
        if "…" in t or "..." in t or len(t) >= 400:
            for m in _CUT.finditer(t):
                if any(c.isdigit() for c in m[0]) and not re.search(r"x{4,}", m[0]):
                    out.append((*m.span(), "cut-key", m[0]))
        return out

    def _places(self, t, low):
        out = []

        def add(a, b, kind, ok=lambda v: True):
            a, b = _trim(t, a, b) if kind != "url-password" else (a, b)
            v = t[a:b]
            if v and not _placeholder(v) and ok(v):
                out.append((a, b, kind, v))

        if "://" in t:
            for m in _URL_USER.finditer(t):
                if "://" not in m["v"] and "," not in m["v"][:1]:
                    add(*m.span("v"), "url-password", lambda v: not (v.isdigit() and len(v) < 6 and not m["u"]))
                if randomish(m["u"], 20):
                    add(*m.span("u"), "url-token")
            for m in _URL_TOKEN.finditer(t):
                add(*m.span("v"), "url-token", lambda v: randomish(v, 16))
        if "=" in t:
            for m in _QUERY.finditer(t):
                n = m["n"].lower()
                if not re.search(r"(?:public|cache|sort|project|group|api_?version).{0,3}key|keycode|(?:zip|country|status|error|lang\w*|postal|area)_?code", n):
                    least = 20 if n.endswith(("code", "session")) else 8
                    add(*m.span("v"), "url-token", lambda v: len(v) >= least and not _word_like(v) and any(c.isdigit() for c in v)
                        and any(c.isalpha() for c in v) and entropy(v) > 2.6)
        if "authorization" in low:
            for m in _AUTH.finditer(t):
                add(*m.span("v"), "auth-header", lambda v: not _word_like(v) and (any(c.isdigit() for c in v) or entropy(v) > 3.8))
        if "bearer" in low or "basic" in low:
            for m in _BEARER.finditer(t):
                add(*m.span("v"), "auth-header", lambda v: not _word_like(v) and any(c.isdigit() for c in v) and randomish(v, 12)
                    or (m[0][:1] in "bB" and v.endswith("=") and self._plain_b64(v) is not None))
        if "cookie" in low or " -b " in t:
            for m in _COOKIE.finditer(t):
                for p in _COOKIE_PAIR.finditer(m["all"]):
                    if p["n"].lower() not in _COOKIE_PLAIN and "(" not in p["v"]:
                        o = m.start("all")
                        sess = re.search(r"sess|sid|auth|token|jwt|csrf|xsrf|login", p["n"], re.I)
                        add(o + p.start("v"), o + p.end("v"), "cookie", lambda v: randomish(v, 8 if sess else 16))
        for gate, rx in _COMMANDS:
            if any(g in low for g in gate):
                for m in rx.finditer(t):
                    a, b = _grp(m)
                    q = m.re.groupindex.keys() & {"dq", "sq"} and (m["dq"] or m["sq"])
                    v = t[a:b]
                    if q and any(c.isspace() for c in v) and not (gate[0] in ("sshpass", "--") and len(v) < 60 and any(c.isdigit() for c in v)):
                        continue
                    if gate[0] == "--":     # prose and help text: --token TOKEN, --secret names
                        cls = "token" if re.search(r"token|key|credential", m[0][:a - m.start()], re.I) else "password"
                        if v.startswith("-") or _word_like(v) and not (cls == "password" and q):
                            continue
                        if cls == "token" and not randomish(v, 12):
                            continue
                        if cls == "password" and not q and not any(c.isdigit() for c in v) and (v.isupper() or v.istitle() or not v[0].isalnum()
                                or not re.match(r"[ \t]*(?:$|[\r\n|;&\"']|-)", t[b:b + 40])):
                            continue
                    elif v.startswith("-") or not q and v.isupper() and v.isalpha() or entropy(v) < 1.5 or gate[0] == "iwctl" and len(v) < 8:
                        continue
                    add(a, b, "command-password", lambda v: len(v) >= 3)
        if "</" in t:
            for m in _XML.finditer(t):
                add(*m.span("v"), "named-secret", lambda v: _secret_value(m["n"].split(":")[-1], v, True, False, False))
        if ":" in t and "5432:" in t or "3306:" in t or ":*:" in t:
            for m in _PGPASS.finditer(t):
                add(*m.span("v"), "password-file", lambda v: len(v) >= 3 and not v.isdigit())
        if "value" in low or "val" in low:
            for m in _NAME_VALUE.finditer(t):
                if _CORE.search(m["n"].lower()):
                    add(*m.span("v"), "named-secret", lambda v: _secret_value(m["n"], v, True, m["n"].isupper(), False))
        if "pass" in low or "pw" in low:
            for m in _SAID.finditer(t):
                if m["q"] and t[m.end():m.end() + 1] != m["q"]:        # a quoted sentence or command, not one word
                    continue
                add(*m.span("v"), "said-password", lambda v: v[0] not in "+,)" and bool(m["q"]) and len(v) >= 6 and not _word_like(v) and not re.search(r"[(){}$]", v)
                    or any(c.isdigit() for c in v) and any(c.isalpha() for c in v) and (not _word_like(v) or bool(re.match(r"^[a-z]{3,}\d{1,4}$", v)) and re.search(r"[:=]\s*$|\b(?:is|was)\s+$", t[max(0, m.start("v") - 6):m.start("v")]) is not None)
                    and not re.search(r"[(){}\[\]$=/]", v) and not _DOTTED.match(v)
                    or len(v) >= 6 and bool(re.search(r"[!@#%^&*?+~]", v)) and any(c.isalpha() for c in v) and not re.search(r"[(){}\[\]$=/]|\*\*", v))
        if "pair" in low or "token:" in low:       # T3's one-time pairing codes
            for m in _PAIR.finditer(t):
                add(*m.span("v"), "pairing-code", lambda v: not v.isdigit())
        if "pin" in low or "code" in low or "otp" in low:
            for m in _PIN.finditer(t):
                add(*m.span("v"), "pin", lambda v: not re.match(r"^(?:19|20)\d\d$", v))
        if "key" in low or "token" in low or "secret" in low or "credential" in low:
            for m in _SAID_KEY.finditer(t):
                add(*m.span("v"), "said-key", lambda v: randomish(v, 20) and not _HEX.match(v) and not _UUID.match(v)
                    and sum(_classes(v)[:3]) == 3 and entropy(v) > 3.7 and "/" not in v[:2])
            for m in _LABEL.finditer(t):
                add(*m.span("v"), "named-secret", lambda v: randomish(v, 20) and not _UUID.match(v) and not (_HEX.match(v) and len(v) == 40) and not _wordy(v))
        if "phrase" in low or "mnemonic" in low or "seed" in low:
            for m in _SEED.finditer(t):
                add(*m.span("v"), "seed-phrase")
        return out

    def _names(self, t, low):
        out = []
        for c in _CORE.finditer(low):
            a, b = c.span()
            left = _LEFT.search(t, max(0, a - 60), a)
            left = left[0] if left else ""
            m = _RHS.match(t, b)
            if not m:
                g = _RHS_GAP.match(t, b) if t[a:b].lower() != "pass" else None     # NAME   value, as tables and `aws configure set NAME value` have it
                if g:
                    name = left + t[a:b] + g["rest"]
                    v = g["v"]
                    if ("_" in name or name.isupper()) and _name_class(name) and randomish(v, 20) and not _placeholder(v) and not _UUID.match(v) and not _HEX.match(v):
                        out.append((*g.span("v"), "named-secret", v))
                continue
            name = (left + t[a:b] + m["rest"]).strip(".-")
            if t[a:b].lower() == "_key" and not name.isupper():       # MAPS_KEY, not correlation_key
                continue
            q, sep, i = m["q"] or "", m["sep"], m.end()
            bare = t[a:b].lower() == "key"
            begin = a - len(left)
            before = t[max(0, begin - 2):begin]
            if sep == "," and not (m["q1"] and q and before[:1] == "(" and name.lower() not in ("pass", "pw", "pwd")):       # setdefault("API_KEY", "value"), not a list of words
                continue
            if not q and (sep == "==" or "\n" in m["gap"]):       # NAME= with nothing after it: the next line is not its value
                continue
            if sep == ":" and before[-2:] == "${" and t[i:i + 1] in ("-", "="):      # ${NAME:-default}
                i += 1
            if q:
                j = _closing(t, q, i, len(m["bs"]))
                if j < 0 or j - i > 8000:
                    j = min(len(t), i + 400)
                    k = re.compile(r"[\s\"'`\\]").search(t, i, j)
                    j = k.start() if k else j
                if "\n" in t[i:j] and len(q) == 1:
                    continue
            else:
                stop = r"[\s\"'`\\]" if sep in ("=", ":=", "?=") and i == m.end("sep") else r"[\s\"'`\\,;)}\]]"
                k = re.compile(stop).search(t, i, i + 8000)
                j = k.start() if k else min(len(t), i + 8000)
                if before[-1:] in ("?", "&", "#") and "&" in t[i:j]:
                    j = t.index("&", i)
                i, j = _trim(t, i, j)
            v = t[i:j]
            if not v or sep == "," and v.isalpha():
                continue
            upper = name.isupper() or bool(re.match(r"^[A-Z][A-Z0-9_]+$", name))
            env = upper and sep in ("=", ":=", ":") and not (not q and (v.isalpha() and sep == ":" or m["gap"] and _word_like(v)))
            bol = t.rfind("\n", 0, a) + 1
            alone = not q and t[bol:a - len(left)].strip(" \t-\"'") == "" and (j >= len(t) or t[j] in "\r\n")
            if bare and not (q and randomish(v, 32) and len(v) not in (40, 64) and not _UUID.match(v) and v.isalnum()):     # {"key": "..."}
                continue
            if _secret_value(name, v, bool(q), env, alone):
                kind = "password" if _name_class(name) == "password" else "named-secret"
                out.append((i, j, kind, _ESC.sub(lambda e: _unesc(e[0]), v) if q and "\\" in v else v))
        return out

    def _plain_b64(self, s):
        """Base64 that holds plain text -> that text, else None. Decided on the first characters, so pictures cost nothing."""
        s = s.replace("\n", "").replace("\r", "").replace("-", "+").replace("_", "/").rstrip("=")
        try:
            head = base64.b64decode(s[:24])
            if head.translate(None, _B64_PLAIN):
                return None
            return base64.b64decode(s[:len(s) - (len(s) % 4 == 1)] + "=" * (-len(s) % 4)).decode("utf-8")
        except ValueError:
            return None

    def _base64(self, t, depth):
        out = []
        for m in _B64.finditer(t):
            if len(m[0]) > B64_MAX:
                continue
            plain = self._plain_b64(m[0])
            if plain and len(plain) > 12:
                found = self.find(plain, depth + 1)
                if found:
                    kinds = {f[2] for f in found}
                    kind = next(iter(kinds)) if len(kinds) == 1 else "secrets"
                    out.append((*m.span(), "base64-" + kind.replace("base64-", ""), m[0]))
        return out

    def _wrapped(self, view, extra, formats=True):
        """Keys a narrow terminal or a mail broke over lines: read again with those lines joined; only finds that cross a break count."""
        t = view.text
        out = []
        for w in _WRAPPED.finditer(t):
            if w.end() - w.start() > 20000:
                continue
            breaks = [(w.start() + b.start(), w.start() + b.end(), "") for b in _WRAP_AT.finditer(w[0])]
            j = _rebuild(_View(w[0]), [(a - w.start(), b - w.start(), r) for a, b, r in breaks])
            joined = j.text
            low = joined.lower()
            first = w.start() - (t.rfind("\n", 0, w.start()) + 1)
            width = first + breaks[0][0] - w.start()
            hits = [h for h in self.held.spans(joined, True) if len(h[3]) >= 12]
            for x in extra:
                hits += [h for h in x.spans(joined, True) if len(h[3]) >= 12]
            if formats and width >= 38:
                hits += [(*h, True) for h in self._formats(joined, low)]
            for a, b, kind, v, *by_format in hits:
                oa, ob = w.start() + j.at(a), w.start() + j.to(b)
                cross = next(((x, y) for x, y, _ in breaks if oa < x and ob > y), None)
                if not cross:
                    continue
                if by_format and self._formats(t[oa:cross[0]], t[oa:cross[0]].lower()):
                    more = t[cross[1]:ob]      # whole before the break: the next line belongs to it only if it looks like more of it
                    if _word_like(more) or not (any(c.isdigit() for c in more) and any(c.isalpha() for c in more)):
                        continue
                out.append((oa, ob, kind, v))
        return out

    def _find1(self, view, extra, depth):
        t = view.text
        low = t.lower()
        if len(low) != len(t):       # a few letters change length in lower case
            low = "".join(c.lower() if len(c.lower()) == 1 else c for c in t)
        out = self._formats(t, low) + self._places(t, low) + self._names(t, low)
        for x in (self.held, *extra):
            out += x.spans(t)
        if "\n" in t:
            out += self._wrapped(view, extra)
        if depth < 2:
            out += self._base64(t, depth)
        return out

    def find(self, text, depth=0, extra=()):
        """[(start, end, kind, secret)] in text, in order, not overlapping. `extra`: more Values to look for."""
        if len(text) < 6:
            return []
        if len(text) > LONG_RUN and depth == 0:
            runs = [m for m in _LONG.finditer(text)]
            if runs:       # pictures and encrypted blocks: read what is around them, and them only as base64
                out, pos = [], 0
                for m in runs:
                    out += [(a + pos, b + pos, k, v) for a, b, k, v in self._find(text[pos:m.start()], depth, extra)]
                    out += [(a + m.start(), b + m.start(), k, v) for a, b, k, v in self._base64(m[0], depth)]
                    pos = m.end()
                out += [(a + pos, b + pos, k, v) for a, b, k, v in self._find(text[pos:], depth, extra)]
                return _merge(text, out)
        return self._find(text, depth, extra)

    def _find(self, text, depth, extra):
        view, out = _View(text), []
        for _ in range(MAX_PEEL):
            for a, b, kind, v in self._find1(view, extra, depth):
                out.append((view.at(a), view.to(b), kind, v))
            nxt = _rebuild(view, [(m.start(), m.end(), _unesc(m[0])) for m in _ESC.finditer(view.text)])
            if nxt is None or nxt.text == view.text:
                break
            view = nxt
        return _merge(text, out)

    def find_values(self, text, values):
        """Only the exact values in `values`, also inside escapes: the second look, once a session's own secrets are known."""
        view, out = _View(text), []
        for _ in range(MAX_PEEL):
            out += [(view.at(a), view.to(b), k, v) for a, b, k, v in values.spans(view.text)]
            if "\n" in view.text:
                out += [(view.at(a), view.to(b), k, v) for a, b, k, v in self._wrapped(view, (values,), formats=False)]
            nxt = _rebuild(view, [(m.start(), m.end(), _unesc(m[0])) for m in _ESC.finditer(view.text)])
            if nxt is None or nxt.text == view.text:
                break
            view = nxt
        return _merge(text, out)

    # -- hiding --

    def hide(self, text, extra=()):
        if not isinstance(text, str) or len(text) < 6:
            return text
        return self.apply(text, self.find(text, extra=extra))

    def apply(self, text, spans):
        if not spans:
            return text
        out, pos = [], 0
        for a, b, kind, v in spans:
            out += (text[pos:a], self.marker(kind, v))
            pos = b
        out.append(text[pos:])
        return "".join(out)


RANK = {k: i for i, k in enumerate(["private-key"] + [k for k, _, _ in _FORMATS] + ["held", "cut-key", "url-password", "password"])}


def _backslashes(text, i):
    n = 0
    while n < i and text[i - n - 1] == "\\":
        n += 1
    return n


def _merge(text, spans):
    if not spans:
        return []
    marks = [m.span() for m in MARK.finditer(text)] if "[hidden:" in text else []
    fixed = []
    for a, b, k, v in spans:
        if a < b and _backslashes(text, a) % 2:       # never start inside an escape (\nTOKEN) or end inside one: JSON stays JSON
            a += 5 if text[a] == "u" else 1
        if a < b and b < len(text) and text[b - 1] == "\\":       # the backslashes before a quote belong to the quote, all of them
            b = max(a, b - _backslashes(text, b))
        if a < b and not any(a < y and b > x for x, y in marks):
            fixed.append((a, b, k, v))
    fixed.sort(key=lambda s: (s[0], -s[1]))
    out = []
    for s in fixed:
        if out and s[0] < out[-1][1]:
            p = out[-1]
            if s[1] <= p[1] and RANK.get(s[2], 99) >= RANK.get(p[2], 99) or (s[0], s[1], s[2]) == p[:3]:
                continue
            best = min((p, s), key=lambda x: (RANK.get(x[2], 99), x[0] - x[1]))
            out[-1] = (p[0], max(p[1], s[1]), best[2], best[3])
        else:
            out.append(s)
    return out


def teachable(kind, v):
    """Whether a value found once may be hidden wherever else it stands: never a word, a short code, or what could as well be a commit id."""
    if kind.startswith("base64-") or kind in ("private-key", "pin", "cookie", "seed-phrase", "password-hash", "cut-key"):
        return False
    if "password" in kind and len(v) >= 12 and all(_classes(v)) and not _placeholder(v) and not _PATHY.search(v):       # Two-Words-77
        return True
    if len(v) < 8 or len(v) > 4000 or _word_like(v) or _placeholder(v) or _UUID.match(v) or v.isdigit():
        return False
    if _HEX.match(v) and kind not in ("password", "url-password", "command-password"):
        return len(v) not in (40, 7, 8, 12) and (len(v) != 64 or kind == "named-secret") and len(v) >= 16
    return sum(_classes(v)) >= 3 or randomish(v, 10)


# ---------- layer 4: what this account really holds ----------
_CRED_FILES = (".claude/.credentials.json", ".claude.json", ".claude/settings.json", ".codex/auth.json", ".codex/config.toml",
               ".config/gh/hosts.yml", ".npmrc", ".yarnrc.yml", ".netrc", ".pgpass", ".my.cnf", ".git-credentials", ".pypirc", ".aws/credentials",
               ".docker/config.json", ".cargo/credentials.toml", ".cargo/credentials", ".gem/credentials", ".kube/config", ".vault-token",
               ".wakatime.cfg", ".config/rclone/rclone.conf", ".config/hub", ".config/glab-cli/config.yml", ".boto", ".s3cfg", ".terraformrc",
               ".terraform.d/credentials.tfrc.json", ".local/share/opencode/auth.json", ".config/opencode/opencode.json", ".gemini/oauth_creds.json",
               ".gemini/settings.json", ".cursor/mcp.json", ".config/gcloud/application_default_credentials.json", ".wrangler/config/default.toml",
               ".config/.wrangler/config/default.toml", ".fly/config.yml", ".config/heroku/config.json", ".stripe/config.toml", ".bashrc", ".zshrc",
               ".profile", ".bash_profile", ".zshenv", ".zprofile", ".config/fish/config.fish", ".config/environment.d/envvars.conf")
_CRED_DIRS = (".ssh", ".cloudflared", ".config/secrets", ".secrets", "secrets", ".config/op", ".cli-proxy-api", ".config/age", ".config/sops/age",
              ".t3/userdata/secrets", ".config/containers", ".config/hcloud", ".config/doctl", ".gnupg/private-keys-v1.d")
_ENV_NAME = re.compile(r"^\.env(?:\..+)?$|^\.dev\.vars$|\.env$|^(?:credentials|secrets?|tokens?|auth|service[-_]?account[\w\-]*)\.(?:json|ya?ml|toml|txt|env)$", re.I)
_CONF_NAME = re.compile(r"secret|cred|token|api[_-]?key|private|[-_.]key|key\.|^key$|pass|auth|\.env|smtp|webhook|\.pem$", re.I)
_ENV_SKIP = re.compile(r"example|sample|template|dist$", re.I)
_PRUNE = {"node_modules", ".git", ".cache", ".venv", "venv", "__pycache__", "target", "dist", "build", ".next", ".turbo", ".nix-profile", "go", "site-packages",
          ".rustup", ".bun", ".local", "Library", "AppData", "Pictures", "Music", "Movies", "vendor", ".gradle", ".m2", "me", ".npm", ".pnpm-store", "Trash",
          ".claude", ".codex"}
_ENV_LINE = re.compile(r"(?m)^[ \t]*(?:export[ \t]+|set[ \t]+-gx[ \t]+)?([A-Za-z_][\w.\-]*)[ \t]*[=:][ \t]*(?:\"([^\"\n]*)\"|'([^'\n]*)'|([^\s#][^\n]*?))[ \t]*(?:[ \t]#.*)?$")


def _leaves(d, name=""):
    if isinstance(d, dict):
        for k, v in d.items():
            yield from _leaves(v, str(k))
    elif isinstance(d, list):
        for v in d:
            yield from _leaves(v, name)
    elif isinstance(d, str):
        yield name, d


def _holds(name, v, whole):
    """Whether a value from one of the account's files is a secret worth looking for everywhere. `whole`: the file holds only credentials."""
    v = v.strip()
    if len(v) < 8 or len(v) > 8000 or _placeholder(v) or _word_like(v) or v.isdigit() or any(c.isspace() for c in v):
        return False
    named = bool(_CORE.search(name.lower())) and _name_class(name) is not None
    if named:
        return sum(_classes(v)) >= 2 or len(v) >= 12
    if _UUID.match(v) or re.search(r"id$|tag$|issuer|email|url|host|version|hash|sha", name, re.I) or "@" in v:
        return False
    return randomish(v, 20) and (whole or sum(_classes(v)[:3]) == 3 and entropy(v) > 3.8 and "/" not in v)


def held_files(home, budget=20.0):
    """The account's own files that may hold secrets: known credential files, credential folders, .env files in its projects."""
    out = [os.path.join(home, f) for f in _CRED_FILES]
    for d in _CRED_DIRS:
        for dp, dns, fns in os.walk(os.path.join(home, d)):
            dns[:] = [x for x in dns if x not in _PRUNE][:200]
            out += [os.path.join(dp, f) for f in fns if not f.endswith((".pub", ".log", ".sqlite", ".db"))][:500]
    conf = os.path.join(home, ".config")        # ~/.config/<tool>/<something-token>
    for dp, dns, fns in os.walk(conf):
        dns[:] = [x for x in dns if x not in _PRUNE and not re.search(r"chrom|brave|firefox|Code|Cursor|cache", x, re.I)] if dp[len(conf):].count(os.sep) < 2 else []
        out += [os.path.join(dp, f) for f in fns if _CONF_NAME.search(f) and not f.endswith((".db", ".pub", ".gpg", ".log", "-journal"))]
    svc = os.path.join(home, "services")        # settings of the servers this account runs
    for dp, dns, fns in os.walk(svc):
        dns[:] = [x for x in dns if x not in _PRUNE] if dp[len(svc):].count(os.sep) < 2 else []
        out += [os.path.join(dp, f) for f in fns if f.endswith((".yaml", ".yml", ".toml", ".conf", ".ini", ".env")) or f in ("config.json", "settings.json")]
    end = time.time() + budget
    for dp, dns, fns in os.walk(home):
        if time.time() > end:
            break
        deep = dp[len(home):].count(os.sep)
        dns[:] = [x for x in dns if x not in _PRUNE and not os.path.islink(os.path.join(dp, x))] if deep < 7 else []
        out += [os.path.join(dp, f) for f in fns if _ENV_NAME.search(f) and not _ENV_SKIP.search(f)]
    return [p for p in dict.fromkeys(out) if os.path.isfile(p)]


def held_values(home, files=None):
    """(Values, {secret: file}) of the secrets in the account's own files. Never leaves memory."""
    vals, where = Values(), {}

    def add(v, kind, path):
        vals.add(v, kind)
        if v in vals.all:
            where.setdefault(v, path)

    for path in files if files is not None else held_files(home):
        try:
            if os.path.getsize(path) > 2 << 20:
                continue
            with open(path, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        base = os.path.basename(path)
        whole = not base.endswith(("rc", ".conf", ".ini")) and base not in ("config.yaml", "config.yml", "config.json",".claude.json", "settings.json", "config.toml", ".profile", ".zshenv", ".bash_profile", ".zprofile", "opencode.json")
        if "PRIVATE KEY" in text:
            for line in text.splitlines():
                if re.fullmatch(r"[A-Za-z0-9+/=]{40,80}", line.strip()) and not line.startswith("b3BlbnNzaC1rZXktdjE"):
                    add(line.strip(), "private-key", path)
        if base.endswith(".json") or text.lstrip().startswith("{"):
            try:
                for name, v in _leaves(json.loads(text)):
                    if _holds(name, v, whole):
                        add(v.strip(), "held", path)
                continue
            except ValueError:
                pass
        for m in _ENV_LINE.finditer(text):
            v = next((x for x in m.groups()[1:] if x is not None), "").strip().rstrip(",")
            if _holds(m[1], v, whole):
                add(v.strip("\"'"), "held", path)
        found = Hider(b"x").find(text) if len(text) < 200000 else []
        for _, _, kind, v in found:
            if teachable(kind, v):
                add(v, kind, path)
        one = text.strip()
        if whole and "\n" not in one and _holds("", one, True):      # a file that is just the key
            add(one, "held", path)
    return vals, where


# ---------- the tag key ----------

def load_key(folder):
    """{"key": hex, "made": unix time} or None."""
    try:
        with open(os.path.join(folder, KEY_FILE)) as f:
            d = json.load(f)
        return d if len(bytes.fromhex(d["key"])) >= 32 and isinstance(d["made"], (int, float)) else None
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_key(folder, d):
    p = os.path.join(folder, KEY_FILE)
    tmp = p + ".sbme-tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"key": d["key"], "made": d["made"]}, f)
    os.replace(tmp, p)


def ensure_key(folder):
    d = load_key(folder)
    if not d:
        d = {"key": secrets.token_hex(32), "made": time.time()}
        save_key(folder, d)
    return d


# ---------- checking a hidden text against its original ----------

def replaced(old, new):
    """[(kind, what stood there)] when `new` is `old` with nothing changed but stretches replaced by markers, else None. Knows
    nothing about the rules, so it catches their mistakes."""
    if old == new:
        return []
    parts = MARK.split(new)
    bits, kinds = parts[0::3], parts[1::3]
    if len(bits) == 1 or not old.startswith(bits[0]) or not old.endswith(bits[-1]):
        return None
    pos, end = len(bits[0]), len(old) - len(bits[-1])
    out = []
    for i, b in enumerate(bits[1:], 1):
        j = end if i == len(bits) - 1 else old.find(b, pos, end)
        if j < pos:
            return None
        out.append((kinds[i - 1], old[pos:j]))
        pos = j + len(b)
    return out


def only_hidden(old, new):
    return replaced(old, new) is not None
