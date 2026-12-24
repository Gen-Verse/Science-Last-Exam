import sys

from phai_eval.sdk import model_outage as _implementation

sys.modules[__name__] = _implementation
