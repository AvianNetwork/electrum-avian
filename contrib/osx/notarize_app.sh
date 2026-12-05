#!/usr/bin/env bash
# from https://github.com/metabrainz/picard/blob/e1354632d2db305b7a7624282701d34d73afa225/scripts/package/macos-notarize-app.sh


if [ -z "$1" ]; then
    echo "Specify app bundle as first parameter"
    exit 1
fi

# Two ways to authenticate to notarytool. An App Store Connect API key is
# preferred: it is a file plus two identifiers, with no Apple ID password and
# nothing that two-factor auth can interrupt, so it works unattended.
# APPLE_ID_PASSWORD, if used, must be an app-specific password.
NOTARY_AUTH=()
if [ -n "$APPLE_API_KEY" ]; then
    if [ -z "$APPLE_API_KEY_ID" ] || [ -z "$APPLE_API_ISSUER" ]; then
        echo "APPLE_API_KEY is set, so APPLE_API_KEY_ID and APPLE_API_ISSUER must be too."
        echo "  APPLE_API_KEY:    path to the AuthKey_XXXXXXXX.p8 file"
        echo "  APPLE_API_KEY_ID: the XXXXXXXX part of that filename"
        echo "  APPLE_API_ISSUER: the issuer UUID from App Store Connect"
        exit 1
    fi
    if [ ! -f "$APPLE_API_KEY" ]; then
        echo "No such API key file: $APPLE_API_KEY"
        exit 1
    fi
    NOTARY_AUTH=(--key "$APPLE_API_KEY"
                 --key-id "$APPLE_API_KEY_ID"
                 --issuer "$APPLE_API_ISSUER")
elif [ -n "$APPLE_ID_USER" ] && [ -n "$APPLE_ID_PASSWORD" ] && [ -n "$APPLE_TEAM_ID" ]; then
    NOTARY_AUTH=(--apple-id "$APPLE_ID_USER"
                 --password "$APPLE_ID_PASSWORD"
                 --team-id "$APPLE_TEAM_ID")
else
    echo "Set either an API key (APPLE_API_KEY, APPLE_API_KEY_ID, APPLE_API_ISSUER)"
    echo "or an Apple ID (APPLE_ID_USER, APPLE_ID_PASSWORD, APPLE_TEAM_ID)."
    exit 1
fi

APP_BUNDLE=$(basename "$1")
APP_BUNDLE_DIR=$(dirname "$1")

cd "$APP_BUNDLE_DIR" || exit 1

# Package app for submission
echo "Generating ZIP archive ${APP_BUNDLE}.zip..."
ditto -c -k --rsrc --keepParent "$APP_BUNDLE" "${APP_BUNDLE}.zip"

# Submit for notarization
echo "Submitting $APP_BUNDLE for notarization..."
RESULT=$(xcrun notarytool submit \
    "${NOTARY_AUTH[@]}" \
    --output-format json \
    --wait \
    --timeout 30m \
    "${APP_BUNDLE}.zip"
)

if [ $? -ne 0 ]; then
    echo "Submitting $APP_BUNDLE failed:"
    echo "$RESULT"
    exit 1
fi

# was parsed out of a plist with xpath, whose behaviour differs across macOS
# releases and which silently yields nothing when it changes
STATUS=$(echo "$RESULT" | python3 -c \
    'import json,sys; print(json.load(sys.stdin).get("status",""))' 2>/dev/null)
SUBMISSION_ID=$(echo "$RESULT" | python3 -c \
    'import json,sys; print(json.load(sys.stdin).get("id",""))' 2>/dev/null)

if [ "$STATUS" = "Accepted" ]; then
    echo "Notarization of $APP_BUNDLE succeeded!"
else
    echo "Notarization of $APP_BUNDLE failed:"
    echo "$RESULT"
    # the submission log says *why*; without it the message above rarely does
    if [ -n "$SUBMISSION_ID" ]; then
        echo "--- notarization log ---"
        xcrun notarytool log "${NOTARY_AUTH[@]}" "$SUBMISSION_ID" || true
    fi
    exit 1
fi

# Staple the notary ticket
xcrun stapler staple "$APP_BUNDLE"

# rm zip
rm "${APP_BUNDLE}.zip"
