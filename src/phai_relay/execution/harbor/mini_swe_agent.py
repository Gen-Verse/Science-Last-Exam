import sys

from phai_eval.sdk import mini_swe_pins as _implementation

sys.modules[__name__] = _implementation
