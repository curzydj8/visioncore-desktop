"""Tests for action_verify."""

from __future__ import annotations

import json
import unittest

from action_verify import make_act_result, verify


def make_element(
    element_id: str = "id-1",
    name: str = "Button",
    control_type: str = "Button",
    *,
    value: object = None,
    include_value: bool = True,
    enabled: bool = True,
    include_enabled: bool = True,
    focused: bool = False,
    include_focused: bool = True,
    automation_id: str = "auto-1",
) -> dict:
    """Build a complete element dictionary for tests."""
    element = {
        "id": element_id,
        "name": name,
        "control_type": control_type,
        "bbox": [0, 0, 100, 30],
        "enabled": enabled,
        "patterns": ["Invoke"],
        "focused": focused,
        "offscreen": False,
        "depth": 0,
        "parent_id": None,
        "source": "test",
        "confidence": 1.0,
        "automation_id": automation_id,
        "snapshot_id": "snapshot-1",
    }
    if include_value:
        element["value"] = value
    if not include_enabled:
        del element["enabled"]
    if not include_focused:
        del element["focused"]
    return element


def make_ref(element: dict) -> dict:
    """Build an ElementRef dictionary from an element."""
    return {
        "snapshot_id": element.get("snapshot_id", "snapshot-1"),
        "element_id": element["id"],
        "window_name": "Test Window",
        "control_type": element["control_type"],
        "name": element["name"],
        "automation_id": element.get("automation_id"),
        "bbox": element["bbox"],
    }


class ActionVerifyTests(unittest.TestCase):
    """Behavioral tests for closed loop verification."""

    def setUp(self) -> None:
        self.element = make_element(value="ready")
        self.ref = make_ref(self.element)

    def test_value_equals_verified_failed_and_unknown_cases(self) -> None:
        self.assertTrue(
            verify([self.element], [self.element], {
                "type": "value_equals", "ref": self.ref, "text": "ready"
            })["verified"]
        )
        failed = verify(
            [self.element],
            [make_element(value="wrong")],
            {"type": "value_equals", "ref": self.ref, "text": "ready"},
        )
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(failed["verified"])

        no_value = make_element(include_value=False)
        unknown_value = verify(
            [self.element],
            [no_value],
            {"type": "value_equals", "ref": self.ref, "text": "ready"},
        )
        self.assertEqual(unknown_value["status"], "unknown")
        self.assertFalse(unknown_value["verified"])

        gone = verify(
            [self.element],
            [],
            {"type": "value_equals", "ref": self.ref, "text": "ready"},
        )
        self.assertEqual(gone["status"], "unknown")
        self.assertFalse(gone["verified"])

        duplicate = [self.element, make_element(element_id="id-2")]
        ambiguous = verify(
            [self.element],
            [duplicate],
            {"type": "value_equals", "ref": self.ref, "text": "ready"},
        )
        self.assertEqual(ambiguous["status"], "unknown")
        self.assertFalse(ambiguous["verified"])

    def test_value_contains(self) -> None:
        verified = verify(
            [self.element],
            [make_element(value="ready now")],
            {"type": "value_contains", "ref": self.ref, "text": "ready"},
        )
        self.assertEqual(verified["status"], "verified")
        failed = verify(
            [self.element],
            [make_element(value="not ready")],
            {"type": "value_contains", "ref": self.ref, "text": "missing"},
        )
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(failed["verified"])

    def test_value_contains_empty_text_is_unknown_never_verified(self) -> None:
        # Regression P1-9: "" is in every string, so it used to verify
        # against any value.
        for value in ("ready", "", "anything"):
            result = verify(
                [self.element],
                [make_element(value=value)],
                {"type": "value_contains", "ref": self.ref, "text": ""},
            )
            self.assertEqual(result["status"], "unknown", value)
            self.assertFalse(result["verified"])

    def test_value_via_element_id(self) -> None:
        result = verify(
            [self.element],
            [self.element],
            {"type": "value_equals", "element_id": "id-1", "text": "ready"},
        )
        self.assertTrue(result["verified"])

    def test_name_equals_after_rename_and_failures(self) -> None:
        renamed = make_element(name="Renamed")
        verified = verify(
            [self.element],
            [renamed],
            {"type": "name_equals", "ref": self.ref, "text": "Renamed"},
        )
        self.assertEqual(verified["status"], "verified")

        failed = verify(
            [self.element],
            [renamed],
            {"type": "name_equals", "ref": self.ref, "text": "Other"},
        )
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(failed["verified"])

        missing = verify(
            [self.element],
            [],
            {"type": "name_equals", "ref": self.ref, "text": "Renamed"},
        )
        self.assertEqual(missing["status"], "unknown")
        self.assertFalse(missing["verified"])

    def test_enabled_equals(self) -> None:
        verified = verify(
            [self.element],
            [self.element],
            {"type": "enabled_equals", "ref": self.ref, "enabled": True},
        )
        self.assertEqual(verified["status"], "verified")

        failed = verify(
            [self.element],
            [make_element(enabled=False)],
            {"type": "enabled_equals", "ref": self.ref, "enabled": True},
        )
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(failed["verified"])

        missing = make_element(include_enabled=False)
        unknown = verify(
            [self.element],
            [missing],
            {"type": "enabled_equals", "ref": self.ref, "enabled": True},
        )
        self.assertEqual(unknown["status"], "unknown")
        self.assertFalse(unknown["verified"])

    def test_focused(self) -> None:
        verified = verify(
            [self.element],
            [make_element(focused=True)],
            {"type": "focused", "ref": self.ref},
        )
        self.assertEqual(verified["status"], "verified")

        failed = verify(
            [self.element],
            [make_element(focused=False)],
            {"type": "focused", "ref": self.ref},
        )
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(failed["verified"])

        unknown = verify(
            [self.element],
            [make_element(include_focused=False)],
            {"type": "focused", "ref": self.ref},
        )
        self.assertEqual(unknown["status"], "unknown")
        self.assertFalse(unknown["verified"])

    def test_element_gone(self) -> None:
        verified = verify(
            [self.element],
            [],
            {"type": "element_gone", "ref": self.ref},
        )
        self.assertEqual(verified["status"], "verified")

        failed = verify(
            [self.element],
            [self.element],
            {"type": "element_gone", "ref": self.ref},
        )
        self.assertEqual(failed["status"], "failed")
        self.assertFalse(failed["verified"])

        never = verify(
            [],
            [],
            {"type": "element_gone", "ref": self.ref},
        )
        self.assertEqual(never["status"], "unknown")
        self.assertFalse(never["verified"])
        self.assertFalse(never["evidence"]["before_present"])

    def test_element_gone_before_ambiguous_is_unknown(self) -> None:
        # Regression P0-3: before_present must be uniquely established.
        duplicates = [self.element, make_element(element_id="id-1")]
        result = verify(
            duplicates,
            [],
            {"type": "element_gone", "ref": self.ref},
        )
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["verified"])
        self.assertFalse(result["evidence"]["before_present"])

    def test_element_appears(self) -> None:
        new_element = make_element(
            element_id="new", name="Dialog", control_type="Window"
        )
        verified = verify(
            [],
            [new_element],
            {"type": "element_appears", "name": "Dialog",
             "control_type": "Window"},
        )
        self.assertEqual(verified["status"], "verified")

        already = verify(
            [new_element],
            [new_element],
            {"type": "element_appears", "name": "Dialog",
             "control_type": "Window"},
        )
        self.assertEqual(already["status"], "failed")

        absent = verify(
            [],
            [],
            {"type": "element_appears", "name": "Dialog",
             "control_type": "Button"},
        )
        self.assertEqual(absent["status"], "failed")

        duplicate = [
            make_element(element_id="one", name="Dialog", control_type="Button"),
            make_element(element_id="two", name="Dialog", control_type="Button"),
        ]
        unknown = verify(
            [],
            duplicate,
            {"type": "element_appears", "name": "Dialog",
             "control_type": "Button"},
        )
        self.assertEqual(unknown["status"], "unknown")
        self.assertFalse(unknown["verified"])

    def test_element_appears_before_multiple_is_unknown(self) -> None:
        # Regression P0-3: multiple matches before = ambiguous identity,
        # not a clean "already present" failure and never verified.
        duplicate = [
            make_element(element_id="one", name="Dialog", control_type="Button"),
            make_element(element_id="two", name="Dialog", control_type="Button"),
        ]
        result = verify(
            duplicate,
            duplicate[:1],
            {"type": "element_appears", "name": "Dialog",
             "control_type": "Button"},
        )
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["verified"])
        self.assertEqual(result["evidence"]["before_matches"], 2)

    def test_invalid_expectation(self) -> None:
        result = verify([self.element], [self.element], {"type": "unknown"})
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["verified"])
        self.assertIn("reason", result["evidence"])
        self.assertIn("error", result["evidence"])

        malformed = verify(
            [self.element],
            [self.element],
            {"type": "value_equals", "text": "ready"},
        )
        self.assertEqual(malformed["status"], "unknown")
        self.assertFalse(malformed["verified"])

    def test_dict_snapshot_form_and_json_evidence(self) -> None:
        result = verify(
            {"elements": [self.element]},
            {"elements": [self.element]},
            {"kind": "value_equals", "ref": self.ref, "text": "ready"},
        )
        self.assertTrue(result["verified"])
        json.dumps(result["evidence"])

    def test_make_act_result(self) -> None:
        self.assertEqual(
            make_act_result(True),
            {
                "executed": True,
                "verified": None,
                "ok": True,
                "verification": None,
                "error": None,
            },
        )
        verification = {"verified": True, "status": "verified", "evidence": {}}
        self.assertTrue(make_act_result(True, verification)["ok"])

        failed = {"verified": False, "status": "unknown", "evidence": {}}
        self.assertFalse(make_act_result(True, failed)["ok"])
        self.assertFalse(make_act_result(False, verification)["ok"])
        self.assertFalse(make_act_result(True, None, "execution error")["ok"])


if __name__ == "__main__":
    unittest.main()
