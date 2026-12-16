#!/usr/bin/env python3
"""Bluetooth SSH and SFTP client and receiver for paired Linux computers.

Connect from any terminal on an installed computer
    btssh operator@pi-a
    btssh operator@192.0.2.10
    btssh operator@pi-b 'hostname; echo "$SSH_CONNECTION"'
    btssh admin@bench
    btsftp operator@pi-a
    btsftp operator@192.0.2.10

    Use the remote account and either the computer name or the IPv4 address
    saved during installation. Both commands look up the Bluetooth address
    locally, even on computers without computers.txt. For IPv4 targets,
    check the displayed computer name before logging in. If the address
    has changed or was reassigned, use the computer name instead.

    The installed btssh and btsftp commands run this file in SSH or
    SFTP mode. Older commands such as ida-bt ssh operator@pi-a and
    ida-bt sftp operator@pi-a still work. From the repository you can use
    python3 bt_ssh.py ssh operator@pi-a to run the checked-out client.

    SSH and SFTP use Bluetooth exclusively. No LAN route, working Wi-Fi or
    central server is required. The peer must be powered on and within
    Bluetooth range. SSH still authenticates the user. The IP shown in a
    password prompt identifies the host key in ~/.ssh/known_hosts. Both
    addresses in SSH_CONNECTION should be 127.0.0.1. Retain the original
    verified key entry. Custom SSH config files are ignored.

Setup and updates
    See setup_bluetooth_pairings.py and install_bluetooth_ssh.py. Rerun
    the installer from your updated checkout to refresh installed copies.
    The receiver accepts authenticated encrypted RFCOMM connections from
    paired and trusted devices, then connects only to 127.0.0.1:22.
    It checks the actual caller with BlueZ on each new connection and
    supports up to four concurrent sessions. The private address book
    under ~/.config/ida-bluetooth/ is for client lookups only.

Optional one-use diagnostics from the setup computer
    python3 bt_ssh.py test operator@pi-a
    python3 bt_ssh.py trial operator@pi-a

    These diagnostics need LAN SSH, computers.txt and an existing pairing.
    They start a temporary receiver via LAN, then test SSH over Bluetooth.
    Expect two logins. The trial opens a shell. Type exit to close it.
"""
import argparse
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
NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]*')


def mac(value):
    if not isinstance(value, str) or not MAC.fullmatch(value.upper()):
        raise ValueError('Expected a Bluetooth adapter address')
    return value.upper()


def verify_pair(local, other=None):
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
    if other is None:
        return  # Permanent listener startup only. No caller yet.
    dev = objects.get(path + '/dev_' + other.replace(':', '_'), {}).get('org.bluez.Device1', {})
    if (not dev.get('Paired') or dev.get('Bonded') is False
            or not dev.get('Trusted') or dev.get('Blocked')):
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
        verify_pair(local, mac(peer))
        try:
            sshd = socket.create_connection(ENDPOINT, timeout=5)
        except OSError as exc:
            raise RuntimeError('Cannot reach sshd at 127.0.0.1:22') from exc
        with sshd:
            pump(sshd.fileno(), sshd.fileno(), conn)


def serve(local, trial_peer=None):
    # Only the one-use test is limited to its initiating adapter.
    once = trial_peer is not None
    verify_pair(local, trial_peer)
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
            if once:
                if peer != trial_peer:
                    conn.close()
                    continue
                handle(conn, local, peer)
                return
            if slots.acquire(blocking=False):
                threading.Thread(target=session, args=(conn, peer), daemon=True).start()
            else:
                conn.close()


def workstation_config():
    # Only interactive users need a home directory.
    return Path.home() / '.config' / 'ida-bluetooth'


def read_hosts():
    path = workstation_config() / 'computers.txt'
    hosts = {}
    names = {'workstation'}
    for i, line in enumerate(path.read_text().splitlines(), 1):
        fields = line.partition('#')[0].split()
        if not fields:
            continue
        if len(fields) != 2 or not NAME.fullmatch(fields[0]):
            raise ValueError(f'Expected NAME IPv4 at {path}:{i}')
        name, ip = fields
        ip = str(ipaddress.IPv4Address(ip))
        if name.lower() in names or ip in hosts.values():
            raise ValueError(f'Duplicate or reserved name or duplicate IP at {path}:{i}')
        names.add(name.lower())
        hosts[name] = ip
    if not hosts:
        raise ValueError(f'No computers listed in {path}')
    return hosts


def alias_path(peer):
    return workstation_config() / 'ssh' / (peer.replace(':', '') + '.alias')


def named_peer(entries, local, name):
    if name not in entries:
        raise RuntimeError('Check the name and rerun install_bluetooth_ssh.py from the setup computer')
    peer = mac(entries[name])
    if peer == local:
        raise RuntimeError('The target is the local adapter')
    return peer


def client_target(entries, local, target):
    """Resolve a name or saved IPv4 address to a Bluetooth peer and SSH host-key label."""
    try:
        ip = str(ipaddress.IPv4Address(target))
    except ipaddress.AddressValueError:
        peer = named_peer(entries, local, target)
        path = alias_path(peer)
        if not path.exists():
            raise RuntimeError('Rerun install_bluetooth_ssh.py from the setup computer with LAN access.')
        return peer, str(ipaddress.IPv4Address(path.read_text().strip()))

    # An old alias file can outlive its address book entry. Only consider
    # current remote adapters, and never guess between multiple matches.
    matches = {}
    for name, address in entries.items():
        peer = mac(address)
        if peer == local:
            continue
        try:
            saved = alias_path(peer).read_text().strip()
        except FileNotFoundError:
            continue
        if saved == ip:
            matches[peer] = name
    if not matches:
        raise RuntimeError(f'No saved Bluetooth computer for {ip}. Use the computer name or rerun the installer.')
    if len(matches) != 1 or (ip in entries and mac(entries[ip]) not in matches):
        raise RuntimeError(f'Ambiguous Bluetooth target {ip}. Use the computer name.')
    peer, name = matches.popitem()
    print(f'Connecting to {name} over Bluetooth (saved IP {ip}).', file=sys.stderr)
    return peer, ip


def save_alias(peer, ip):
    path = alias_path(peer)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as f:
        f.write(ip + '\n')
    os.replace(f.name, path)


def save_book(local, book):
    """Update client lookups only. The receiver never reads these files."""
    if not book:
        return
    path = workstation_config() / 'addresses.json'
    entries = json.loads(path.read_text()) if path.exists() else {}
    # The pairing utility uses "workstation" for the local adapter.
    if mac(entries.get('workstation', local)) != local:
        raise ValueError(f'Unexpected local adapter in {path}')
    peers = {}
    for name, (address, ip) in book.items():
        address = mac(address)
        if address == local:
            continue
        if not NAME.fullmatch(name) or name.lower() == 'workstation':
            raise ValueError('Invalid peer name')
        if name in entries and mac(entries[name]) != address:
            raise ValueError(f'Bluetooth address for {name} changed. Check {path}.')
        if ip is None:
            # This is the setup computer, as seen from this LAN SSH session.
            ip = os.environ['SSH_CONNECTION'].split()[0]
        peers[name] = (address, str(ipaddress.IPv4Address(ip)))
    if len({ip for _, ip in peers.values()}) != len(peers):
        raise ValueError('Duplicate SSH host key labels. Check computers.txt and --local-ip.')
    current = {addr for addr, _ in peers.values()} | {local}
    entries = {n: a for n, a in entries.items() if mac(a) not in current}
    entries['workstation'] = local
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, (address, ip) in peers.items():
        entries[name] = address
        save_alias(address, ip)
    with tempfile.NamedTemporaryFile(mode='w', dir=path.parent, delete=False) as f:
        json.dump(entries, f, indent=2, sort_keys=True)
        f.write('\n')
    os.replace(f.name, path)


def client(user, local, peer, alias, channel, command, sftp=False):
    # Only the proxy opens the transport. The alias is used solely for key checks.
    script = str(Path(__file__).resolve())
    bridge = shlex.join([PYTHON, '-I', script, '_proxy', local, peer, str(channel)])
    options = BASIC + ['-oHostKeyAlias=' + alias, '-oCheckHostIP=no',
                       '-oProxyCommand=' + bridge.replace('%', '%%')]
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


def main():
    # Installed links select a client mode. The service and proxy always
    # invoke the resolved Python file and use their own internal arguments.
    mode = {'btssh': 'ssh', 'btsftp': 'sftp'}.get(Path(sys.argv[0]).name)
    if mode is None and sys.argv[1:2] == ['_serve']:
        if len(sys.argv) != 3:
            raise ValueError('Unexpected receiver arguments. Reinstall the service.')
        serve(mac(sys.argv[2]))
        return 0
    if mode is None and sys.argv[1:2] == ['_book']:
        save_book(mac(sys.argv[2]), json.load(sys.stdin))
        return 0
    if mode is None and sys.argv[1:2] in (['_once'], ['_prepare'], ['_proxy']):
        mode, local, other = sys.argv[1], mac(sys.argv[2]), mac(sys.argv[3])
        if mode == '_prepare':
            verify_pair(local, other)
        elif mode == '_proxy':
            proxy(local, other, int(sys.argv[4]))
        else:
            serve(local, other)
        return 0

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    if mode:
        parser.set_defaults(action=mode)
    else:
        parser.add_argument('action', choices=('ssh', 'sftp', 'test', 'trial'))
    parser.add_argument('target', metavar='USER@HOST',
                        help='computer name, or saved IPv4 address for SSH and SFTP')
    parser.add_argument('command', nargs=argparse.REMAINDER, help='optional remote command for ssh')
    args = parser.parse_args()
    if os.geteuid() == 0:
        parser.error('run as the user who set up Bluetooth SSH, without sudo')
    if args.command and args.action != 'ssh':
        parser.error('only the ssh action takes a command')
    match = re.fullmatch(r'([A-Za-z0-9_][A-Za-z0-9_.-]*)@([A-Za-z0-9][A-Za-z0-9_.-]*)', args.target)
    if not match or match[2].lower() == 'workstation':
        parser.error('expected USER@HOST, for example operator@pi-a')
    user, target = match.groups()
    path = workstation_config() / 'addresses.json'
    if not path.is_file():
        raise RuntimeError('No Bluetooth address book. Run install_bluetooth_ssh.py from the setup computer.')
    entries = json.loads(path.read_text())
    if 'workstation' not in entries:
        raise RuntimeError('Missing local Bluetooth address. Rerun install_bluetooth_ssh.py.')
    local = mac(entries['workstation'])
    if args.action in ('test', 'trial'):
        peer = named_peer(entries, local, target)
        verify_pair(local, peer)
        hosts = read_hosts()
        if target not in hosts:
            raise ValueError(f'No entry for {target} in computers.txt')
        return test(user, local, peer, hosts[target], interactive=args.action == 'trial')
    peer, alias = client_target(entries, local, target)
    return client(user, local, peer, alias, CHANNEL, args.command, args.action == 'sftp')


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        sys.exit(f'bt_ssh: {exc}')
