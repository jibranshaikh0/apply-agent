"""Variant materialisation: no invented answers, no policy objects reaching fill."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import profile  # noqa: E402

SOURCE = {
    "first_name": "A",
    "email": "a@example.test",
    "pronouns": {"mode": "omit", "reason": "none"},
    "address_line1": {"mode": "select_application_variant", "field": "address_line1"},
    "location_city": {"mode": "select_application_variant", "field": "location_city"},
    "desired_salary": {"mode": "per_application", "instruction": "use the posted range"},
    "referred_by": {"mode": "per_application", "instruction": "only if confirmed"},
    "current_company": {"mode": "per_application", "most_recent_employer": "Old Co"},
    "referral_source": {"mode": "per_application", "usual_source": "LinkedIn"},
    "resume_path": {"mode": "select_application_variant", "field": "resume_path"},
    "_review": {"notes": "x"},
    "custom_answers": {"skills": "TypeScript", "why_this_company": "TODO: draft one"},
    "application_variants": {
        "home": {"address_line1": "1 Main St", "location_city": "Town", "resume_path": "resumes/a.pdf"},
        "away": {"address_line1": "2 Side St", "location_city": "City", "resume_path": "resumes/b.pdf"},
    },
}


class TestMaterialize(unittest.TestCase):
    def test_variant_fields_come_from_the_chosen_entry(self):
        out = profile.materialize(SOURCE, "away", "/base")
        self.assertEqual((out["address_line1"], out["location_city"]), ("2 Side St", "City"))
        self.assertEqual(out["resume_path"], "/base/resumes/b.pdf")
        self.assertEqual(out["_variant"], "away")

    def test_policy_objects_never_leak(self):
        out = profile.materialize(SOURCE, "home", "/base")
        for key in ("pronouns", "_review", "application_variants"):
            self.assertNotIn(key, out)
        self.assertTrue(all(not isinstance(v, dict) for k, v in out.items() if k != "custom_answers"))

    def test_omit_drops_the_key(self):
        self.assertNotIn("pronouns", profile.materialize(SOURCE, "home", "/base"))

    def test_per_application_keeps_only_safe_literals(self):
        out = profile.materialize(SOURCE, "home", "/base")
        self.assertEqual(out["current_company"], "Old Co")
        self.assertEqual(out["referral_source"], "LinkedIn")
        self.assertNotIn("desired_salary", out)  # no literal -> human to-do
        self.assertNotIn("referred_by", out)

    def test_todo_custom_answers_are_filtered(self):
        out = profile.materialize(SOURCE, "home", "/base")
        self.assertEqual(out["custom_answers"], {"skills": "TypeScript"})

    def test_variant_is_required_when_variants_exist(self):
        with self.assertRaises(SystemExit):
            profile.materialize(SOURCE, None, "/base")

    def test_unknown_variant_is_an_error(self):
        with self.assertRaises(SystemExit) as cm:
            profile.materialize(SOURCE, "nowhere", "/base")
        self.assertIn("unknown variant", str(cm.exception))

    def test_absolute_resume_path_is_kept(self):
        src = dict(SOURCE, resume_path="/abs/r.pdf")
        self.assertEqual(profile.materialize(src, "home", "/base")["resume_path"], "/abs/r.pdf")

    def test_fill_plan_accepts_the_result(self):
        import fill
        out = profile.materialize(SOURCE, "home", "/base")
        plan = fill.build_fill_plan(
            [{"id": "e", "label": "Email", "type": "text"},
             {"id": "c", "label": "Current company", "type": "text"}], out, use_model=False)
        self.assertEqual([f["value"] for f in plan["fills"]], ["a@example.test", "Old Co"])


if __name__ == "__main__":
    unittest.main()
