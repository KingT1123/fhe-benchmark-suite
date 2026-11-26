#!/usr/bin/env bash
# run_demo_docker.sh -- builds and runs seckey_encrypt_demo.cpp in helib-env and
# records its output in examples/demo_output.txt (read by
# make_helib_pilot_tables.py). No sudo; about 1 minute.
set -euo pipefail
cd "$(dirname "$0")/.."
EXP="$(cd .. && pwd)"
docker run --rm -u "$(id -u):$(id -g)" -v "$EXP":/work -w /tmp helib-env bash -c '
  g++ -std=c++17 -O2 /work/helib/examples/seckey_encrypt_demo.cpp -o demo -L/usr/local/lib -lhelib -lntl -lgmp -pthread
  ./demo' > examples/demo_output.txt
cat examples/demo_output.txt
