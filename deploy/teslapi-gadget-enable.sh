#!/bin/bash
# TeslaPi USB Gadget Enable
# Loads dwc2 and libcomposite dynamically (no boot-time module loading),
# configures USB mass storage gadget via configfs, and activates UDC.
#
# SAFETY CONTRACT: the gadget presents EVERY backing image to the car at once. If any
# of them is still mounted read-write or attached to a read-write loop device on the
# host, binding the UDC gives one FAT/exFAT filesystem two writers and corrupts it.
# Each caller only releases its own image, so this script checks all of them and
# exits non-zero (without touching configfs) if any is still held, or if the state
# can't be read. Read-only mounts/loops are allowed: the dashcam archive reads a ro
# snapshot of cam_disk.bin while the car records, and a host that can't write the
# image can't corrupt it.
#
# A hold file (default /run/teslapi/gadget-hold) also blocks enabling. The backend
# writes it when a filesystem may be half-repaired or an image could not be released;
# it is cleared by hand or by a reboot (/run is tmpfs).
set -euo pipefail

# Overridable only so tests can exercise the checks without a real configfs or
# real mounts; production uses the defaults.
GADGET="${TESLAPI_GADGET_DIR:-/sys/kernel/config/usb_gadget/teslapi}"
BACKING_DIR="${GADGET_BACKING_DIR:-${BACKING_DIR:-/backingfiles}}"
MOUNT_DIRS="${MOUNT_DIRS:-/mnt/cam /mnt/music /mnt/lightshow /mnt/boombox}"
LOSETUP_CMD="${LOSETUP_CMD:-losetup}"
MOUNTINFO_PATH="${MOUNTINFO_PATH:-/proc/self/mountinfo}"
HOLD_FILE="${TESLAPI_GADGET_HOLD_FILE:-/run/teslapi/gadget-hold}"

refuse() {
    echo "error: $*; refusing to enable the USB gadget" >&2
    exit 1
}

check_images_released() {
    if [ -e "$HOLD_FILE" ]; then
        refuse "gadget hold is set ($HOLD_FILE: $(head -c 300 "$HOLD_FILE" 2>/dev/null || true))"
    fi
    [ -r "$MOUNTINFO_PATH" ] || refuse "cannot read $MOUNTINFO_PATH"

    local images=() img
    for img in "$BACKING_DIR"/*_disk.bin; do
        [ -e "$img" ] && images+=("$img")
    done

    # mountinfo (proc(5)): field 5 = mount point, field 6 = per-mount options, and
    # after the " - " separator: fstype, then mount source. Print the options of any
    # mount on a backing-image mount point or whose source is a backing image.
    local held
    held="$(awk -v dirs="$MOUNT_DIRS" -v imgs="${images[*]+${images[*]}}" '
        BEGIN {
            n = split(dirs, d, " "); for (i = 1; i <= n; i++) if (d[i] != "") want[d[i]] = 1
            n = split(imgs, m, " "); for (i = 1; i <= n; i++) if (m[i] != "") want[m[i]] = 1
        }
        {
            src = ""
            for (i = 7; i <= NF; i++) if ($i == "-") { src = $(i + 2); break }
            if (($5 in want) || (src in want)) print $5, $6, src
        }' "$MOUNTINFO_PATH")" || refuse "could not parse $MOUNTINFO_PATH"

    local mp opts src
    while read -r mp opts src; do
        [ -z "$mp" ] && continue
        case ",$opts," in
            *,ro,*) echo "  $mp is mounted read-only ($src); allowed" ;;
            *) refuse "$mp is still mounted read-write ($src)" ;;
        esac
    done <<< "$held"

    local out name ro
    for img in ${images[@]+"${images[@]}"}; do
        out="$("$LOSETUP_CMD" --list --noheadings --raw --output NAME,RO --associated "$img" 2>&1)" \
            || refuse "could not query loop devices for $img: $out"
        while read -r name ro; do
            [ -z "$name" ] && continue
            if [ "$ro" != "1" ]; then
                refuse "$img is still attached read-write to $name"
            fi
            echo "  $img has read-only loop $name; allowed"
        done <<< "$out"
    done
}

if [ -d "$GADGET" ]; then
    echo "Gadget already configured at $GADGET"
    exit 0
fi

check_images_released
if [ "${TESLAPI_GADGET_CHECK_ONLY:-0}" = "1" ]; then
    echo "Backing images released; safe to enable."
    exit 0
fi

# Load modules (safe if already loaded)
modprobe dwc2 || true
modprobe libcomposite || true

# Ensure configfs is mounted
if ! mountpoint -q /sys/kernel/config 2>/dev/null; then
    mount -t configfs none /sys/kernel/config 2>/dev/null || true
fi

mkdir -p "$GADGET"
cd "$GADGET"

echo 0x1d6b > idVendor    # Linux Foundation
echo 0x0104 > idProduct   # Multifunction Composite Gadget
echo 0x0100 > bcdDevice
echo 0x0200 > bcdUSB

mkdir -p strings/0x409
echo "TeslaPi" > strings/0x409/manufacturer
echo "TeslaPi USB Drive" > strings/0x409/product
# Use Pi serial number or machine-id as serial
if [ -f /proc/cpuinfo ]; then
    SERIAL=$(grep Serial /proc/cpuinfo | cut -d: -f2 | tr -d ' ' || echo "unknown")
else
    SERIAL="unknown"
fi
echo "$SERIAL" > strings/0x409/serialnumber

mkdir -p configs/c.1/strings/0x409
echo "TeslaPi Config" > configs/c.1/strings/0x409/configuration
echo 250 > configs/c.1/MaxPower

# Create mass storage functions for each existing backing file
DRIVE_COUNT=0
for drive in cam music lightshow boombox; do
    img="$BACKING_DIR/${drive}_disk.bin"
    if [ -f "$img" ]; then
        mkdir -p "functions/mass_storage.${drive}"
        echo 1 > "functions/mass_storage.${drive}/stall"
        echo 0 > "functions/mass_storage.${drive}/lun.0/cdrom"
        echo 0 > "functions/mass_storage.${drive}/lun.0/ro"
        echo 0 > "functions/mass_storage.${drive}/lun.0/nofua"
        echo "$img" > "functions/mass_storage.${drive}/lun.0/file"
        ln -sf "functions/mass_storage.${drive}" "configs/c.1/"
        DRIVE_COUNT=$((DRIVE_COUNT + 1))
        echo "  Added $drive ($img)"
    fi
done

if [ "$DRIVE_COUNT" -eq 0 ]; then
    echo "ERROR: No backing files found in $BACKING_DIR/. Cannot enable gadget."
    # Clean up the empty gadget
    rmdir configs/c.1/strings/0x409 2>/dev/null || true
    rmdir configs/c.1 2>/dev/null || true
    rmdir strings/0x409 2>/dev/null || true
    cd /
    rmdir "$GADGET" 2>/dev/null || true
    exit 1
fi

# Activate
UDC=$(ls /sys/class/udc 2>/dev/null | head -1)
if [ -n "$UDC" ]; then
    echo "$UDC" > UDC
    echo "USB gadget enabled with $DRIVE_COUNT drive(s) on UDC $UDC"
else
    echo "WARNING: No UDC found. Gadget configured but not activated."
    echo "This may mean dwc2 is not loaded or the hardware does not support USB gadget mode."
fi
