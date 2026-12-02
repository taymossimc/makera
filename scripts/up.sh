#!/bin/sh
# Build and start the stack. USB devices are attached only when present.
set -eu
EXTRA_ARGS="$*"
cd "$(dirname "$0")/.."
mkdir -p jobs/timelapses jobs/portal config
./scripts/init-secrets.sh
export HOST_UID="$(id -u)"
export HOST_GID="$(id -g)"
export DIALOUT_GID="$(getent group dialout | cut -d: -f3)"
export VIDEO_GID="$(getent group video | cut -d: -f3)"
export PLUGDEV_GID="$(getent group plugdev | cut -d: -f3 || echo 46)"
set -- -f compose.yaml
if [ -e /dev/carvera ]; then
    export CARVERA_TTY_DEVICE="$(readlink -f /dev/carvera)"
elif [ -e /dev/ttyUSB0 ]; then
    export CARVERA_TTY_DEVICE=/dev/ttyUSB0
fi
if [ -n "${CARVERA_TTY_DEVICE:-}" ]; then
    set -- "$@" -f compose.machine.yaml
    echo "Carvera serial port: $CARVERA_TTY_DEVICE"
else
    echo "No Carvera serial port yet. The controller will start without the CNC."
fi
if [ -e /dev/carvera-cam ]; then
    export CARVERA_CAM_DEVICE=/dev/carvera-cam
elif [ -e /dev/video0 ]; then
    export CARVERA_CAM_DEVICE=/dev/video0
else
    for dev in /dev/video*; do
        [ -e "$dev" ] || continue
        if v4l2-ctl -d "$dev" --info 2>/dev/null | grep -q 'Video Capture'; then
            export CARVERA_CAM_DEVICE=$dev
            break
        fi
    done
fi
if [ -n "${CARVERA_CAM_DEVICE:-}" ]; then
    set -- "$@" -f compose.camera.yaml
    echo "Camera: $CARVERA_CAM_DEVICE"
else
    echo "No webcam found. The camera inset will wait for one."
fi
if [ -e /dev/carvera-shuttle ]; then
    export CARVERA_SHUTTLE_DEVICE=/dev/carvera-shuttle
else
    for uev in /sys/class/hidraw/hidraw*/device/uevent; do
        [ -e "$uev" ] || continue
        if grep -qi '00000B33:00000020' "$uev" 2>/dev/null; then
            devname="$(basename "$(dirname "$(dirname "$uev")")")"
            if [ -e "/dev/$devname" ]; then
                export CARVERA_SHUTTLE_DEVICE="/dev/$devname"
                break
            fi
        fi
    done
fi
if [ -n "${CARVERA_SHUTTLE_DEVICE:-}" ]; then
    set -- "$@" -f compose.shuttle.yaml
    echo "ShuttleXpress jog wheel: $CARVERA_SHUTTLE_DEVICE"
fi
if [ -n "${EXTRA_ARGS:-}" ]; then
    # shellcheck disable=SC2086
    exec docker compose "$@" up -d $EXTRA_ARGS
fi
exec docker compose "$@" up -d --build
