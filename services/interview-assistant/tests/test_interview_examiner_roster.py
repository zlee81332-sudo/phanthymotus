"""One-time Feishu binding codes and the persistent examiner roster."""
import hashlib
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from r1_interview.interview_examiner_roster import ExaminerRoster, RosterError


class Roster(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.now = 1000.0
        self.roster = ExaminerRoster(Path(temp.name) / 'roster.db', clock=lambda: self.now,
                                     code_ttl_s=600)

    def test_issue_and_redeem_store_digest_only_and_report_external(self):
        code = self.roster.issue_code('cli_test')
        self.assertRegex(code, r'[A-Za-z0-9_-]{8,64}')
        self.assertNotIn(code.encode(), Path(self.roster.path).read_bytes())
        entry = self.roster.redeem(code, 'cli_test', 'ou_examiner', 'tenant_external', True)
        self.assertEqual(entry['open_id'], 'ou_examiner')
        self.assertTrue(entry['external'])
        rows = self.roster.list_examiners('cli_test')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['sender_tenant'], 'tenant_external')
        self.assertEqual(rows[0]['external'], 1)
        self.assertEqual(rows[0]['revoked_at'], None)

    def test_code_is_single_use_and_expires(self):
        code = self.roster.issue_code('cli_test')
        self.roster.redeem(code, 'cli_test', 'ou_examiner', 'tenant', False)
        with self.assertRaisesRegex(RosterError, 'CODE_USED'):
            self.roster.redeem(code, 'cli_test', 'ou_examiner', 'tenant', False)
        other = self.roster.issue_code('cli_test')
        self.now += 601
        with self.assertRaisesRegex(RosterError, 'CODE_EXPIRED'):
            self.roster.redeem(other, 'cli_test', 'ou_other', 'tenant', False)

    def test_new_code_retires_previous_and_app_must_match(self):
        first = self.roster.issue_code('cli_test')
        second = self.roster.issue_code('cli_test')
        with self.assertRaisesRegex(RosterError, 'CODE_EXPIRED'):
            self.roster.redeem(first, 'cli_test', 'ou_examiner', 'tenant', False)
        with self.assertRaisesRegex(RosterError, 'INVALID_CODE'):
            self.roster.redeem(second, 'cli_other', 'ou_examiner', 'tenant', False)
        entry = self.roster.redeem(second, 'cli_test', 'ou_examiner', 'tenant', False)
        self.assertEqual(entry['app_id'], 'cli_test')

    def test_revoke_then_rebind_reactivates_entry(self):
        code = self.roster.issue_code('cli_test')
        self.roster.redeem(code, 'cli_test', 'ou_examiner', 'tenant', False)
        self.roster.revoke('cli_test', 'ou_examiner')
        self.assertEqual(self.roster.list_examiners('cli_test'), [])
        with self.assertRaisesRegex(RosterError, 'NOT_BOUND'):
            self.roster.revoke('cli_test', 'ou_examiner')
        code = self.roster.issue_code('cli_test')
        self.roster.redeem(code, 'cli_test', 'ou_examiner', 'tenant_external', True)
        rows = self.roster.list_examiners('cli_test')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['external'], 1)

    def test_invalid_inputs_are_rejected(self):
        for changes in [dict(code='short'), dict(code='bad code!'),
                        dict(app_id='other'), dict(open_id='examiner'),
                        dict(sender_tenant=''), dict(external='yes')]:
            arguments = dict(code='a' * 24, app_id='cli_test', open_id='ou_examiner',
                             sender_tenant='tenant', external=True)
            arguments.update(changes)
            with self.subTest(changes=changes), self.assertRaises(RosterError):
                self.roster.redeem(**arguments)

    def test_code_table_keeps_audit_of_used_digest(self):
        code = self.roster.issue_code('cli_test')
        self.roster.redeem(code, 'cli_test', 'ou_examiner', 'tenant', False)
        digest = hashlib.sha256(code.encode()).hexdigest()
        with closing(sqlite3.connect(self.roster.path)) as db:
            row = db.execute('SELECT app_id, used_at, bound_open_id FROM interview_binding_codes '
                             'WHERE code_hash=?', (digest,)).fetchone()
        self.assertEqual(row[0], 'cli_test')
        self.assertEqual(row[1], 1000.0)
        self.assertEqual(row[2], 'ou_examiner')
