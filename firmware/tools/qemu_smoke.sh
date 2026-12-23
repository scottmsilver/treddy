#!/usr/bin/env bash
# Boot smoke test of the production image: verifies the bundle, then runs
# qemu_smoke_boot.sh on a private copy of it.
set -euo pipefail

SOURCE="${BASH_SOURCE[0]}"
while [ -h "$SOURCE" ]; do
    SOURCE_DIR="$(CDPATH= cd -P -- "$(dirname -- "$SOURCE")" && pwd)"
    SOURCE="$(readlink -- "$SOURCE")"
    case "$SOURCE" in
        /*) ;;
        *) SOURCE="$SOURCE_DIR/$SOURCE" ;;
    esac
done
HERE="$(CDPATH= cd -P -- "$(dirname -- "$SOURCE")" && pwd)"
FIRMWARE_DIR="$(CDPATH= cd -P -- "$HERE/.." && pwd)"
REPO_ROOT="$(CDPATH= cd -P -- "$FIRMWARE_DIR/.." && pwd)"
BOOT_SMOKE="$HERE/qemu_smoke_boot.sh"

exec python3 "$HERE/artifact_provenance.py" \
    --repo-root "$REPO_ROOT" \
    exec --kind production -- \
    bash -c '
        set -euo pipefail
        fw_root=$1
        repo_root=$2
        boot_smoke=$3
        shift 3

        [ "$fw_root" = "$repo_root/firmware" ] || {
            echo "qemu_smoke: unsafe firmware workspace" >&2
            exit 1
        }
        bundle="$(readlink -f -- "$fw_root/build")"
        case "$bundle" in
            "$fw_root"/.artifacts/prod/*) ;;
            *)
                echo "qemu_smoke: production bundle resolved outside artifact store" >&2
                exit 1
                ;;
        esac
        [ -d "$bundle" ] && [ ! -L "$bundle" ] || {
            echo "qemu_smoke: production bundle is not a physical directory" >&2
            exit 1
        }

        smoke_root="$(mktemp -d -- "$fw_root/.treddy-smoke.XXXXXXXX")"
        cleanup() {
            case "${smoke_root:-}" in
                "$fw_root"/.treddy-smoke.*) ;;
                *) return ;;
            esac
            [ -d "$smoke_root" ] && [ ! -L "$smoke_root" ] || return
            rm -rf -- "$smoke_root"
        }
        trap cleanup EXIT
        trap "exit 129" HUP
        trap "exit 130" INT
        trap "exit 143" TERM
        [ "$(stat -c %u -- "$smoke_root")" = "$(id -u)" ] &&
            [ "$(stat -c %a -- "$smoke_root")" = 700 ] || {
                echo "qemu_smoke: unsafe private workspace" >&2
                exit 1
            }
        mkdir -m 700 -- "$smoke_root/build" "$smoke_root/tools"

        for member in \
            treddy.bin bootloader.bin partition-table.bin flash_args sdkconfig
        do
            source_member="$bundle/$member"
            target_member="$smoke_root/build/$member"
            [ -f "$source_member" ] && [ ! -L "$source_member" ] || {
                echo "qemu_smoke: unsafe production member: $member" >&2
                exit 1
            }
            cp -f -- "$source_member" "$target_member"
            chmod 0444 -- "$target_member"
            cmp -s -- "$source_member" "$target_member" || {
                echo "qemu_smoke: private copy mismatch: $member" >&2
                exit 1
            }
        done
        [ "$(find "$smoke_root/build" -mindepth 1 -maxdepth 1 -printf . | wc -c)" = 5 ] || {
            echo "qemu_smoke: private build has unexpected members" >&2
            exit 1
        }

        # qemu_smoke_boot.sh derives FIRMWARE_DIR from $0, so source it under a
        # tools path inside the private copy.
        bash -c "source \"\$1\" \"\${@:2}\"" \
            "$smoke_root/tools/qemu_smoke.sh" "$boot_smoke" "$@"
    ' "$SOURCE" "$FIRMWARE_DIR" "$REPO_ROOT" "$BOOT_SMOKE" "$@"
