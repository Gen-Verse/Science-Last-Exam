import sys

from phai_eval.sdk import exchanges as _implementation

sys.modules[__name__] = _implementation
