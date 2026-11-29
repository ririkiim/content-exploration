"""Compatibility alias; new imports should use personalization.profiles.preference_profile."""
import sys
from personalization.profiles import preference_profile as _module
sys.modules[__name__] = _module
