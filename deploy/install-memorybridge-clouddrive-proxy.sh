#!/bin/sh
set -eu

# Run only after a scoped recovery point is verified.
# Relay authorization, private keys and CloudDrive settings are prepared separately.
repo_dir=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
explicit_repo=false
activate=false
for argument in "$@"; do
    case "$argument" in
        --activate) activate=true ;;
        --*) echo 'usage: install-memorybridge-clouddrive-proxy.sh [REPO_DIR] [--activate]' >&2; exit 2 ;;
        *)
            if [ "$explicit_repo" = true ]; then
                echo 'only one repository directory may be specified' >&2
                exit 2
            fi
            repo_dir=$argument
            explicit_repo=true
            ;;
    esac
done
if [ "$(id -u)" -ne 0 ]; then
    echo 'root required' >&2
    exit 1
fi
install -d -m 0755 /usr/local/libexec
install -d -m 0700 /etc/memorybridge-clouddrive-proxy
install -m 0755 "$repo_dir/scripts/memorybridge_clouddrive_proxy.py" /usr/local/libexec/memorybridge-clouddrive-proxy.py
install -m 0644 "$repo_dir/deploy/systemd/memorybridge-clouddrive-proxy.service" /etc/systemd/system/memorybridge-clouddrive-proxy.service
/usr/bin/python3 /usr/local/libexec/memorybridge-clouddrive-proxy.py --check-config
systemd-analyze verify /etc/systemd/system/memorybridge-clouddrive-proxy.service
systemctl daemon-reload
if [ "$activate" = true ]; then
    systemctl enable memorybridge-clouddrive-proxy.service
    systemctl restart memorybridge-clouddrive-proxy.service
fi
