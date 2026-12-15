#!/bin/sh
checkout=$(CDPATH= cd -- "${0%/*}/../../../.." && pwd -P) || exit
export PYTHONPATH="$checkout${PYTHONPATH:+:$PYTHONPATH}"
exec "${MEIVA_PYTHON_EXECUTABLE:?Meiva interpreter path is required}" -P "$@"
