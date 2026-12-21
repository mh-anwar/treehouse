#!/bin/bash
# Runs as root on a VM's first start from a base image: its own identity and LAN address.
# Env: VM_NAME LAN_MAC LAN_IP LAN_PREFIXLEN PEERS("ip=name ...") PEER_KEY_B64 PEER_PUB
set -euo pipefail
hostnamectl set-hostname "$VM_NAME"
sed -i '/^127\.0\.1\.1 /d; /# vmlab-peer$/d' /etc/hosts
echo "127.0.1.1 $VM_NAME" >> /etc/hosts
for p in $PEERS; do echo "${p%%=*} ${p#*=}  # vmlab-peer" >> /etc/hosts; done

# fresh machine-id and SSH host keys (clones of one base image must not share them)
rm -f /etc/machine-id /var/lib/dbus/machine-id
systemd-machine-id-setup
rm -f /etc/ssh/ssh_host_*
ssh-keygen -A >/dev/null

# The private LAN (QEMU stream netdev to the lab hub). Static, like a home LAN with reserved addresses.
cat > /etc/netplan/60-vmlab-lan.yaml <<EOF
network:
  version: 2
  renderer: networkd
  ethernets:
    lan0:
      match:
        macaddress: "$LAN_MAC"
      set-name: lan0
      dhcp4: false
      addresses: [$LAN_IP/$LAN_PREFIXLEN]
EOF
chmod 600 /etc/netplan/60-vmlab-lan.yaml
netplan generate

# Peer key: every lab VM can SSH every other one over the LAN (when the firewall lets it).
install -d -m 700 -o lab -g lab /home/lab/.ssh
echo "$PEER_KEY_B64" | base64 -d > /home/lab/.ssh/id_ed25519
echo "$PEER_PUB" > /home/lab/.ssh/id_ed25519.pub
grep -qF "$PEER_PUB" /home/lab/.ssh/authorized_keys || echo "$PEER_PUB" >> /home/lab/.ssh/authorized_keys
chown lab:lab /home/lab/.ssh/*
chmod 600 /home/lab/.ssh/id_ed25519
echo "personalized $VM_NAME lan=$LAN_IP mac=$LAN_MAC"
