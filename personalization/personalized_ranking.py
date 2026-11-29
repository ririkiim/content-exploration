"""Compatibility alias; new imports should use personalization.ranking.personalized_ranking."""
import sys
from personalization.ranking import personalized_ranking as _module
sys.modules[__name__] = _module
