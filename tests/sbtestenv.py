"""One throwaway config + state dir for the whole test run. Every test module imports this FIRST.

sbcommon reads SHAREDBOX_CONF / SHAREDBOX_STATE once, when it's first imported (and load_config's default path is
fixed then), so whichever test module imports it first decides for all of them. Without this, that depended on
the order modules were discovered in, and could fall back to this machine's real /etc/sharedbox and
/var/lib/sharedbox. Not a test module itself (no test_ prefix).

The distro and the systemd unit folders are the test's too, never this machine's: without that the same test took
the Debian path on one machine and the NixOS path on the next, and on NixOS (where units are enabled by files
treehouse writes itself, not by systemctl) it wrote into the real /etc/systemd/system.attached. Every test starts on
"debian"; on_nixos() switches one test to NixOS."""

import atexit
import glob
import os
import shutil
import sys
import tempfile
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LIB = os.path.join(ROOT, "lib")
TMP = tempfile.mkdtemp(prefix="sbtest-")
CONF = os.path.join(TMP, "sharedbox.conf")
STATE = os.path.join(TMP, "state")
SITE = "https://treehouse.example.com"

with open(CONF, "w") as f:
    f.write(f"PUBLIC_URL={SITE}\nPUBLIC_MODE=cloudflare\nCF_ACCOUNT_ID=acct12345\nCF_TUNNEL_ID=tunnel12345\n"
            "CF_ACCESS_POLICY_ID=policy12345\nCF_TEAM_DOMAIN=team.cloudflareaccess.com\n"
            "CF_ACCESS_AUD=aud0123456789abcdef\nCF_OWNER_EMAILS=owner@example.com\n"
            "SSH_HOST=treehouse-ssh.example.com\nCF_SSH_APP_ID=sshapp12345\n"
            "WEB_PORT=8090\n")
os.makedirs(os.path.join(STATE, "gate"), exist_ok=True)
os.environ.update(SHAREDBOX_CONF=CONF, SHAREDBOX_STATE=STATE, SHAREDBOX_LIB=LIB,
                  SHAREDBOX_SHARE=os.path.join(ROOT, "share"), SHAREDBOX_WEB_SOCK=os.path.join(TMP, "web.sock"))
os.environ.pop("T3CODE_HOME", None)  # the T3 test sets its own
if LIB not in sys.path:
    sys.path.insert(0, LIB)

import sbdistro  # noqa: E402  (after LIB is on the path)
import sbunits  # noqa: E402

REAL_UNIT_DIRS = (sbunits.ETC, sbunits.ATTACHED)
sbdistro._FAMILY = "debian"
sbunits.ETC, sbunits.ATTACHED = (os.path.join(TMP, "systemd", d) for d in ("system", "system.attached"))


def on_nixos(case):
    """For the rest of this test the machine is NixOS, set up as treehouse's module leaves it: treehouse's unit files
    in the read-only /etc/systemd/system, nothing enabled at runtime yet. Returns the folder the enabling files go to."""
    root = tempfile.mkdtemp(prefix="nixos-", dir=TMP)
    etc, attached = os.path.join(root, "system"), os.path.join(root, "system.attached")
    shutil.copytree(os.path.join(ROOT, "systemd"), etc)
    os.chmod(etc, 0o555)
    for obj, name, value in ((sbdistro, "_FAMILY", "nixos"), (sbunits, "ETC", etc), (sbunits, "ATTACHED", attached)):
        p = mock.patch.object(obj, name, value)
        p.start()
        case.addCleanup(p.stop)
    case.addCleanup(os.chmod, etc, 0o755)
    return attached


atexit.register(shutil.rmtree, TMP, True)

# the website's source: the service and its modules (sbweb*.py; sbweekly.py isn't one)
WEB_FILES = [os.path.join(LIB, "sharedbox-web")] + sorted(glob.glob(os.path.join(LIB, "sbweb*.py")))


def web_source():
    out = []
    for path in WEB_FILES:
        with open(path) as f:
            out.append(f.read())
    return "\n".join(out)
