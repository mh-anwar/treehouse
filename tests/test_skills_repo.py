"""The person's own skills repo (lib/sbskillsrepo.py): which repo a pasted text means, where skills sit in a repo,
and that linking never touches a skill of the person's own and drops links to skills the repo no longer has.
The webhook: GitHub's signature, which messages lead to a pull, and how often the tick pulls with and without one.
The laptop's follower (share/skills-follow.py) finds the same skills and links them by the same rules.
    python3 -m unittest tests.test_skills_repo -v"""

import hashlib
import hmac
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import sbtestenv  # noqa: E402,F401  (first: shared conf/state for the run)
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
import sbskillsrepo as sr  # noqa: E402


class ParseRepo(unittest.TestCase):
    def test_forms(self):
        for text in ("ada/skills", "github.com/ada/skills", "https://github.com/ada/skills",
                     "https://github.com/ada/skills.git", "git@github.com:ada/skills.git", " ada/skills/ ", "ada"):
            self.assertEqual(sr.parse_repo(text), "ada/skills", text)
        for bad in ("", "https://example.net/ada/skills", "ada/skills; rm -rf ~", "../x", "ada/..", "-x/y"):
            self.assertIsNone(sr.parse_repo(bad), bad)


class HasSkills(unittest.TestCase):
    def test_where_find_skills_looks(self):
        for layout in ("bro/SKILL.md", "skills/bro/SKILL.md", "plugin/skills/bro/SKILL.md"):
            self.assertTrue(sr.has_skills(["README.md", layout]), layout)
        for layout in ("SKILL.md", "a/b/SKILL.md", ".github/x/SKILL.md", "bro/skill.md", "docs/a/b/c/SKILL.md"):
            self.assertFalse(sr.has_skills(["README.md", layout]), layout)


class Links(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="sbskills-")
        self.clone = os.path.join(self.home, sr.CLONE_REL)

    def skill(self, rel):
        os.makedirs(os.path.join(self.clone, rel))
        open(os.path.join(self.clone, rel, "SKILL.md"), "w").close()

    def sync(self):
        skills = sr.find_skills(self.clone)
        add, drop, conflicts = sr.plan_links(self.home, self.clone, skills)
        sr.apply_links(add, drop)
        return skills, conflicts

    def test_layouts_own_skills_and_removed_ones(self):
        self.skill("council")                     # at the top
        self.skill("skills/pickup")               # under skills/
        self.skill("myplugin/skills/teardown")    # a plugin's skills/
        self.skill(".github/hidden")              # dot folders are not skills
        os.makedirs(os.path.join(self.clone, "docs"))
        os.makedirs(os.path.join(self.home, ".claude/skills/pickup"))  # the person's own, same name
        skills, conflicts = self.sync()
        self.assertEqual(sorted(skills), ["council", "pickup", "teardown"])
        self.assertEqual(conflicts, ["pickup"])
        cl, ag = (os.path.join(self.home, d) for d in sr.LINK_DIRS)
        self.assertFalse(os.path.islink(os.path.join(cl, "pickup")))          # theirs, untouched
        self.assertTrue(os.path.islink(os.path.join(ag, "pickup")))
        self.assertEqual(os.readlink(os.path.join(cl, "council")), os.path.join(self.clone, "council"))
        # a skill deleted from the repo loses its links; a second run changes nothing
        import shutil
        shutil.rmtree(os.path.join(self.clone, "council"))
        self.sync()
        self.assertFalse(os.path.lexists(os.path.join(cl, "council")))
        self.assertEqual(sr.plan_links(self.home, self.clone, sr.find_skills(self.clone))[:2], ([], []))
        # off: every link into the clone goes, the person's own stays
        os.symlink("/elsewhere", os.path.join(cl, "mine"))
        self.assertEqual(sr.unlink_all(self.home, self.clone), 3)
        self.assertEqual(sorted(os.listdir(cl)), ["mine", "pickup"])


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_spec = importlib.util.spec_from_file_location("skills_follow", os.path.join(ROOT, "share", "skills-follow.py"))
follow = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(follow)


def signed(secret, body):
    return "sha256=" + hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()


class Webhook(unittest.TestCase):
    PUSH = json.dumps({"ref": "refs/heads/main", "repository": {"full_name": "ada/skills", "default_branch": "main"}})

    def test_signature(self):
        self.assertTrue(sr.signature_ok("s3cret", self.PUSH, signed("s3cret", self.PUSH)))
        self.assertFalse(sr.signature_ok("other", self.PUSH, signed("s3cret", self.PUSH)))
        self.assertFalse(sr.signature_ok("s3cret", self.PUSH + " ", signed("s3cret", self.PUSH)))
        for bad in ("", None, "sha1=abc", signed("s3cret", self.PUSH)[7:]):
            self.assertFalse(sr.signature_ok("s3cret", self.PUSH, bad), bad)
        self.assertFalse(sr.signature_ok("", self.PUSH, signed("", self.PUSH)))  # no secret here: nothing passes

    def test_repo_and_what_matters(self):
        self.assertEqual(sr.hook_repo(self.PUSH), "ada/skills")
        for bad in ("", "[]", "{}", '{"repository": {"full_name": "../x"}}', "not json"):
            self.assertIsNone(sr.hook_repo(bad), bad)
        self.assertTrue(sr.push_matters("push", self.PUSH))
        self.assertTrue(sr.push_matters("ping", "{}"))
        other = json.dumps({"ref": "refs/heads/wip", "repository": {"default_branch": "main"}})
        self.assertFalse(sr.push_matters("push", other))
        self.assertFalse(sr.push_matters("push", "[]"))

    def test_how_often_the_tick_pulls(self):
        now = time.time()
        self.assertEqual(sr.pull_every({}, now), sr.PULL_EVERY)
        self.assertEqual(sr.pull_every({"hook": {"ok": False, "why": "x"}}, now), sr.PULL_EVERY)
        self.assertEqual(sr.pull_every({"hook": {"ok": True}}, now), sr.PULL_EVERY)  # made, nothing came yet
        self.assertEqual(sr.pull_every({"hook": {"ok": True, "seen": now - 5}}, now), sr.PULL_EVERY_HOOKED)
        self.assertEqual(sr.pull_every({"nudged": now - 86400}, now), sr.PULL_EVERY_HOOKED)
        self.assertEqual(sr.pull_every({"nudged": now - sr.HOOK_FRESH - 1}, now), sr.PULL_EVERY)

    def test_hook_on_github(self):
        url = sr.hook_url("https://box.example.net/")
        self.assertEqual(url, "https://box.example.net/_hook/github")
        self.assertEqual(sr.hook_url(""), "")
        self.assertEqual(sr.hook_url("http://100.64.0.1:8090"), "")  # GitHub only gets https
        body = sr.hook_body(url, "s")
        self.assertEqual((body["events"], body["config"]["url"], body["config"]["insecure_ssl"]), (["push"], url, "0"))
        hooks = [{"id": 1, "config": {"url": "https://elsewhere.example.net/x"}}, {"id": 2, "config": {"url": url}}]
        self.assertEqual(sr.find_hook(hooks, url)["id"], 2)
        self.assertIsNone(sr.find_hook(hooks[:1], url))
        self.assertIsNone(sr.find_hook({"message": "Not Found"}, url))


class LaptopFollower(Links):
    def test_same_skills_and_link_rules(self):
        for rel in ("pickup", "skills/council", "plug/skills/lock-in", ".hidden"):
            self.skill(rel)
        self.assertEqual(sorted(follow.find_skills(self.clone)), sorted(sr.find_skills(self.clone)))
        mine = os.path.join(self.home, ".claude", "skills", "council")
        os.makedirs(mine)  # the person's own skill with that name
        linked, conflicts = follow.link(self.home, self.clone)
        self.assertEqual((linked, conflicts), (["council", "lock-in", "pickup"], ["council"]))
        self.assertFalse(os.path.islink(mine))
        self.assertTrue(os.path.islink(os.path.join(self.home, ".agents", "skills", "council")))
        import shutil
        shutil.rmtree(os.path.join(self.clone, "pickup"))
        follow.link(self.home, self.clone)
        self.assertFalse(os.path.lexists(os.path.join(self.home, ".claude", "skills", "pickup")))


if __name__ == "__main__":
    unittest.main()
