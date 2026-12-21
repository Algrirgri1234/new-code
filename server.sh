#!/usr/bin/env bash
# Run this inside Oracle Cloud Shell. It creates a free (Always Free) Oracle server and
# installs the bot on it, so the bot keeps running 24/7.
# Safe to run again: it reuses the network and the server it made before.
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="https://github.com/Algrirgri1234/new-code"
NAME="perps-desk"
KEY="$HOME/.ssh/perps_desk_rsa"   # RSA, because Cloud Shell runs in FIPS mode and refuses ed25519
ERR="$(mktemp)"
say() { printf "\n\033[1;33m==> %s\033[0m\n" "$1"; }
die() { printf "\n\033[1;31m❌ %s\033[0m\n" "$1"; exit 1; }
nn() { [ -n "$1" ] && [ "$1" != "null" ]; }
run() {  # run a command; on failure show its error and return non-zero
  local out
  if ! out=$("$@" 2>"$ERR"); then
    { echo "----"; tail -n 12 "$ERR"; echo "----"; } >&2
    return 1
  fi
  printf "%s" "$out"
}

command -v oci >/dev/null 2>&1 || die "Run this inside Oracle Cloud Shell (the oci command is missing)."

say "1/6 your Oracle account"
C="${OCI_TENANCY:-}"
nn "$C" || C=$(run oci iam availability-domain list --query 'data[0]."compartment-id"' --raw-output)
nn "$C" || die "Could not read your tenancy."
AD=$(run oci iam availability-domain list --compartment-id "$C" --query 'data[0].name' --raw-output)
nn "$AD" || die "Could not read your availability domain."
echo "region ${OCI_REGION:-?} · $AD"

say "2/6 network (VCN, internet gateway, subnet)"
VCN=$(run oci network vcn list --compartment-id "$C" --display-name perps-vcn --query 'data[0].id' --raw-output)
if ! nn "$VCN"; then
  VCN=$(run oci network vcn create --compartment-id "$C" --display-name perps-vcn --cidr-blocks '["10.20.0.0/16"]' \
        --dns-label perpsvcn --wait-for-state AVAILABLE --query 'data.id' --raw-output) || die "Could not create the network."
fi
IGW=$(run oci network internet-gateway list --compartment-id "$C" --vcn-id "$VCN" --query 'data[0].id' --raw-output)
if ! nn "$IGW"; then
  IGW=$(run oci network internet-gateway create --compartment-id "$C" --vcn-id "$VCN" --is-enabled true \
        --display-name perps-igw --wait-for-state AVAILABLE --query 'data.id' --raw-output) || die "Could not create the internet gateway."
fi
RT=$(run oci network vcn get --vcn-id "$VCN" --query 'data."default-route-table-id"' --raw-output)
nn "$RT" || die "Could not read the route table."
run oci network route-table update --rt-id "$RT" --force \
    --route-rules "[{\"destination\":\"0.0.0.0/0\",\"destinationType\":\"CIDR_BLOCK\",\"networkEntityId\":\"$IGW\"}]" >/dev/null \
    || die "Could not add the internet route."
SUB=$(run oci network subnet list --compartment-id "$C" --vcn-id "$VCN" --display-name perps-subnet --query 'data[0].id' --raw-output)
if ! nn "$SUB"; then
  SUB=$(run oci network subnet create --compartment-id "$C" --vcn-id "$VCN" --display-name perps-subnet \
        --cidr-block 10.20.0.0/24 --dns-label perpssub --wait-for-state AVAILABLE --query 'data.id' --raw-output) \
        || die "Could not create the subnet."
fi
echo "network ready"

say "3/6 SSH key"
mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
[ -f "$KEY" ] || ssh-keygen -q -t rsa -b 4096 -N "" -f "$KEY" -C perps-desk || die "Could not make an SSH key."
echo "key ready"

say "4/6 the free server"
INST=$(run oci compute instance list --compartment-id "$C" --display-name "$NAME" --lifecycle-state RUNNING --query 'data[0].id' --raw-output)
if ! nn "$INST"; then
  STOPPED=$(run oci compute instance list --compartment-id "$C" --display-name "$NAME" --lifecycle-state STOPPED --query 'data[0].id' --raw-output)
  if nn "$STOPPED"; then
    echo "starting your stopped server…"
    run oci compute instance action --instance-id "$STOPPED" --action START --wait-for-state RUNNING >/dev/null && INST="$STOPPED"
  fi
fi
if ! nn "$INST"; then
  CI="$(mktemp)"
  cat > "$CI" <<EOF
#!/bin/bash
fallocate -l 2G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile && echo '/swapfile none swap sw 0 0' >> /etc/fstab
export DEBIAN_FRONTEND=noninteractive
apt-get update -y
apt-get install -y git python3-venv python3-pip
sudo -u ubuntu git clone $REPO /home/ubuntu/new-code
touch /home/ubuntu/.perps_ready
EOF
  for SHAPE in VM.Standard.E2.1.Micro VM.Standard.A1.Flex; do
    OFFERED=$(run oci compute shape list --compartment-id "$C" --availability-domain "$AD" \
              --query "data[?shape=='$SHAPE'].shape | [0]" --raw-output)
    if ! nn "$OFFERED"; then echo "$SHAPE isn't offered here, skipping"; continue; fi
    IMG=$(run oci compute image list --compartment-id "$C" --operating-system "Canonical Ubuntu" \
          --operating-system-version "22.04" --shape "$SHAPE" --sort-by TIMECREATED --sort-order DESC \
          --query 'data[0].id' --raw-output)
    if ! nn "$IMG"; then echo "no Ubuntu 22.04 image for $SHAPE, skipping"; continue; fi
    EXTRA=()
    [ "$SHAPE" = "VM.Standard.A1.Flex" ] && EXTRA=(--shape-config '{"ocpus":1,"memoryInGBs":6}')
    echo "creating a free $SHAPE server… (1-3 minutes)"
    INST=$(run oci compute instance launch --compartment-id "$C" --availability-domain "$AD" --shape "$SHAPE" \
           "${EXTRA[@]}" --image-id "$IMG" --subnet-id "$SUB" --assign-public-ip true --display-name "$NAME" \
           --ssh-authorized-keys-file "$KEY.pub" --user-data-file "$CI" --wait-for-state RUNNING \
           --query 'data.id' --raw-output) && nn "$INST" && break
    echo "⚠️ $SHAPE didn't work (see the message above), trying the other free option"
    INST=""
  done
fi
nn "$INST" || die "Oracle couldn't make a free server right now (usually 'Out of host capacity'). Try again later: bash ~/new-code/server.sh"
IP=$(run oci compute instance list-vnics --instance-id "$INST" --query 'data[0]."public-ip"' --raw-output)
nn "$IP" || die "The server has no public IP address."
echo "$IP" > "$DIR/.server_ip"
echo "server: $IP"

say "5/6 waiting for the server to finish its first boot (2-6 minutes)"
SSHO=(-i "$KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 -o BatchMode=yes)
ready=0
for i in $(seq 1 60); do
  if ssh "${SSHO[@]}" "ubuntu@$IP" "test -f ~/.perps_ready" 2>/dev/null; then ready=1; break; fi
  printf "."
  sleep 10
done
echo
[ "$ready" = 1 ] || die "The server isn't ready after 10 minutes. Run this again in a few minutes: bash ~/new-code/server.sh"

say "6/6 installing the bot on the server"
if [ -f "$DIR/.env" ]; then
  scp -q "${SSHO[@]}" "$DIR/.env" "ubuntu@$IP:/home/ubuntu/new-code/.env" || die "Could not copy your settings to the server."
  echo "copied your settings (.env) to the server"
fi
ssh "${SSHO[@]}" "ubuntu@$IP" "cd ~/new-code && git pull -q; PERPS_NONINTERACTIVE=1 bash install.sh" </dev/null
pkill -f "$DIR/bot.py" 2>/dev/null   # the copy in Cloud Shell isn't needed any more

printf "\n\033[1;32m✅ Done. Your bot runs 24/7 on your free server (%s).\033[0m\n" "$IP"
cat <<TXT
Next: send any message (like hi) to your bot in Telegram. It connects within a minute.
Later, to reach the server from Cloud Shell:  ssh -i ~/.ssh/perps_desk_rsa ubuntu@$IP
TXT
