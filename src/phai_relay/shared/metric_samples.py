import sys

from phai_eval.sdk import metric_samples as _implementation

sys.modules[__name__] = _implementation
