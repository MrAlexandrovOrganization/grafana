#!/bin/sh
# Run from a verified git archive on WSL. Keep the previous release for rollback.
set -eu
umask 077
base="$HOME/.local/share/music-grafana"
units="$HOME/.config/systemd/user"
mkdir -p "$base" "$units"
for name in music-grafana.service music-grafana.timer; do
    dest="$units/$name"
    if [ -e "$dest" ] || [ -L "$dest" ]; then
        [ "$(readlink "$dest")" = "$base/current/systemd/$name" ] || exit 1
    fi
done
release=$(mktemp -d "$base/release.XXXXXXXX")
mkdir "$release/music" "$release/scripts" "$release/systemd"
cp music/dashboard.py music/refresh.py "$release/music/"
cp scripts/grafana-probes.py "$release/scripts/"
cp systemd/music-grafana.service systemd/music-grafana.timer "$release/systemd/"
systemd-analyze --user verify "$release/systemd/"music-grafana.*
if [ -L "$base/current" ]; then
    ln -sfn "$(readlink "$base/current")" "$base/previous"
fi
ln -s "$release" "$release.link"
mv -Tf "$release.link" "$base/current"
for name in music-grafana.service music-grafana.timer; do
    ln -sfn "$base/current/systemd/$name" "$units/$name"
done
systemctl --user daemon-reload
systemctl --user start music-grafana.service
systemctl --user enable --now music-grafana.timer
