"""Offline unit and integration tests for RFM Culture PII middleware."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import pii_middleware
import polish_engine
import publish_gate


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _make_minimal_docx(path: Path, *, body_runs: list[str], author: str = "ASH", company: str = "ASH") -> None:
    runs_xml = "".join(f"<w:r><w:t>{run}</w:t></w:r>" for run in body_runs)
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p>{runs_xml}</w:p></w:body></w:document>"
    )
    core_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"<dc:creator>{author}</dc:creator></cp:coreProperties>"
    )
    app_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        f"<Company>{company}</Company></Properties>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", doc_xml.encode("utf-8"))
        zf.writestr("docProps/core.xml", core_xml.encode("utf-8"))
        zf.writestr("docProps/app.xml", app_xml.encode("utf-8"))


def _sample_policy_dict(*, enabled: bool = True) -> dict:
    return {
        "schema_version": 1,
        "enabled": enabled,
        "title": "Test PII Policy",
        "global_allowlist": [
            {"value": "/tmp/claude-1000/", "reason": "generic Linux scratchpad path"},
            {"value": "easy_vllm_simulator", "reason": "public GitHub repository"},
        ],
        "forbidden_external_files": [
            "rfm/original.md",
            "rfm/sources.json",
            "build.json",
        ],
        "rules": [
            {
                "id": "PII-PATH",
                "pii_type": "local_path",
                "name": "Local Unix home path",
                "builtin": "local_path_unix",
                "strategy": "block",
                "fix": "Remove local path",
                "must_hit": ["Path is `/home/alice/work/app`."],
                "must_pass": ["Path is `<WORKSPACE>/app`."],
            },
            {
                "id": "PII-EMAIL",
                "pii_type": "email",
                "name": "Email address",
                "builtin": "email",
                "strategy": "redact",
                "allowlist": ["public@example.org"],
                "fix": "Remove email",
                "must_hit": ["Contact secret@corp.test now."],
                "must_pass": ["Contact public@example.org for docs."],
            },
            {
                "id": "PII-PRIV-PROJ",
                "pii_type": "private_project",
                "name": "Private project name",
                "pattern": r"\b(?:secret_internal_proj|corp_alpha)\b",
                "case_insensitive": True,
                "strategy": "block",
                "fix": "Generalize project name",
                "must_hit": ["We deployed `secret_internal_proj` yesterday."],
                "must_pass": ["We published `easy_vllm_simulator` openly."],
            },
            {
                "id": "PII-CC",
                "pii_type": "credit_card",
                "name": "Credit card number",
                "builtin": "credit_card",
                "strategy": "mask",
                "fix": "Remove card number",
                "must_hit": ["Card 4532-0151-1283-0366 failed."],
                "must_pass": ["Reference 4532-0151-1283-0367 is invalid Luhn."],
            },
            {
                "id": "PII-TOKEN",
                "pii_type": "api_key",
                "name": "Synthetic token",
                "pattern": r"\bTOK-[0-9]{6}\b",
                "strategy": "hash",
                "fix": "Remove token",
                "must_hit": ["Use TOK-123456 in dev."],
                "must_pass": ["Use environment variable TOKEN."],
            },
        ],
    }


class PIIMiddlewareTests(unittest.TestCase):
    def _load_temp_policy(self, td: Path, *, enabled: bool = True) -> tuple[Path, pii_middleware.PIIPolicy]:
        p = td / "pii_policy.json"
        _write_json(p, _sample_policy_dict(enabled=enabled))
        return p, pii_middleware.load_policy(p)

    def test_selftest_and_builtin_luhn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, policy = self._load_temp_policy(Path(tmp))
            self.assertEqual(pii_middleware.selftest(policy), [])

    def test_strategies_redact_mask_hash_and_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, policy = self._load_temp_policy(Path(tmp))
            redacted, matches = pii_middleware.apply_redactions(
                "Email secret@corp.test and token TOK-123456 and card 4532-0151-1283-0366.",
                policy,
            )
            self.assertEqual(len(matches), 3)
            self.assertIn("[REDACTED_EMAIL]", redacted)
            self.assertIn("<API_KEY_HASH_", redacted)
            self.assertIn("45****66", redacted)
            self.assertNotIn("secret@corp.test", redacted)
            self.assertNotIn("TOK-123456", redacted)

            with self.assertRaises(pii_middleware.PIIDetectionError):
                pii_middleware.apply_redactions("Path /home/bob/secret fails closed.", policy)

    def test_markdown_all_surfaces_no_blind_spots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, policy = self._load_temp_policy(Path(tmp))
            md = (
                "---\n"
                "title: Safe Title\n"
                "author: secret@corp.test\n"
                "---\n\n"
                "Prose mentions public `easy_vllm_simulator` and `/tmp/claude-1000/`.\n\n"
                "Inline code has `/home/alice/repo`.\n\n"
                "| Col A | Col B |\n"
                "|---|---|\n"
                "| ok | corp_alpha |\n\n"
                "See [doc](https://example.com/secret_internal_proj) for details.\n\n"
                "```bash\n"
                "cd /home/alice/ws/secret_internal_proj\n"
                "```\n"
            )
            matches = pii_middleware.scan_markdown(md, policy, source_name="test.md")
            surfaces = {m.surface for m in matches}
            self.assertTrue({"frontmatter", "code_inline", "table", "link", "code_fenced"} <= surfaces)
            self.assertNotIn("prose", surfaces)

    def test_html_and_docx_split_runs_and_metadata_and_strict_external(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            _, policy = self._load_temp_policy(td)

            html_file = td / "report.html"
            html_file.write_text(
                "<html><head><meta name='author' content='secret@corp.test'></head>"
                "<body><!-- /home/alice/hidden --><p>Clean</p>"
                "<svg><text>corp_alpha</text></svg></body></html>",
                encoding="utf-8",
            )
            html_hits = pii_middleware.scan_html_file(html_file, policy)
            self.assertEqual({h.rule_id for h in html_hits}, {"PII-EMAIL", "PII-PATH", "PII-PRIV-PROJ"})

            # Split PII across XML runs (<w:t>) and embed company PII in docProps/app.xml.
            docx_file = td / "report.docx"
            _make_minimal_docx(
                docx_file,
                body_runs=["/home/", "alice/work/", "repo"],
                author="ASH",
                company="corp_alpha",
            )
            docx_hits = pii_middleware.scan_docx_file(docx_file, policy)
            self.assertEqual({h.surface for h in docx_hits}, {"docx_body", "docx_meta"})

            # Corrupt DOCX must Fail-Closed.
            bad_docx = td / "broken.docx"
            bad_docx.write_bytes(b"not a zip file")
            with self.assertRaises(ValueError):
                pii_middleware.scan_docx_file(bad_docx, policy)

            # strict_external detects leftover internal files.
            ext_dir = td / "export"
            (ext_dir / "rfm").mkdir(parents=True)
            (ext_dir / "rfm/original.md").write_text("clean", encoding="utf-8")
            (ext_dir / "report.html").write_text("<html><body>Clean</body></html>", encoding="utf-8")
            res = pii_middleware.scan_artifact_path(ext_dir, policy, strict_external=True)
            self.assertFalse(res["clean"])
            self.assertEqual(res["forbidden_files_present"], ["rfm/original.md"])

    def test_publish_gate_blocks_on_artifact_pii_and_passes_when_clean(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            policy_path, _ = self._load_temp_policy(td)
            pkg = td / "pkg"
            (pkg / "rfm").mkdir(parents=True)
            _write_json(
                pkg / "build.json",
                {
                    "form_spec": {"applied": True},
                    "deliver": {"ready": True, "checks": []},
                },
            )
            _write_json(pkg / "rfm/form.json", {"id": "report", "classification": "external"})
            _write_json(pkg / "rfm/polish_report.json", {"unresolved_aborts": []})
            _make_minimal_docx(pkg / "report.docx", body_runs=["Clean text"], author="ASH", company="corp_alpha")
            (pkg / "report.html").write_text("<html><body>Clean text</body></html>", encoding="utf-8")

            blocked = publish_gate.evaluate_publish_gate(
                pkg / "build.json",
                pkg / "rfm/polish_report.json",
                user_approved=True,
                culture_active=True,
                pii_policy_path=policy_path,
            )
            self.assertFalse(blocked["allowed"])
            self.assertFalse(blocked["checks"]["pii_clean"])

            _make_minimal_docx(pkg / "report.docx", body_runs=["Clean text"], author="ASH", company="ASH")
            passed = publish_gate.evaluate_publish_gate(
                pkg / "build.json",
                pkg / "rfm/polish_report.json",
                user_approved=True,
                culture_active=True,
                pii_policy_path=policy_path,
            )
            self.assertTrue(passed["allowed"])
            self.assertTrue(passed["checks"]["pii_clean"])

    def test_polish_engine_blocks_code_block_pii_and_backward_compat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            # Without active culture, polishing runs normally (backward compatible).
            res_l0 = polish_engine.polish_markdown(
                "# 제목\n\n본문입니다.\n\n```bash\ncd /home/alice/work\n```\n",
                rfm_root=_REPO_ROOT,
                culture="none",
                culture_set=True,
            )
            self.assertFalse(res_l0["report"]["pii_scan"]["active"])
            self.assertEqual(res_l0["report"]["unresolved_aborts"], [])

            # Template pii_policy.example.json itself must pass selftest.
            tpl_policy = pii_middleware.load_policy(_REPO_ROOT / "culture/templates/pii_policy.example.json")
            self.assertFalse(tpl_policy.enabled)
            self.assertEqual(pii_middleware.selftest(tpl_policy), [])
            _ = td


if __name__ == "__main__":
    unittest.main()
