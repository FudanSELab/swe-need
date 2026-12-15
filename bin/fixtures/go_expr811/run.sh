#!/bin/bash
# server: install the fixture into a prepared workspace and run the checker.  usage: run.sh <workdir> [variant]
W=$1; F=$(cd "$(dirname "$0")" && pwd)
cd $W/repo && git checkout -q HEAD -- . && git clean -fdq
cp $F/CHAIN.json $F/problem.md . && cp -r $F/benchmark .
