#!/bin/bash

here=$(dirname "$0")
if [ -z "$WIN_SIGNING_PASSWORD" ]; then
    echo "password missing"
    exit 1
fi

test -n "$here" -a -d "$here" || exit
cd $here

CERT_FILE=${CERT_FILE:-~/codesigning/cert.pem}
KEY_FILE=${KEY_FILE:-~/codesigning/key.pem}
# What Windows shows as the signed product, in SmartScreen, in the UAC
# prompt and in the file's properties. These said "Electrum" and
# electrum.org, which is upstream, not this project.
SIGN_NAME=${SIGN_NAME:-Electrum-Avian}
SIGN_URL=${SIGN_URL:-https://github.com/AvianNetwork/electrum-avian}
TIMESTAMP_URL=${TIMESTAMP_URL:-http://timestamp.digicert.com/}
if [[ ! -f "$CERT_FILE" || ! -f "$KEY_FILE" ]]; then
    echo "Make sure that $CERT_FILE and $KEY_FILE exist"
    exit 1
fi

if ! which osslsigncode > /dev/null 2>&1; then
    echo "Please install osslsigncode"
    exit 1
fi

set -e

rm -rf signed
mkdir -p signed >/dev/null 2>&1

cd dist
echo "Found $(ls *.exe | wc -w) files to sign."

for f in $(ls *.exe); do
    echo "Signing $f..."
    osslsigncode sign \
        -pass "$WIN_SIGNING_PASSWORD" \
        -h sha256 \
        -certs "$CERT_FILE" \
        -key "$KEY_FILE" \
        -n "$SIGN_NAME" \
        -i "$SIGN_URL" \
        -t "$TIMESTAMP_URL" \
        -in "$f" \
        -out "../signed/$f"
    ls "../signed/$f" -lah
done
