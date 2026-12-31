import contextlib
import io
import json

from phai_eval import cli

FORBIDDEN = ("nomad", "nexus", "rjob", "cluster", "phai relay", "--client-config")


def invoke(main, *args):
    with (
        contextlib.redirect_stdout(io.StringIO()) as out,
        contextlib.redirect_stderr(io.StringIO()) as err,
    ):
        code = main(list(args))
    return code, out.getvalue(), err.getvalue()


def test_reject_remote_inputs(tmp_path):
    path = tmp_path / "remote.phai"
    for section, key in (
        ("benchmark", "address"),
        ("benchmark", "path"),
        ("harness", "address"),
        ("recipe", "address"),
    ):
        path.write_text(f'[{section}]\n{key}="phai://demo/name/benchmark/test@1"\n')
        code, out, err = invoke(cli.main, "--json", "validate", str(path))
        assert code == 2 and not out
        assert "local paths" in json.loads(err)["error"]
