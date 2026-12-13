#!/bin/sh
# Select the process role of the single accelerator image.
#
#   (no argument)  ACCELERATOR_ROLE=worker runs the queue worker; anything else serves HTTP
#                  exactly as before (role "all": HTTP plus in-process workers)
#   api            HTTP only; queued runs and jobs are left to worker replicas
#   worker         claims and executes queued runs and generation jobs; no HTTP listener
#   migrate        applies the PostgreSQL schema migrations, then exits
#   <command>      anything else is executed as given (for example "tool gc --dry-run")
#
# Behind a TLS-terminating ingress set FORWARDED_ALLOW_IPS (read by uvicorn) so the
# original scheme and client address are honoured.
set -eu

serve() {
    exec uvicorn accelerator.api:app --host 0.0.0.0 --port "${PORT:-8050}"
}

if [ "$#" -eq 0 ]; then
    if [ "${ACCELERATOR_ROLE:-all}" = "worker" ]; then
        exec tool worker
    fi
    serve
fi

case "$1" in
    api)
        export ACCELERATOR_ROLE=api
        serve
        ;;
    worker)
        export ACCELERATOR_ROLE=worker
        shift
        exec tool worker "$@"
        ;;
    migrate)
        exec tool db migrate
        ;;
    *)
        exec "$@"
        ;;
esac