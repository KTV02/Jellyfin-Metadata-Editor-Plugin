#!/bin/sh
# Enable the privacy hooks for this clone (run once after cloning).
set -e
cd "$(git rev-parse --show-toplevel)"
git config core.hooksPath .githooks
chmod +x .githooks/* tools/privacy_check.py
echo "Privacy hooks enabled (.githooks)."
email=$(git config user.email || true)
case "$email" in
  *@users.noreply.github.com) echo "Commit e-mail: $email" ;;
  *) echo "Note: set a GitHub no-reply commit e-mail for this repository, e.g."
     echo "  git config user.email <id>+<username>@users.noreply.github.com" ;;
esac
