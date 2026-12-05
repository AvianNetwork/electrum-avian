# Building and signing Electrum-Avian

Three platforms, two of them signed. The short version:

| Platform | Built by | Signed |
|---|---|---|
| Linux (AppImage) | GitHub Actions, Docker | not signed |
| Windows (`.exe`) | GitHub Actions, Wine in Docker | **by you, afterwards** |
| macOS (`.dmg`) | GitHub Actions, macOS runner | in CI, with notarization |

Windows is the odd one out, and it is not an oversight — see below.

---

## Running a build

Actions → **build** → *Run workflow*, or push a `v*` tag. Each platform is a
separate job, so one failing does not stop the others. Artifacts are attached
to the run.

Builds do **not** run on every push: they take tens of minutes each.

---

## Windows: why it is signed separately

The signing key is a Certum Open Source Code Signing certificate held in
Certum's cloud HSM and reached through **SimplySign Desktop**. That client
presents the key as a virtual smart card in the Windows certificate store,
and a session only exists after an interactive login — card ID plus a
one-time code from the phone app.

A GitHub-hosted runner is ephemeral and has no one to type that code, so the
key cannot be reached from CI. Two consequences:

* `contrib/build-wine/sign.sh` **cannot be used with this certificate.** It
  drives `osslsigncode` from a certificate and key *file*, and a SimplySign
  key is not a file. It is kept for anyone holding a file-based certificate.
* The Windows job publishes **unsigned** binaries. You sign them.

### Signing the Windows binaries

1. Download the `windows-unsigned` artifact from the run and unzip it, say to
   `C:\Users\craig\win-signing`. Clear that folder first — stale signed
   binaries from a previous release are easy to ship by accident.

2. Start **SimplySign Desktop** and log in. The certificate is only in the
   store while a session is open.

3. From PowerShell:

   ```powershell
   cd C:\development\electrum-avian
   .\contrib\build-wine\sign-windows.ps1 `
       -Path C:\Users\craig\win-signing `
       -Thumbprint <your cert thumbprint>
   ```

   Run it without `-Thumbprint` and it lists the code-signing certificates it
   can see, with their thumbprints and expiry dates — which is also the
   quickest way to tell whether the SimplySign session is actually up.

   It signs with `/fd SHA256 /td SHA256` and timestamps against
   `http://time.certum.pl`, then verifies every binary with `signtool verify
   /pa` and prints the SHA256 of each. Set `WIN_SIGN_THUMBPRINT` to avoid
   passing `-Thumbprint` each time.

**If a signing step seems to hang:** an expired SimplySign session does not
make `signtool` fail, it makes the client raise a login window that
`signtool` then waits on forever. The script puts a timeout around each call
and tells you this, rather than hanging the terminal. Log in again and rerun.

---

## macOS: signed and notarized in CI

This needs five repository secrets (Settings → Secrets and variables →
Actions):

| Secret | What it is |
|---|---|
| `MACOS_CERT_P12_BASE64` | your Developer ID Application certificate and key, as a `.p12`, base64-encoded |
| `MACOS_CERT_PASSWORD` | the passphrase on that `.p12` |
| `MACOS_CODESIGN_IDENTITY` | the identity string, e.g. `Developer ID Application: Your Name (TEAMID)` |
| `APPLE_API_KEY_P8_BASE64` | your App Store Connect `AuthKey_XXXXXXXX.p8`, base64-encoded |
| `APPLE_API_KEY_ID` | the `XXXXXXXX` from that filename |
| `APPLE_API_ISSUER` | the issuer UUID from App Store Connect |

To base64 a file for pasting into a secret:

```bash
base64 -w0 < Certificates.p12     # Linux / WSL
base64 < Certificates.p12         # macOS
```

The certificate must be **Developer ID Application**, not Mac App Store:
only that one is accepted for software distributed outside the App Store.

The workflow imports the certificate into a keychain created for that run,
writes the API key to `RUNNER_TEMP`, builds, and deletes the key afterwards
whether or not the build succeeded. It then checks the result three ways:
`codesign --verify --deep --strict`, `spctl --assess` (what a user's Mac
actually does on first launch), and `xcrun stapler validate`.

Notarization uses the **API key** rather than an Apple ID and app-specific
password. Both work; the key has no two-factor prompt to interrupt it.
`contrib/osx/notarize_app.sh` accepts either — set `APPLE_ID_USER`,
`APPLE_ID_PASSWORD` and `APPLE_TEAM_ID` instead if you prefer.

To produce an unsigned `.app` — for testing, or before the secrets exist —
run the workflow manually and untick **sign_macos**.

### Architecture

The macOS job runs on `macos-latest`, which is **arm64**. An arm64 build does
not run on Intel Macs. Intel would need a `macos-13` runner, which GitHub is
retiring, or a `universal2` build. If Intel users matter, that is an open
piece of work.

---

## Building locally

All three scripts work outside CI. Windows and Linux need Docker; macOS needs
a Mac with Xcode command line tools.

```bash
./contrib/build-linux/appimage/build.sh     # -> dist/
./contrib/build-wine/build.sh               # -> contrib/build-wine/dist/
./contrib/osx/make_osx.sh                   # -> dist/
```

`make_osx.sh` signs only if `CODESIGN_CERT` is set, and notarizes only if
notarization credentials are set too, so it produces an unsigned `.app` by
default.

For a reproducible build, set `ELECBUILD_COMMIT` to a commit-ish: the script
makes a fresh clone and checks it out, so nothing in your working tree can
leak into the result.

---

## Note for whoever updates this

Several things in the packaging were wrong because they were inherited from
upstream Electrum and never revisited for this fork — a `datas` entry for
`electrum/lnwire`, which no longer exists; hidden imports for a `jade` plugin
that never existed here; hardware-wallet libraries bundled for plugins that
are not in this tree; and `osslsigncode` being told to sign binaries as
"Electrum", from electrum.org.

If you remove a subsystem, grep `contrib/` for it as well.
