#!/bin/sh
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Elena Viter
#
# Keyring interop with a real Secret Service, in a throwaway session bus and
# keyring that exist only while this script runs: the Python caller writes,
# the Go caller reads, replaces and removes, the Python caller checks, then
# the keyring is locked and the Go caller must refuse at once.
#
# usage: live_keyring.sh <python with the caller on PYTHONPATH> <go test binary> <empty directory>
# The directory holds the throwaway keyring; remove it afterwards.
set -eu
python=$1
gotest=$2
scratch=$3
export HOME="$scratch" XDG_DATA_HOME="$scratch/data" XDG_RUNTIME_DIR="$scratch/run"
mkdir -p "$XDG_DATA_HOME" "$XDG_RUNTIME_DIR"
chmod 700 "$XDG_RUNTIME_DIR"
exec dbus-run-session -- sh -eu -c '
  python=$1; gotest=$2
  # A new keyring, unlocked with a throwaway passphrase for this run only.
  printf "throwaway" | gnome-keyring-daemon --replace --unlock --components=secrets >/dev/null
  sleep 1
  "$python" - <<PY
from connection_hub.caller.credentials import NativeCredentialStore
NativeCredentialStore(platform_name="Linux").put("a" * 32, "Bearer py-written-value")
print("python wrote")
PY
  CONNECTION_HUB_GO_LIVE_KEYRING_STEP=read-write "$gotest" -test.run LiveSecretService -test.v -test.count=1
  "$python" - <<PY
from connection_hub.caller.credentials import NativeCredentialStore
store = NativeCredentialStore(platform_name="Linux")
assert store.get("b" * 32) == "go-written-value", "Python did not read the Go item"
assert store.get("a" * 32) is None, "the Go remove did not take"
import secretstorage
connection = secretstorage.dbus_init()
secretstorage.get_default_collection(connection).lock()
print("python read the Go item and locked the keyring")
PY
  CONNECTION_HUB_GO_LIVE_KEYRING_STEP=locked timeout 30 "$gotest" -test.run LiveSecretService -test.v -test.count=1
' sh "$python" "$gotest"
