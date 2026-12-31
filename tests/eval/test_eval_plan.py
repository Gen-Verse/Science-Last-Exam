from pathlib import Path

import pytest

from phai_eval import cli
from phai_eval.cli.plan import prepare
from phai_eval.contracts.models.model_capabilities import capability_warnings
from phai_eval.relay.credentials import CredentialAndRedactionSource

PACKAGES = ("codex-cli", "codex-gui", "claude-code", "claude-code-gui")


@pytest.mark.parametrize("package", PACKAGES)
@pytest.mark.parametrize("command", ["self-check", "run"])
@pytest.mark.parametrize("explicit", [False, True])
def test_judge_keeps_chat_provider(tmp_path, package, command, explicit):
    root = Path(__file__).resolve().parents[2] / "harnesses" / package
    (tmp_path / "solution").mkdir()
    (tmp_path / "task.toml").touch()
    (tmp_path / "instruction.md").touch()
    (tmp_path / "phai-benchmark.toml").write_text('[roles]\nrequired=["agent","judge"]')
    recipe = tmp_path / "demo.phai"
    text = f'[benchmark]\npath="."\n[harness]\npath="{root.as_posix()}"\n'
    if package.startswith("codex") and explicit:
        text += '[harness.kwargs]\nupstream_api="responses"\n'
    if command == "run":
        text += '[models.agent]\nname="agent"\nbase_url="http://localhost"\n'
    text += '[models.judge]\nname="judge"\nbase_url="http://localhost/v1"\n'
    if explicit:
        text += 'provider="openai-chat"\n'
    recipe.write_text(text)
    args = cli.parser().parse_args([command, str(recipe)])
    plans = prepare(args, CredentialAndRedactionSource())
    if command == "run":
        assert set(plans) == {None}
    else:
        assert set(plans) == ({"empty"} if package.endswith("-gui") else {"reference", "empty"})
    for plan in plans.values():
        models = plan["models"]
        assert models["judge"].get("provider", "openai-chat") == "openai-chat"
        assert not any("role judge" in message for message in capability_warnings(plan))
        if command == "run":
            expected = "openai-responses" if package.startswith("codex") else "anthropic-messages"
            assert models["agent"]["provider"] == expected
        else:
            assert set(models) == {"judge"}
