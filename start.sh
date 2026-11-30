#!/bin/sh
cd "$(dirname "$0")/app" && exec python3 brickmon.py "$@"
