import unittest

from kanban import WorkflowError
from role_evidence import require_head_checks


class ReleaseCheckPolicyTest(unittest.TestCase):
    def test_explicit_no_required_checks_allows_no_checks(self):
        require_head_checks('example/project', {'url': 'fixture', 'statusCheckRollup': []}, {'required_checks': []})

    def test_omitting_policy_or_naming_a_check_still_requires_check_results(self):
        for entry in ({}, {'required_checks': ['build']}):
            with self.subTest(entry=entry), self.assertRaisesRegex(WorkflowError, 'no verified'):
                require_head_checks('example/project', {'url': 'fixture', 'statusCheckRollup': []}, entry)

    def test_incomplete_present_check_still_blocks(self):
        with self.assertRaisesRegex(WorkflowError, 'incomplete'):
            require_head_checks('example/project', {
                'url': 'fixture', 'statusCheckRollup': [{'state': 'PENDING'}]}, {'required_checks': []})
