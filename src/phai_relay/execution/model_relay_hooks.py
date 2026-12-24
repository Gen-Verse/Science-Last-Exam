import sys

from phai_eval.sdk import hooks as _implementation

sys.modules[__name__] = _implementation
