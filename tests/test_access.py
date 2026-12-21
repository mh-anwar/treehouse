"""sbaccess: the Cloudflare Access JWT check, the only thing keeping strangers out of the public site. Real RSA
signatures (openssl makes a throwaway key), every rejection path, the key set's refresh rules.
    python3 -m unittest tests.test_access"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
import sbaccess as a  # noqa: E402

TEAM, AUD, NOW = "team.cloudflareaccess.com", "a" * 64, 1_800_000_000


@unittest.skipUnless(shutil.which("openssl"), "openssl makes the test key")
class Verify(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.key = os.path.join(cls.tmp, "k.pem")
        subprocess.run(["openssl", "genrsa", "-out", cls.key, "2048"], check=True, capture_output=True)
        mod = subprocess.run(["openssl", "rsa", "-in", cls.key, "-noout", "-modulus"], check=True,
                             capture_output=True, text=True).stdout.strip().split("=", 1)[1]
        n = int(mod, 16)
        cls.jwk = {"kty": "RSA", "kid": "k1", "alg": "RS256", "use": "sig",
                   "n": a.b64url_encode(n.to_bytes((n.bit_length() + 7) // 8, "big")), "e": "AQAB"}

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, True)

    def sign(self, msg):
        return subprocess.run(["openssl", "dgst", "-sha256", "-sign", self.key], input=msg, check=True,
                              capture_output=True).stdout

    def token(self, header=None, **claims):
        h = {"alg": "RS256", "kid": "k1", "typ": "JWT"} if header is None else header
        c = {"aud": [AUD], "iss": "https://" + TEAM, "exp": NOW + 600, "iat": NOW - 5, "nbf": NOW - 5,
             "email": "Ada@Example.net"}
        c.update(claims)
        c = {k: v for k, v in c.items() if v is not None}
        h64 = a.b64url_encode(json.dumps(h).encode())
        p64 = a.b64url_encode(json.dumps(c).encode())
        return f"{h64}.{p64}." + a.b64url_encode(self.sign(f"{h64}.{p64}".encode()))

    def verifier(self, jwks=None, clock=lambda: NOW):
        self.fetched = []

        def fetch(url):
            self.fetched.append(url)
            return jwks if jwks is not None else {"keys": [self.jwk]}
        return a.Verifier(TEAM, AUD, keyset=a.KeySet(a.certs_url(TEAM), fetch=fetch, clock=clock), clock=clock)

    def bad(self, tok, why, v=None):
        with self.assertRaises(a.InvalidToken) as cm:
            (v or self.verifier()).verify(tok)
        self.assertIn(why, str(cm.exception))

    def test_a_good_token_passes_with_its_email_lowercased(self):
        self.assertEqual(self.verifier().verify(self.token())["email"], "ada@example.net")
        self.assertEqual(self.verifier().verify(self.token(aud=AUD))["email"], "ada@example.net")   # aud as a string

    def test_every_wrong_token_is_refused(self):
        good = self.token()
        h, p, s = good.split(".")
        sig = bytearray(a.b64url_decode(s))
        sig[-1] ^= 1
        self.bad(f"{h}.{p}." + a.b64url_encode(bytes(sig)), "bad signature")
        other = a.b64url_encode(json.dumps({"aud": [AUD], "iss": "https://" + TEAM, "exp": NOW + 600,
                                            "email": "mallory@example.net"}).encode())
        self.bad(f"{h}.{other}.{s}", "bad signature")                   # someone else's claims, this signature
        self.bad(self.token(aud=["b" * 64]), "wrong audience")
        self.bad(self.token(iss="https://evil.cloudflareaccess.com"), "wrong issuer")
        self.bad(self.token(exp=NOW - 61), "expired")
        self.bad(self.token(nbf=NOW + 120), "not yet valid")
        self.bad(self.token(iat=NOW + 120), "issued in the future")
        self.bad(self.token(exp="never"), "bad exp")
        self.bad(self.token(email=None), "no email")
        self.bad(self.token(header={"alg": "none", "kid": "k1"}), "alg must be RS256")
        self.bad(self.token(header={"alg": "HS256", "kid": "k1"}), "alg must be RS256")
        self.bad(self.token(header={"alg": "RS256", "kid": "k1", "crit": ["x"]}), "critical")
        self.bad(self.token(header={"alg": "RS256", "kid": "nope"}), "unknown signing key")
        self.bad(self.token(header={"alg": "RS256"}), "missing kid")
        for junk in ("", "a.b", "a.b.c.d", "!!!.###.$$$", good[:-10], 5):
            with self.assertRaises(a.InvalidToken):
                self.verifier().verify(junk)

    def test_skew_is_allowed_both_ways(self):
        self.assertTrue(self.verifier().verify(self.token(exp=NOW - 30)))
        self.assertTrue(self.verifier().verify(self.token(nbf=NOW + 30)))

    def test_a_short_or_unusable_key_is_never_used(self):
        weak = dict(self.jwk, n=a.b64url_encode((2 ** 511 + 1).to_bytes(64, "big")))
        self.assertEqual(a.parse_jwks({"keys": [weak]}), {})
        self.assertEqual(a.parse_jwks({"keys": [dict(self.jwk, alg="HS256")]}), {})
        self.assertEqual(a.parse_jwks({"keys": [dict(self.jwk, kty="oct")]}), {})
        self.bad(self.token(), "unknown signing key", v=self.verifier(jwks={"keys": [weak]}))

    def test_an_unknown_kid_refetches_at_most_once_a_minute(self):
        t = [NOW]
        v = self.verifier(clock=lambda: t[0])
        v.verify(self.token())
        self.assertEqual(len(self.fetched), 1)
        tok = self.token(header={"alg": "RS256", "kid": "rotated"})
        for _ in range(5):
            with self.assertRaises(a.InvalidToken):
                v.verify(tok)
        self.assertEqual(len(self.fetched), 1)                          # fetched a moment ago: not again
        t[0] += a.REFRESH_MIN_INTERVAL + 1
        for _ in range(5):
            with self.assertRaises(a.InvalidToken):
                v.verify(tok)
        self.assertEqual(len(self.fetched), 2)                          # a minute later: once

    def test_bad_settings_are_refused(self):
        with self.assertRaises(ValueError):
            a.Verifier("not a domain", AUD)
        with self.assertRaises(ValueError):
            a.Verifier(TEAM, "short")


if __name__ == "__main__":
    unittest.main()
