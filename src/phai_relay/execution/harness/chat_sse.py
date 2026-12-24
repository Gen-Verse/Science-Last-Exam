import sys

from phai_eval.sdk import chat_sse as _implementation

sys.modules[__name__] = _implementation
