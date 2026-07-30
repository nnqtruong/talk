"""Provider invocation guarantees (#9 and the epic's no-API-token rule).

These assert the *constructed argv and environment*, not observed behavior on a
developer machine whose config happens to be clean - a user's global allowlist
or MCP server must not be able to widen a duet run, and a stray API key must
not be able to switch billing off the subscription."""

import os
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import duet


def claude_speaker() -> duet.Speaker:
    return duet.Speaker("Fable", "claude", "claude", "some-model", "persona", "high")


def codex_speaker() -> duet.Speaker:
    spk = duet.Speaker("Sol", "codex", "codex", "", "persona", "")
    spk.resolve = lambda: "/fake/codex"  # type: ignore[method-assign]
    return spk


class ClaudeIsolation(unittest.TestCase):
    REQUIRED_PAIRS = [
        ("--tools", duet.READ_ONLY_TOOLS),
        ("--allowedTools", duet.READ_ONLY_TOOLS),
        ("--setting-sources", ""),
    ]
    REQUIRED_FLAGS = ["--strict-mcp-config", "--no-session-persistence"]
    DENIED = ["Write", "Edit", "NotebookEdit", "Bash", "WebFetch", "WebSearch", "Task"]

    def assert_isolated(self, argv: list[str]) -> None:
        for flag, value in self.REQUIRED_PAIRS:
            self.assertIn(flag, argv, f"missing {flag}")
            self.assertEqual(argv[argv.index(flag) + 1], value, f"wrong value for {flag}")
        for flag in self.REQUIRED_FLAGS:
            self.assertIn(flag, argv, f"missing {flag}")
        deny = argv[argv.index("--disallowedTools") + 1]
        for tool in self.DENIED:
            self.assertIn(tool, deny, f"{tool} not denied")

    def test_streaming_argv_is_isolated(self):
        spk = claude_speaker()
        spk.resolve = lambda: "/fake/claude"  # type: ignore[method-assign]
        self.assert_isolated(spk.stream_command(cwd=Path("/tmp")))

    def test_print_argv_is_isolated(self):
        spk = claude_speaker()
        spk.resolve = lambda: "/fake/claude"  # type: ignore[method-assign]
        argv, _stdin, _out = spk.command("prompt", cwd=Path("/tmp"), scratch=Path("/tmp"))
        self.assert_isolated(argv)

    def test_missing_isolation_flags_fails_closed_on_unknown_binary(self):
        # A binary whose --help cannot be read reports every flag missing:
        # the caller must refuse to run, not run weaker.
        missing = duet.missing_isolation_flags("/nonexistent/claude-binary")
        self.assertEqual(sorted(missing), sorted(duet.CLAUDE_ISOLATION_FLAGS))


class CodexReadOnly(unittest.TestCase):
    def test_codex_argv_keeps_read_only_sandbox(self):
        for argv in (
            codex_speaker().stream_command(cwd=Path("/tmp")),
            codex_speaker().command("p", cwd=Path("/tmp"), scratch=Path("/tmp"))[0],
        ):
            self.assertIn("--sandbox", argv)
            self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")


class SubscriptionOnlyEnvironment(unittest.TestCase):
    """The epic's core guarantee: both CLIs run on logged-in subscriptions.
    No API key variable may reach a child process."""

    def test_api_keys_are_stripped(self):
        saved = {k: os.environ.get(k) for k in duet.API_KEY_ENV_VARS}
        try:
            for key in duet.API_KEY_ENV_VARS:
                os.environ[key] = "sk-test-should-never-leak"
            env = duet.subscription_env()
            for key in duet.API_KEY_ENV_VARS:
                self.assertNotIn(key, env, f"{key} leaked into the child environment")
            self.assertEqual(env.get("NO_COLOR"), "1")
        finally:
            for key, value in saved.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value

    def test_known_key_names_are_covered(self):
        for expected in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY"):
            self.assertIn(expected, duet.API_KEY_ENV_VARS)


if __name__ == "__main__":
    unittest.main()
