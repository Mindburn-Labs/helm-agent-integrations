import os
from functools import partial

from helm_worker_runtime import serve_worker

from .engine import run
from .models import DIALECTS, effort_setting

engine = partial(run, effort=effort_setting(os.environ))
serve_worker("helm-worker", tuple(DIALECTS), engine, settles=True)
