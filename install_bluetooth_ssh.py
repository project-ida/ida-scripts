#!/usr/bin/env python3
"""Install or update Bluetooth SSH on this computer and all listed computers.

First-time setup
    Run from the ida-scripts checkout as the user who normally connects
    over SSH. Leave LAN access available. Every machine needs a powered
    Bluetooth Classic adapter, BlueZ, /usr/bin/python3 with python3-gi,
    RFCOMM, systemd, sudo, OpenSSH and an SSH server on 127.0.0.1:22.
    Verify SSH fingerprints by LAN IPv4 address from each account to each
    destination in advance. The installer never accepts new host keys.

    Set COMPUTER_NAME on the setup computer with python3 set_env.py, then
    open a new terminal. This is its name on the other computers.

    Create ~/.config/ida-bluetooth/computers.txt outside the repository.
    List only the other machines, one unique name and LAN IPv4 address
    per line separated by whitespace. Blank lines and # comments are OK.

        pi-a 192.0.2.10
        pi-b 192.0.2.11

    If you have pis.txt, rename it to computers.txt. Use --hosts PATH on
    both commands for another location. From the checkout run

        python3 setup_bluetooth_pairings.py --mesh
        python3 install_bluetooth_ssh.py

    Omit --mesh from pairing to make links only from the setup computer.
    The installer installs the same software in either case. Enter the
    common SSH username on the other machines when prompted. Each remote
    installation uses two verified LAN SSH sessions and may prompt for
    sudo. No passwords are saved. The setup computer's SSH source IPv4
    address is used as its host-key label on each peer. Supply --local-ip
    only if you originally verified a different address.

Everyday use
    Run these commands from any directory on any installed machine

        btssh operator@pi-a
        btssh operator@192.0.2.10
        btssh admin@bench
        btsftp operator@pi-b
        btsftp operator@192.0.2.11

    Use the destination's username and either its name or the IPv4 address
    saved at installation. Each account used for setup has its own private
    address book and host-key labels. If an IP changes, connect by name.
    Bluetooth connections need no LAN access. Any paired and trusted
    device with an authenticated encrypted link can reach the SSH login
    prompt. Check SSH rules for loopback clients, since sshd sees the
    connection as coming from 127.0.0.1. To prevent new connections from
    a device, remove its pairing or trust in BlueZ.

Updates and new computers
    For software updates, git pull on the setup computer, then rerun this
    installer. A pull alone updates the checkout. The installer deploys
    bt_ssh.py and creates btssh, btsftp and the compatible ida-bt command.
    A changed receiver or service unit requires a restart and disconnects
    active Bluetooth sessions, so use LAN or a local terminal for updates.
    Updating an address book alone leaves a running receiver in place.

    To add a machine, verify its host keys in both directions, add its row
    to computers.txt and rerun both commands with all machines online.
    Pairing reuses existing bonds. This installer refreshes every address
    book, installs missing services and updates old ones. It does not change
    Bluetooth pairings, sshd, Wi-Fi or firewall settings.

Troubleshooting and removal
    Check the receiver on the affected machine with

        systemctl status ida-bt-ssh.service
        journalctl -u ida-bt-ssh.service -b --no-pager

    To uninstall, use a separate session on that machine and remove the
    files installed by this utility. These steps leave the private address
    book and dedicated non-login account in place.

        sudo systemctl disable --now ida-bt-ssh.service
        sudo rm /etc/systemd/system/ida-bt-ssh.service
        sudo rm /usr/local/bin/btssh /usr/local/bin/btsftp /usr/local/bin/ida-bt
        sudo rm /usr/local/lib/ida-bt-ssh/receiver.py
        sudo systemctl daemon-reload
"""
import argparse
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

from bt_ssh import BASIC, PYTHON, SSH, mac, save_book, verify_pair, workstation_config
from setup_bluetooth_pairings import check_keys, prompt_user, read_config

SOURCE = Path(__file__).resolve().with_name('bt_ssh.py')
UNIT = 'ida-bt-ssh.service'
RECEIVER = '/usr/local/lib/ida-bt-ssh/receiver.py'
SERVICE_USER = '_ida-bt-ssh'
COMMANDS = ('/usr/local/bin/btssh', '/usr/local/bin/btsftp', '/usr/local/bin/ida-bt')


def unit(local):
    return f"""[Unit]
Description=SSH over paired Bluetooth RFCOMM
Wants=bluetooth.service
After=bluetooth.service
StartLimitIntervalSec=0

[Service]
Type=notify
TimeoutStartSec=20
User={SERVICE_USER}
Group={SERVICE_USER}
ExecStart={PYTHON} -I -u {RECEIVER} _serve {mac(local)}
Restart=on-failure
RestartSec=10
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
RemoveIPC=yes
RestrictSUIDSGID=yes
CapabilityBoundingSet=
RestrictAddressFamilies=AF_UNIX AF_INET AF_BLUETOOTH
IPAddressDeny=any
IPAddressAllow=localhost

[Install]
WantedBy=multi-user.target
"""


def activation_script():
    """Apply the same update locally and in the remote sudo session."""
    return f"""for cmd in {' '.join(COMMANDS)}; do
    if [ -e "$cmd" ] || [ -L "$cmd" ]; then
        if [ "$(readlink "$cmd")" != "{RECEIVER}" ]; then
            echo "Refusing to replace an unrelated $cmd." >&2
            exit 1
        fi
    fi
done

if ! getent passwd {SERVICE_USER} >/dev/null; then
    echo 'u {SERVICE_USER} - "Bluetooth SSH receiver" /nonexistent /usr/sbin/nologin' | sudo systemd-sysusers -
fi
if ! getent passwd {SERVICE_USER} | grep -Eq '^{SERVICE_USER}:[^:]*:[1-9][0-9]*:[1-9][0-9]*:Bluetooth SSH receiver:/nonexistent:/usr/sbin/nologin$' ||
   [ "$(id -Gn {SERVICE_USER})" != "{SERVICE_USER}" ]; then
    echo 'Expected a dedicated non-login account and group named {SERVICE_USER}.' >&2
    exit 1
fi

changed=no
if ! cmp -s receiver.py {RECEIVER} || [ ! -x {RECEIVER} ]; then
    sudo install -D -o root -g root -m 0755 receiver.py {RECEIVER}
    changed=yes
fi
if ! cmp -s unit /etc/systemd/system/{UNIT}; then
    sudo install -o root -g root -m 0644 unit /etc/systemd/system/{UNIT}
    sudo systemctl daemon-reload
    changed=yes
fi
for cmd in {' '.join(COMMANDS)}; do
    if [ ! -L "$cmd" ]; then sudo ln -s {RECEIVER} "$cmd"; fi
done
if ! systemctl is-enabled --quiet {UNIT}; then sudo systemctl enable {UNIT}; fi
if [ "$changed" = yes ] || ! systemctl is-active --quiet {UNIT}; then
    if ! sudo systemctl restart {UNIT} || ! systemctl is-active --quiet {UNIT}; then
        sudo journalctl -u {UNIT} -b -n 20 --no-pager >&2
        exit 1
    fi
    echo 'Receiver started.'
else
    echo 'Receiver already current and running.'
fi"""


def install_remote(user, local, peer, ip, book, source):
    dest = user + '@' + ip
    # Transfer the private address book and the standalone runtime over
    # verified SSH. Check the adapter and bond as the login user before sudo.
    stage = f"""set -eu
umask 077
dir=$(mktemp -d /tmp/ida-bt-ssh.XXXXXXXXXX)
trap 'rm -f "$dir/receiver.py" "$dir/unit" "$dir/book"; rmdir "$dir"' EXIT
IFS= read -r book
printf '%s\\n' "$book" > "$dir/book"
cat > "$dir/receiver.py"
{PYTHON} -I "$dir/receiver.py" _prepare {mac(peer)} {mac(local)}
printf '%s' {shlex.quote(unit(peer))} > "$dir/unit"
printf 'BTSSH_STAGE %s\\n' "$dir"
trap - EXIT"""
    payload = json.dumps(book).encode() + b'\n' + source
    result = subprocess.run([SSH, *BASIC, '-T', dest, stage], input=payload, stdout=subprocess.PIPE)
    match = re.fullmatch(rb'BTSSH_STAGE (/tmp/ida-bt-ssh\.[A-Za-z0-9]{10})\n', result.stdout)
    if result.returncode or not match:
        raise RuntimeError('Staging failed. Check LAN SSH and Bluetooth pairing.')
    directory = match[1].decode('ascii')
    activate = f"""set -eu
cd {directory}
trap 'rm -f receiver.py unit book; rmdir {directory}' EXIT
{activation_script()}
{PYTHON} -I receiver.py _book {mac(peer)} < book"""
    if subprocess.run([SSH, *BASIC, '-tt', dest, activate]).returncode:
        raise RuntimeError('Installation or address book update failed. See the errors above.')


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--hosts', type=Path, help='override ~/.config/ida-bluetooth/computers.txt')
    parser.add_argument('--local-ip', type=ipaddress.IPv4Address,
                        help='local host key label if different from the LAN SSH source IPv4')
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error('run as the user who verified the SSH keys, without sudo')
    name, hosts = read_config(args.hosts)
    if args.local_ip and str(args.local_ip) in hosts.values():
        parser.error('--local-ip must differ from the addresses in the computers file')

    path = workstation_config() / 'addresses.json'
    if not path.is_file():
        raise ValueError('Run setup_bluetooth_pairings.py first.')
    entries = json.loads(path.read_text())
    local = mac(entries['workstation'])
    book = {name: (local, str(args.local_ip) if args.local_ip else None)}
    for other, ip in hosts.items():
        if other not in entries:
            raise ValueError(f'{other} is missing from addresses.json. Run setup_bluetooth_pairings.py first.')
        book[other] = (mac(entries[other]), ip)
    if len({addr for addr, _ in book.values()}) != len(book):
        raise ValueError('Duplicate Bluetooth addresses. Check addresses.json.')

    check_keys(hosts)
    verify_pair(local)
    user = prompt_user()
    source = SOURCE.read_bytes()
    print(f'Installing on {name} and {", ".join(hosts)}.', flush=True)
    print('All paired and trusted devices with a secure Bluetooth link can reach SSH.', flush=True)
    with tempfile.TemporaryDirectory(prefix='ida-bt-ssh.') as tmp:
        (Path(tmp) / 'receiver.py').write_bytes(source)
        (Path(tmp) / 'unit').write_text(unit(local))
        if subprocess.run(['/bin/sh', '-eu', '-c', activation_script()], cwd=tmp).returncode:
            raise RuntimeError(f'Local installation failed. Check systemctl status {UNIT}.')
    save_book(local, book)
    failed = []
    for other, ip in hosts.items():
        peer = book[other][0]
        print(f'Updating {other} via LAN SSH. You may be prompted for sudo.', flush=True)
        try:
            verify_pair(local, peer)
            install_remote(user, local, peer, ip, book, source)
        except (OSError, RuntimeError, ValueError) as exc:
            failed.append(other)
            print(f'{other}: {exc}', file=sys.stderr, flush=True)
    if failed:
        raise RuntimeError('Incomplete on ' + ', '.join(failed) + '. Fix and rerun this installer.')
    print('All machines updated. Use btssh USER@HOST or btsftp USER@HOST with a name or saved IPv4 address.')


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        sys.exit(f'install_bluetooth_ssh: {exc}')
