"""Compatibility alias; new imports should use service.personalization.profiles.unified_preference_profile."""
import sys
from service.personalization.profiles import unified_preference_profile as _module
sys.modules[__name__] = _module
