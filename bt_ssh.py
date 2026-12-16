#!/usr/bin/env python3
"""Use OpenSSH over Bluetooth Classic between a workstation and Raspberry Pis.

Requirements
    Run setup from the Linux account that ran setup_bluetooth_pairings.py.
    Pair and trust the two adapters in advance. Both machines need BlueZ,
    /usr/bin/python3 with python3-gi, and RFCOMM. The Pi needs its normal SSH
    server listening on 127.0.0.1:22. The workstation needs OpenSSH.

    Use ~/.config/ida-bluetooth/pis.txt (one NAME and IPv4 address per line)
    and addresses.json from the pairing utility. Verify the Pi's SSH host key
    at that IP before setup. Keep these files private. Close desktop pairing
    dialogs and leave Wi-Fi up for testing and installation.

Try one Pi while it is reachable on the LAN
    python3 bt_ssh.py test operator@pi-a
    python3 bt_ssh.py trial operator@pi-a

    A normal SSH connection starts a temporary receiver on the Pi. A second
    SSH login uses RFCOMM to run a diagnostic command, then the receiver
    exits. With password authentication expect two SSH password prompts.
    The test makes no permanent changes. It checks the radio path rather
    than relying on the Pi's Wi-Fi to carry the second SSH session.

    Use trial to open a temporary interactive shell instead. Run hostname,
    whoami and echo "$SSH_CONNECTION" in the shell. Both addresses should
    be 127.0.0.1. Type exit when finished. Keep the initial LAN session
    available during the trial. Install the receiver before relying on it
    for recovery after a Wi-Fi failure.

Enable recovery across reboots
    python3 bt_ssh.py install operator@pi-a

    Run once for each Pi from the workstation. The installer uses two
    host-key-checked LAN SSH sessions and interactive sudo on the Pi. It
    installs /usr/local/lib/ida-bt-ssh/receiver.py and the systemd unit
    /etc/systemd/system/ida-bt-ssh.service. Reinstalling replaces this
    utility's unit and restarts its receiver. A different workstation
    replaces the previous allowed adapter. Each Pi receiver allows just
    one workstation.

    The installer uses systemd-sysusers to create a dedicated, unprivileged
    system account (_ida-bt-ssh) with no login shell. The receiver checks
    the pairing through BlueZ as this account before reporting ready and
    again for each connection. It listens on Bluetooth Classic channel 22
    and accepts only the configured, paired, trusted adapter over an
    authenticated encrypted link. It forwards the byte stream only to
    127.0.0.1:22. Existing SSH authentication and host-key checks still
    apply. SSH logs and rules see 127.0.0.1 as the client, so check any
    special permissions for loopback clients first.
    No Wi-Fi, firewall, pairing or sshd configuration is changed.

Connect from the workstation
    python3 bt_ssh.py ssh operator@pi-a
    python3 bt_ssh.py ssh operator@pi-a 'hostname; echo "$SSH_CONNECTION"'
    python3 bt_ssh.py ssh operator@pi-a 'nmcli device status'
    python3 bt_ssh.py sftp operator@pi-a

    The ssh and sftp actions use Bluetooth exclusively. HostKeyAlias uses
    the verified IP from installation as a label in ~/.ssh/known_hosts.
    The label is saved under ~/.config/ida-bluetooth/ssh/ by Bluetooth
    address. The address need not be routable and the Pi need not have an
    IP address on Wi-Fi. Retain the original known_hosts entry. If it
    changes, verify the Pi's identity before reinstalling. Custom SSH
    config files are ignored. No passwords or private keys are saved.

    One Pi can have up to four concurrent sessions from the workstation.
    The service depends on working Bluetooth, loopback and sshd. It cannot
    recover a powered-off computer or a stalled kernel.

Optional access from selected Pis back to the workstation
    On the workstation, keep LAN access available for setup. Its SSH server
    must listen on 127.0.0.1:22 and use /etc/ssh/ssh_host_ed25519_key.pub
    as its public host key. Supply the Pi login names and the complete list
    of Pis allowed to connect. For example, run on the workstation

        python3 bt_ssh.py install-workstation operator@pi-a operator@pi-b

    This installs the same receiver locally with sudo and replaces its
    allowlist. It also sends this script, the two relevant Bluetooth
    addresses and the workstation's public host key to each Pi account
    over host-key-checked LAN SSH. No sudo or Git checkout is needed on
    the Pis. Client files go in ~/.config/ida-bluetooth/ on each Pi.
    Existing Pi receivers and normal SSH config are untouched.
    Each listed adapter can reach the workstation's SSH login prompt.
    Review any SSH rules that give special access to loopback clients.

    On a configured Pi, use the workstation's login and the literal name
    "workstation". Verify both SSH_CONNECTION addresses are 127.0.0.1.

        ~/.config/ida-bluetooth/bt_ssh.py ssh admin@workstation 'echo "$SSH_CONNECTION"'
        ~/.config/ida-bluetooth/bt_ssh.py ssh admin@workstation

    No LAN IP or Wi-Fi is needed for these logins. Rerun setup with the
    full desired list to add or remove Pis. A Pi that missed the client
    setup needs another run while reachable. If the workstation host key
    changes, verify the new key independently before removing the old
    ~/.config/ida-bluetooth/workstation.known_hosts on each Pi.

Inspect or disable the receiver on either machine
    systemctl status ida-bt-ssh.service
    journalctl -u ida-bt-ssh.service -b --no-pager
    sudo systemctl disable --now ida-bt-ssh.service

    Stop the service from a separate session, since stopping it closes
    active Bluetooth sessions. To uninstall after disabling, run on the Pi
    sudo rm /etc/systemd/system/ida-bt-ssh.service
    sudo rm /usr/local/lib/ida-bt-ssh/receiver.py
    sudo systemctl daemon-reload

    These steps leave the non-login service account in place for reuse.
"""
import argparse
import contextlib
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time

CHANNEL = 22
ENDPOINT = ('127.0.0.1', 22)
PYTHON = '/usr/bin/python3'
SSH = '/usr/bin/ssh'
SFTP = '/usr/bin/sftp'
BASIC = ['-F', '/dev/null', '-oStrictHostKeyChecking=yes', '-oUpdateHostKeys=no',
         '-oConnectTimeout=25', '-oServerAliveInterval=15', '-oServerAliveCountMax=3']
MAC = re.compile(r'(?:[0-9A-F]{2}:){5}[0-9A-F]{2}')
UNIT = 'ida-bt-ssh.service'
RECEIVER = '/usr/local/lib/ida-bt-ssh/receiver.py'
SERVICE_USER = '_ida-bt-ssh'
TARGET = re.compile(r'([A-Za-z0-9_][A-Za-z0-9_.-]*)@([A-Za-z0-9][A-Za-z0-9_.-]*)')


def mac(value):
    if not isinstance(value, str) or not MAC.fullmatch(value.upper()):
        raise ValueError('Expected a Bluetooth adapter address')
    return value.upper()


def verify_pair(local, other, *alternatives):
    from gi.repository import Gio, GLib
    try:
        bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        objects = bus.call_sync('org.bluez', '/', 'org.freedesktop.DBus.ObjectManager',
                                'GetManagedObjects', None, None, Gio.DBusCallFlags.NONE,
                                5000, None).unpack()[0]
    except GLib.Error as exc:
        raise RuntimeError(f'Cannot query BlueZ on the system bus as UID {os.geteuid()}: {exc}') from exc
    for path, item in objects.items():
        adapter = item.get('org.bluez.Adapter1', {})
        if adapter.get('Address', '').upper() == local:
            if not adapter.get('Powered'):
                raise RuntimeError('Bluetooth is powered off')
            break
    else:
        raise RuntimeError('The expected local Bluetooth adapter is missing. Check addresses.json.')
    for peer in (other, *alternatives):
        dev = objects.get(path + '/dev_' + peer.replace(':', '_'), {}).get('org.bluez.Device1', {})
        if dev.get('Paired') and dev.get('Bonded') is not False and dev.get('Trusted'):
            return
    raise RuntimeError('The other adapter must be paired and trusted. Check both ends in BlueZ.')


def radio(local, channel=0):
    sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
    try:
        # Linux bluetooth.h: SOL_BLUETOOTH, BT_SECURITY, BT_SECURITY_HIGH.
        sock.setsockopt(274, 4, bytes((3, 0)))
        sock.bind((local, channel))
        return sock
    except Exception:
        sock.close()
        raise


def pump(left_in, left_out, right):
    """Forward binary SSH packets with bounded buffers and backpressure."""
    fd = right.fileno()
    for descriptor in {left_in, left_out, fd}:
        os.set_blocking(descriptor, False)
    to_right, to_left = bytearray(), bytearray()
    limit = 128 * 1024
    eof = False
    while True:
        reads, writes = [], []
        if not eof:
            if len(to_right) < limit:
                reads.append(left_in)
            if len(to_left) < limit:
                reads.append(fd)
        if to_right:
            writes.append(fd)
        if to_left:
            writes.append(left_out)
        if eof and not writes:
            return
        readable, writable, _ = select.select(reads, writes, [], 15 if eof else None)
        if eof and not writable:
            return
        for src, buf in ((left_in, to_right), (fd, to_left)):
            if src in readable:
                try:
                    data = os.read(src, 32768)
                except BlockingIOError:
                    continue
                except ConnectionResetError:
                    if src != fd:
                        raise
                    # Linux RFCOMM can report a normal peer disconnect as
                    # ECONNRESET. Drain received bytes and let SSH decide
                    # whether the session ended before its exit status arrived.
                    to_right.clear()
                    data = b''
                if not data:
                    eof = True
                buf.extend(data)
        for dest, buf in ((fd, to_right), (left_out, to_left)):
            if dest in writable and buf:
                try:
                    del buf[:os.write(dest, buf)]
                except BlockingIOError:
                    continue
                except (ConnectionResetError, BrokenPipeError):
                    if dest != fd:
                        raise
                    to_right.clear()
                    eof = True


def proxy(local, other, channel):
    if os.isatty(0) or os.isatty(1):
        raise RuntimeError('The proxy runs only as a child of OpenSSH')
    verify_pair(local, other)
    with radio(local) as conn:
        conn.settimeout(18)
        conn.connect((other, channel))
        pump(0, 1, conn)


def handle(conn, local, peer):
    with conn:
        verify_pair(local, peer)
        try:
            sshd = socket.create_connection(ENDPOINT, timeout=5)
        except OSError as exc:
            raise RuntimeError('Cannot reach sshd at 127.0.0.1:22') from exc
        with sshd:
            pump(sshd.fileno(), sshd.fileno(), conn)


def serve(local, allowed, once):
    # One usable bond is enough to start. Check the actual caller in handle()
    # so revoking one Pi does not prevent other trusted Pis from connecting.
    verify_pair(local, *allowed)
    slots = threading.BoundedSemaphore(4)

    def session(conn, peer):
        try:
            handle(conn, local, peer)
        except Exception as exc:
            print('Session ended:', exc, file=sys.stderr, flush=True)
        finally:
            slots.release()

    with radio(local, 0 if once else CHANNEL) as listener:
        listener.listen(4)
        number = listener.getsockname()[1]
        # Only the installed receiver needs to signal readiness to systemd.
        notify = os.environ.get('NOTIFY_SOCKET')
        if not once and notify:
            if notify.startswith('@'):
                notify = '\0' + notify[1:]
            with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as status:
                status.sendto(b'READY=1', notify)
        print('BTSSH_READY', number, flush=True)
        deadline = time.monotonic() + 60
        while True:
            if once:
                listener.settimeout(max(0.1, deadline - time.monotonic()))
                if time.monotonic() >= deadline:
                    raise TimeoutError('Temporary receiver expired')
            conn, remote = listener.accept()
            peer = remote[0].upper()
            if peer not in allowed:
                conn.close()
                continue
            if once:
                handle(conn, local, peer)
                return
            if slots.acquire(blocking=False):
                threading.Thread(target=session, args=(conn, peer), daemon=True).start()
            else:
                conn.close()


def unit(local, allowed, *others):
    peers = ' '.join(mac(peer) for peer in (allowed, *others))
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
ExecStart={PYTHON} -I -u {RECEIVER} _serve {mac(local)} {peers}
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


def workstation_config():
    # Only interactive users need a home directory.
    return Path.home() / '.config' / 'ida-bluetooth'


def host_ip(name):
    path = workstation_config() / 'pis.txt'
    matches = []
    for line in path.read_text().splitlines():
        fields = line.partition('#')[0].split()
        if fields and fields[0] == name and len(fields) == 2:
            matches.append(fields[1])
    if len(matches) != 1:
        raise ValueError(f'Expected one entry for {name} in {path}')
    return str(ipaddress.IPv4Address(matches[0]))


def alias_path(peer):
    return workstation_config() / 'ssh' / (peer.replace(':', '') + '.alias')


def save_alias(peer, ip):
    path = alias_path(peer)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as f:
        f.write(ip + '\n')
    os.replace(f.name, path)


def client(user, local, peer, alias, channel, command, sftp=False):
    # Only the proxy opens the transport. The alias is used solely for key checks.
    script = str(Path(__file__).resolve())
    bridge = shlex.join([PYTHON, '-I', script, '_proxy', local, peer, str(channel)])
    options = BASIC + ['-oHostKeyAlias=' + alias, '-oCheckHostIP=no',
                       '-oProxyCommand=' + bridge.replace('%', '%%')]
    if alias == 'workstation':
        options += ['-oUserKnownHostsFile=~/.config/ida-bluetooth/workstation.known_hosts',
                    '-oGlobalKnownHostsFile=none', '-oHostKeyAlgorithms=ssh-ed25519']
    dest = user + '@bt-' + peer.replace(':', '').lower()
    argv = [SFTP if sftp else SSH, *options, dest, *command]
    return subprocess.run(argv).returncode


def test(user, local, peer, ip, interactive=False):
    print('1. Starting a one-use receiver via LAN SSH...', flush=True)
    source = Path(__file__).read_bytes()
    loader = 'import sys; exec(compile(sys.stdin.buffer.read(%d), "bt_ssh.py", "exec"))' % len(source)
    remote = shlex.join([PYTHON, '-I', '-u', '-c', loader, '_once', peer, local])
    cmd = [SSH, *BASIC, '-T', user + '@' + ip, remote]
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
        try:
            proc.stdin.write(source)
            proc.stdin.close()
            if not select.select([proc.stdout], [], [], 90)[0]:
                raise TimeoutError('No reply from the temporary receiver')
            line = proc.stdout.readline().decode().strip()
            match = re.fullmatch(r'BTSSH_READY ([0-9]{1,2})', line)
            if not match or not 1 <= int(match[1]) <= 30:
                raise RuntimeError('The temporary receiver did not start. See SSH or BlueZ output above.')
            print('2. Opening a second SSH session over Bluetooth...', flush=True)
            check = ('hostname && whoami && printf "SSH_CONNECTION=%s\\n" "$SSH_CONNECTION" && '
                     'set -- $SSH_CONNECTION && test "$1" = 127.0.0.1 && test "$3" = 127.0.0.1')
            if interactive:
                print('Temporary shell. Type exit to stop the receiver.', flush=True)
            result = client(user, local, peer, ip, int(match[1]), [] if interactive else [check])
            if result and not interactive:
                raise RuntimeError('Bluetooth SSH test failed. No service installed.')
            if result == 255 or result < 0:
                print(f'Bluetooth SSH ended with status {result}.', file=sys.stderr)
                return result
            if proc.wait(timeout=10):
                raise RuntimeError('The temporary receiver returned an error')
            if interactive:
                print('Temporary receiver closed.')
            else:
                print('Bluetooth SSH verified. The temporary receiver has exited.')
            return result
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()


def activation_script():
    # A local account lets D-Bus resolve the receiver UID even on systems
    # without nss-systemd. Refuse to reuse an unrelated account.
    return f"""sudo -v
echo 'u {SERVICE_USER} - "Bluetooth SSH receiver" /nonexistent /usr/sbin/nologin' | sudo systemd-sysusers -
if ! getent passwd {SERVICE_USER} | grep -Eq '^{SERVICE_USER}:[^:]*:[1-9][0-9]*:[1-9][0-9]*:Bluetooth SSH receiver:/nonexistent:/usr/sbin/nologin$' ||
   [ "$(id -Gn {SERVICE_USER})" != "{SERVICE_USER}" ]; then
    echo 'Expected a dedicated non-login account and group named {SERVICE_USER}.' >&2
    exit 1
fi
sudo install -D -o root -g root -m 0644 receiver.py {RECEIVER}
sudo install -o root -g root -m 0644 unit /etc/systemd/system/{UNIT}
sudo systemctl daemon-reload
sudo systemctl enable {UNIT}
if ! sudo systemctl restart {UNIT} || ! systemctl is-active {UNIT}; then
    sudo journalctl -u {UNIT} -b -n 20 --no-pager >&2
    exit 1
fi"""


def install(user, local, peer, ip):
    print('Staging receiver and checking the Pi via LAN SSH...', flush=True)
    dest = user + '@' + ip
    # The Pi verifies its own adapter and the workstation bond before sudo.
    stage = """set -eu
umask 077
dir=$(mktemp -d /tmp/ida-bt-ssh.XXXXXXXXXX)
trap 'rm -f "$dir/receiver.py" "$dir/unit"; rmdir "$dir"' EXIT
cat > "$dir/receiver.py"
/usr/bin/python3 -I "$dir/receiver.py" _prepare %s %s > "$dir/unit"
printf 'BTSSH_STAGE %%s\\n' "$dir"
trap - EXIT""" % (mac(peer), mac(local))
    result = subprocess.run([SSH, *BASIC, '-T', dest, stage], input=Path(__file__).read_bytes(),
                            stdout=subprocess.PIPE, check=False)
    match = re.fullmatch(rb'BTSSH_STAGE (/tmp/ida-bt-ssh\.[A-Za-z0-9]{10})\n', result.stdout)
    if result.returncode or not match:
        raise RuntimeError('Staging failed. No service installed.')
    directory = match[1].decode('ascii')
    print('Installing the receiver via LAN SSH. The Pi may prompt for sudo.', flush=True)
    activate = f"""set -eu
cd {directory}
trap 'rm -f receiver.py unit; rmdir {directory}' EXIT
{activation_script()}"""
    if subprocess.run([SSH, *BASIC, '-tt', dest, activate]).returncode:
        raise RuntimeError(f'Installation incomplete. Check systemctl status {UNIT} on the Pi.')
    save_alias(peer, ip)
    print('Receiver installed. Verify it with the ssh action while LAN access is available.')


def save_workstation_client(local, peer, key):
    """Run as the Pi user over the already verified LAN SSH connection."""
    if local == peer or not re.fullmatch(r'[A-Za-z0-9+/]+={0,2}', key):
        raise ValueError('Invalid workstation settings')
    verify_pair(local, peer)
    base = workstation_config()
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    pin = base / 'workstation.known_hosts'
    line = f'workstation ssh-ed25519 {key}\n'
    if pin.exists() and pin.read_text() != line:
        raise RuntimeError(f'Workstation SSH host key changed. Verify it before replacing {pin}.')
    addresses = json.dumps({'local': local, 'workstation': peer}) + '\n'
    with tempfile.TemporaryDirectory(dir=base) as tmp:
        for name, data, mode in [
            (pin.name, line.encode(), 0o600),
            ('workstation.json', addresses.encode(), 0o600),
            ('bt_ssh.py', Path(__file__).read_bytes(), 0o700),
        ]:
            staged = Path(tmp) / name
            staged.write_bytes(data)
            staged.chmod(mode)
            staged.replace(base / name)
    print('Workstation client ready.')


def install_workstation(targets):
    entries = json.loads((workstation_config() / 'addresses.json').read_text())
    local = mac(entries['workstation'])
    clients = {}
    for target in targets:
        match = TARGET.fullmatch(target)
        if not match or match[2] not in entries or match[2].lower() == 'workstation':
            raise ValueError(f'Expected USER@PI from the pairing list, got {target!r}')
        user, name = match.groups()
        peer = mac(entries[name])
        if local == peer or peer in clients:
            raise ValueError(f'Local or duplicate Bluetooth adapter for {name}')
        try:
            verify_pair(local, peer)
        except RuntimeError as exc:
            raise RuntimeError(f'{name}: {exc}') from exc
        clients[peer] = (name, user + '@' + host_ip(name))

    key = Path('/etc/ssh/ssh_host_ed25519_key.pub').read_text().split()
    if len(key) < 2 or key[0] != 'ssh-ed25519' or not re.fullmatch(r'[A-Za-z0-9+/]+={0,2}', key[1]):
        raise ValueError('Expected an Ed25519 workstation SSH public host key')
    try:
        with socket.create_connection(ENDPOINT, timeout=5) as sshd, sshd.makefile('rb') as stream:
            if not stream.readline(256).startswith(b'SSH-2.0-'):
                raise RuntimeError('Expected an SSH server on 127.0.0.1:22')
    except OSError as exc:
        raise RuntimeError('Cannot reach the workstation SSH server on 127.0.0.1:22') from exc

    source = Path(__file__).read_bytes()
    print('Installing workstation receiver for: ' + ', '.join(name for name, _ in clients.values()),
          flush=True)
    with tempfile.TemporaryDirectory(prefix='ida-bt-ssh.') as tmp:
        (Path(tmp) / 'receiver.py').write_bytes(source)
        (Path(tmp) / 'unit').write_text(unit(local, *clients))
        if subprocess.run(['/bin/sh', '-eu', '-c', activation_script()], cwd=tmp).returncode:
            raise RuntimeError(f'Check systemctl status {UNIT} on the workstation.')

    failed = []
    for peer, (name, dest) in clients.items():
        print(f'Configuring {name} via LAN SSH...', flush=True)
        stage = f"""set -eu
umask 077
file=$(mktemp /tmp/ida-bt-client.XXXXXXXXXX)
trap 'rm -f "$file"' EXIT
cat > "$file"
{PYTHON} -I "$file" _client {peer} {local} {key[1]}"""
        if subprocess.run([SSH, *BASIC, '-T', dest, stage], input=source).returncode:
            failed.append(name)
    if failed:
        raise RuntimeError('Workstation receiver active. Client setup failed on: ' + ', '.join(failed)
                           + '. Rerun with the full list when reachable.')
    print('On each Pi, test with ~/.config/ida-bluetooth/bt_ssh.py ssh USER@workstation')


def main():
    if sys.argv[1:2] in (['_serve'], ['_once'], ['_prepare'], ['_proxy'], ['_client']):
        mode, local, other = sys.argv[1], mac(sys.argv[2]), mac(sys.argv[3])
        if mode == '_prepare':
            verify_pair(local, other)
            print(unit(local, other), end='')
        elif mode == '_proxy':
            proxy(local, other, int(sys.argv[4]))
        elif mode == '_client':
            save_workstation_client(local, other, sys.argv[4])
        else:
            allowed = tuple(mac(addr) for addr in sys.argv[3:]) if mode == '_serve' else (other,)
            serve(local, allowed, mode == '_once')
        return 0

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('action', choices=('test', 'trial', 'install', 'install-workstation', 'ssh', 'sftp'))
    parser.add_argument('target', metavar='USER@PI')
    parser.add_argument('command', nargs=argparse.REMAINDER,
                        help='remote command for ssh or more USER@PI targets for install-workstation')
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error('run as your normal user, without sudo')
    if args.action == 'install-workstation':
        install_workstation([args.target, *args.command])
        return 0
    if args.command and args.action != 'ssh':
        parser.error('only the ssh action takes a command')
    match = TARGET.fullmatch(args.target)
    if not match:
        parser.error('expected USER@PI, for example operator@pi-a')
    user, name = match.groups()
    if name.lower() == 'workstation':
        if args.action not in ('ssh', 'sftp'):
            parser.error('use install-workstation on the workstation itself')
        path = workstation_config() / 'workstation.json'
        if not path.is_file():
            raise RuntimeError('Run install-workstation on the workstation to configure this Pi first.')
        pair = json.loads(path.read_text())
        return client(user, mac(pair['local']), mac(pair['workstation']), 'workstation',
                      CHANNEL, args.command, args.action == 'sftp')
    entries = json.loads((workstation_config() / 'addresses.json').read_text())
    if name not in entries or 'workstation' not in entries:
        raise RuntimeError('Check the name and run setup_bluetooth_pairings.py --apply first')
    local, peer = mac(entries['workstation']), mac(entries[name])
    if local == peer:
        raise RuntimeError('The target is the local adapter')
    if args.action in ('test', 'trial', 'install'):
        verify_pair(local, peer)
        if args.action != 'install':
            return test(user, local, peer, host_ip(name), interactive=args.action == 'trial')
        install(user, local, peer, host_ip(name))
        return 0
    path = alias_path(peer)
    if not path.exists():
        raise RuntimeError('Run the install action for this Pi while it is reachable over the LAN.')
    alias = str(ipaddress.IPv4Address(path.read_text().strip()))
    return client(user, local, peer, alias, CHANNEL, args.command, args.action == 'sftp')


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        sys.exit(f'bt_ssh: {exc}')
