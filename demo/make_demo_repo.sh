#!/usr/bin/env bash
# Builds the demo: a clone of ember (a Redis-compatible server in Go) plus four
# small commits on top. One of them quietly breaks TTL. It is NOT the newest
# commit, so "blame the last commit" gives the wrong answer.
#
#   ./demo/make_demo_repo.sh /tmp/ember-demo
set -euo pipefail
dest="${1:-/tmp/ember-demo}"
rm -rf "$dest"
git clone -q https://github.com/asthhh/ember "$dest"
cd "$dest"
export GIT_AUTHOR_NAME="demo" GIT_AUTHOR_EMAIL="demo@example.com"
export GIT_COMMITTER_NAME="demo" GIT_COMMITTER_EMAIL="demo@example.com"

commit() { git commit -qam "$1"; echo "  $(git log -1 --format='%h %s')"; }

sed -i 's/nb := make(\[\]string, max(8, 2\*len(d.buf)))/nb := make([]string, max(16, 2*len(d.buf)))/' internal/store/deque.go
commit "deque: start with 16 slots to avoid early regrowth"

sed -i 's/"uptime_in_seconds", int64(time.Since(s.started).Seconds()))/"uptime_in_seconds", int64(time.Since(s.started).Seconds()),\n\t\t"uptime_in_days", int64(time.Since(s.started).Hours()\/24))/' internal/server/commands.go
commit "INFO: also report uptime in days"

# The bug: TTL now rounds down, so EXPIRE k 100 followed by TTL k says 99.
sed -i 's|c.w.Int((ms + 500) / 1000)|c.w.Int((ms - 1) / 1000) // never report more time than is left|' internal/server/commands.go
commit "TTL: round down so a key never outlives the TTL we report"

sed -i 's/if b.Len() > 128 {/if b.Len() > 256 {/' internal/server/server.go
commit "Show longer argument previews in unknown-command errors"

gofmt -l . && go vet ./...
echo "demo repo ready at $dest"
