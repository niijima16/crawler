"""テスト改変ガード（lean-implement の TDD 用）。標準ライブラリのみ。

lock -- <テストコマンド...>  コマンドが失敗（red）したら、テストファイルを固定して証跡を記録する
unlock [理由]                固定を外す（人が実行する。エージェントの Bash からは拒否される）
verify                       固定後にテストが変わっていないか確認する（ずれがあれば終了コード 1）
hook-pre / hook-stop         Claude Code の PreToolUse / Stop フック（stdin に JSON）
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / ".claude" / "state"
LOCK = STATE / "test-lock.json"
LOG = STATE / "red-log.jsonl"
SUMMARY_PATTERN = re.compile(r"FAILED|ERROR|Error|failed|✗|×")
WRITE_TO = (
    r"(sed\s+(-\S+\s+)*-i|perl\s+-\S*i|>>?\s*|tee\s+(-\S+\s+)*"
    r"|\brm\s|\bmv\s|\btruncate\s|git\s+(checkout|restore|rm|mv)\s)"
)
DENY_MESSAGE = (
    "テストは固定中です（red 確認後）。テストを書き換えずに実装で通してください。"
    "テストを直す必要があるなら、作業を止めて人に unlock を依頼してください。"
)
ALWAYS_DENIED = re.compile(
    r"git\s+reset\s+--hard|git\s+stash|git\s+(checkout|restore)\s+(--\s+)?\.(\s|$)|test_guard\.py\W+unlock"
)


def test_files() -> list[str]:
    paths = [p for p in (ROOT / "backend" / "test").rglob("*") if "__pycache__" not in p.parts]
    for pattern in ("*.test.ts", "*.test.tsx"):
        paths += [p for p in (ROOT / "frontend").rglob(pattern) if "node_modules" not in p.parts]
    return sorted(p.relative_to(ROOT).as_posix() for p in paths if p.is_file())


def digest(rel: str) -> str | None:
    path = ROOT / rel
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def load_lock() -> dict[str, Any] | None:
    return json.loads(LOCK.read_text()) if LOCK.exists() else None


def changed(lock: dict[str, Any]) -> list[str]:
    return [rel for rel, sha in lock["files"].items() if digest(rel) != sha]


def now() -> str:
    # macOS 付属の python3（3.9）でも動かすため datetime.UTC（3.11+）は使わない
    return datetime.now(timezone.utc).isoformat()  # noqa: UP017


def head() -> str | None:
    result = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def append_log(entry: dict[str, Any]) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    with LOG.open("a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def cmd_lock(cmd: list[str]) -> int:
    lock = load_lock()
    if lock and (diff := changed(lock)):
        print(
            "固定済みのテストが変わっているため固定できません:\n" + "\n".join(diff), file=sys.stderr
        )
        return 1
    result = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    if result.returncode == 0:
        print("テストが通りました（red ではありません）。固定しません。", file=sys.stderr)
        return 1
    lines = (result.stdout + result.stderr).splitlines()
    summary = [line for line in lines if SUMMARY_PATTERN.search(line)][:30] or lines[-20:]
    old = lock["files"] if lock else {}
    files = {rel: digest(rel) for rel in test_files()}
    files.update(old)
    at, sha = now(), head()
    STATE.mkdir(parents=True, exist_ok=True)
    LOCK.write_text(json.dumps({"locked_at": at, "head": sha, "files": files}, indent=2))
    new_files = [rel for rel in files if rel not in old]
    append_log(
        {
            "event": "lock",
            "at": at,
            "head": sha,
            "cmd": cmd,
            "exit_code": result.returncode,
            "summary": summary,
            "new_files": new_files,
        }
    )
    print(
        f"red を確認し、{len(files)} 件のテストファイルを固定しました（新規 {len(new_files)} 件）。"
    )
    return 0


def cmd_unlock(reason: str) -> int:
    LOCK.unlink(missing_ok=True)
    append_log({"event": "unlock", "at": now(), "head": head(), "reason": reason})
    print("テストの固定を外しました。")
    return 0


def cmd_verify() -> int:
    lock = load_lock()
    if not lock:
        print("固定されていません。")
        return 0
    diff = changed(lock)
    if diff:
        print("固定後に変わったテスト:\n" + "\n".join(diff))
        return 1
    print(f"固定中の {len(lock['files'])} 件はすべて変わっていません。")
    return 0


def deny(reason: str) -> None:
    output = {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }
    print(json.dumps({"hookSpecificOutput": output}, ensure_ascii=False))


def cmd_hook_pre(event: dict[str, Any]) -> int:
    lock = load_lock()
    if not lock:
        return 0
    tool_input = event.get("tool_input", {})
    if event.get("tool_name") == "Bash":
        command = tool_input.get("command", "")
        # 固定パスそのものと、先頭ディレクトリを落とした形（cd backend 後の test/... など）。
        # ガード自身と状態（.claude/hooks・.claude/state・.claude ごと）への書き込みも止める
        files = list(lock["files"])
        targets = [
            *(re.escape(t) for t in [".claude/state", ".claude/hooks", *files]),
            *(re.escape(rel.split("/", 1)[1]) for rel in files),
            r"\.claude/?(\s|$)",
        ]
        # 書き込みと対象は同じ行・同じコマンドの中で、対象は前後がパスの続きでないこと
        if ALWAYS_DENIED.search(command) or any(
            re.search(WRITE_TO + r"[^|;&\n]*(?<![\w.-])(?:" + target + r")(?![\w.-])", command)
            for target in targets
        ):
            deny(DENY_MESSAGE)
        return 0
    path = tool_input.get("file_path") or tool_input.get("notebook_path")
    if not path:
        return 0
    try:
        rel = Path(path).resolve().relative_to(ROOT).as_posix()
    except ValueError:
        return 0
    if rel in lock["files"] or rel.startswith(".claude/state/"):
        deny(f"{rel}: {DENY_MESSAGE}")
    return 0


def cmd_hook_stop(event: dict[str, Any]) -> int:
    lock = load_lock()
    if not lock:
        return 0
    diff = changed(lock)
    if not diff:
        return 0
    message = "固定中のテストが変わっています: " + ", ".join(diff)
    if event.get("stop_hook_active"):
        print(json.dumps({"systemMessage": message}, ensure_ascii=False))
    else:
        reason = message + "。元に戻せないなら、作業を止めて人に報告し、unlock を依頼してください。"
        print(json.dumps({"decision": "block", "reason": reason}, ensure_ascii=False))
    return 0


def main(argv: list[str]) -> int:
    sub = argv[0] if argv else ""
    if sub == "lock" and argv[1:2] == ["--"] and len(argv) > 2:
        return cmd_lock(argv[2:])
    if sub == "unlock":
        return cmd_unlock(" ".join(argv[1:]))
    if sub == "verify":
        return cmd_verify()
    if sub in ("hook-pre", "hook-stop"):
        event = json.loads(sys.stdin.read() or "{}")
        return cmd_hook_pre(event) if sub == "hook-pre" else cmd_hook_stop(event)
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
