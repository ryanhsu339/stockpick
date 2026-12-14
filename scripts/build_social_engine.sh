#!/usr/bin/env bash
# Render build step for the News card (social_brief.py, dash_app._news_card).
#
# 1. Fetches the last30days engine at the commit pinned in social_brief.py
#    into vendor/last30days.
# 2. Downloads Go (checksum-verified) into a temp folder and compiles the
#    news-rss-pp-cli tool (Google/Bing News RSS) into ./bin, where
#    social_brief looks for it.
#
# Both folders are git-ignored; they exist only in the build output Render
# deploys. Nothing here is fatal: if a step fails the deploy still goes
# ahead, and the News card shows without news (step 2) or stays hidden
# (step 1) until the next build.
set -uo pipefail
cd "$(dirname "$0")/.."

GO_VERSION=1.27.4
GO_SHA256=7226736c2339719cda28fbf3a54d71aa63bcefe376e98cef00034268dab24840  # go1.27.4.linux-amd64.tar.gz, from go.dev/dl
NEWS_TOOL=github.com/mvanhorn/printing-press-library/library/media-and-entertainment/news-rss/cmd/news-rss-pp-cli
NEWS_TOOL_COMMIT=c511d152aa07135f3cbf100e9da6e2c7d1dc9ede

if ! python -c "import social_brief; social_brief.ensure_engine()"; then
    echo "WARNING: couldn't fetch the last30days engine; the News card will stay hidden." >&2
    exit 0
fi
echo "last30days engine ready."

if [ -x bin/news-rss-pp-cli ]; then
    echo "news-rss-pp-cli already built."
    exit 0
fi

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
if curl -fsSL "https://go.dev/dl/go${GO_VERSION}.linux-amd64.tar.gz" -o "$tmp/go.tgz" \
    && echo "${GO_SHA256}  $tmp/go.tgz" | sha256sum -c --quiet - \
    && echo "Go checksum OK." \
    && tar -C "$tmp" -xzf "$tmp/go.tgz" \
    && mkdir -p bin \
    && GOBIN="$PWD/bin" GOPATH="$tmp/gopath" GOCACHE="$tmp/gocache" GOTOOLCHAIN=local \
        "$tmp/go/bin/go" install "${NEWS_TOOL}@${NEWS_TOOL_COMMIT}"; then
    echo "news-rss-pp-cli built into bin/."
else
    echo "WARNING: couldn't build news-rss-pp-cli; the News card will have no news articles." >&2
fi
exit 0
