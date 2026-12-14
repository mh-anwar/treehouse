"""The person's own skills repo (lib/sbskillsrepo.py): which repo a pasted text means, where skills sit in a repo,
and that linking never touches a skill of the person's own and drops links to skills the repo no longer has.
    python3 -m unittest tests.test_skills_repo -v"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib"))
import sbskillsrepo as sr  # noqa: E402


class ParseRepo(unittest.TestCase):
    def test_forms(self):
        for text in ("ada/skills", "github.com/ada/skills", "https://github.com/ada/skills",
                     "https://github.com/ada/skills.git", "git@github.com:ada/skills.git", " ada/skills/ ", "ada"):
            self.assertEqual(sr.parse_repo(text), "ada/skills", text)
        for bad in ("", "https://example.net/ada/skills", "ada/skills; rm -rf ~", "../x", "ada/..", "-x/y"):
            self.assertIsNone(sr.parse_repo(bad), bad)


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


if __name__ == "__main__":
    unittest.main()
