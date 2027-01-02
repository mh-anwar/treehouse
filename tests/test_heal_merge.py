"""Which repairs merge by themselves, and that GitHub is asked for exactly the checked commit."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
import sbhealmerge as hm  # noqa: E402


def pr(number=7, state="CLEAN", ends=("SUCCESS", "SKIPPED"), **more):
    d = {"number": number, "title": "self-heal(box): works again", "author": {"login": "ada"}, "isDraft": False,
         "isCrossRepository": False, "baseRefName": "main", "headRefOid": "a" * 40, "mergeStateStatus": state,
         "latestReviews": [], "files": [{"path": "lib/box"}], "changedFiles": 1,
         "commits": [{"messageBody": "Why.\n\nSelf-healed: 0123456789abcdef\nHealed-by: agent"}],
         "statusCheckRollup": [{"status": "COMPLETED" if e else "IN_PROGRESS", "conclusion": e} for e in ends]}
    return dict(d, **more)


class HealMerge(unittest.TestCase):
    def test_next_step(self):
        for why, prs, want in (
            ("checked on today's main", [pr()], ("merge", 7)),
            ("behind main", [pr(state="BEHIND")], ("update", 7)),
            ("oldest first", [pr(9, "BEHIND"), pr(8, "BEHIND")], ("update", 8)),
            ("one at a time", [pr(8, "BEHIND"), pr(9, "BLOCKED", ("SUCCESS", ""))], None),
            ("a failed one doesn't hold up the next", [pr(8, "BEHIND", ("FAILURE",)), pr(9, "BEHIND")], ("update", 9)),
            ("nor does a conflict", [pr(8, "DIRTY"), pr(9)], ("merge", 9)),
            ("no checks yet", [pr(ends=())], None),
            ("a check still runs", [pr(ends=("SUCCESS", ""))], None),
            ("draft", [pr(isDraft=True)], None),
            ("someone else's", [pr(author={"login": "bob"})], None),
            ("a fork", [pr(isCrossRepository=True)], None),
            ("an ordinary change", [pr(title="box: works again")], None),
            ("no trailer", [pr(commits=[{"messageBody": "Self-healed: soon"}])], None),
            ("held by a review", [pr(latestReviews=[{"state": "CHANGES_REQUESTED"}])], None),
            ("the merge rules", [pr(files=[{"path": ".github/workflows/checks.yml"}])], None),
            ("this feature", [pr(files=[{"path": "lib/sbhealmerge.py"}])], None),
            ("more files than listed", [pr(changedFiles=101)], None),
            ("another branch", [pr(baseRefName="release/2.4")], None),
        ):
            with self.subTest(why):
                got = hm.plan(prs, "ada")
                self.assertEqual(got and (got[0], got[1]["number"]), want)

    def test_off_by_default_and_pinned_to_the_checked_commit(self):
        with tempfile.TemporaryDirectory() as home:
            calls = []

            def run(*args):
                calls.append(args)
                return "ada\n" if args[:2] == ("api", "user") else json.dumps([pr()])
            conf = os.path.join(home, hm.CONF_REL)
            os.makedirs(os.path.dirname(conf))
            for text in (None, "[]", '{"repo": "ada/treehouse", "key": "/k"}', '{"repo": "ada/treehouse", "merge": "yes"}',
                         '{"repo": "--web", "merge": true}'):
                if text:
                    with open(conf, "w") as f:
                        f.write(text)
                self.assertEqual(hm.tick(home, run), {"ok": True, "did": ""})
            self.assertEqual(calls, [])
            with open(conf, "w") as f:
                f.write('{"repo": "ada/treehouse", "merge": true}')
            self.assertEqual(hm.tick(home, run)["did"], "merge #7")
            self.assertEqual(calls[-1], ("pr", "merge", "7", "-R", "ada/treehouse", "--merge", "--match-head-commit", "a" * 40))


if __name__ == "__main__":
    unittest.main()
