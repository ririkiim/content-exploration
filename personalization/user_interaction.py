"""Compatibility alias; new imports should use personalization.storage.user_interaction."""
import sys
from personalization.storage import user_interaction as _module
sys.modules[__name__] = _module
