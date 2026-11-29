"""Compatibility alias; new imports should use personalization.storage.user_preference."""
import sys
from personalization.storage import user_preference as _module
sys.modules[__name__] = _module
