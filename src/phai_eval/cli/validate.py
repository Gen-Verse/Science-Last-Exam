import json
from pathlib import Path

from phai_eval.cli.plan import load_local
from phai_eval.contracts.config.config_overrides import emit_parameter_warnings
from phai_eval.contracts.config.credentials import Credentials
from phai_eval.contracts.config.validation import check_local_benchmark
from phai_eval.relay.credentials import CredentialAndRedactionSource


def validate(args):
    credentials = Credentials(args.env_file, default_file=True)
    credentials.check()
    source = CredentialAndRedactionSource(credentials)
    try:
        config, _ = load_local(Path(args.file).resolve(), args.set, source)
        warnings = emit_parameter_warnings(config)
        check_local_benchmark(config)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ValueError(source.redact(str(exc))) from None
    result = {
        "valid": True,
        "config": source.redact_json(config),
        "warnings": source.redact_json(warnings),
        "deferred": [],
    }
    print(json.dumps(result, indent=2))
    return 0
