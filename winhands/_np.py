"""numpy with one math thread. Its OpenBLAS sets memory aside for every core when it loads (245 MB),
for linear algebra that winhands never does: 10 MB this way. Import it from here, never directly."""
import os

_KEY = "OPENBLAS_NUM_THREADS"
_old = os.environ.get(_KEY)
os.environ[_KEY] = "1"
try:
    import numpy as np
finally:  # the programs that winhands opens inherit the environment: theirs stays as it was
    if _old is None:
        del os.environ[_KEY]
    else:
        os.environ[_KEY] = _old
