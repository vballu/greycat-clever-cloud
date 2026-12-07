#!/usr/bin/env bash
# The single reader of switches for the shell scripts, to be included with `source`.
# `switch NAME`: true if the environment variable NAME is 1, false if it is empty, absent or 0.
# Any other value stops the script (code 2) with the setting's name: GC_WARM_UP=yes does not silently pass for
# "not requested". The same rule as `common.switch` for the Python tools.
switch() {
  local value="${!1:-}"
  case "$value" in
    1) return 0 ;;
    ""|0) return 1 ;;
    *) echo "$1 is a switch: 1 to turn it on, empty to leave it off. Got '$value'" >&2
       exit 2 ;;
  esac
}
