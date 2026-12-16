#!/usr/bin/env bash
set -euo pipefail

# Configure Ubuntu 24.04 on Oracle Cloud (OCI) for AI Options Intelligence:
# 1. Open HTTP (80) and HTTPS (443) in OCI's local iptables firewall
# 2. Add 4G swapfile for reliable container builds on 6-12 GB ARM VMs
# 3. Install Docker Engine + Docker Compose plugin

export DEBIAN_FRONTEND=noninteractive

echo "[1/3] Opening ports 80 and 443 in iptables..."
if ! sudo iptables -C INPUT -p tcp --dport 80 -m state --state NEW -j ACCEPT 2>/dev/null; then
  sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 80 -j ACCEPT || sudo iptables -I INPUT 1 -m state --state NEW -p tcp --dport 80 -j ACCEPT
fi
if ! sudo iptables -C INPUT -p tcp --dport 443 -m state --state NEW -j ACCEPT 2>/dev/null; then
  sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 443 -j ACCEPT || sudo iptables -I INPUT 1 -m state --state NEW -p tcp --dport 443 -j ACCEPT
fi

sudo apt-get update -y
sudo apt-get install -y ca-certificates curl git iptables-persistent
sudo netfilter-persistent save

echo "[2/3] Ensuring 4G swapfile..."
if ! swapon --show | grep -q '/swapfile'; then
  sudo fallocate -l 4G /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count=4096
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  if ! grep -q '/swapfile' /etc/fstab; then
    echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  fi
fi

echo "[3/3] Installing Docker Engine and Compose plugin..."
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sudo sh
fi
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER" || true

mkdir -p "$HOME/trading-tool"
echo "[OK] Ubuntu OCI host bootstrap complete."
