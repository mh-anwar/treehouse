"""Public auth has one identity source; private self-join keeps root's whois verification."""
import asyncio
import contextlib
import importlib.machinery
import importlib.util
import io
import os
import re
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import sbtestenv
import sbcommon as sb
import sbwebcore  # noqa: E402
import sbwebpages


def load(name):
    loader = importlib.machinery.SourceFileLoader('test_modes_' + name, os.path.join(sbtestenv.LIB, name))
    mod = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(mod)
    return mod


admin = sbtestenv.load_admin()
gate = load('sharedbox-gate')
web = load('sharedbox-web')


class PublicModes(unittest.TestCase):
    def test_legacy_config_disables_public_url_and_listener(self):
        for mode in ('funnel', '', 'unknown'):
            cfg = dict(sb.DEFAULTS, PUBLIC_URL='https://box.example.org', PUBLIC_MODE=mode)
            self.assertEqual(sb.public_url(cfg), '')
            self.assertEqual(sb.public_mode(cfg), '')
            with patch.object(gate, 'CF', False), patch.object(gate.asyncio, 'start_server') as listen:
                with contextlib.redirect_stderr(io.StringIO()) as err:
                    asyncio.run(gate.main())
                listen.assert_not_called()
                self.assertIn('Cloudflare', err.getvalue())

    def test_join_defaults_and_explicit_open(self):
        for mode, explicit, expected in (('', '', 'open'), ('cloudflare', '', 'closed'),
                                         ('cloudflare', 'JOIN_MODE=open\n', 'open')):
            with tempfile.NamedTemporaryFile(mode='w') as f:
                f.write(f'PUBLIC_MODE={mode}\n' + explicit)
                f.flush()
                self.assertEqual(sb.load_config(f.name)['JOIN_MODE'], expected)

    def test_private_join_reverifies_whois_and_creates_immediately(self):
        cfg = dict(sb.DEFAULTS, JOIN_MODE='open')
        who = dict(id='friend-id', login='friend@example.com', node='laptop')
        req = dict(ip='100.64.0.2', ts_id='friend-id', username='alice', email='friend@example.com')
        with patch.object(sb, 'tailscale_whois', return_value=who), \
                patch.object(sb, 'tailscale_ip4', return_value='100.64.0.1'), \
                patch.object(sb, 'email_taken', return_value=None), \
                patch.object(sb, 'validate_username', return_value=None), \
                patch.object(admin, 'create_joined', return_value=({'uid': 2000}, None)) as create:
            self.assertTrue(admin.handle_join(cfg, 'id', req)['ok'])
            create.assert_called_once_with(cfg, 'alice', '', who['login'], who['id'], who['node'], req['email'])
            create.reset_mock()
            for changed in (dict(req, ts_id='forged'), dict(req, ip='100.64.0.1')):
                self.assertFalse(admin.handle_join(cfg, 'id', changed)['ok'])
            for mode in ('closed', 'approve', 'invalid'):
                self.assertFalse(admin.handle_join(dict(cfg, JOIN_MODE=mode), 'id', req)['ok'])
            create.assert_not_called()
            # another treehouse machine: its accounts all send from this address, which Tailscale says belongs to its owner
            fleet = dict(cfg, BOXES='here=100.64.0.1 other=100.64.0.2')
            self.assertFalse(admin.handle_join(fleet, 'id', req)['ok'])
            create.assert_not_called()
            # the owner email typed on the join page would get the owner account's public-site sign-in: refused
            with patch.object(sb, 'owner_emails', return_value=['owner@example.com']):
                res = admin.handle_join(cfg, 'id', dict(req, email='Owner@example.com'))
            self.assertFalse(res['ok'])
            self.assertIn('owner', res['error'])
            create.assert_not_called()

    def test_no_account_ever_gets_the_owner_s_email(self):
        cfg = dict(sb.DEFAULTS)
        with patch.object(sb, 'owner_emails', return_value=['owner@example.com']), \
                patch.object(sb, 'validate_username', return_value=None), \
                patch.object(admin, 'account_changes_paused', return_value=''), \
                patch.object(admin, 'next_uid', side_effect=AssertionError('an account would be made')):
            rec, err = admin.create_user.__wrapped__(cfg, 'mallory', '', email='owner@example.com')
            self.assertIsNone(rec)
            self.assertIn('owner', err)
            with self.assertRaises(admin.InviteError):
                admin.invite_account(dict(cfg, PUBLIC_URL='https://box.example.org', PUBLIC_MODE='cloudflare'),
                                     email='owner@example.com')

    def test_public_invite_reverifies_jwt_and_bound_email(self):
        cfg = sb.load_config()
        inv = dict(email='friend@example.com', hash='a' * 64)
        req = dict(invite='x' * 43, username='alice', cf_jwt='signed', email='spoof@example.com')
        ready = threading.Barrier(2)

        def verify(cfg, jwt):
            if jwt == 'invalid':
                return None
            ready.wait(timeout=5)
            return {'signed': inv['email'], 'other': 'other@example.com'}[jwt]

        with patch.object(sb, 'gate_lookup', return_value=(inv, inv['hash'])), \
                patch.object(sb, 'validate_username', return_value=None), \
                patch.object(sb, 'email_taken', return_value=None), \
                patch.object(admin, 'cf_email', side_effect=verify), \
                patch.object(admin, 'create_user', return_value=({'uid': 2000}, None)) as create, \
                patch.object(admin, 'gate_consume') as consume, patch.object(sb, 'log_event'), ThreadPoolExecutor(2) as pool:
            self.assertFalse(admin.handle_invite_join(cfg, 'id', dict(req, cf_jwt='invalid'))['ok'])
            # A second sign-in claims the invited address in the form. Only the verified identity counts.
            other = dict(req, cf_jwt='other', email=inv['email'], username='bob')
            wrong = pool.submit(admin.handle_invite_join, cfg, 'one', other)
            right = pool.submit(admin.handle_invite_join, cfg, 'two', req)
            self.assertFalse(wrong.result()['ok'])
            self.assertTrue(right.result()['ok'])
            create.assert_called_once_with(cfg, 'alice', '', login='cloudflare', email=inv['email'])
            consume.assert_called_once_with('invites', req['invite'])

    def test_invite_by_email_opens_dashboard_without_a_signup_or_a_secret_link(self):
        cfg = sb.load_config()
        users = {'alice': {'email': 'existing@example.net'}}

        def create(cfg, name, key, login, email):
            self.assertEqual((name, key, login, email), ('alice2', '', 'cloudflare', 'alice@example.net'))
            users[name] = dict(uid=2001, email=email, status='active')
            return users[name], None

        with patch.object(sb, 'registry', return_value={'users': users}), \
                patch.object(sb, 'friend_users', return_value=users), patch.object(sb, 'log_event'), \
                patch.object(sb, 'validate_username', return_value=None), \
                patch.object(admin, 'cf_email', return_value='owner@example.com'), \
                patch.object(admin, 'owner_t3_user', return_value=SimpleNamespace(pw_name='ada')), \
                patch.object(admin, 'create_user', side_effect=create), patch.object(admin, 'save_registry'), \
                patch.object(admin, 'cf_access', return_value=None) as access:
            res = admin.handle_portal(cfg, 'id', dict(action='invite', cf_jwt='signed', email='Alice@example.net'))
        self.assertTrue(res['ok'], res)
        access.assert_called_once_with(cfg, add=['alice@example.net'], quiet=True)
        self.assertEqual(users['alice2']['invited_by'], 'ada')
        self.assertIs(users['alice2']['welcome'], True)
        self.assertEqual(res['invite_link'], sbtestenv.SITE + "/")
        self.assertIn(res['invite_link'], res['invite_message'])
        self.assertNotIn('ada', res['invite_message'])
        card = sbwebpages.portal_result(res, None)
        self.assertIn('data-copy="invite-link"', card)
        self.assertIn('data-copy="invite-message"', card)

    def test_parallel_invites_do_not_make_a_duplicate_or_revoke_the_first_login(self):
        cfg = sb.load_config()
        with patch.object(sb, 'email_taken', side_effect=[None, 'alice']), \
                patch.object(admin, 'cf_access', return_value=None) as access, patch.object(admin, 'create_user') as create:
            with self.assertRaisesRegex(admin.InviteError, 'already belongs'):
                admin.invite_account(cfg, email='alice@example.net')
        access.assert_not_called()  # another account won the lock before the Access update
        create.assert_not_called()

    def test_failed_account_invite_preserves_access_only_for_a_live_link(self):
        cfg, email = sb.load_config(), 'alice@example.net'
        allowed = set()

        def access(cfg, add=(), remove=(), quiet=False):
            self.assertGreater(getattr(admin._account_held, 'depth', 0), 0)
            allowed.update(add)
            allowed.difference_update(remove)

        with patch.object(admin, 'cf_access', side_effect=access), patch.object(sb, 'registry', return_value={'users': {}}), \
                patch.object(sb, 'validate_username', return_value=None), \
                patch.object(admin, 'create_user', return_value=(None, 'full')):
            for address, ttl, keep in (('Alice@example.net', 60, True), (email, -60, False), ('bob@example.net', 60, False)):
                with self.subTest(address=address, ttl=ttl):
                    allowed.clear()
                    if keep:
                        allowed.add(email)
                    h = 'a' * 64
                    link = dict(hash=h, email=address, expires=time.time() + ttl)
                    with patch.object(sb, 'gate_records', return_value=[(h, link)]), \
                            self.assertRaisesRegex(admin.InviteError, 'full'):
                        admin.invite_account(cfg, email=email)
                    self.assertEqual(email in allowed, keep)

    def test_invites_refuse_owner_solo_and_secondary_before_allowing_sign_in(self):
        cfg = sb.load_config()
        with patch.object(admin, 'cf_access') as access, patch.object(admin, 'gate_mint') as mint, \
                patch.object(admin, 'create_user') as create:
            for make in (admin.invite_account, admin.public_invite):
                for config, email in ((cfg, 'Owner@example.com'), (dict(cfg, SOLO='yes'), 'alice@example.net'),
                                      (dict(cfg, BOX_ROLE='secondary'), 'alice@example.net')):
                    with self.assertRaises(admin.InviteError):
                        make(config, email=email)
        access.assert_not_called()
        mint.assert_not_called()
        create.assert_not_called()

    def test_deferred_invite_auto_username_one_use_after_creation_only(self):
        cfg = dict(sb.load_config(), ADMIN_USERS='alice')
        email, tok = 'alice@example.net', 'z' * 43
        req = dict(action='join', invite=tok, cf_jwt='signed', email='forged@example.net')
        with tempfile.TemporaryDirectory() as temp, patch.object(sb, 'GATE_DIR', temp), \
                patch.object(sb, 'registry', return_value={'users': {}}), patch.object(sb, 'log_event'), \
                patch.object(sb.pwd, 'getpwnam', side_effect=KeyError), patch.object(sb.grp, 'getgrnam', side_effect=KeyError), \
                patch.object(admin, 'cf_email', return_value=email), \
                patch.object(admin, 'create_user', side_effect=[(None, 'full'), ({'uid': 2001}, None)]) as create:
            os.mkdir(os.path.join(temp, 'invites'))
            h = sb.token_hash(tok)
            path = sb.gate_path('invites', h)
            sb.write_json(path, dict(hash=h, email=email, expires=time.time() - 1))
            self.assertTrue(admin.handle_join(cfg, 'id', req)['bad_invite'])
            create.assert_not_called()
            sb.write_json(path, dict(hash=h, email=email, expires=time.time() + 60))
            self.assertEqual(admin.handle_join(cfg, 'id', req)['error'], 'full')
            self.assertTrue(os.path.exists(path))
            self.assertEqual(admin.handle_join(cfg, 'id', req)['username'], 'alice2')
            create.assert_called_with(cfg, 'alice2', '', login='cloudflare', email=email)
            self.assertFalse(os.path.exists(path))
            self.assertTrue(admin.handle_join(cfg, 'id', req)['bad_invite'])
            self.assertEqual(create.call_count, 2)

    def test_invite_get_is_read_only_and_blank_name_post_requires_csrf(self):
        tok, email = 'a' * 43, 'alice@example.net'
        handler = object.__new__(web.GateHandler)
        handler.path = '/i/' + tok
        handler.headers = {'X-Sharedbox-Cf-Email': email, 'X-Sharedbox-Cf-Jwt': 'signed'}
        with patch.object(handler, 'limited', return_value=False), \
                patch.object(handler, 'redirect') as redirect, patch.object(handler, 'send') as send, \
                patch.object(sb, 'friend_users', return_value={}), patch.object(sbwebcore, 'HOST', 'birchbox'), \
                patch.object(sb, 'gate_lookup', return_value=({'email': email}, None)), \
                patch.object(sbwebcore, 'spool_call', return_value={'ok': True}) as spool:
            handler.do_GET()
            body = send.call_args.args[1]
            self.assertIn('T3', body)
            self.assertNotIn('required', body.split('<form')[1].split('</form>')[0])
            token = re.search(r'name="token" value="([0-9a-f]+)"', body)[1]
            handler.headers['Content-Length'] = '0'
            handler.rfile = io.BytesIO()
            handler.do_POST()
            self.assertEqual(send.call_args.args[0], 400)
            spool.assert_not_called()
            form = ('token=' + token).encode()
            handler.headers['Content-Length'] = str(len(form))
            handler.rfile = io.BytesIO(form)
            handler.do_POST()
            redirect.assert_called_once_with('/_box/me?welcome=1')
            self.assertEqual(spool.call_args.args[0]['username'], '')
            self.assertEqual(spool.call_args.args[0]['cf_jwt'], 'signed')
            handler.headers['X-Sharedbox-Cf-Email'] = 'bob@example.net'
            with patch.object(sb, 'friend_users', return_value={'bob': {'email': 'bob@example.net'}}):
                handler.do_GET()
                self.assertIn('different email', send.call_args.args[1])
                self.assertNotIn(email, send.call_args.args[1])
                self.assertNotIn('<form', send.call_args.args[1])
                # The browser changed accounts between opening the form and submitting it.
                handler.rfile = io.BytesIO(form)
                handler.do_POST()
                redirect.assert_called_once_with('/_box/me?welcome=1')
                self.assertEqual(send.call_args.args[0], 400)
                self.assertIn('different email', send.call_args.args[1])
                spool.assert_called_once()

    def test_concurrent_invite_posts_and_retry_open_one_account(self):
        for same_link in (True, False):
            with self.subTest(same_link=same_link):
                self._race_invite_posts(same_link)

    def _race_invite_posts(self, same_link):
        email, users = 'alice@example.net', {}
        cfg = sb.load_config()
        ready = threading.Barrier(2)

        def create(cfg, name, key, login, email):
            users[name] = dict(uid=2001, email=email, status='active')
            return users[name], None

        def join(req, wait):
            # Both forms reached root before either account lookup could find the new friend.
            ready.wait(timeout=5)
            return admin.handle_join(cfg, 'id', req)

        def post(args, address=email):
            tok, form, jwt = args
            handler = object.__new__(web.GateHandler)
            handler.path = '/i/' + tok
            handler.headers = {'X-Sharedbox-Cf-Email': address, 'X-Sharedbox-Cf-Jwt': jwt,
                               'Content-Length': str(len(form))}
            handler.rfile = io.BytesIO(form)
            with patch.object(handler, 'redirect') as redirect, patch.object(handler, 'send') as send:
                handler.do_POST()
                return redirect.call_args.args[0] if redirect.called else send.call_args.args[0]

        with tempfile.TemporaryDirectory() as temp, patch.object(sb, 'GATE_DIR', temp), \
                patch.dict(web.CFG, cfg), patch.object(web.GateHandler, 'limited', return_value=False), \
                patch.object(sb, 'registry', return_value={'users': users}), \
                patch.object(sb, 'friend_users', return_value=users), patch.object(sbwebcore, 'HOST', 'birchbox'), \
                patch.object(sb, 'validate_username', return_value=None), patch.object(sb, 'log_event') as log, \
                patch.object(admin, 'cf_email', return_value=email) as verify, \
                patch.object(admin, 'create_user', side_effect=create) as make, \
                patch.object(sbwebcore, 'spool_call', side_effect=join) as spool, ThreadPoolExecutor(2) as pool:
            os.mkdir(os.path.join(temp, 'invites'))
            tokens = ['a' * 43, ('a' if same_link else 'b') * 43]
            for tok in set(tokens):
                h = sb.token_hash(tok)
                sb.write_json(sb.gate_path('invites', h), dict(hash=h, email=email, expires=time.time() + 60))
            forms = []
            for tok, jwt in zip(tokens, ('first', 'second')):
                body = sbwebpages.invite_page(tok, email=email)
                token = re.search(r'name="token" value="([0-9a-f]+)"', body)[1]
                forms.append((tok, ('token=' + token).encode(), jwt))
            self.assertCountEqual(list(pool.map(post, forms)), ['/_box/me?welcome=1', '/_box/me'])
            self.assertCountEqual([c.args[1] for c in verify.call_args_list], ['first', 'second'])
            make.assert_called_once_with(cfg, 'alice', '', login='cloudflare', email=email)
            self.assertEqual([c.args[0] for c in log.call_args_list], ['invite_used'])
            self.assertEqual(len(sb.gate_records('invites')), 0 if same_link else 1)
            spool.side_effect = None
            spool.return_value = {'ok': False, 'bad_invite': True}
            self.assertEqual(post(forms[0]), '/_box/me')
            users['bob'] = dict(email='bob@example.net')
            self.assertEqual(post(forms[0], address='bob@example.net'), 400)
            self.assertEqual(spool.call_count, 2)
            users['alice']['status'] = 'suspended'
            self.assertEqual(post(forms[0]), 400)
            users['alice']['status'] = 'active'
            users['bob']['email'] = email
            self.assertEqual(post(forms[0]), 400)

    def test_removed_login_routes_redirect_without_action(self):
        handler = object.__new__(web.GateHandler)
        handler.path = '/login/' + 'x' * 43
        handler.headers = {}
        with patch.object(handler, 'redirect') as redirect:
            handler.do_GET()
            redirect.assert_called_once_with('/')
        handler.path = '/_box/logout'
        handler.headers = {'Content-Length': '0'}
        handler.rfile = io.BytesIO()
        with patch.object(handler, 'redirect') as redirect, patch.object(sbwebcore, 'spool_call') as spool:
            handler.do_POST()
            redirect.assert_called_once_with('/')
            spool.assert_not_called()

    def signed_in(self, path):
        handler = object.__new__(web.GateHandler)
        handler.path, handler.headers = path, {}
        who = {'id': 'cf:alice', 'name': 'alice', 'rec': {}, 'cf_jwt': 'x'}
        return handler, patch.object(handler, 'who', return_value=who)

    def test_old_links_open_a_signed_in_friends_dashboard(self):
        for path in ('/_box/logout', '/_box/gone', '/'):
            handler, who = self.signed_in(path)
            with who, patch.object(handler, 'redirect') as redirect:
                handler.do_GET()
                redirect.assert_called_once_with('/_box/me')

    def test_t3_error_page_has_the_public_site_s_links(self):
        handler, _ = self.signed_in('/_box/open')
        handler.headers = {'X-Sharedbox-Cf-Email': 'owner@example.com'}
        with patch.object(web, 'CF', True), patch.object(sb, 'owner_emails', return_value=['owner@example.com']), \
                patch.object(handler, 'who', return_value=None), patch.object(handler, 'limited', return_value=False), \
                patch.object(sbwebcore, 'spool_call', return_value={'ok': False}), \
                patch.object(handler, 'send') as send:
            handler.do_GET()
        code, body = send.call_args.args
        self.assertEqual(code, 502)
        self.assertIn('href="/_box/me"', body)
        self.assertNotIn('href="/join"', body)  # the Tailscale site's menu, dead links here

    def test_session_header_cannot_authenticate_portal(self):
        handler = object.__new__(web.GateHandler)
        handler.headers = {'X-Sharedbox-Session': 'old-secret'}
        self.assertIsNone(handler.who())

    def test_every_status_the_gate_answers_has_its_name(self):
        with open(gate.__file__) as f:
            codes = set(re.findall(r'(?:(?:respond|refuse)\(writer|HTTPError)[(, ]+(\d{3})', f.read()))
        self.assertIn('413', codes)
        self.assertEqual({c for c in codes if int(c) not in gate.REASONS}, set())
