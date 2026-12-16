"""Return the same named-worker model suggestions used by installation."""

import sys

from deployment import environment
from kanban import emit, hermes_home
from model_choices import worker_catalog


if __name__ == "__main__":
    home = hermes_home()
    emit(worker_catalog(home, sys.argv[1], environment(home.parent, home=home)))
