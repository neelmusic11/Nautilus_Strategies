import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

# BP-004: the v1 mixin subsystem (4 mixins + frozen parity oracles + the shelved
# S2/S7 strategies + their v1-behaviour tests) was retired to ``retired/`` as
# legacy reference. It is intentionally OFF CI — its imports point at the old
# live paths and are no longer resolvable, by design. Never collect it.
collect_ignore = ["retired"]
