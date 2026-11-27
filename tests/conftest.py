import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# Keep tests hermetic: never talk to a real key/config.
os.environ.pop("SQUAWK_API_KEY", None)
os.environ.pop("SQUAWK_DISABLED_SOURCES", None)
