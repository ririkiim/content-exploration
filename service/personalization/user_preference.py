"""Compatibility alias; new imports should use service.personalization.storage.user_preference."""
import sys
from service.personalization.storage import user_preference as _module
sys.modules[__name__] = _module
