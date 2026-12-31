import sys

from phai_eval.sdk import atomic as _implementation

sys.modules[__name__] = _implementation
