"""screend: HDMI capture screen reader for DOS PCs."""
import os

# The recogniser's matrices are tiny. numpy's BLAS thread pool (about one thread per core) spins on them and used
# ~15 cores while text changed. This must be set before numpy is first imported, so it lives here.
for _var in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    os.environ.setdefault(_var, "1")

__version__ = "0.1.0"
