import sys

from phai_eval.sdk import harness_version as _implementation

sys.modules[__name__] = _implementation
