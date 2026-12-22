import sys

if sys.version_info < (3, 11):
    sys.exit('cuenca-dashboard requires Python 3.11 or later')

from cuenca_dashboard.cli import main  # noqa: E402

main()
