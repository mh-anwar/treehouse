#!/usr/bin/env python3
"""Install a new unarmed witness on an existing Cloudflare account. No domain, key or membership changes."""
import argparse
import json
from pathlib import Path
import secrets
import sys
import urllib.error
import urllib.request


NAME = 'treehouse-successor-witness'


def upload(script, boundary):
    metadata = {'main_module': 'worker.js', 'compatibility_date': '2026-01-01',
                'bindings': [{'type': 'durable_object_namespace', 'name': 'WITNESS', 'class_name': 'SuccessorWitness'}],
                'migrations': {'new_tag': 'v1', 'new_sqlite_classes': ['SuccessorWitness']}}
    return (f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\n'
            f'Content-Type: application/json\r\n\r\n{json.dumps(metadata)}\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="worker.js"; filename="worker.js"\r\n'
            f'Content-Type: application/javascript+module\r\n\r\n{script}\r\n--{boundary}--\r\n').encode()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--create', action='store_true', help='install after the read-only checks')
    parser.add_argument('--token-file', default='/etc/sharedbox/cloudflare-workers-token',
                        help='a token with only Workers Scripts: Edit; without this file, the website token is used')
    args = parser.parse_args()
    sys.path.insert(0, '/usr/lib/sharedbox')
    import sbcloudflare
    import sbcommon
    cfg = sbcommon.load_config()
    if not cfg.get('CF_ACCOUNT_ID'):
        sys.exit('Set up the Cloudflare account in treehouse first.')
    own = Path(args.token_file)
    c = sbcloudflare.Client(sbcloudflare.read_token(str(own))) if own.exists() else sbcloudflare.client(cfg)
    path = '/accounts/' + cfg['CF_ACCOUNT_ID'] + '/workers/scripts'
    try:
        scripts = c.all(path)
    except sbcloudflare.CFError:
        sys.exit('Cannot list workers. Check Workers Scripts permissions.')
    if any(s.get('id') == NAME for s in scripts):
        sys.exit('A worker with this name exists already. Nothing changed.')
    if not args.create:
        print('No existing witness. Run with --create to install the unarmed worker.')
        return
    boundary = secrets.token_hex(24)
    body = upload(Path(__file__).with_name('worker.js').read_text(), boundary)
    request = urllib.request.Request(c.base + path + '/' + NAME, data=body, method='PUT', headers={
        'Content-Type': f'multipart/form-data; boundary={boundary}', 'Authorization': c._auth,
        'If-None-Match': '*', 'User-Agent': 'api-client'})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=45) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        sys.exit(f'Cloudflare refused installation (HTTP {exc.code}). Check Workers Scripts: Edit on this account.')
    if not result.get('success'):
        sys.exit('Cloudflare did not confirm installation. Check the Workers page.')
    print('Installed. Bootstrap is disabled. No machines have been registered.')


if __name__ == '__main__':
    main()
