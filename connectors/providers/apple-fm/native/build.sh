#!/usr/bin/env bash
# build.sh -- builds Apple's own C ABI over Foundation Models (decision:
# apple/python-apple-fm-sdk's
# `foundation-models-c` SwiftPM package, over a hand-written Swift shim --
# its Package.swift already declares `.iOS(.v26)` and built + linked clean
# for `generic/platform=iOS` in the spike that decided this).
#
# Pinned at an exact commit (never a branch/tag -- this repo has no control
# over Apple's repo), fetched into a gitignored cache on first use and
# reused after. Two targets:
#   macos   native Mac arch, as a flat `FoundationModelsC.framework` --
#           tests/test_bindings_contract.py dlopens this to check our
#           ctypes declarations against the real symbols. Never dlsym'd to
#           actually CALL a model function (maintainer ruling: Apple
#           Intelligence is exercised only on the paired iPhone, never the
#           Mac).
#   ios     an XCFramework with a device slice (`iphoneos` arm64) and a
#           simulator slice (`iphonesimulator` arm64 + x86_64), via
#           `xcodebuild -create-xcframework` -- what a host app links
#           against on device and in its own (non-model) Simulator tests.
#           The model itself is never run on the Simulator.
#
# Apple's own product/scheme is named "FoundationModels" -- restamp()
# below renames every built framework to "FoundationModelsC" before it
# leaves this script (the bare name
# collides with iOS's own system FoundationModels.framework in install
# name, module name, and App Store validation). Never touches the pinned
# source tree, only the build OUTPUT.
#
# Prints the built product's path (a `.framework` for macos, a
# `.xcframework` for ios) on the last stdout line; everything else goes to
# stderr. Needs network on first run per cache dir (git clone);
# `scripts/test.sh`'s suite tier stays offline by skipping (not building)
# when the cache is cold -- see test_bindings_contract.py's own skip.
set -euo pipefail

REPO_URL="https://github.com/apple/python-apple-fm-sdk"
PIN="9da5bfec00f3636c8852e1e98f44e0db01c5db8d"

# Apple's product name (what xcodebuild's -scheme and the built .framework
# are called) vs. the name this script restamps every build to.
UPSTREAM_PRODUCT="FoundationModels"
OUR_PRODUCT="FoundationModelsC"

usage() {
    echo "usage: build.sh <macos|ios> [cache-dir]" >&2
    exit 2
}

[ "$#" -ge 1 ] || usage
platform="$1"
case "$platform" in
macos | ios) ;;
*) usage ;;
esac
cache_dir="${2:-$(cd "$(dirname "$0")" && pwd)/.build-cache}"

src_dir="$cache_dir/python-apple-fm-sdk"
derived_data="$cache_dir/derived-data-$platform"

if [ ! -d "$src_dir/.git" ]; then
    echo "build.sh: cloning $REPO_URL (pinned $PIN) into $src_dir" >&2
    git clone --quiet "$REPO_URL" "$src_dir" >&2
fi

current="$(git -C "$src_dir" rev-parse HEAD)"
if [ "$current" != "$PIN" ]; then
    echo "build.sh: checking out pinned commit $PIN (was $current)" >&2
    git -C "$src_dir" fetch --quiet origin "$PIN" >&2 || true
    git -C "$src_dir" checkout --quiet "$PIN" >&2
fi

# restamp BUILT_FRAMEWORK -- renames an Apple-named `.framework` this
# script just built to `$OUR_PRODUCT.framework` in place beside it: the
# bundle directory, the inner binary, Info.plist's CFBundleExecutable/
# CFBundleName, and the binary's own `LC_ID_DYLIB` (via
# `install_name_tool -id`, so `otool -D` reports the new name, not a
# collision with Apple's system framework). Handles both framework
# layouts xcodebuild produces: macOS's versioned
# `Foo.framework/Versions/A/Foo` (with `Foo` and `Resources` as top-level
# symlinks into `Versions/Current`) and iOS/Simulator's flat
# `Foo.framework/Foo`. Re-signs ad hoc afterward -- renaming invalidates
# whatever signature xcodebuild already applied -- which is only ever a
# local, throwaway signature: the host app re-signs for real when it
# embeds this framework into its own `Frameworks/` (governor SCOPE: that
# embed-and-sign step is the host's job, not this script's).
restamp() {
    built="$1"
    renamed="$(dirname "$built")/$OUR_PRODUCT.framework"
    rm -rf "${renamed:?}"
    cp -R "$built" "$renamed"
    if [ -d "$renamed/Versions" ]; then
        mv "${renamed:?}/Versions/A/${UPSTREAM_PRODUCT:?}" "$renamed/Versions/A/$OUR_PRODUCT"
        rm -f "${renamed:?}/${UPSTREAM_PRODUCT:?}" "${renamed:?}/Resources"
        ln -s "Versions/Current/$OUR_PRODUCT" "$renamed/$OUR_PRODUCT"
        ln -s "Versions/Current/Resources" "$renamed/Resources"
        plist="$renamed/Versions/A/Resources/Info.plist"
        binary="$renamed/Versions/A/$OUR_PRODUCT"
        install_name="@rpath/$OUR_PRODUCT.framework/Versions/A/$OUR_PRODUCT"
    else
        mv "${renamed:?}/${UPSTREAM_PRODUCT:?}" "$renamed/$OUR_PRODUCT"
        plist="$renamed/Info.plist"
        binary="$renamed/$OUR_PRODUCT"
        install_name="@rpath/$OUR_PRODUCT.framework/$OUR_PRODUCT"
    fi
    plutil -replace CFBundleExecutable -string "$OUR_PRODUCT" "$plist" >&2
    plutil -replace CFBundleName -string "$OUR_PRODUCT" "$plist" >&2
    install_name_tool -id "$install_name" "$binary"
    codesign --force --sign - "$renamed" >&2
    echo "$renamed"
}

# build_one DESTINATION CONFIG_DIR -- one xcodebuild invocation against
# Apple's own scheme/product name, then restamp()s the result.
build_one() {
    destination="$1"
    config_dir="$2"
    echo "build.sh: xcodebuild -scheme $UPSTREAM_PRODUCT -destination '$destination'" >&2
    (
        cd "$src_dir/foundation-models-c"
        xcodebuild build \
            -scheme "$UPSTREAM_PRODUCT" \
            -destination "$destination" \
            -derivedDataPath "$derived_data" \
            >&2
    )
    framework="$derived_data/Build/Products/$config_dir/PackageFrameworks/$UPSTREAM_PRODUCT.framework"
    if [ ! -d "$framework" ]; then
        # Non-package-framework layout fallback (plain .framework next to the
        # product, seen on some macOS Package.swift product shapes).
        framework="$derived_data/Build/Products/$config_dir/$UPSTREAM_PRODUCT.framework"
    fi
    [ -d "$framework" ] || {
        echo "build.sh: build succeeded but no framework found under $derived_data/Build/Products/$config_dir" >&2
        exit 1
    }
    restamp "$framework"
}

if [ "$platform" = "macos" ]; then
    build_one "platform=macOS" "Debug"
else
    device_framework="$(build_one "generic/platform=iOS" "Debug-iphoneos")"
    sim_framework="$(build_one "generic/platform=iOS Simulator" "Debug-iphonesimulator")"

    xcframework="$derived_data/$OUR_PRODUCT.xcframework"
    rm -rf "${xcframework:?}"
    echo "build.sh: xcodebuild -create-xcframework (device + simulator slices)" >&2
    xcodebuild -create-xcframework \
        -framework "$device_framework" \
        -framework "$sim_framework" \
        -output "$xcframework" \
        >&2
    echo "$xcframework"
fi
