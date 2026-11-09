import sys
from pathlib import Path

# Tests must exercise this checkout, not a device_library installed into
# site-packages by a coordinator deployment. `python -m pytest` only puts the
# current directory on sys.path, so running from anywhere else would silently
# import the installed package.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
