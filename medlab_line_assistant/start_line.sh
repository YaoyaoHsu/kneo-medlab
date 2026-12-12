#!/bin/sh
# Start on the board's serial console. A leading newline isolates each marker
# from the interactive shell's prompt and bracketed-paste control characters.
tag=$1
printf '\n%s BOOT shell\n' "$tag"
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 python3 -u "${0%/*}/board_assistant.py" "$@"
status=$?
printf '\n%s EXIT %d\n' "$tag" "$status"
exit "$status"
