#!/bin/sh
# The packaged binary must start: imports that only the tests' library
# resolves (like `weekly`) crash it before it does anything.
set -eu
"$1" --help >/dev/null
