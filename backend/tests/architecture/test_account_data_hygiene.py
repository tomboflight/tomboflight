"""Keep customer information out of examples and account maintenance fixtures."""

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[3]
# Account-specific scripts, tests and documentation use only reserved examples.
ACCOUNT_FILES = {
    "backend/reports/full_backend_live_portal_audit.md",
    "backend/scripts/audit_larry_workspace_integrity.py",
    "backend/scripts/complete_internal_validation_accounts.py",
    "backend/tests/test_asset_delivery.py",
    "backend/tests/test_internal_account_service_safety.py",
    "backend/tests/test_internal_validation_account_completion_script.py",
    "backend/tests/test_pr465_hotfix_backend_portal_audit.py",
    "backend/tests/test_step7_link_access_truth.py",
    "backend/tests/test_workspace_context_snapshot.py",
    "viewer/README.md",
}
TEXT_EXTENSIONS = {".py", ".md", ".txt", ".html", ".js", ".mjs", ".json", ".yml", ".yaml", ".csv"}
MAIL = re.compile(r"[\w.+%-]+@([\w.-]+\.[a-z]{2,})\b", re.I)
PERSONAL_DOMAINS = {
    "gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com",
    "icloud.com", "aol.com", "live.com", "msn.com", "proton.me", "protonmail.com",
}
EXAMPLE_DOMAINS = {"example.com", "example.org", "example.net"}
OBJECT_ID = re.compile(r"(?<![a-f0-9])(?!00000000)[a-f0-9]{24}(?![a-f0-9])", re.I)
PAYMENT_REF = re.compile(r"\b(?:plink_|cs_live_|(?:sk|rk)_live_)[a-zA-Z0-9]{14,}\b")
CHAIN_REF = re.compile(r"\b0x(?:[0-9a-f]{40}|[0-9a-f]{64})\b", re.I)


def findings(line, *, account_file):
    for match in MAIL.finditer(line):
        domain = match[1].lower()
        if domain in PERSONAL_DOMAINS or (
            account_file and domain not in EXAMPLE_DOMAINS
            and not domain.endswith((".test", ".invalid", ".example"))
        ):
            yield "email address"
    if account_file and OBJECT_ID.search(line):
        yield "non-fixture database ID"
    if PAYMENT_REF.search(line):
        yield "payment reference"
    if account_file and CHAIN_REF.search(line):
        yield "blockchain reference"


def paths_to_check():
    for folder in ("backend/app", "backend/scripts", "backend/tests", "backend/reports", "viewer", "browser-tests"):
        yield from (ROOT / folder).rglob("*")
    yield from ROOT.iterdir()


class AccountDataHygieneTests(unittest.TestCase):
    def test_repository_examples(self):
        issues = []
        for path in paths_to_check():
            if path.suffix.lower() not in TEXT_EXTENSIONS or path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(ROOT).as_posix()
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            for number, line in enumerate(lines, start=1):
                for reason in findings(line, account_file=relative in ACCOUNT_FILES):
                    # Never echo the matched value or source line to public CI logs.
                    issues.append(f"{relative}:{number} ({reason})")
        if issues:
            self.fail("Use reserved examples or private input files.\n" + "\n".join(sorted(issues)))

    def test_detection_without_real_account_values(self):
        cases = [
            ("example" + "@GMAIL.COM", False),
            ("member" + "@business.com", True),
            ("a1" * 12, True),
            ("plink_" + "x" * 18, True),
            ("0x" + "b" * 40, True),
        ]
        for value, strict in cases:
            self.assertTrue(list(findings(value, account_file=strict)))
        example = "user@example.com demo@example.test " + "0" * 22 + "10"
        self.assertFalse(list(findings(example, account_file=True)))
