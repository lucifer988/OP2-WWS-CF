#!/usr/bin/env bash
# Reproduce a rollback health check running under a nonzero EXIT trap.
# shellcheck disable=SC2317 # EXIT invokes check_trap, then healthy calls the test doubles.
set -euo pipefail
source lib/service.sh
D=$1
CUR=$D/current
direct_mode() { return 0; }
service_action() { [[ $1 == active ]]; }
guard() { [[ $1 == status ]]; }
value() { echo client; }
curl() { printf '%s' "$reply"; }
check_trap() {
    trap - EXIT
    local reply=200
    if ! healthy; then exit 41; fi
    reply=503
    if healthy; then exit 42; fi
    exit 0
}
trap check_trap EXIT
exit 1
