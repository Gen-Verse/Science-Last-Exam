import sys

from phai_eval.sdk import chat_stream as _implementation

sys.modules[__name__] = _implementation
