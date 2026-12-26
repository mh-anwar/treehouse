"""Writes docs/screen-codes.md from sbconsole.CODES (the one list the installer, the login screen and agents use). Run it
after changing CODES: python3 tests/screen_codes_doc.py; test_first_screen checks they match."""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import sbconsole  # noqa: E402

if __name__ == "__main__":
    with open(os.path.join(ROOT, "docs", "screen-codes.md"), "w") as f:
        f.write(sbconsole.document())
    print("wrote docs/screen-codes.md")
