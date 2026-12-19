"""Native Codex payloads and shell-policy regressions; no destructive execution."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agentctl import policy
from agentctl.common import Refused


class GuardCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        (self.root / '.git').mkdir()
        (self.root / '.git/HEAD').write_text('ref: refs/heads/main\n')
        self.store = self.root / 'store'
        self.store.mkdir()
        (self.root / 'Models').symlink_to(self.store, target_is_directory=True)
        self.policy_file = self.root / 'policy.json'
        self.policy_file.write_text('{"protected_paths": []}')

    def inspect(self, command):
        policy.inspect('Bash', {'command': command}, str(self.root))

    def run_hook(self, tool, args):
        payload = {'tool_name': tool, 'tool_input': args, 'cwd': str(self.root)}
        with patch('sys.stdin', io.StringIO(json.dumps(payload))), patch('sys.stdout', new_callable=io.StringIO) as output:
            code = policy.hook('codex', self.policy_file)
        return code, json.loads(output.getvalue())

    def test_normal_native_patches_and_legacy_inputs_pass(self):
        for key in ('command', 'patch', 'input'):
            with self.subTest(key=key):
                code, result = self.run_hook('apply_patch', {key: '*** Begin Patch\n*** Update File: src/main.py\n@@\n-old\n+new\n*** End Patch'})
                self.assertEqual(code, 0, result)

    def test_all_project_path_keys_protect_symlink_targets_and_moves(self):
        for key in ('protected', 'protected_paths', 'protected_dirs'):
            (self.root / '.agent-guards.json').write_text(json.dumps({key: ['Models']}))
            for filename in ('Models/weight', str(self.store / 'weight')):
                for operation in ('Add File', 'Update File', 'Delete File', 'Move to'):
                    with self.subTest(key=key, filename=filename, operation=operation):
                        text = f'*** Begin Patch\n*** {operation}: {filename}\n*** End Patch'
                        code, result = self.run_hook('apply_patch', {'command': text})
                        self.assertEqual(code, 2, result)
                        self.assertEqual(result['hookSpecificOutput']['permissionDecision'], 'deny')
            code, result = self.run_hook('Bash', {'command': f'rm -rf {self.store}'})
            self.assertEqual(code, 2, result)

    def test_protected_reads_and_routine_commands_pass(self):
        (self.root / '.agent-guards.json').write_text('{"protected": ["Models"]}')
        for command in ('cat Models/weight', 'git diff', 'git restore src/main.py',
                        'git push -u origin codex/topic', 'git add .', 'git -C . add src/', '/Users/manu/Desktop/PointStream/scripts/ps-fleet status',
                        'rm -rf /tmp/agentctl-owned-scratch'):
            with self.subTest(command=command):
                code, result = self.run_hook('Bash', {'command': command})
                self.assertEqual(code, 0, result)

    def test_read_prefix_does_not_allow_a_later_protected_write(self):
        (self.root / '.agent-guards.json').write_text('{"protected": ["Models"]}')
        for command in ('cat Models/weight && rm -rf store',
                        'cat Models/weight; rm -rf store',
                        'cat Models/weight > store/copy',
                        "find Models -delete", "find Models -exec rm {} +"):
            with self.subTest(command=command):
                code, result = self.run_hook('Bash', {'command': command})
                self.assertEqual(code, 2, result)

    def test_plain_pushes_to_any_branch_pass(self):
        # A non-force push is revertible; the remote rejects non-fast-forwards.
        for command in ('git push origin main', 'git push origin master',
                        'git push origin HEAD:refs/heads/main', 'git push', 'git push origin HEAD',
                        'git push --all origin', '/usr/bin/git -C . push origin main',
                        "bash -c 'git push origin main'", 'env X=1 git push origin main',
                        'echo ready && git push origin main', 'git push -u origin codex/topic'):
            with self.subTest(command=command):
                self.inspect(command)

    def test_force_pushes_inside_wrappers_are_denied(self):
        for command in ("bash -c 'git push --force origin main'", 'env X=1 git push -f origin main',
                        'echo ready && git push origin +main', "ssh gpu1 'git push --delete origin topic'"):
            with self.subTest(command=command), self.assertRaises(Refused):
                self.inspect(command)

    def test_recursive_protected_and_sweeping_deletes_are_denied(self):
        for command in ('rm -rf .', 'rm -rf ..', 'rm -rf /', 'rm -rf ~',
                        'rm -rf "$HOME"', 'rm -rf *', 'rm -r Models', 'rm -rf Datasets/raw',
                        'rm -r /home/itec/emanuele/Datasets/raw', "bash -c 'rm -rf Models'",
                        "ssh gpu1 'rm -rf /home/itec/emanuele/Models'"):
            with self.subTest(command=command), self.assertRaises(Refused):
                self.inspect(command)

    def test_pull_request_merges_pass(self):
        # A merge is revertible with a revert commit (user decision, 2026-12-19).
        for command in ('gh pr merge 12', 'gh pr merge 12 --auto --merge', 'gh pr merge --merge --delete-branch',
                        'gh api -X PUT repos/o/r/pulls/12/merge',
                        'curl -X PUT https://api.github.com/repos/o/r/pulls/12/merge',
                        "gh api graphql -f 'query=mutation { enablePullRequestAutoMerge(input: {}) { clientMutationId } }'",
                        "bash -c 'gh pr merge 12 --auto --merge'", 'git merge origin/main'):
            with self.subTest(command=command):
                self.inspect(command)

    def test_existing_destructive_blocks_are_preserved(self):
        for command in ('git reset --hard', 'git clean -fd', 'git push --force-with-lease origin topic',
                        'git push --mirror', 'git push origin +topic', 'git push origin :topic',
                        'git worktree remove other', 'git reflog expire --all', 'git gc --prune=now'):
            with self.subTest(command=command), self.assertRaises(Refused):
                self.inspect(command)

    def test_bad_protected_declarations_fail_closed(self):
        for value in ('Models', 5, None, [5]):
            (self.root / '.agent-guards.json').write_text(json.dumps({'protected': value}))
            code, result = self.run_hook('Bash', {'command': 'git diff'})
            self.assertEqual(code, 2, result)


if __name__ == '__main__':
    unittest.main()
