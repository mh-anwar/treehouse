"""The Cloudflare handler's actual response must open with the same verifier as the Linux witness."""
import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(__file__))
from test_successor import load_script  # noqa: E402


class Replies(unittest.TestCase):
    @unittest.skipUnless(shutil.which('node') and shutil.which('ssh-keygen'), 'needs Node and OpenSSH')
    def test_real_worker_reply_and_missing_trust(self):
        script = '''
          import {SuccessorWitness} from './share/witness/worker.js';
          const state = {storage: {sql: {exec: () => ({toArray: () => []})},
              get: async () => null, put: async () => {}}};
          const worker = new SuccessorWitness(state, {});
          const read = async () => (await worker.fetch(new Request('https://example.net/health'))).json();
          console.log(JSON.stringify(await Promise.all([read(), read()])));
        '''
        replies = json.loads(subprocess.check_output(['node', '--input-type=module', '-e', script],
                                                    cwd=Path(__file__).resolve().parents[1]))
        decode = load_script('sharedbox-successor')._decode_witness_reply
        with tempfile.TemporaryDirectory() as tmp:
            signers = Path(tmp) / 'allowed_signers'
            with self.assertRaises(ValueError):
                decode(replies[0], signers)
            # Stand-in for provisioning the test witness's key via a trusted channel.
            raw = base64.b64decode(replies[0]['pub'])
            pub = base64.b64encode(b'\0\0\0\x0bssh-ed25519\0\0\0\x20' + raw).decode()
            signers.write_text(f'witness namespaces="treehouse-successor" ssh-ed25519 {pub}\n')
            for reply in replies:
                self.assertTrue(decode(reply, signers)['ok'])
                with self.assertRaises(ValueError):
                    decode(dict(reply, doc='{}'), signers)
            with self.assertRaises(ValueError):
                decode({'ok': True}, signers)
