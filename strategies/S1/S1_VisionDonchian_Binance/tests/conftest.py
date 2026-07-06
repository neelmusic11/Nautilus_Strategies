import os
import sys

# Make the strategy module importable by its runner name (the live runner adds
# the strategy directory to sys.path; mirror that for tests).
_STRAT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _STRAT_DIR not in sys.path:
    sys.path.insert(0, _STRAT_DIR)
