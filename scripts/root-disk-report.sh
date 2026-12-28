#!/bin/sh
# Read-only Linux host inventory. Review paths and container names before sharing.
set -u
export LC_ALL=C
printf '\nRoot filesystem and inodes\n'
df -h /
df -i /
printf '\nLargest root directories (parent totals include children)\n'
du -x -h --max-depth=2 / | sort -hr | head -40
printf '\nLargest regular files above 100 MiB (allocated space)\n'
find / -xdev -type f -size +100M -exec du -h -- {} + | sort -hr | head -30
if command -v journalctl >/dev/null; then
    journalctl --disk-usage
fi
if command -v docker >/dev/null; then
    printf '\nDocker storage location and usage\n'
    docker info --format '{{.DockerRootDir}}'
    docker system df
    docker ps -a --size --format '{{.Names}}  {{.Size}}'
    printf '\nLargest container logs (current file only)\n'
    docker ps -aq | while read -r id; do
        log=$(docker inspect -f '{{.LogPath}}' "$id") || continue
        [ -n "$log" ] && [ -f "$log" ] || continue
        printf '%s  %s\n' "$(du -h -- "$log" | cut -f1)" "$(docker inspect -f '{{.Name}}' "$id")"
    done | sort -hr | head -20
fi
if command -v lsof >/dev/null; then
    printf '\nDeleted root files still open (bytes, process, PID)\n'
    lsof -nP -a +L1 / 2>/dev/null | awk '$5=="REG" && $7 ~ /^[0-9]+$/ && !seen[$6,$9]++ {print $7,$1,$2}' | sort -rn | head -20
fi
