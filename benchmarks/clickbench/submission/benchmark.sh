#!/bin/bash
set -eu
export PGVERSION=18
export BENCH_DOWNLOAD_SCRIPT=download-hits-tsv
exec ../lib/benchmark-common.sh
