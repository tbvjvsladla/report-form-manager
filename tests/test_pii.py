"""Tests of the PII matrix: what is replaced and what is found. Every name in them is invented."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import kami_ko
import pii_policy
import pii_replace
import pii_scan

KAMI_KO = kami_ko.find_kami_ko({})
NAME, HOME = "샘플상사", "/home/alice/work"


def entry(item_id: str, replacement: str, action: str = "block", **how: Any) -> dict[str, Any]:
    common = {"id": item_id, "name": item_id, "replacement": replacement, "reason": "시험", "registered": "2026-01-02"}
    return {**common, "matrix": {"external": action}, **how}


class PiiTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.found = pii_scan.Findings()
        self.policy = self.load(
            entry("customer", "[고객사]", values=[NAME]),
            entry("branch", "[지점]", values=[f"{NAME} 부산지점"]),
            entry("home", "<작업 폴더>", format="local_path"),
            entry("partner", "[협력사]", "warn", values=["새벽상점"]),
        )
        self.replacer = pii_replace.Replacer(self.policy, "external", KAMI_KO, self.found)

    def load(self, *items: dict[str, Any]) -> pii_policy.Policy:
        path = self.folder / "pii_policy.json"
        path.write_text(json.dumps({"schema_version": 2, "items": items, "allow": []}), encoding="utf-8")
        return pii_policy.load_policy(path)

    def assert_markdown(self, cases: dict[str, str]) -> None:
        for source, expected in cases.items():
            with self.subTest(source):
                self.assertEqual(self.replacer.markdown(source, "a.md"), expected)

    def test_a_replacement_is_text_in_markdown(self) -> None:
        self.assert_markdown({
            f"{NAME}(주)": "&#91;고객사&#93;(주)",
            f"원자료는 {HOME}에 있다.": "원자료는 &#60;작업 폴더&#62;에 있다.",
            f"`cd {HOME}`이다": "`cd <작업 폴더>`이다",
            f"```\n{NAME}\n```": "```\n[고객사]\n```",
            f"글\n\n    {NAME}": "글\n\n    [고객사]",
            f"[글](https://example.com/{NAME})": "[글](https://example.com/%5B%EA%B3%A0%EA%B0%9D%EC%82%AC%5D)",
            f'<b title="{HOME}">가</b>': '<b title="&lt;작업 폴더&gt;">가</b>',
        })

    def test_no_sign_loses_its_partner(self) -> None:
        self.assert_markdown({
            "**샘플**상사와": "**&#91;고객사&#93;**와",
            "샘**플상**사와": "&#91;고객사&#93;와",
            "**새 샘플**상사와": "**새 &#91;고객사&#93;**와",
            "*샘플*~~상사 등~~": "~~&#91;고객사&#93; 등~~",
            "<b>샘플</b>상사가": "<b>&#91;고객사&#93;</b>가",
            "샘플[상사](https://example.com)": "[&#91;고객사&#93;](https://example.com)",
        })

    def test_front_matter_stays_valid_yaml(self) -> None:
        self.assert_markdown({
            f"---\ntitle: {NAME} 제안서\ntags: [{NAME}, 나]\nauthor: 김 {NAME}\n---\n":
                '---\ntitle: "&#91;고객사&#93; 제안서"\ntags: ["&#91;고객사&#93;", 나]\nauthor: 김 &#91;고객사&#93;\n---\n',
            f"---\nabstract: |\n  {NAME}: 글\n---\n": "---\nabstract: |\n  &#91;고객사&#93;: 글\n---\n",
        })

    def test_the_longest_blocked_phrase_wins_and_warned_ones_stay(self) -> None:
        self.assertEqual(self.replacer.text(f"{NAME} 부산지점, {NAME}, 새벽상점"), "[지점], [고객사], 새벽상점")

    def test_markup_and_file_names(self) -> None:
        self.assertEqual(self.replacer.markup(f"<text>{HOME}</text>", "a.svg"), "<text>&lt;작업 폴더&gt;</text>")
        self.assertEqual(self.replacer.file_name(f"{NAME} {HOME}", "title", "title"), "[고객사] 작업 폴더")

    def test_a_stand_in_of_a_form_program_becomes_the_replacement(self) -> None:
        given = self.replacer.with_stand_ins().text(f"{NAME}와 {HOME}")
        self.assertNotRegex(given, r"[\[\]<>]")
        self.assertEqual(self.replacer.markdown(given, "a.md"), "&#91;고객사&#93;와 &#60;작업 폴더&#62;")
        self.assertEqual(self.found.listed(), [])

    def test_a_manuscript_is_copied_with_its_pictures(self) -> None:
        source = self.folder / "docs"
        (source / "pics").mkdir(parents=True)
        drawing = f"<svg><text>{NAME}</text></svg>"
        (source / f"pics/{NAME}.svg").write_text(drawing, encoding="utf-8")
        contract = {"kind": "flow", "svg": f"{NAME}.svg", "caption": NAME, "labels": [NAME]}
        (source / "pics/flow.json").write_text(json.dumps(contract), encoding="utf-8")
        text = f"# {NAME}\n\n```kami-visual\npics/flow.json\n```\n"
        (source / "a.md").write_text(text, encoding="utf-8")
        facts = {"tables": {NAME: [[NAME]]}, "visuals": {"flow": {"svg": drawing}}, "report": [{"tables": [NAME]}]}
        (source / "facts.json").write_text(json.dumps(facts), encoding="utf-8")

        copy = self.replacer.copy_manuscript(source / "a.md", self.folder / "copy")
        new_contract = json.loads((self.folder / "copy/pics/flow.json").read_text(encoding="utf-8"))
        new_facts = json.loads((self.folder / "copy/facts.json").read_text(encoding="utf-8"))
        new_drawing = (self.folder / "copy/pics" / new_contract["svg"]).read_text(encoding="utf-8")
        self.assertIn("pics/flow.json", copy.read_text(encoding="utf-8"))
        self.assertEqual((new_contract["labels"], new_drawing), (["[고객사]"], "<svg><text>[고객사]</text></svg>"))
        self.assertEqual(new_facts["visuals"]["flow"]["svg"], new_drawing)
        self.assertEqual((new_facts["tables"], new_facts["report"]), ({NAME: [["[고객사]"]]}, [{"tables": [NAME]}]))
        self.assertEqual((source / "a.md").read_text(encoding="utf-8"), text)

    def test_the_check_reports_what_is_left_and_what_it_could_not_read(self) -> None:
        page = self.folder / "report.html"
        page.write_text(f"<p>샘<b>플상</b>사와 새벽상점</p>", encoding="utf-8")
        for number in range(3):
            (self.folder / f"{number}.png").write_bytes(b"\x89PNG\r\n\x1a\n")
        files = [page, *sorted(self.folder.glob("*.png"))]
        report = pii_scan.check_document(files, f"{NAME} 보고", self.policy, "external")
        self.assertEqual([(item["id"], item["count"]) for item in report["not_replaced"]], [("customer", 2)])
        self.assertEqual({place["file"] for place in report["not_replaced"][0]["locations"]}, {".", "report.html"})
        self.assertEqual([item["id"] for item in report["warnings"]], ["partner"])
        self.assertEqual([(entry["file"], entry["count"]) for entry in report["not_inspected"]], [("0.png", 3)])

    def test_the_words_of_a_drawing_are_read_from_its_source(self) -> None:
        shapes = "<svg><path d='M 1 1 C 2 2 3 3 4 4'/></svg>"
        page = self.folder / "report.html"
        page.write_text(f'<img src="data:image/svg+xml,{shapes}">'.replace("'", "%27"), encoding="utf-8")
        report = pii_scan.check_document([page], None, self.policy, "external")
        self.assertEqual([entry["file"] for entry in report["not_inspected"]], ["report.html"])

        assets = self.folder / "assets"
        assets.mkdir()
        (assets / "visual-001.print.svg").write_text(shapes, encoding="utf-8")
        drawing = '<svg><text x="9" y="20">샘플</text><text x="9" y="40">상사</text><text x="300" y="40">새벽상점</text></svg>'
        (assets / "visual-001.svg").write_text(drawing, encoding="utf-8")
        report = pii_scan.check_document([page], None, self.policy, "external", assets=assets)
        self.assertEqual(report["not_inspected"], [])
        self.assertEqual([item["id"] for item in report["not_replaced"]], ["customer"])
        self.assertEqual([item["id"] for item in report["warnings"]], ["partner"])
        self.assertIn("assets/visual-001.svg", report["warnings"][0]["locations"][0]["where"])

    def test_spaces_and_lines_are_read_alike_in_the_matrix_and_in_a_text(self) -> None:
        code = {"pattern": r"^SEC-\d{4}$", "must_hit": ["SEC-1234"], "must_pass": ["SEC"]}
        policy = self.load(entry("name", "[고객사]", values=["Sample\u00a0 Trading"]), entry("code", "[번호]", **code))
        replacer = pii_replace.Replacer(policy, "external", KAMI_KO, self.found)
        text = "고객은 Sample\\ Trading이다.\n\n- SEC-1234\n"
        self.assertEqual(replacer.markdown(text, "a.md"), "고객은 &#91;고객사&#93;이다.\n\n- &#91;번호&#93;\n")


if __name__ == "__main__":
    unittest.main()
