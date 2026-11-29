"""Compatibility alias; new imports should use personalization.profiles.interaction_to_preference."""
import sys
from personalization.profiles import interaction_to_preference as _module
sys.modules[__name__] = _module
