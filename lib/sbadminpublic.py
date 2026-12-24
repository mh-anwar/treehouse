"""The public site: Cloudflare Tunnel and Access, who may sign in."""

import os
import re
import socket
import stat
import subprocess
import sys
import time
import urllib.request

import sbcommon as sb
import sbfed
import sbunits
from sbadmincore import SYSTEMD_DIR, daemon_reload, die, fed_me, fed_state, run

_verifier = None


def cf_mode(cfg):
    return sb.public_mode(cfg) == "cloudflare"


def cf_email(cfg, jwt):
    """The verified email in a Cloudflare Access token, else None. Root checks it itself: the web and gate
    processes only pass the raw token along."""
    global _verifier
    import sbaccess
    try:
        if _verifier is None:
            _verifier = sbaccess.Verifier(cfg.get("CF_TEAM_DOMAIN"), cfg.get("CF_ACCESS_AUD"),
                                          cache_file=sb.CF_CERTS_CACHE)
        return _verifier.verify(jwt if isinstance(jwt, str) else "")["email"]
    except (sbaccess.InvalidToken, ValueError):
        return None


def cf_access(cfg, add=(), remove=(), quiet=False):
    """Change the Access allow list. Returns None on success, else the error text (also printed)."""
    if not cf_mode(cfg):
        return None
    import sbcloudflare
    try:
        sbcloudflare.update_policy(cfg, sbcloudflare.client(cfg), add=add, remove=remove)
        sb.log_event("cf_access", None, added=sorted(add), removed=sorted(remove))
        return None
    except sbcloudflare.CFError as e:
        if not quiet:
            print(f"warning: Cloudflare Access not updated: {e}", file=sys.stderr)
        return str(e)


def cmd_public(cfg, a):
    if not cf_mode(cfg):
        print("Public access is disabled. Set up Cloudflare: sharedbox-admin cloudflare setup "
              "(PUBLIC_MODE=cloudflare). Private Tailscale access is unchanged.")
        return
    return cmd_cloudflare_status(cfg, a)


# ---------- Cloudflare Tunnel + Access: setup, status, allow list ----------

GATE_DROPIN = os.path.join(SYSTEMD_DIR, "sharedbox-gate.service.d", "cloudflare.conf")


def tunnel_running():
    r = run(["systemctl", "is-active", "--quiet", "sharedbox-cloudflared.service"], check=False)
    return r.returncode == 0


def public_tunnel(cfg):
    """What this machine's roster says about the public site: the tunnel id its running connector serves (so a
    machine with another tunnel isn't blocked), or None when its connector isn't running."""
    return (cfg.get("CF_TUNNEL_ID") or True) if tunnel_running() else None


class GuardUnknown(Exception):
    """The guard couldn't tell whether another machine runs the public site."""


def own_connector_ids():
    """The connector ids this machine's own tunnel connector used since this boot (cloudflared logs "Generated
    Connector ID: ..." once, at each start, so a window of hours would miss a connector that has run for longer).
    Machines behind one router share their public address, so the connector id, not the origin address, tells this
    machine's own connector from another's. None when the log can't be read."""
    try:
        r = run(["journalctl", "-u", "sharedbox-cloudflared.service", "-b", "--no-pager", "-o", "cat"],
                check=False, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if getattr(r, "returncode", 1) != 0:
        return None
    return set(re.findall(r"Connector ID: ([0-9a-fA-F-]{36})", getattr(r, "stdout", "") or ""))


def public_guard(cfg):
    """Why this machine must not start the public site's tunnel connector now ("" = it may). Both count: Cloudflare's
    list of live connectors (it sees every machine, inside BOXES or not; this machine's own just-stopped connector
    excluded) and the other machines' recent rosters (PUBLIC_FRESH_S) for the same tunnel, which still say so while
    another machine's connector is briefly reconnecting. Raises GuardUnknown when Cloudflare lists connectors this
    machine can't tell from its own (its log unreadable). Two connectors for one tunnel split every request between
    two machines' front doors."""
    import sbcloudflare
    if tunnel_running():
        return ""
    conns = None
    if cfg.get("CF_ACCOUNT_ID") and cfg.get("CF_TUNNEL_ID"):
        try:
            conns = sbcloudflare.tunnel_connectors(sbcloudflare.client(cfg), cfg["CF_ACCOUNT_ID"], cfg["CF_TUNNEL_ID"])
        except sbcloudflare.CFError as e:  # no token or no API: the machines' own rosters are the check
            print(f"public site guard: couldn't ask Cloudflare ({str(e).splitlines()[0][:200]})", file=sys.stderr)
    boxes, now = sb.boxes(cfg), time.time()
    docs = {p: d for p, d in fed_state()["docs"].items() if p in boxes} if len(boxes) > 1 else {}
    sup = {}
    if sbfed.role(cfg) == "primary":
        from sbadmincore import handover_state
        hs = handover_state()
        if hs.get("from") and hs.get("state") == "done" and hs.get("at"):
            sup[hs["from"]] = int(hs["at"])
    peers = sbfed.public_sites(docs, now, fed_me(cfg) if boxes else "", cfg.get("CF_TUNNEL_ID") or "",
                               superseded_before=sup)
    if conns:  # this machine's own connector that just stopped can still be listed for a minute
        own = own_connector_ids()
        if own is None:
            raise GuardUnknown("Cloudflare lists running connectors, and this machine's own log can't be read to "
                               "tell them apart")
        conns = [c for c in conns if c.get("id") not in own]
    return sbcloudflare.live_elsewhere(False, peers, conns)


GUARD_REFUSE = 10


def cmd_cloudflare_guard(cfg, a):
    """install.sh asks before it starts the tunnel connector: exit 0 = go ahead, GUARD_REFUSE (10) = another machine
    runs it, anything else = couldn't tell (leave the connector as it is). Not 1 for "refuse": a crash (a failed
    import after a half-finished update, a bad config) also exits 1, and must never switch the public site off."""
    try:
        why = public_guard(cfg)
    except Exception as e:  # noqa: BLE001 - not knowing must never switch the public site off
        print(f"couldn't check whether another machine runs the public site ({e}); leaving it as it is")
        sys.exit(2)
    if why and not a.take_over:
        print(f"not starting the public site here: {why}. Turn it off there first (clear its public site settings "
              "and run the installer), or take it over here: the installer with --take-over-public-site, or "
              "sharedbox-admin cloudflare enable --take-over")
        sys.exit(GUARD_REFUSE)
    if why:
        print(f"taking the public site over although {why}")


def cloudflare_enable(cfg, take_over=False):
    """Run cloudflared as a hardened unit with the tunnel token, let the gate fetch Access keys,
    (re)start the gate and web. Root; touches only sharedbox's own units. Refuses while another machine runs the
    tunnel's connector (public_guard), unless take_over."""
    if not os.path.exists(cfg["CF_TUNNEL_ENV"]):
        die(f"{cfg['CF_TUNNEL_ENV']} is missing; run: sudo sharedbox-admin cloudflare setup ...")
    try:
        why = public_guard(cfg)
    except GuardUnknown as e:
        why = str(e)
    if why and not take_over:
        die(f"not starting the public site here: {why}. Turn it off there first, or add --take-over.")
    unit = os.path.join(SYSTEMD_DIR, "sharedbox-cloudflared.service")
    if not os.path.exists(unit):  # install.sh puts it there (not enabled) with the other units
        die(f"{unit} is missing; re-run install.sh --apply from the treehouse checkout")
    os.makedirs(os.path.dirname(GATE_DROPIN), mode=0o755, exist_ok=True)
    with open(GATE_DROPIN, "w") as f:
        f.write("# managed by sharedbox (PUBLIC_MODE=cloudflare): the gate fetches Cloudflare Access's signing keys\n"
                "# from https://<team>.cloudflareaccess.com/cdn-cgi/access/certs, so it needs outbound HTTPS.\n"
                "[Service]\nIPAddressDeny=\n")
    daemon_reload()
    if sbunits.enable(["sharedbox-cloudflared.service", "sharedbox-gate.service"]) != 0:
        die("couldn't enable sharedbox-cloudflared and sharedbox-gate (see journalctl)")
    run(["systemctl", "restart", "sharedbox-cloudflared.service", "sharedbox-gate.service"])
    run(["systemctl", "restart", "sharedbox-web.service"], check=False)
    print("cloudflared, sharedbox-gate and sharedbox-web (re)started")


def cmd_cloudflare(cfg, a):
    import sbcloudflare
    if a.what == "status":
        return cmd_cloudflare_status(cfg, a)
    if a.what == "enable":
        return cloudflare_enable(sb.load_config(), take_over=a.take_over)
    if a.what == "guard":
        return cmd_cloudflare_guard(cfg, a)
    if a.what == "ssh":
        return cloudflare_ssh(cfg)
    if a.what == "hooks":  # GitHub's webhook path past Access (idempotent; install.sh runs it)
        try:
            c = sbcloudflare.client(cfg)
            host = sbcloudflare.normalize_host(sb.public_url(cfg))
            sbcloudflare.ensure_hook_bypass(c, sbcloudflare.find_account(c, cfg, host), host)
        except sbcloudflare.CFError as e:
            die(str(e))
        print(f"GitHub's webhook can reach https://{host}{sb.HOOK_PATH}")
        return
    # setup
    try:
        host = sbcloudflare.normalize_host(a.hostname or sb.public_url(cfg))
        owners = sorted(set((a.owner_email or []) + sb.owner_emails(cfg)))
        c = sbcloudflare.client(cfg)
        print(f"setting up Cloudflare Tunnel + Access for https://{host} ...", flush=True)
        sbcloudflare.setup(cfg, c, host, owners, log=lambda m: print("  " + m, flush=True))
    except sbcloudflare.CFError as e:
        die(str(e))
    sb.log_event("cloudflare_setup", None, host=host)
    if not a.no_enable:
        cloudflare_enable(sb.load_config(), take_over=a.take_over)
    print(f"\ndone. Friends will open https://{host}/ and sign in with the email you invite them with:\n"
          "  box invite --email friend@example.com   (or: sudo sharedbox-admin invite --email ...)")


def cloudflare_ssh(cfg):
    """SSH through Cloudflare on a box already in cloudflare mode: SSH_HOST -> tunnel -> sshd on localhost:22,
    behind an Access app on the website's allow-list policy. Only Cloudflare's side and the config change:
    sshd, its config and the firewall are not touched (friends are in SSH_GROUP already). Idempotent."""
    import sbcloudflare
    try:
        c = sbcloudflare.client(cfg)
        print("turning on SSH through Cloudflare ...", flush=True)
        up = sbcloudflare.setup_ssh(cfg, c, log=lambda m: print("  " + m, flush=True))
    except sbcloudflare.CFError as e:
        die(str(e))
    sb.log_event("cloudflare_ssh", None, host=up["SSH_HOST"])
    print(f"\ndone. Friends' own agents can now connect their laptops: the prompt is on their page "
          f"({sb.public_url(cfg)}/_box/me) and at {sb.public_url(cfg)}/_box/connect.md.\n"
          f"By hand: cloudflared access ssh --hostname {up['SSH_HOST']} as the ssh ProxyCommand.")


def cmd_cloudflare_status(cfg, a):
    import sbaccess
    import sbcloudflare
    ok = True

    def line(good, text):
        nonlocal ok
        ok &= bool(good)
        print(f"  [{'ok' if good else '!!'}] {text}")

    pub, port = sb.public_url(cfg), sb.cfg_int(cfg, "GATE_PORT")
    print("public front door via Cloudflare Tunnel + Access:")
    line(cf_mode(cfg), f"PUBLIC_MODE={cfg.get('PUBLIC_MODE') or '(unset: disabled)'}  PUBLIC_URL={pub or '(empty)'}")
    for k in ("CF_ACCOUNT_ID", "CF_TEAM_DOMAIN", "CF_ACCESS_AUD", "CF_TUNNEL_ID", "CF_ACCESS_APP_ID",
              "CF_ACCESS_POLICY_ID", "CF_OWNER_EMAILS"):
        line(cfg.get(k), f"{k}={cfg.get(k) or '(empty)'}")
    print("  [--] SSH through Cloudflare: " + (f"ssh {sb.ssh_host(cfg)} (SSH_HOST)" if sb.ssh_host(cfg) else
                                              "off (sudo sharedbox-admin cloudflare ssh turns it on)"))
    try:
        sbcloudflare.read_token(cfg["CF_TOKEN_FILE"])
        line(True, f"API token: {cfg['CF_TOKEN_FILE']} (root, 600)")
        token_ok = True
    except sbcloudflare.CFError as e:
        line(False, f"API token: {e}")
        token_ok = False
    try:
        st = os.stat(cfg["CF_TUNNEL_ENV"])
        line(stat.S_IMODE(st.st_mode) & 0o077 == 0, f"tunnel token: {cfg['CF_TUNNEL_ENV']} (mode {stat.S_IMODE(st.st_mode):o})")
    except OSError:
        line(False, f"tunnel token: {cfg['CF_TUNNEL_ENV']} missing (sharedbox-admin cloudflare setup writes it)")
    for unit in ("sharedbox-cloudflared.service", "sharedbox-gate.service"):
        r = run(["systemctl", "is-active", unit], check=False, capture_output=True, text=True)
        line(r.stdout.strip() == "active", f"{unit}: {r.stdout.strip() or '?'}")
    line(os.path.exists(GATE_DROPIN), f"gate may fetch Access keys ({GATE_DROPIN})")
    try:  # without a token the gate must refuse everything, even from this machine
        with socket.create_connection(("127.0.0.1", port), timeout=3) as conn:
            host = urllib.parse.urlsplit(pub).netloc if pub else "127.0.0.1"
            conn.sendall(f"GET /_box/healthz HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n".encode())
            first = conn.recv(200).split(b"\r\n")[0].decode(errors="replace")
        line(" 403 " in first + " ", f"gate on 127.0.0.1:{port} refuses requests without an Access token: {first}")
    except OSError as e:
        line(False, f"gate not reachable on 127.0.0.1:{port}: {e}")
    if cfg.get("CF_TEAM_DOMAIN"):
        ks = sbaccess.KeySet(sbaccess.certs_url(cfg["CF_TEAM_DOMAIN"]))
        line(ks.refresh(), f"Access signing keys: {ks.count()} from {ks.url}" + (f" ({ks.last_error})" if ks.last_error else ""))
    if token_ok and cfg.get("CF_ACCOUNT_ID"):
        try:
            c = sbcloudflare.client(cfg)
            acct = cfg["CF_ACCOUNT_ID"]
            if cfg.get("CF_TUNNEL_ID"):
                t = c.get(f"/accounts/{acct}/cfd_tunnel/{cfg['CF_TUNNEL_ID']}", need="tunnel")
                line(t.get("status") == "healthy", f"tunnel {t.get('name')}: {t.get('status')}")
                conns = sbcloudflare.tunnel_connectors(c, acct, cfg["CF_TUNNEL_ID"])
                line(len(conns) <= 1, f"tunnel connectors running: {len(conns)}" + (
                    " (more than one machine serves the public site: requests are split between them)"
                    if len(conns) > 1 else ""))
            if cfg.get("CF_ACCESS_APP_ID"):
                app = c.get(f"/accounts/{acct}/access/apps/{cfg['CF_ACCESS_APP_ID']}", need="access")
                line(app.get("aud") == cfg.get("CF_ACCESS_AUD"), f"Access app {app.get('domain')}: AUD "
                     + ("matches" if app.get("aud") == cfg.get("CF_ACCESS_AUD") else "DIFFERS from CF_ACCESS_AUD"))
            for good, text in sbcloudflare.ssh_status(cfg, c):
                line(good, text)
            if cfg.get("CF_ACCESS_POLICY_ID"):
                emails = sbcloudflare.policy_emails(sbcloudflare.get_policy(cfg, c))
                missing = [o for o in sb.owner_emails(cfg) if o not in emails]
                line(not missing, f"Access allow list: {len(emails)} email(s)"
                     + (f"; owner missing: {', '.join(missing)}" if missing else ""))
        except sbcloudflare.CFError as e:
            line(False, f"Cloudflare API: {e}")
    now = time.time()
    boxes = sb.boxes(cfg)
    if len(boxes) > 1:
        others = sbfed.public_sites({p: d for p, d in fed_state()["docs"].items() if p in boxes}, now, fed_me(cfg),
                                    cfg.get("CF_TUNNEL_ID") or "")
        line(not others, "other machines running the public site: " + (", ".join(others) or "none"))
    live = sum(1 for _, r in sb.gate_records("invites") if float(r.get("expires", 0) or 0) > now)
    print(f"  invites: {live} open")
    if not ok:
        print(f"\nFix: sudo bash {sb.SHARE_DIR}/cloudflare-setup.sh   (safe to re-run)")
    return ok
