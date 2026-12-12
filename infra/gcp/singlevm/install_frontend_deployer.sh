#!/usr/bin/env bash
# Let the frontend deployer's OS Login account run the frontend release, and nothing
# else, as root. Run once on the VM as an administrator:
#   sudo bash install_frontend_deployer.sh sa_<unique id of weaves-frontend-deploy>
set -euo pipefail
user="${1:?usage: install_frontend_deployer.sh <os-login user of the frontend deployer>}"
if [[ ! "$user" =~ ^sa_[0-9]+$ ]]; then
  printf 'Expected a service-account OS Login user (sa_<digits>), got %s\n' "$user" >&2
  exit 1
fi
rule="/etc/sudoers.d/weaves-frontend-deploy"
staged="$(mktemp)"
trap 'rm -f "$staged"' EXIT
printf '%s ALL=(root) NOPASSWD: /usr/bin/python3 /opt/weaves/singlevm/deploy_frontend.py *\n' "$user" > "$staged"
visudo -cf "$staged"
install -m 0440 -o root -g root "$staged" "$rule"
printf 'Installed %s for %s\n' "$rule" "$user"
