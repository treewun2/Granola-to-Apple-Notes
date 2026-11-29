#!/bin/bash
# Pre-release security gate. Run before building/publishing a release:
#
#     scripts/release-preflight.sh
#
# Read-only: checks the working tree, versions, tests, dependency CVEs,
# static analysis, bundled-runtime freshness, and (if present) the
# bundled OpenSSL's support status and the code signature of the built
# app. Writes nothing to the repo (scratch output goes to a temp dir
# that's removed on exit). Exits non-zero if anything needs attention.
# See docs/SECURITY-PROCESS.md.
#
# Scanner tools (bandit, pip-audit) live in a private venv under
# ~/Library/Caches (created on first run) so the repo and system Python
# stay clean.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(dirname "$SCRIPT_DIR")"
TOOLS_VENV="$HOME/Library/Caches/GranolaSyncBuild/tools-venv"
APP_BUNDLE="$HOME/Library/Caches/GranolaSyncBuild/dist/Granola Sync.app"
FAILURES=0

WORK=$(mktemp -d "${TMPDIR:-/tmp}/granola-preflight.XXXXXX") \
    || { echo "couldn't create a temp dir" >&2; exit 1; }
trap 'rm -rf "$WORK"' EXIT

# OpenSSL release series → end of upstream support (step 7 fails on or
# after this date). The app bundles whatever OpenSSL the build Python
# links, and nothing else watches it (pip-audit and Dependabot only see
# pip packages).
# UPDATE THIS TABLE when OpenSSL ships a new series or changes a date.
# A series missing from it fails step 7 until it's added.
# Sources: https://openssl-library.org/policies/releasestrat/index.html
#          https://endoflife.date/openssl
# Last checked: 2026-11-28.
OPENSSL_EOL="
3.0 2026-09-07
3.1 2025-03-14
3.2 2025-11-23
3.3 2026-04-09
3.4 2026-10-22
3.5 2030-04-08
3.6 2026-11-01
4.0 2027-05-14
4.1 2027-11-23
"
OPENSSL_EOL_WARN_DAYS=90

fail() { echo "  ✗ $1"; FAILURES=$((FAILURES + 1)); }
ok()   { echo "  ✓ $1"; }
warn() { echo "  ! $1"; }

cd "$REPO"

echo "== 1/9 Working tree"
if [ -z "$(git status --porcelain)" ]; then
    ok "clean (releases build from committed code only)"
else
    fail "uncommitted changes — commit or stash before a release build"
    git status --short | sed 's/^/      /'
fi

echo "== 2/9 Version consistency"
APP_VER=$(sed -n 's/^APP_VERSION = "\(.*\)"/\1/p' app/granola_sync_app.py)
SPEC_VERS=$(grep -o '"CFBundle\(ShortVersion\)\{0,1\}\(String\|Version\)": "[^"]*"' \
            app/GranolaSync.spec | grep -o '[0-9][0-9.]*' | sort -u)
if [ -n "$APP_VER" ] && [ "$SPEC_VERS" = "$APP_VER" ]; then
    ok "app and PyInstaller spec agree: $APP_VER"
else
    fail "version mismatch: APP_VERSION='$APP_VER' vs spec: $SPEC_VERS"
fi

echo "== 3/9 Unit tests"
if python3 -m unittest discover -s tests >/dev/null 2>&1; then
    ok "all tests pass"
else
    fail "unit tests failed — run: python3 -m unittest discover -s tests -v"
fi

echo "== 4/9 Scanner tools"
if [ ! -x "$TOOLS_VENV/bin/pip-audit" ] || [ ! -x "$TOOLS_VENV/bin/bandit" ]; then
    echo "  … installing bandit + pip-audit into $TOOLS_VENV (one time)"
    python3 -m venv "$TOOLS_VENV" >/dev/null 2>&1
    "$TOOLS_VENV/bin/pip" install --quiet --upgrade pip bandit pip-audit \
        || warn "couldn't install scanners (offline?) — CI still covers these"
fi

if [ -x "$TOOLS_VENV/bin/pip-audit" ]; then
    if "$TOOLS_VENV/bin/pip-audit" -r app/requirements-build.txt \
            >"$WORK/audit.txt" 2>&1; then
        ok "pip-audit: no known CVEs in pinned build dependencies"
    else
        fail "pip-audit found problems:"
        sed 's/^/      /' "$WORK/audit.txt"
    fi
else
    warn "pip-audit unavailable — skipped (weekly CI run covers it)"
fi

echo "== 5/9 Static analysis (bandit, medium+ severity)"
if [ -x "$TOOLS_VENV/bin/bandit" ]; then
    if "$TOOLS_VENV/bin/bandit" -q --severity-level medium \
            -r granola_sync.py app/granola_sync_app.py app/schedule_logic.py \
            app/v1_job.py \
            >"$WORK/bandit.txt" 2>&1; then
        ok "bandit: no medium/high findings"
    else
        fail "bandit findings:"
        sed 's/^/      /' "$WORK/bandit.txt"
    fi
else
    warn "bandit unavailable — skipped (CI runs it on every push)"
fi

echo "== 6/9 Bundled Python runtime freshness"
FRESH_OUT=$(python3 "$SCRIPT_DIR/check_build_freshness.py" 2>&1)
FRESH_CODE=$?
echo "$FRESH_OUT" | sed 's/^/      /'
case $FRESH_CODE in
    0) ok "bundled runtime is current" ;;
    2) fail "bundled runtime is stale — update python.org Python before building" ;;
    *) warn "freshness check couldn't run (offline?)" ;;
esac

echo "== 7/9 Bundled OpenSSL support status (build cache)"
if [ -d "$APP_BUNDLE" ]; then
    # Every real libcrypto in the bundle (symlinks skipped), e.g.
    # Contents/Frameworks/libcrypto.3.dylib → "OpenSSL 3.6.3 9 Jun 2026".
    OSSL_VERS=$(find "$APP_BUNDLE/Contents" -type f -name 'libcrypto*.dylib' \
                    -exec strings -a {} \; 2>/dev/null \
                | sed -n 's/^OpenSSL \([0-9][0-9a-z.]*\) .*/\1/p' | sort -u)
    if [ -z "$OSSL_VERS" ]; then
        fail "couldn't find a bundled OpenSSL version (no libcrypto*.dylib with an 'OpenSSL x.y.z' string)"
    fi
    TODAY=$(date +%Y-%m-%d)
    SOON=$(date -v+"${OPENSSL_EOL_WARN_DAYS}"d +%Y-%m-%d 2>/dev/null \
           || date -d "+${OPENSSL_EOL_WARN_DAYS} days" +%Y-%m-%d)
    for OSSL_VER in $OSSL_VERS; do
        SERIES=$(echo "$OSSL_VER" | cut -d. -f1,2)
        EOL=$(printf '%s\n' "$OPENSSL_EOL" | awk -v s="$SERIES" '$1 == s { print $2 }')
        if [ -z "$EOL" ]; then
            fail "OpenSSL $OSSL_VER: series $SERIES isn't in the OPENSSL_EOL table in scripts/release-preflight.sh — add its end-of-life date"
        elif [[ ! "$TODAY" < "$EOL" ]]; then
            fail "OpenSSL $OSSL_VER is end-of-life (series $SERIES support ended $EOL) — rebuild with a build Python that links a supported OpenSSL series"
        elif [[ ! "$SOON" < "$EOL" ]]; then
            warn "OpenSSL $OSSL_VER: series $SERIES reaches end of life on $EOL — move to a supported series soon"
        else
            ok "OpenSSL $OSSL_VER (series $SERIES supported until $EOL)"
        fi
    done
    # Cross-check against Homebrew: a Homebrew-Python build bundles the
    # installed openssl@3. Informational only (python.org builds bundle
    # their own OpenSSL) — never a failure.
    if [ -n "$OSSL_VERS" ] && command -v brew >/dev/null 2>&1; then
        BREW_OSSL=$(brew info --json=v2 openssl@3 2>/dev/null | python3 -c '
import json, sys
f = json.load(sys.stdin)["formulae"][0]
inst = [i["version"] for i in f.get("installed", [])]
print(f["versions"]["stable"], inst[-1] if inst else "none")' 2>/dev/null)
        read -r BREW_STABLE BREW_INSTALLED <<<"$BREW_OSSL"
        if [ -z "${BREW_STABLE:-}" ]; then
            warn "couldn't read Homebrew's openssl@3 info — skipped that comparison"
        elif [ "$BREW_STABLE" = "$OSSL_VERS" ]; then
            ok "matches Homebrew's openssl@3 ($BREW_STABLE)"
        else
            warn "Homebrew's openssl@3 is $BREW_STABLE (installed: $BREW_INSTALLED), bundled: ${OSSL_VERS//$'\n'/ } — a Homebrew-Python build bundles the installed openssl@3; update it before rebuilding"
        fi
    fi
else
    warn "no built app found — run app/build.sh, then re-run this check"
fi

echo "== 8/9 Built app signature (build cache)"
if [ -d "$APP_BUNDLE" ]; then
    if codesign --verify --deep --strict "$APP_BUNDLE" 2>/dev/null; then
        # Authority= lines only appear at verbosity 2+ (-dvv).
        SIGNER=$(codesign -dvv "$APP_BUNDLE" 2>&1 | sed -n 's/^Authority=//p' | head -1)
        ok "code signature valid (${SIGNER:-ad-hoc signed})"
    else
        fail "code signature invalid — rebuild with app/build.sh"
    fi
    if spctl --assess --type execute "$APP_BUNDLE" 2>/dev/null; then
        ok "Gatekeeper accepts the app (signed + notarized)"
    else
        fail "Gatekeeper rejects this build — releases must be Developer ID signed and notarized (docs/NOTARIZING.md); rebuild with GS_SIGN_IDENTITY + GS_NOTARY_PROFILE"
    fi
else
    warn "no built app found — run app/build.sh, then re-run this check"
fi

echo "== 9/9 GitHub security automation"
# GitHub silently disables scheduled workflows after 60 days without a
# commit to the default branch, and a disabled workflow skips PR runs too.
if command -v gh >/dev/null 2>&1 \
        && WF=$(gh workflow list --all --json name,state \
                --jq '.[] | "\(.state)\t\(.name)"' 2>/dev/null); then
    DISABLED=$(printf '%s\n' "$WF" | grep -v '^active' || true)
    if [ -z "$DISABLED" ]; then
        ok "all workflows active (CI, CodeQL, Security audit, Dependabot)"
    else
        fail "disabled workflows — re-enable with: gh workflow enable \"<name>\""
        printf '%s\n' "$DISABLED" | sed 's/^/      /'
    fi
else
    warn "couldn't query GitHub (gh missing, offline, or not logged in)"
fi

echo
if [ "$FAILURES" -eq 0 ]; then
    echo "PREFLIGHT PASSED — clear to build and release."
else
    echo "PREFLIGHT FAILED: $FAILURES item(s) above need attention."
fi
exit $((FAILURES > 0))
