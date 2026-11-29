"""Compatibility alias; new imports should use personalization.features.preference_feature_mapping."""
import sys
from personalization.features import preference_feature_mapping as _module
sys.modules[__name__] = _module
