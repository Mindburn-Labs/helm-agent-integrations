from helm_worker_runtime import serve_worker

from .engine import run
from .models import DIALECTS

serve_worker("helm-worker", tuple(DIALECTS), run, settles=True)
