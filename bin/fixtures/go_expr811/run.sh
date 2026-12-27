#!/bin/bash
# Install the fixture files into a prepared workspace. Usage: run.sh <workdir>
W=$1; F=$(cd "$(dirname "$0")" && pwd)
cd $W/repo && git checkout -q HEAD -- . && git clean -fdq
cp $F/CHAIN.json $F/problem.md . && cp -r $F/benchmark .
