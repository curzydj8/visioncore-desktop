"""Tests for element_ref."""

from __future__ import annotations

import unittest

from element_ref import make_ref, resolve


def make_element(
    element_id: str = "e1",
    name: str = "Button",
    control_type: str = "Button",
    bbox: list[int] | None = None,
    *,
    automation_id: str | None = None,
    snapshot_id: str = "s1",
    depth: int = 1,
    parent_id: str | None = "window",
    enabled: bool = True,
) -> dict:
    """Build a complete test element dictionary."""
    return {
        "id": element_id,
        "name": name,
        "control_type": control_type,
        "bbox": bbox if bbox is not None else [10, 10, 30, 30],
        "enabled": enabled,
        "patterns": [],
        "focused": False,
        "offscreen": False,
        "depth": depth,
        "parent_id": parent_id,
        "source": "test",
        "confidence": 1.0,
        "value": "",
        "automation_id": automation_id,
        "snapshot_id": snapshot_id,
    }


class ElementRefTests(unittest.TestCase):
    """Contract tests for reference creation and resolution."""

    def setUp(self) -> None:
        self.window = make_element(
            "window",
            "Main",
            "Window",
            [0, 0, 800, 600],
            depth=0,
            parent_id=None,
        )

    def test_make_ref_fields_and_bbox_copy(self) -> None:
        element = make_element(automation_id="")
        ref = make_ref(element, "Main", "s1")

        self.assertEqual(ref["snapshot_id"], "s1")
        self.assertEqual(ref["element_id"], "e1")
        self.assertEqual(ref["window_name"], "Main")
        self.assertEqual(ref["control_type"], "Button")
        self.assertEqual(ref["name"], "Button")
        self.assertIsNone(ref["automation_id"])
        self.assertEqual(ref["bbox"], [10, 10, 30, 30])
        self.assertIsNot(ref["bbox"], element["bbox"])

        ref["bbox"][0] = 999
        self.assertEqual(element["bbox"][0], 10)

    def test_exact_with_snapshot_argument(self) -> None:
        element = make_element()
        ref = make_ref(element, "Main", "s1")
        result = resolve(ref, [self.window, element], snapshot_id="s1")

        self.assertEqual(result["status"], "exact")
        self.assertIs(result["element"], element)
        self.assertEqual(result["candidates"], 1)

    def test_exact_with_element_snapshot(self) -> None:
        element = make_element(snapshot_id="s2")
        ref = make_ref(element, "Main", "s2")
        result = resolve(ref, [self.window, element])

        self.assertEqual(result["status"], "exact")

    def test_id_hit_different_snapshot_is_relocated(self) -> None:
        element = make_element(snapshot_id="old")
        current = make_element(snapshot_id="new")
        ref = make_ref(element, "Main", "old")

        result = resolve(ref, [self.window, current], snapshot_id="new")

        self.assertEqual(result["status"], "relocated")
        self.assertIs(result["element"], current)

    def test_id_hit_name_changed_falls_through_to_identity(self) -> None:
        original = make_element(name="Save")
        changed = make_element(name="Cancel")
        ref = make_ref(original, "Main", "s1")

        result = resolve(ref, [self.window, changed], snapshot_id="s1")

        self.assertEqual(result["status"], "gone")
        self.assertIsNone(result["element"])

    def test_relocated_after_id_change(self) -> None:
        original = make_element(element_id="old-id")
        current = make_element(element_id="new-id")
        ref = make_ref(original, "Main", "s1")

        result = resolve(ref, [self.window, current], snapshot_id="s2")

        self.assertEqual(result["status"], "relocated")
        self.assertIs(result["element"], current)

    def test_ambiguous_far_candidates(self) -> None:
        original = make_element(bbox=[0, 0, 10, 10])
        first = make_element("a", bbox=[500, 500, 510, 510])
        second = make_element("b", bbox=[700, 700, 710, 710])
        ref = make_ref(original, "Main", "s1")

        result = resolve(ref, [self.window, first, second], snapshot_id="s2")

        self.assertEqual(result["status"], "ambiguous")
        self.assertIsNone(result["element"])
        self.assertEqual(result["candidates"], 2)

    def test_ambiguous_tie(self) -> None:
        original = make_element(bbox=[0, 0, 10, 10])
        first = make_element("a", bbox=[90, 0, 100, 10])
        second = make_element("b", bbox=[-90, 0, -80, 10])
        ref = make_ref(original, "Main", "s1")

        result = resolve(ref, [self.window, first, second], snapshot_id="s2")

        self.assertEqual(result["status"], "ambiguous")
        self.assertIsNone(result["element"])

    def test_bbox_disambiguation(self) -> None:
        original = make_element(bbox=[0, 0, 10, 10])
        near = make_element("near", bbox=[12, 0, 22, 10])
        far = make_element("far", bbox=[80, 0, 90, 10])
        ref = make_ref(original, "Main", "s1")

        result = resolve(ref, [self.window, near, far], snapshot_id="s2")

        self.assertEqual(result["status"], "relocated")
        self.assertIs(result["element"], near)
        self.assertEqual(result["candidates"], 2)
        self.assertIn("bbox disambiguation", result["reason"])

    def test_gone_no_match(self) -> None:
        original = make_element()
        other = make_element(name="Different")
        ref = make_ref(original, "Main", "s1")

        result = resolve(ref, [self.window, other], snapshot_id="s2")

        self.assertEqual(result["status"], "gone")
        self.assertEqual(result["candidates"], 0)

    def test_gone_window_absent_from_full_desktop(self) -> None:
        original = make_element()
        other_window = make_element(
            "other-window",
            "Other",
            "Window",
            [0, 0, 400, 300],
            depth=0,
            parent_id=None,
        )
        ref = make_ref(original, "Missing", "s1")

        result = resolve(ref, [other_window], snapshot_id="s2")

        self.assertEqual(result["status"], "gone")
        self.assertIn("window not found", result["reason"])

    def test_window_subtree_restriction(self) -> None:
        original = make_element(name="Run")
        correct_window = make_element(
            "correct-window",
            "Correct",
            "Window",
            [0, 0, 400, 300],
            depth=0,
            parent_id=None,
        )
        other_window = make_element(
            "other-window",
            "Other",
            "Window",
            [400, 0, 800, 300],
            depth=0,
            parent_id=None,
        )
        outside = make_element(
            "outside",
            "Run",
            "Button",
            parent_id="other-window",
        )
        inside = make_element(
            "inside",
            "Run",
            "Button",
            parent_id="correct-window",
        )
        ref = make_ref(original, "Correct", "s1")

        result = resolve(
            ref,
            [correct_window, other_window, outside, inside],
            snapshot_id="s2",
        )

        self.assertEqual(result["status"], "relocated")
        self.assertIs(result["element"], inside)

    def test_automation_id_distinguishes_duplicates(self) -> None:
        original = make_element(automation_id="save")
        matching = make_element("matching", automation_id="save")
        other = make_element("other", automation_id="cancel")
        ref = make_ref(original, "Main", "s1")

        result = resolve(ref, [self.window, matching, other], snapshot_id="s2")

        self.assertEqual(result["status"], "relocated")
        self.assertIs(result["element"], matching)

    def test_automation_id_mismatch_is_gone(self) -> None:
        original = make_element(automation_id="save")
        current = make_element(automation_id="cancel")
        ref = make_ref(original, "Main", "s1")

        result = resolve(ref, [self.window, current], snapshot_id="s2")

        self.assertEqual(result["status"], "gone")

    def test_malformed_ref_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            resolve({"snapshot_id": "s1"}, [], snapshot_id="s1")

    def test_malformed_element_entries_are_skipped(self) -> None:
        original = make_element()
        ref = make_ref(original, "Main", "s1")

        result = resolve(ref, [None, "bad", self.window, make_element()], snapshot_id="s2")

        self.assertEqual(result["status"], "relocated")


if __name__ == "__main__":
    unittest.main()
