import os
import sys

# `python -m recheck`와 `python /경로/recheck/__main__.py` 둘 다 동작하게 한다.
if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from recheck.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
