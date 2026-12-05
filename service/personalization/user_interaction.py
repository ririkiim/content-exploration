"""Compatibility alias; new imports should use service.personalization.storage.user_interaction."""
import sys
from service.personalization.storage import user_interaction as _module
sys.modules[__name__] = _module
