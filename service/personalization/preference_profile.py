"""Compatibility alias; new imports should use service.personalization.profiles.preference_profile."""
import sys
from service.personalization.profiles import preference_profile as _module
sys.modules[__name__] = _module
