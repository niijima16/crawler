"""test_guard.py のテスト。実行: python3 -m unittest discover -s .claude/hooks -v"""

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

SCRIPT = Path(__file__).resolve().parent / "test_guard.py"
FAIL_CMD = [
    sys.executable,
    "-c",
    "import sys; print('ok line'); print('FAILED test_a'); sys.exit(1)",
]
PASS_CMD = [sys.executable, "-c", "print('1 passed')"]


class GuardTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        hooks = self.root / ".claude" / "hooks"
        hooks.mkdir(parents=True)
        shutil.copy(SCRIPT, hooks / "test_guard.py")
        self.write("backend/test/test_a.py", "def test_a(): assert True\n")
        self.write("frontend/src/a.test.ts", "test('a', () => {})\n")
        self.write("backend/spider/x.py", "x = 1\n")

    def write(self, rel: str, text: str) -> None:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def run_guard(
        self, *args: str, stdin: dict[str, Any] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, self.path(".claude/hooks/test_guard.py"), *args],
            input=json.dumps(stdin) if stdin is not None else "",
            capture_output=True,
            text=True,
            cwd=self.root,
        )

    def lock(self) -> None:
        result = self.run_guard("lock", "--", *FAIL_CMD)
        self.assertEqual(result.returncode, 0, result.stderr)

    def lock_data(self) -> dict[str, Any]:
        data: dict[str, Any] = json.loads((self.root / ".claude/state/test-lock.json").read_text())
        return data

    def log_entries(self) -> list[dict[str, Any]]:
        text = (self.root / ".claude/state/red-log.jsonl").read_text()
        return [json.loads(line) for line in text.splitlines()]

    def path(self, rel: str) -> str:
        return str(self.root / rel)

    def pre(self, tool_name: str, tool_input: dict[str, Any]) -> subprocess.CompletedProcess[str]:
        return self.run_guard("hook-pre", stdin={"tool_name": tool_name, "tool_input": tool_input})

    def assert_denied(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)["hookSpecificOutput"]
        self.assertEqual(output["hookEventName"], "PreToolUse")
        self.assertEqual(output["permissionDecision"], "deny")
        self.assertTrue(output["permissionDecisionReason"])

    def assert_silent(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "")


class LockTest(GuardTestCase):
    def test_failing_command_locks_test_files_and_logs_red(self) -> None:
        self.lock()
        files = self.lock_data()["files"]
        self.assertEqual(sorted(files), ["backend/test/test_a.py", "frontend/src/a.test.ts"])
        entry = self.log_entries()[-1]
        self.assertEqual(entry["event"], "lock")
        self.assertEqual(entry["exit_code"], 1)
        self.assertEqual(entry["cmd"], FAIL_CMD)
        self.assertIn("FAILED test_a", entry["summary"])
        self.assertNotIn("ok line", entry["summary"])
        self.assertEqual(sorted(entry["new_files"]), sorted(files))
        self.assertIsNone(entry["head"])

    def test_passing_command_is_not_red_and_does_not_lock(self) -> None:
        result = self.run_guard("lock", "--", *PASS_CMD)
        self.assertEqual(result.returncode, 1)
        self.assertFalse((self.root / ".claude/state/test-lock.json").exists())

    def test_ignores_pycache_and_node_modules(self) -> None:
        self.write("backend/test/__pycache__/test_a.cpython-314.pyc", "x")
        self.write("frontend/node_modules/pkg/b.test.ts", "x")
        self.lock()
        self.assertEqual(
            sorted(self.lock_data()["files"]), ["backend/test/test_a.py", "frontend/src/a.test.ts"]
        )

    def test_records_head_in_git_repo(self) -> None:
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        subprocess.run([*git, "add", "."], cwd=self.root, check=True)
        subprocess.run([*git, "commit", "-qm", "init"], cwd=self.root, check=True)
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.root, capture_output=True, text=True, check=True
        ).stdout.strip()
        self.lock()
        self.assertEqual(self.log_entries()[-1]["head"], head)

    def test_relock_adds_new_test_file(self) -> None:
        self.lock()
        self.write("backend/test/test_b.py", "def test_b(): assert False\n")
        self.lock()
        self.assertIn("backend/test/test_b.py", self.lock_data()["files"])
        self.assertEqual(self.log_entries()[-1]["new_files"], ["backend/test/test_b.py"])

    def test_relock_refuses_when_locked_file_changed(self) -> None:
        self.lock()
        before = self.lock_data()
        self.write("backend/test/test_a.py", "def test_a(): pass\n")
        result = self.run_guard("lock", "--", *FAIL_CMD)
        self.assertEqual(result.returncode, 1)
        self.assertIn("backend/test/test_a.py", result.stdout + result.stderr)
        self.assertEqual(self.lock_data(), before)


class HookPreEditTest(GuardTestCase):
    def test_denies_edit_of_locked_test(self) -> None:
        self.lock()
        path = self.path("backend/test/test_a.py")
        self.assert_denied(self.pre("Edit", {"file_path": path}))
        self.assert_denied(self.pre("Write", {"file_path": path}))
        self.assert_denied(
            self.pre("MultiEdit", {"file_path": self.path("frontend/src/a.test.ts")})
        )
        self.assert_denied(self.pre("NotebookEdit", {"notebook_path": path}))

    def test_denies_edit_of_state_dir(self) -> None:
        self.lock()
        self.assert_denied(
            self.pre("Write", {"file_path": self.path(".claude/state/test-lock.json")})
        )

    def test_allows_new_test_file_and_production_code(self) -> None:
        self.lock()
        self.assert_silent(self.pre("Write", {"file_path": self.path("backend/test/test_new.py")}))
        self.assert_silent(self.pre("Edit", {"file_path": self.path("backend/spider/x.py")}))

    def test_silent_when_not_locked(self) -> None:
        self.assert_silent(self.pre("Edit", {"file_path": self.path("backend/test/test_a.py")}))
        self.assert_silent(self.pre("Bash", {"command": "rm backend/test/test_a.py"}))


class HookPreBashTest(GuardTestCase):
    def test_denies_writes_to_locked_tests(self) -> None:
        self.lock()
        commands = [
            "sed -i '' s/a/b/ backend/test/test_a.py",
            "perl -pi -e 's/a/b/' frontend/src/a.test.ts",
            "echo x > backend/test/test_a.py",
            "echo x >> backend/test/test_a.py",
            "echo x | tee frontend/src/a.test.ts",
            "cd backend && rm test/test_a.py",
            "mv frontend/src/a.test.ts /tmp/",
            "truncate -s 0 backend/test/test_a.py",
            "git checkout -- frontend/src/a.test.ts",
            "git restore backend/test/test_a.py",
            "git reset --hard",
            "git stash",
            "git checkout -- .",
            "python3 .claude/hooks/test_guard.py unlock",
            "python3 .claude/hooks/test_guard.py 'unlock' x",
            "rm .claude/state/test-lock.json",
            "rm -rf .claude",
            "sed -i '' s/deny/allow/ .claude/hooks/test_guard.py",
            "cd backend && rm ./test/test_a.py",
            f"rm {self.root}/backend/test/test_a.py",
        ]
        for command in commands:
            with self.subTest(command=command):
                self.assert_denied(self.pre("Bash", {"command": command}))

    def test_allows_running_and_reading_tests(self) -> None:
        self.lock()
        commands = [
            "uv run --directory backend pytest test/test_a.py 2>&1 | tail",
            "cat backend/test/test_a.py",
            "python3 .claude/hooks/test_guard.py verify",
            "echo x > backend/spider/x.py",
            "echo x > /tmp/state.txt",
            "rm .claude/worktrees/x/backend/spider/x.py",
            "cat <<'EOF' > /tmp/n.md\nsee backend/test/test_a.py\nEOF",
            "echo x > /tmp/a.txt\nls -la .claude",
            "ls src/a.test.ts.bak > /tmp/x/test/test_a.py.log",
        ]
        for command in commands:
            with self.subTest(command=command):
                self.assert_silent(self.pre("Bash", {"command": command}))


class HookStopTest(GuardTestCase):
    def test_blocks_when_locked_test_changed(self) -> None:
        self.lock()
        self.write("backend/test/test_a.py", "def test_a(): pass\n")
        result = self.run_guard("hook-stop", stdin={"stop_hook_active": False})
        self.assertEqual(result.returncode, 0, result.stderr)
        output = json.loads(result.stdout)
        self.assertEqual(output["decision"], "block")
        self.assertIn("backend/test/test_a.py", output["reason"])

    def test_blocks_when_locked_test_deleted(self) -> None:
        self.lock()
        (self.root / "frontend/src/a.test.ts").unlink()
        output = json.loads(self.run_guard("hook-stop", stdin={"stop_hook_active": False}).stdout)
        self.assertEqual(output["decision"], "block")
        self.assertIn("frontend/src/a.test.ts", output["reason"])

    def test_only_warns_when_stop_hook_active(self) -> None:
        self.lock()
        self.write("backend/test/test_a.py", "def test_a(): pass\n")
        output = json.loads(self.run_guard("hook-stop", stdin={"stop_hook_active": True}).stdout)
        self.assertNotIn("decision", output)
        self.assertIn("backend/test/test_a.py", output["systemMessage"])

    def test_silent_when_unchanged_or_not_locked(self) -> None:
        self.assert_silent(self.run_guard("hook-stop", stdin={"stop_hook_active": False}))
        self.lock()
        self.assert_silent(self.run_guard("hook-stop", stdin={"stop_hook_active": False}))


class OldPythonTest(GuardTestCase):
    @unittest.skipUnless(Path("/usr/bin/python3").exists(), "/usr/bin/python3 がない")
    def test_runs_on_system_python(self) -> None:
        # フックの PATH で古い python3（macOS 付属 3.9）が使われてもガードが動くこと
        script = str(self.root / ".claude/hooks/test_guard.py")
        result = subprocess.run(
            ["/usr/bin/python3", script, "verify"], capture_output=True, text=True, cwd=self.root
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class VerifyAndUnlockTest(GuardTestCase):
    def test_verify(self) -> None:
        self.assertEqual(self.run_guard("verify").returncode, 0)
        self.lock()
        self.assertEqual(self.run_guard("verify").returncode, 0)
        self.write("backend/test/test_a.py", "def test_a(): pass\n")
        result = self.run_guard("verify")
        self.assertEqual(result.returncode, 1)
        self.assertIn("backend/test/test_a.py", result.stdout)

    def test_unlock_removes_lock_and_logs_reason(self) -> None:
        self.lock()
        result = self.run_guard("unlock", "期待値が仕様と違っていた")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((self.root / ".claude/state/test-lock.json").exists())
        entry = self.log_entries()[-1]
        self.assertEqual(entry["event"], "unlock")
        self.assertEqual(entry["reason"], "期待値が仕様と違っていた")


if __name__ == "__main__":
    unittest.main()
