import sys

from phai_eval.sdk import primitives as _implementation

sys.modules[__name__] = _implementation
