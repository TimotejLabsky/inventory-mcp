"""Token file handling of the bootstrap script; the browser flow is faked."""

from __future__ import annotations

import importlib.util
import stat
from pathlib import Path
from types import ModuleType

import pytest

from inventory_mcp.gmail.client import load_tokens

SCRIPT = Path(__file__).parent.parent / "scripts" / "oauth_bootstrap.py"


@pytest.fixture
def script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("oauth_bootstrap", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_accounts_are_merged_privately_and_silently(
    script: ModuleType,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert script.SCOPES == ["https://www.googleapis.com/auth/gmail.readonly"]
    output = tmp_path / "new" / "tokens.json"
    signed_in = iter(
        (email, {"refresh_token": f"s3cret-{i}"})
        for i, email in enumerate(["a@example.com", "b@example.com", "a@example.com"])
    )
    answers = iter(["y", "n", ""])
    monkeypatch.setattr(script, "authorize", lambda _: next(signed_in))
    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    args = ["--client-secret", "unused.json", "--output", str(output)]

    assert script.main(args) == 0
    output.chmod(0o644)  # a careless copy is tightened again
    assert script.main(args) == 0

    tokens = load_tokens(output)
    assert {email: info["refresh_token"] for email, info in tokens.items()} == {
        "a@example.com": "s3cret-2",
        "b@example.com": "s3cret-1",
    }
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    captured = capsys.readouterr()
    assert "s3cret" not in captured.out + captured.err


def test_corrupt_file_is_not_overwritten(script: ModuleType, tmp_path: Path) -> None:
    output = tmp_path / "tokens.json"
    output.write_text("{broken")
    assert script.main(["--client-secret", "unused.json", "--output", str(output)]) == 1
    assert output.read_text() == "{broken"
