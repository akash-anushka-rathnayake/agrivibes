#!/usr/bin/env bash
# One-time setup of an Ubuntu 24.04 EC2 instance for AgriVibe. Run it on the server, as the ubuntu user:
#
#   curl -fsSL https://raw.githubusercontent.com/<you>/agrivibes/main/deploy/ec2-setup.sh -o ec2-setup.sh
#   bash ec2-setup.sh https://github.com/<you>/agrivibes.git
#
# It installs Docker with Compose, adds swap (the backend's build needs more than 1 GB), and clones the fork.
# It never writes your keys: you create .env yourself afterwards (docs/deployment.md, step 5).
set -euo pipefail

REPO="${1:?usage: bash ec2-setup.sh <your fork's git URL>}"

echo "==> Docker Engine and the Compose plugin, from Docker's apt repository"
sudo apt-get update -y
sudo apt-get install -y ca-certificates curl git
sudo install -m 0755 -d /etc/apt/keyrings
sudo curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
sudo chmod a+r /etc/apt/keyrings/docker.asc
echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] \
https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
  | sudo tee /etc/apt/sources.list.d/docker.list >/dev/null
sudo apt-get update -y
sudo apt-get install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
sudo usermod -aG docker "$USER"
sudo systemctl enable --now docker

echo "==> 2 GB swap, so the image builds do not run out of memory"
if ! swapon --show | grep -q /swapfile; then
  sudo fallocate -l 2G /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

echo "==> Your fork"
if [ ! -d "$HOME/agrivibes" ]; then
  git clone "$REPO" "$HOME/agrivibes"
fi

cat <<'NEXT'

Done. Next:
  1. Log out and back in (so your user can run docker without sudo).
  2. cd ~/agrivibes && cp .env.example .env && nano .env    # fill in every key, FRONTEND_PORT=80
  3. chmod 600 .env
  4. docker compose up -d --build
  5. docker compose ps                                       # all three healthy
NEXT
