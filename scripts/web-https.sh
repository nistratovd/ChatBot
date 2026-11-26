#!/usr/bin/env bash
set -euo pipefail
umask 077
cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

venv=${WEB_VENV:-.venv-web}
case "${1:-deploy}" in
  deploy|setup)
    if [[ ! -x "$venv/bin/python" ]]; then
      python3 -m venv "$venv"
    fi
    "$venv/bin/python" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 12) else "Python 3.12 or newer is required")'
    "$venv/bin/python" -m pip --disable-pip-version-check install pip==26.3
    "$venv/bin/python" -m pip --disable-pip-version-check install --require-hashes -r requirements-web.txt
    "$venv/bin/python" -m pip --disable-pip-version-check check
    ;;
  serve) ;;
  *) printf '%s\n' 'Usage: scripts/web-https.sh [deploy|setup|serve]' >&2; exit 2 ;;
esac

exec "$venv/bin/python" -m app.web.deploy "${1:-deploy}"
