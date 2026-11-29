#!/usr/bin/env bash
# build.sh — reproducible containerized Rust build for the Esp32Tap ESP32-S3
# safety core.
#
# Produces, under esp32_rs/build/ and esp32_rs/build_qemu_test/ — the EXACT
# layout tools/qemu_smoke.sh and tools/qemu_harness/ expect, at the same
# nesting depth as the C++ tree, so both gates run completely unmodified:
#   esp32tap.bin        the app image
#   bootloader.bin      IDF second-stage bootloader
#   partition-table.bin generated from partitions_esp32tap.csv
#   flash_args          esptool merge_bin argfile
#
# The repo is ALWAYS bind-mounted at /project so the absolute
# CONFIG_PARTITION_TABLE_CUSTOM_FILENAME in sdkconfig.defaults resolves.
#
# The prod and qemu-test images use SEPARATE CARGO_TARGET_DIRs so flipping the
# feature does not invalidate the other image.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ESP32_RS="$(cd "$HERE/.." && pwd)"
REPO_ROOT="$(cd "$ESP32_RS/../../../.." && pwd)"
REL="${ESP32_RS#"$REPO_ROOT"/}/esp32tap"
IMAGE="${RUST_IMAGE:-esp32tap-rust:build}"
CARGO_CACHE="${CARGO_CACHE:-/tmp/rustcargo}"
PROFILE="${PROFILE:-release}"
# ONLY=prod, ONLY=qemu, ONLY=hw or ONLY=hwproxy to build a single image.
ONLY="${ONLY:-both}"
case "$ONLY" in
    both|prod|qemu|hw|hwproxy) ;;
    *) echo "build.sh: unknown ONLY=$ONLY (both, prod, qemu, hw, hwproxy)" >&2; exit 2 ;;
esac

# EXCLUSIVE BUILD LOCK. Sessions in tools/qemu_harness/qemu_session.py read
# build_qemu_test/ off the bind-mounted repo to merge their flash images, and
# they hold this same file SHARED for their lifetime. Without this a rebuild
# could rewrite the directory a running guest was booting from — which happened
# on 2026-07-29 and cost two wrong diagnoses (a firmware bug, then a QEMU clock
# artifact) before the real cause, a second concurrent builder, was found.
#
# HELD ON AN FD, NOT VIA `exec flock`. The first version re-exec'd itself under
# flock with a `|| { echo ...; exit 4; }` fallback — which codex proved
# UNREACHABLE: once exec succeeds the shell is gone, so a lock timeout returned
# status 1 with no message. A silent 30-minute wait ending in an unexplained
# failure is precisely what the diagnostic was there to prevent. Holding fd 9
# keeps this shell alive to report, needs no re-exec and no env-var guard, and
# the kernel releases the lock when the script exits by any path.
#
# The key must match _BUILD_LOCK in qemu_session.py, which derives it from a
# RESOLVED path — so use `pwd -P`. A logical path from a symlinked checkout
# hashes differently and would disable the interlock with no error at all.
_lock="/tmp/esp32tap-build-$(printf '%s' "$(cd "$ESP32_RS" && pwd -P)" | md5sum | cut -c1-12).lock"
exec 9>"$_lock"
# Overridable ONLY so the timeout path is testable in place. It was unreachable
# in the first version and nobody could have noticed without exercising it.
if ! flock -x -w "${BUILD_LOCK_WAIT:-1800}" 9; then
  echo "build.sh: could not acquire $_lock within ${BUILD_LOCK_WAIT:-1800}s." >&2
  echo "  A QEMU session holds it SHARED for its lifetime, or another build holds it." >&2
  echo "  Inspect with: fuser -v $_lock" >&2
  exit 4
fi

mkdir -p "$CARGO_CACHE"

# --- host-side source gates (fail BEFORE spending 10 min in the container) ---
#
# check_unsafe_budget.py is the REAL enforcement of the unsafe containment.
# `#![deny(unsafe_code)]` at the crate root is a lint level any module can lift
# for itself with an inner `#[allow(unsafe_code)]`, so it never enforced the
# claimed containment (proven by counterexample: qemu_test/ does contain
# unsafe). safety_core and the unsafe-free firmware modules now use `forbid`,
# which the compiler does enforce; this script covers what `forbid` cannot —
# the allowlist of unsafe-bearing files, the allowlist of `allow` sites, a
# SAFETY comment on every unsafe block, and the exact line budget.
echo "== host gates =="
python3 "$HERE/check_unsafe_budget.py"
python3 "$HERE/check_case_parity.py"
python3 "$HERE/check_pins.py"
python3 "$HERE/check_wdt_chain.py"

docker run --rm \
    -v "$REPO_ROOT":/project \
    -v "$CARGO_CACHE":/cargo \
    -e CARGO_HOME=/cargo \
    -e PROFILE="$PROFILE" \
    -e NET_FEATURE="${NET_FEATURE:-}" \
    -e ONLY="$ONLY" \
    -w "/project/$REL" \
    "$IMAGE" bash -lc '
set -euo pipefail
source /opt/rust/esp-export.sh >/dev/null 2>&1
source /opt/esp/idf/export.sh  >/dev/null 2>&1

# Pinning IDF to v5.5.4 moves qemu-xtensa off the exported PATH. The
# esp_develop_9.2.2_20260417 build the C++ gate uses is still on disk — put it
# back so BOTH gates run the same emulator.
export PATH="$PATH:$(dirname "$(ls /opt/esp/tools/qemu-xtensa/*/qemu/bin/qemu-system-xtensa | head -1)")"

echo "== toolchain =="
echo "idf       $(git -C /opt/esp/idf describe --tags)"
echo "rustc     $(rustc +esp --version)"
echo "qemu      $(qemu-system-xtensa --version | head -1)"

build_one() {
    local outdir="$1"; shift
    local tgtdir="$1"; shift
    local extra=("$@")

    echo "== cargo build ${extra[*]:-（prod)} -> $outdir =="
    # The TEST image additionally applies sdkconfig.defaults.qemu, exactly as
    # the C++ run.sh does with
    #   -DSDKCONFIG_DEFAULTS="sdkconfig.defaults;sdkconfig.defaults.qemu".
    # It enables the OpenCores MAC, disables interrupt-driven hardware MPI
    # (which Guru-Meditates under this QEMU), and turns SILENT_REBOOT into
    # PANIC_PRINT_REBOOT so a harness dump shows WHY a guest died. Production
    # never sees these keys.
    local RS_DIR=/project/hardware/Esp32Tap/firmware/esp32_rs
    local SDK="$RS_DIR/sdkconfig.defaults"
    if [ "$outdir" = "../build_qemu_test" ]; then
        SDK="$SDK;$RS_DIR/sdkconfig.defaults.qemu"
    fi
    # The hardware image mirrors its log to the USB port (see the file).
    if [ "$outdir" = "../build_hw" ] || [ "$outdir" = "../build_hw_proxy" ]; then
        SDK="$SDK;$RS_DIR/sdkconfig.defaults.hw"
    fi
    # LOCAL COMPONENTS ARE NOT WATCHED. esp-idf-sys reruns its CMake build on
    # a change to a bindings header and to its env vars, and on nothing else in
    # components/: an edit to a .c file there builds "successfully" with the
    # OLD code (board 1 ran a Wi-Fi fix that was never compiled in). Keep a
    # digest of components/ per target dir and, when it moves, touch the
    # bindings headers so cargo reruns esp-idf-sys and ninja recompiles what
    # changed.
    #
    # The same holds for the CONTENT of the sdkconfig defaults files: the list
    # is an env var esp-idf-sys watches, the files in it are not, so an edited
    # key never reaches the generated sdkconfig (the diagnostic overlay for board 1
    # did not take until its target was deleted). Their digest is part of the
    # stamp, and a change there also deletes the generated sdkconfig so it is
    # regenerated from the defaults.
    #
    # Each hash stage writes its own file and is checked on its own, so a
    # failure in one cannot be masked by the next succeeding. The stamp is
    # removed BEFORE a forced rebuild and rewritten only after cargo succeeds:
    # a build that fails half way must not leave the previous stamp to match a
    # later revert.
    local stamp="$tgtdir/.components.sha256" digest list
    list="$(mktemp)"
    ( cd "$RS_DIR/components" && find . -type f -print0 | sort -z | xargs -0 sha256sum ) > "$list" \
        || { echo "FATAL: could not hash components/"; exit 1; }
    ( cd "$RS_DIR" && sha256sum sdkconfig.defaults sdkconfig.defaults.* ) >> "$list" \
        || { echo "FATAL: could not hash the sdkconfig defaults"; exit 1; }
    digest="$(sha256sum < "$list" | cut -c1-64)"
    rm -f "$list"
    if [ "$(cat "$stamp" 2>/dev/null)" != "$digest" ]; then
        echo "components/ or sdkconfig defaults changed: forcing the IDF rebuild"
        rm -f "$stamp"
        find "$RS_DIR/components" -path "*/include/*.h" -exec touch {} +
        find "$tgtdir" -path "*esp-idf-sys-*/out/sdkconfig" -delete 2>/dev/null || true
    fi
    # pipefail + errexit end the script here if cargo fails, before the stamp.
    ESP_IDF_SDKCONFIG_DEFAULTS="$SDK" \
    CARGO_TARGET_DIR="$tgtdir" cargo +esp build --profile "$PROFILE" "${extra[@]}" 2>&1 \
        | grep -vE "^\s+(Compiling|Downloaded|Checking) " | tail -80
    echo "$digest" > "$stamp"

    local T="$tgtdir/xtensa-esp32s3-espidf/$PROFILE"

    # The mandated hard gate on the generated sdkconfig. Located BEFORE
    # elf2image because the image header flash size is derived from it.
    local sdk
    sdk="$(ls -d "$tgtdir"/xtensa-esp32s3-espidf/"$PROFILE"/build/../../../*/out/sdkconfig 2>/dev/null | head -1 || true)"
    if [ -z "$sdk" ]; then
        sdk="$(find "$tgtdir" -name sdkconfig -path "*esp-idf-sys*" | head -1 || true)"
    fi
    [ -n "$sdk" ] || { echo "FATAL: generated sdkconfig not found; the mandated gate cannot run"; exit 1; }

    # SINGLE SOURCE OF TRUTH for the flash size. It was hard-coded to 8MB
    # while esp-idf-sys generated CONFIG_ESPTOOLPY_FLASHSIZE="2MB" (the
    # custom partition table does not apply under esp-idf-sys, so the build
    # is a 2MB single-app one). A header that claims MORE flash than the part
    # actually has makes IDF spi_flash init abort and reboot forever
    # ("Detected size(2048k) smaller than the size in the binary image
    # header(8192k). Probe failed.") — which is exactly the boot loop this
    # image had. Derive it, never assume it.
    local FLASH_SIZE
    FLASH_SIZE="$(grep -E ^CONFIG_ESPTOOLPY_FLASHSIZE= "$sdk" | head -1 | cut -d\" -f2)"
    [ -n "$FLASH_SIZE" ] || { echo "FATAL: CONFIG_ESPTOOLPY_FLASHSIZE missing from $sdk"; exit 1; }
    echo "flash size (from generated sdkconfig): $FLASH_SIZE"

    # Every flash erase must go through components/flash_pace, or a burst of
    # them drops the relay (bd precor-9_3x-dh2). The wrap is a link option, so
    # check the linked image, not the build files, and before any output is
    # written: a failed check must not leave a fresh image behind.
    python3 "$RS_DIR/tools/check_flash_pace.py" "$T/esp32tap"
    # The proxy-only image must not contain the RELAY_PULSE tick at all: with
    # no callback there are no edges and K1 cannot close. Checked in the linked
    # image, so a cfg typo that silently built the full branch cannot pass.
    if [ "$outdir" = "../build_hw_proxy" ]; then
        if xtensa-esp32s3-elf-nm -C "$T/esp32tap" | grep -q "hal::pulse::on_tick"; then
            echo "FATAL: the proxy-only image contains the RELAY_PULSE tick (hal::pulse::on_tick)"; exit 1
        fi
        echo "proxy-only: no RELAY_PULSE tick in the image"
    fi

    rm -rf "$outdir"; mkdir -p "$outdir"
    cp "$T/bootloader.bin"      "$outdir/bootloader.bin"
    cp "$T/partition-table.bin" "$outdir/partition-table.bin"
    python -m esptool --chip esp32s3 elf2image \
        --flash_mode dio --flash_freq 80m --flash_size "$FLASH_SIZE" \
        -o "$outdir/esp32tap.bin" "$T/esp32tap"


    cat > "$outdir/flash_args" <<ARGS
--flash_mode dio --flash_freq 80m --flash_size $FLASH_SIZE
0x0 bootloader.bin
0x8000 partition-table.bin
0x10000 esp32tap.bin
ARGS

    # Prove the header we just wrote agrees with the configured part, so a
    # future divergence fails the BUILD instead of silently boot-looping in
    # QEMU (or, worse, only on the bench).
    python -m esptool --chip esp32s3 image_info --version 2 "$outdir/esp32tap.bin" 2>/dev/null \
        | grep -qi "^Flash size: *$FLASH_SIZE\$" \
        || { echo "FATAL: $outdir/esp32tap.bin header flash size != $FLASH_SIZE"; exit 1; }

    echo "-- $outdir --"
    ls -l "$outdir"
    # FACTORY PARTITION FIT — a real gate, not a label.
    #
    # This line used to print a HARD-CODED "factory partition = 2097152",
    # which was wrong: the custom 8 MB table does not apply under esp-idf-sys,
    # so the generated table is the stock 2 MB single-app one whose factory
    # partition is 1 MB. Every headroom figure derived from the old number was
    # out by 2x. Parse the table we just wrote instead, and FAIL rather than
    # produce an image that cannot be flashed — the qemu-test image is at 80%
    # and this is now the binding constraint.
    python - "$outdir" <<'"'"'PYFIT'"'"'
import pathlib, struct, sys
d = pathlib.Path(sys.argv[1])
tbl = d.joinpath("partition-table.bin").read_bytes()
factory = None
for i in range(0, len(tbl), 32):
    e = tbl[i:i+32]
    if e[:2] != b"\xaa\x50":
        continue
    _, ptype, _, _, size = struct.unpack("<HBBII", e[:12])
    if ptype == 0:  # app
        factory = size
        break
if factory is None:
    sys.exit("FATAL: no app partition in the generated partition table")
img = d.joinpath("esp32tap.bin").stat().st_size
print(f"app image: {img} bytes / {factory} factory partition ({img*100//factory}%)")
if img > factory:
    sys.exit(f"FATAL: image does not fit the factory partition ({img} > {factory})")
PYFIT

    {
        # The mandated grep, kept verbatim as the first line of defence...
        grep -q "CONFIG_ESP_TASK_WDT_PANIC=y" "$sdk" \
            || { echo "FATAL: CONFIG_ESP_TASK_WDT_PANIC=y missing from $sdk"; exit 1; }
        grep -q "CONFIG_FREERTOS_HZ=1000" "$sdk" \
            || { echo "FATAL: CONFIG_FREERTOS_HZ=1000 missing from $sdk"; exit 1; }
        # ...and then the REAL gate: build_safety_manifest.py'"'"'s own
        # REQUIRED / FORBIDDEN / selector rules, imported (not duplicated) by
        # tools/check_sdkconfig.py. Two hand-picked greps are a SUBSET of the
        # mandated gate and the subset has a hole: CONFIG_ESP_DEBUG_OCDAWARE
        # defaults to =y and is PLAN-forbidden in an Emulate-capable build.
        local qemu_flag=()
        [ "$outdir" = "../build_qemu_test" ] && qemu_flag=(--allow-qemu)
        python3 "$RS_DIR/tools/check_sdkconfig.py" "$sdk" \
            --label "$(basename "$outdir")" "${qemu_flag[@]}" \
            || { echo "FATAL: generated sdkconfig fails the safety-manifest rules"; exit 1; }
        cp "$sdk" "$outdir/sdkconfig"
    }
}

if [ "$ONLY" = "both" ] || [ "$ONLY" = "prod" ]; then
    build_one ../build target/prod
fi
if [ "$ONLY" = "both" ] || [ "$ONLY" = "qemu" ]; then
    # The QEMU-test image ALWAYS carries `net`: Slice 1/2 are network work and
    # the scenarios drive the device over HTTP. Production never enables it
    # until the tier is signed off, which is what keeps the safety image and
    # its gates unaffected.
    # ...and `ble`, for the same reason and with the same honesty: QEMU has no
    # BLE radio, so carrying the feature here is what makes every gate below
    # run against a device whose radio FAILED TO COME UP. That is the one BLE
    # property this environment can actually prove, and proving it on every
    # scenario rather than in one test is the strongest form of it.
    build_one ../build_qemu_test target/qemu --features qemu-test,net,ble
fi
# The HARDWARE image (bd precor-9_3x-p0q): the same net + ble tiers the QEMU
# image proves, without the qemu-test shim, joining Wi-Fi through
# components/wifi_sta instead of the emulated Ethernet. It is the standalone
# device for the bench and, once signed off, for the treadmill. It carries no
# credentials: tools/provision_wifi.py writes them to NVS. ONLY=hw for just it.
if [ "$ONLY" = "both" ] || [ "$ONLY" = "hw" ]; then
    build_one ../build_hw target/hw --features net,ble
fi
# FIRST TREADMILL CONTACT: the hardware image with relay energisation compiled
# out (feature proxy-only; see esp32tap/Cargo.toml). The board listens to the
# console and the motor and serves the app; it can never take the belt.
if [ "$ONLY" = "both" ] || [ "$ONLY" = "hwproxy" ]; then
    build_one ../build_hw_proxy target/hwproxy --features net,ble,proxy-only
fi
'
