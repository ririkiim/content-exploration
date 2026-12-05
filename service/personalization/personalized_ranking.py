"""Compatibility alias; new imports should use service.personalization.ranking.personalized_ranking."""
import sys
from service.personalization.ranking import personalized_ranking as _module
sys.modules[__name__] = _module
