"""Outgoing mail for sharedbox (weekly report, alerts). stdlib smtplib, STARTTLS or SMTPS.

Config (sharedbox.conf): MAIL_TO, MAIL_FROM, SMTP_HOST, SMTP_PORT, SMTP_USER.
The password lives alone in SMTP_PASSWORD_FILE (root-only, 0600), never in the config.
"""

import hashlib
import json
import os
import smtplib
import socket
import ssl
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid


class MailNotConfigured(Exception):
    pass


def configured(cfg):
    return bool(cfg.get("MAIL_TO") and cfg.get("SMTP_HOST") and os.path.exists(cfg["SMTP_PASSWORD_FILE"]))


def send(cfg, subject, text, html=None, to=None, *, retry=False):
    """Only owner alerts opt into retry. Never persist personal mail, mail tests or credential settings."""
    mid = make_msgid(domain=socket.gethostname())
    try:
        _send(cfg, subject, text, html, to, mid, 30)
    except OSError as exc:
        if retry and to is None and transient(exc):
            try:
                _defer(cfg, subject, text, html, mid, int(time.time()))
            except OSError as error:
                print(f"alert email queue unavailable: {type(error).__name__}")
        raise  # callers still deliver their immediate inbox fallback


def _send(cfg, subject, text, html, to, mid, timeout):
    if not cfg.get("MAIL_TO") or not cfg.get("SMTP_HOST"):
        raise MailNotConfigured("set MAIL_TO and SMTP_HOST in sharedbox.conf")
    pw_file = cfg["SMTP_PASSWORD_FILE"]
    try:
        st = os.stat(pw_file)
        with open(pw_file) as f:
            password = f.read().strip()
    except FileNotFoundError:
        raise MailNotConfigured(f"missing {pw_file} (put the SMTP/app password in it, chmod 600)")
    if st.st_mode & 0o077:
        raise MailNotConfigured(f"{pw_file} is readable by others; chmod 600 it")
    user = cfg.get("SMTP_USER") or cfg["MAIL_TO"].split(",")[0].strip()
    sender = cfg.get("MAIL_FROM") or user
    host = socket.gethostname()

    msg = EmailMessage()
    msg["Subject"] = f"[{host}] {subject}"
    msg["From"] = f"{(cfg.get('BRAND') or 'treehouse').strip()} on {host} <{sender}>"
    msg["To"] = to or cfg["MAIL_TO"]
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = mid
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")

    port = int(cfg.get("SMTP_PORT") or 587)
    ctx = ssl.create_default_context()
    if port == 465:
        s = smtplib.SMTP_SSL(cfg["SMTP_HOST"], port, context=ctx, timeout=timeout)
    else:
        s = smtplib.SMTP(cfg["SMTP_HOST"], port, timeout=timeout)
        s.starttls(context=ctx)
    with s:
        s.login(user, password)
        s.send_message(msg)


# The health sample takes at most one due mail each minute. A retry never enters the inbox or starts an agent.
MAX_PENDING = 64
MAX_AGE = 86400


def transient(error):
    if isinstance(error, smtplib.SMTPRecipientsRefused):
        return any(400 <= code < 500 for code, _ in error.recipients.values())
    if isinstance(error, smtplib.SMTPResponseException):
        return 400 <= error.smtp_code < 500
    return isinstance(error, (smtplib.SMTPServerDisconnected, OSError)) and not isinstance(
        error, (ssl.SSLCertVerificationError, smtplib.SMTPNotSupportedError))


def _destination(cfg):
    # Never redirect old mail after a recipient or mail service change.
    fields = [cfg.get(key) for key in ("MAIL_TO", "MAIL_FROM", "SMTP_HOST", "SMTP_PORT", "SMTP_USER")]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def _defer(cfg, subject, text, html, mid, now):
    import sbcommon as sb
    path = os.path.join(sb.STATE_DIR, "pending-alert-mail.json")
    item = {"recipient": _destination(cfg), "subject": subject, "text": text, "html": html,
            "mid": mid, "created": now, "next": now + 60, "delay": 60}
    if len(json.dumps(item)) > 65536:
        print("alert email too large to queue")
        return
    with sb.file_lock(path + ".lock", wait=2):
        items = sb.read_json(path, []) or []
        if any(all(i[k] == item[k] for k in ("recipient", "subject", "text", "html"))
               and now - i["created"] < MAX_AGE for i in items):
            return
        sb.write_json_durable(path, (items + [item])[-MAX_PENDING:], mode=0o600)


def retry_due(cfg, now=None):
    """Reserve before sending, outside the lock. A crash leaves a bounded retry with the same Message-ID."""
    import sbcommon as sb
    path = os.path.join(sb.STATE_DIR, "pending-alert-mail.json")
    if not os.path.exists(path):
        return
    now = int(time.time() if now is None else now)
    with sb.file_lock(path + ".lock", wait=2):
        items = sb.read_json(path, []) or []
        recipient = _destination(cfg)
        keep = [i for i in items if 0 <= now - i["created"] < MAX_AGE and i["recipient"] == recipient]
        item = min(keep, key=lambda i: i["next"], default=None)
        if item is None or item["next"] > now or not configured(cfg):
            if len(keep) != len(items):
                sb.write_json_durable(path, keep, mode=0o600)
            return
        item["delay"] = min(3600, item["delay"] * 2)
        item["next"] = now + item["delay"]
        sb.write_json_durable(path, keep, mode=0o600)
    try:
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(item["created"]))
        _send(cfg, f"Delayed ({when}) {item['subject']}", item["text"], item["html"], None, item["mid"], 5)
    except (OSError, MailNotConfigured) as error:
        if transient(error) or isinstance(error, MailNotConfigured):
            return
        print(f"alert email permanently refused: {type(error).__name__}")
    with sb.file_lock(path + ".lock", wait=2):
        items = sb.read_json(path, []) or []
        sb.write_json_durable(path, [i for i in items if i["mid"] != item["mid"]], mode=0o600)
