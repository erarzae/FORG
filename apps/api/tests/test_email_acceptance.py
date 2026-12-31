"""The acceptance suite for the synthetic task "add an email validator".

The agent never sees ``acceptance/email.js``. It judges what the agent wrote, because tests
that the agent wrote for its own code once passed although two kinds of dots were wrong.
"""

from pathlib import Path
import shutil
import subprocess

import pytest

from forg_api.agent import prompts
from forg_api.execution import agent_runtime, sprite_agent

SUITE = Path(__file__).with_name("acceptance") / "email.js"
RULES = {
    "invalid type": 'if (typeof value !== "string") return false;',
    "total length": "if (value.length > 254) return false;",
    "malformed address": 'const parts = value.split("@"); if (parts.length !== 2) return false;',
    "local length": "if (parts[0].length > 64) return false;",
    "local dots": 'if (parts[0].split(".").some((item) => item === "")) return false;',
    "local characters": "if (!/^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+$/.test(parts[0])) return false;",
    "missing TLD": 'const labels = parts[1].split("."); if (labels.length < 2) return false;',
    "last label": "if (!/^[A-Za-z]{2,}$/.test(labels.at(-1))) return false;",
    "labels": "return labels.every((item) => item.length <= 63 && "
    "/^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?$/.test(item));",
}
# What the agent wrote in a real Sprite on 30 December 2026. Its own seven tests passed.
WRITTEN = (
    "const re = /^[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    "(?:\\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)*\\.[a-zA-Z]{2,}$/;\n"
    'return typeof value === "string" && value.length <= 254 && re.test(value);'
)


def judge(folder: Path, body: str) -> tuple[int, str]:
    (folder / "email.js").write_text(
        f"exports.isValidEmail = function (value) {{\n{body}\n}};\n"
    )
    done = subprocess.run(
        [shutil.which("node") or "node", str(SUITE), str(folder / "email.js")],
        capture_output=True, text=True, timeout=60,
    )
    assert done.stderr == ""
    return done.returncode, done.stdout


needs_node = pytest.mark.skipif(not shutil.which("node"), reason="Needs Node.js.")


@needs_node
def test_a_correct_validator_passes(tmp_path: Path) -> None:
    code, output = judge(tmp_path, "\n".join(RULES.values()))
    assert (code, output.count("->")) == (0, 0), output


@needs_node
@pytest.mark.parametrize(
    ("missing", "group"),
    [
        ("total length", "length limit"),
        ("local length", "length limit"),
        ("local dots", "misplaced or consecutive dots"),
        ("local characters", "malformed address"),
        ("last label", "missing TLD"),
    ],
)
def test_every_missing_rule_is_noticed(tmp_path: Path, missing: str, group: str) -> None:
    code, output = judge(
        tmp_path, "\n".join(rule for name, rule in RULES.items() if name != missing)
    )
    assert code == 1 and f"{group}:" in output, output


@needs_node
@pytest.mark.parametrize("body", ["return true;", "return false;", "return value.includes('@');"])
def test_a_shortcut_does_not_pass(tmp_path: Path, body: str) -> None:
    assert judge(tmp_path, body)[0] == 1


@needs_node
def test_it_finds_what_the_agents_own_tests_missed(tmp_path: Path) -> None:
    code, output = judge(tmp_path, WRITTEN)
    assert code == 1
    for address in (".user@example.com", "user.@example.com", "us..er@example.com"):
        assert f'"{address}" -> true' in output


def test_the_general_agent_knows_nothing_about_this_task() -> None:
    known = [
        prompts.AGENT_SYSTEM_INSTRUCTIONS,
        prompts.CODING_SYSTEM_INSTRUCTIONS,
        prompts.PLANNING_SYSTEM_INSTRUCTIONS,
        Path(agent_runtime.__file__).read_text(),
        Path(sprite_agent.__file__).read_text(),
    ]
    for text in known:
        for word in ("email", "e-mail", "mailbox", "tld", "top-level domain"):
            assert word not in text.lower()
