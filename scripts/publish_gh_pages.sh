#!/usr/bin/env bash
set -euo pipefail

# 将纯静态日报产物目录（默认 ./site）安全发布到 GitHub Pages 的 gh-pages 分支。
# 注意：本脚本只发布纯静态 HTML/CSS，绝不包含 .env 或任何 API 密钥。

SITE_DIR="${1:-site}"
BRANCH="${GH_PAGES_BRANCH:-gh-pages}"
REPO_URL="${GH_PAGES_REPO:-$(git config --get remote.origin.url || true)}"

if [[ ! -d "$SITE_DIR" ]]; then
  echo "[publish_gh_pages] 错误：静态目录不存在: $SITE_DIR" >&2
  exit 1
fi

if [[ -z "$REPO_URL" ]]; then
  echo "[publish_gh_pages] 错误：未配置 GH_PAGES_REPO 且当前目录无 git origin" >&2
  exit 1
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

cp -R "$SITE_DIR"/. "$TMP_DIR"/
touch "$TMP_DIR/.nojekyll"

cd "$TMP_DIR"
git init -q
git checkout -q -b "$BRANCH"
git config user.name "${GIT_AUTHOR_NAME:-gbpush-bot}"
git config user.email "${GIT_AUTHOR_EMAIL:-gbpush-bot@users.noreply.github.com}"
git add -A

COMMIT_MSG="chore(site): update daily digest $(date '+%Y-%m-%d %H:%M:%S %Z')"
git commit -q -m "$COMMIT_MSG"
git push --force "$REPO_URL" "$BRANCH:$BRANCH"

echo "[publish_gh_pages] 已发布 $SITE_DIR 到 $BRANCH 分支"
