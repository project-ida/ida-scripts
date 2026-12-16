#!/usr/bin/env python3
"""Pair a Linux workstation with Raspberry Pis and test Bluetooth serial links.

Run this script on the workstation as the user who normally connects to the
Pis over SSH. The workstation is included automatically. The script runs a
temporary Python helper on each Pi over SSH and tests each selected Bluetooth
link by exchanging data over an encrypted RFCOMM connection. It does not
install a login service or change Wi-Fi settings.

Requirements
    Each computer needs one powered Bluetooth Classic adapter, BlueZ, RFCOMM
    support and /usr/bin/python3 with PyGObject. On Ubuntu or Raspberry Pi OS,
    install any missing packages with the following command.

        sudo apt install bluez python3-gi

    The workstation also needs the OpenSSH client with SSH_ASKPASS_REQUIRE
    support. Each Pi must accept SSH password authentication on port 22 using
    the same username and password. Keep both ends of each Bluetooth link
    within radio range and close any desktop pairing dialogs before starting.

First run
    Replace the example addresses and username with your own. From the
    workstation, log in to each Pi by its IP address and verify its SSH host
    key fingerprint through a trusted channel. Exit each session afterwards.

        ssh operator@192.0.2.10

    Run the following commands from the script directory without sudo. The
    first checks the local adapter. The second checks both adapters and the
    existing pairing records without changing them.

        python3 setup_bluetooth_pairings.py
        python3 setup_bluetooth_pairings.py --user operator pi-a=192.0.2.10

    To pair the two computers and test the link, add --apply.

        python3 setup_bluetooth_pairings.py --user operator pi-a=192.0.2.10 --apply

    If you omit --user, enter the Pi username when prompted. The script
    prompts once per run for the SSH password and does not save it. It
    requires a verified entry in ~/.ssh/known_hosts for every Pi. SSH config
    aliases and custom ports are not used.

Multiple Pis
    Keep your host list outside the repository. For example, create
    ~/.config/ida-bluetooth/pis.txt with one stable name and IPv4 address
    per line. Omit the workstation. Blank lines and # comments are allowed.

        pi-a 192.0.2.10
        pi-b 192.0.2.11

    Check all listed Pis, then pair and test the workstation with each Pi.

        python3 setup_bluetooth_pairings.py --hosts ~/.config/ida-bluetooth/pis.txt
        python3 setup_bluetooth_pairings.py --hosts ~/.config/ida-bluetooth/pis.txt --apply

    To include all Pi-to-Pi pairs, add --mesh. To grant mutual BlueZ service
    trust after each successful test, also add --trust. Use --trust only
    for devices you control, as it can allow services without further approval.

        python3 setup_bluetooth_pairings.py --hosts ~/.config/ida-bluetooth/pis.txt --mesh --apply --trust

Bluetooth display names
    After each successful RFCOMM test, --apply sets the Bluetooth alias on
    both computers, including for existing pairings. Each Pi appears under
    its host list name, such as pi-a. With --mesh, the Pis also see each
    other by these names. This replaces any previous aliases for those peers
    and leaves system hostnames and advertised Bluetooth names unchanged.

    The Pis display the workstation as "workstation" by default. To use a
    different label, include --workstation-name on each run with --apply.

        python3 setup_bluetooth_pairings.py --hosts ~/.config/ida-bluetooth/pis.txt --mesh --apply --workstation-name bench

Reruns
    All listed Pis must be reachable by SSH before pairing begins. Omit any
    offline Pi, then add it back once reachable and rerun with the full list.
    Existing pairings are reused and retested. New pairings require matching
    numeric confirmation codes on both computers. The script reports one-sided
    pairings for manual review and leaves completed pairings intact if a test
    fails. With --apply, the workstation stores the name-to-address mapping
    in ~/.config/ida-bluetooth/addresses.json. Keep this file private.
    Each listed Bluetooth address keeps only its current name. Entries for
    omitted devices are preserved. If a saved name now refers to a different
    address, the script stops before changing the file.
"""
import argparse
import contextlib
import getpass
import ipaddress
import itertools
import json
import os
from pathlib import Path
import queue
import re
import secrets
import shlex
import socket
import subprocess
import sys
import tempfile
import threading
import time
import warnings


def emit(**data):
    print(json.dumps(data), flush=True)


class Radio:
    """Small BlueZ agent running locally at either end of a single pair."""

    def __init__(self):
        from gi.repository import Gio, GLib
        self.Gio, self.GLib = Gio, GLib
        self.bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
        self.owner = self.call('/org/freedesktop/DBus', 'org.freedesktop.DBus',
                               'GetNameOwner', '(s)', 'org.bluez',
                               dest='org.freedesktop.DBus')[0]
        adapters = [p for p, o in self.objects().items() if 'org.bluez.Adapter1' in o]
        if len(adapters) != 1:
            raise RuntimeError('Expected one Bluetooth adapter, found %d' % len(adapters))
        self.adapter = adapters[0]
        props = self.settings()
        if not props['Powered']:
            raise RuntimeError('Bluetooth is powered off')
        self.address = props['Address'].upper()
        self.generation = 0
        self.initiator = False
        self.path = None
        self.pending = None
        self.error = None
        self.pair_done = False
        self.stack = contextlib.ExitStack()
        self.listener = None
        with self.radio_socket() as sock:
            sock.bind((self.address, 0))

    def call(self, path, interface, method, signature=None, *args, dest=None):
        data = self.GLib.Variant(signature, args) if signature else None
        return self.bus.call_sync(dest or self.owner, path, interface, method, data,
                                  None, self.Gio.DBusCallFlags.NONE, 8000, None).unpack()

    def objects(self):
        return self.call('/', 'org.freedesktop.DBus.ObjectManager', 'GetManagedObjects')[0]

    def settings(self):
        return self.call(self.adapter, 'org.freedesktop.DBus.Properties', 'GetAll',
                         '(s)', 'org.bluez.Adapter1')[0]

    def set_flag(self, path, interface, prop, val):
        self.call(path, 'org.freedesktop.DBus.Properties', 'Set', '(ssv)',
                  'org.bluez.' + interface, prop, self.GLib.Variant('b', val))

    def peer(self, address):
        return self.adapter + '/dev_' + address.replace(':', '_')

    def status(self, address):
        device = self.objects().get(self.peer(address), {}).get('org.bluez.Device1', {})
        return dict(seen=bool(device), paired=bool(device.get('Paired')),
                    bonded=device.get('Bonded'), trusted=bool(device.get('Trusted')),
                    alias=device.get('Alias'))

    def set_alias(self, address, name):
        device = self.status(address)
        if not device['paired'] or device['bonded'] is False:
            raise RuntimeError('Cannot set an alias without a saved pairing')
        if device['alias'] == name:
            return
        self.call(self.peer(address), 'org.freedesktop.DBus.Properties', 'Set',
                  '(ssv)', 'org.bluez.Device1', 'Alias', self.GLib.Variant('s', name))
        if self.status(address)['alias'] != name:
            raise RuntimeError(f'Could not verify Bluetooth alias {name!r}')

    def wait(self, check, seconds, message):
        context = self.GLib.MainContext.default()
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            while context.pending():
                context.iteration(False)
            if self.error:
                raise RuntimeError(self.error)
            if check():
                return
            time.sleep(0.12)
        raise TimeoutError(message)

    def agent_call(self, conn, sender, path, interface, method, arguments, reply):
        values = arguments.unpack()
        if sender == self.owner and path == self.agent:
            if method in ('Release', 'Cancel'):
                self.error = 'BlueZ cancelled pairing'
                reply.return_value(None)
                return
            if (method == 'RequestConfirmation' and values[0] == self.path
                    and self.pending is None and self.path is not None):
                self.pending = reply
                self.code = int(values[1])
                return
            if values and values[0] == self.path:
                self.error = 'Expected numeric comparison, got ' + method
        reply.return_dbus_error('org.bluez.Error.Rejected', 'Only the selected peer and numeric comparison are allowed')

    def enable_agent(self, address, incoming):
        self.generation += 1
        self.agent = f'/org/ida/PairAgent{self.generation}'
        methods = {
            'Release': '', 'Cancel': '', 'RequestPinCode': 'o', 'DisplayPinCode': 'os',
            'RequestPasskey': 'o', 'DisplayPasskey': 'ouq', 'RequestConfirmation': 'ou',
            'RequestAuthorization': 'o', 'AuthorizeService': 'os',
        }
        xml = '<node><interface name="org.bluez.Agent1">'
        for method, types in methods.items():
            xml += '<method name="%s">' % method
            xml += ''.join('<arg type="%s" direction="in"/>' % t for t in types)
            if method in ('RequestPinCode', 'RequestPasskey'):
                output = 's' if method == 'RequestPinCode' else 'u'
                xml += '<arg type="%s" direction="out"/>' % output
            xml += '</method>'
        self.info = self.Gio.DBusNodeInfo.new_for_xml(xml + '</interface></node>')
        self.path = self.peer(address)
        props = self.settings()
        self.stack.callback(self.restore, props)
        token = self.bus.register_object(self.agent, self.info.interfaces[0], self.agent_call, None, None)
        self.stack.callback(self.bus.unregister_object, token)
        manager = ('/org/bluez', 'org.bluez.AgentManager1')
        self.call(*manager, 'RegisterAgent', '(os)', self.agent, 'DisplayYesNo')
        self.stack.callback(self.call, *manager, 'UnregisterAgent', '(o)', self.agent)
        if incoming:
            self.call(*manager, 'RequestDefaultAgent', '(o)', self.agent)
            for flag in ('Pairable', 'Discoverable'):
                if not props[flag]:
                    self.set_flag(self.adapter, 'Adapter1', flag, True)

    def restore(self, original):
        current = self.settings()
        for name in ('Discoverable', 'Pairable'):
            if current[name] != original[name]:
                # If an already open discoverable window expired, leave it closed.
                if name == 'Discoverable' and original[name]:
                    continue
                self.set_flag(self.adapter, 'Adapter1', name, original[name])

    def start_pair(self, address):
        if not self.status(address)['seen']:
            adapter = (self.adapter, 'org.bluez.Adapter1')
            self.call(*adapter, 'SetDiscoveryFilter', '(a{sv})',
                      {'Transport': self.GLib.Variant('s', 'bredr'),
                       'Pattern': self.GLib.Variant('s', address)})
            self.call(*adapter, 'StartDiscovery')
            try:
                self.wait(lambda: self.status(address)['seen'], 23, 'Pi not found by Bluetooth Classic')
            finally:
                self.call(*adapter, 'StopDiscovery')
                self.call(*adapter, 'SetDiscoveryFilter', '(a{sv})', {})

        generation = self.generation

        def finished(bus, result, *_):
            # A cancelled Pair call may finish during the next peer's scan.
            try:
                bus.call_finish(result)
            except Exception as exc:
                if self.generation == generation:
                    self.error = str(exc)
            if self.generation == generation:
                self.pair_done = True

        self.bus.call(self.owner, self.path, 'org.bluez.Device1', 'Pair', None, None,
                      self.Gio.DBusCallFlags.NONE, 60000, None, finished, None)

    def compare(self, address, incoming):
        if not incoming:
            self.start_pair(address)
        self.wait(lambda: self.pending is not None, 48 if incoming else 24,
                  'No matching BlueZ numeric confirmation request')
        return self.code

    def accept(self, address, incoming):
        if self.pending is None or self.path != self.peer(address):
            raise RuntimeError('No live confirmation for this peer')
        self.pending.return_value(None)
        self.pending = None
        self.wait(lambda: (incoming or self.pair_done) and self.status(address)['paired'],
                  35, 'Pairing did not complete')

    def close_pair(self):
        self.generation += 1
        if self.pending is not None:
            self.pending.return_dbus_error('org.bluez.Error.Rejected', 'Pairing stopped')
            self.pending = None
        if self.path and not self.pair_done and self.initiator:
            with contextlib.suppress(Exception):
                self.call(self.path, 'org.bluez.Device1', 'CancelPairing')
        if self.listener:
            self.listener.close()
            self.listener = None
        self.path = None
        self.error = None
        self.pair_done = False
        self.stack.close()

    @staticmethod
    def radio_socket():
        # Linux bluetooth.h: SOL_BLUETOOTH, BT_SECURITY, BT_SECURITY_HIGH.
        sock = socket.socket(socket.AF_BLUETOOTH, socket.SOCK_STREAM, socket.BTPROTO_RFCOMM)
        try:
            sock.setsockopt(274, 4, bytes((3, 0)))
            sock.settimeout(14)
            return sock
        except Exception:
            sock.close()
            raise

    def offer(self):
        self.listener = self.radio_socket()
        self.listener.bind((self.address, 0))
        self.listener.listen(1)
        return self.listener.getsockname()[1]

    @staticmethod
    def check_token(sock, expected):
        data = b''
        while len(data) < len(expected):
            part = sock.recv(len(expected) - len(data))
            if not part:
                break
            data += part
        if not secrets.compare_digest(data, expected):
            raise RuntimeError('Incorrect Bluetooth test reply')

    def exchange(self, address, channel, token, incoming):
        expected, response = bytes.fromhex(token[:32]), bytes.fromhex(token[32:])
        if incoming:
            conn, remote = self.listener.accept()
            with conn:
                if remote[0].upper() != address:
                    raise RuntimeError('Wrong Bluetooth peer')
                self.check_token(conn, expected)
                conn.sendall(response)
                self.check_token(conn, b'OK')
        else:
            with self.radio_socket() as conn:
                conn.bind((self.address, 0))
                conn.connect((address, channel))
                conn.sendall(expected)
                self.check_token(conn, response)
                conn.sendall(b'OK')

    def handle(self, action, *args):
        if action == 'register':
            self.initiator = not args[1]
            return self.enable_agent(*args)
        if action == 'trust':
            address, = args
            if not self.status(address)['paired']:
                raise RuntimeError('Will not trust an unpaired device')
            self.set_flag(self.peer(address), 'Device1', 'Trusted', True)
            return self.status(address)['trusted']
        operations = {'status': self.status, 'alias': self.set_alias,
                      'compare': self.compare, 'accept': self.accept,
                      'reset': self.close_pair, 'offer': self.offer, 'exchange': self.exchange}
        return operations[action](*args)


def worker():
    try:
        radio = Radio()
    except Exception as exc:
        emit(error=str(exc))
        return
    try:
        emit(value=radio.address)
        for line in sys.stdin.buffer:
            try:
                emit(value=radio.handle(*json.loads(line)))
            except Exception as exc:
                emit(error=str(exc))
    finally:
        radio.close_pair()


@contextlib.contextmanager
def askpass(password):
    """Pass one password via a private in-memory pipe. Never put it in argv or env."""
    with tempfile.TemporaryDirectory(prefix='pi-bt-', dir='/tmp') as temp:
        helper = Path(temp) / 'askpass'
        helper.write_text("""#!/bin/sh
[ -z "$SSH_ASKPASS_PROMPT" ] || exit 1
case "$1" in *password:*) ;; *) exit 1 ;; esac
IFS= read -r answer < "$0.pipe" || exit 1
printf '%s\\n' "$answer"
""")
        helper.chmod(0o700)
        fifo = str(helper) + '.pipe'
        os.mkfifo(fifo, 0o600)
        fd = os.open(fifo, os.O_RDWR | os.O_NONBLOCK)
        try:
            value = (password + '\n').encode()
            if len(value) > 4096 or os.write(fd, value) != len(value):
                raise ValueError('Password exceeds pipe limit')
            yield dict(os.environ, SSH_ASKPASS=str(helper), SSH_ASKPASS_REQUIRE='force', LC_ALL='C')
        finally:
            os.close(fd)


class Peer:
    def __init__(self, name, stack, ip=None, user=None, password=None):
        self.name = name
        filename = Path(__file__).resolve()
        if ip is None:
            cmd = ['/usr/bin/python3', '-u', str(filename), '--worker']
            program = b''
            env = contextlib.nullcontext(None)
        else:
            # Send only the helper source over the verified SSH stream. It runs
            # with the Pi user's permissions and needs no remote temporary file.
            program = filename.read_bytes().split(b'\n@contextlib.contextmanager\n')[0] + b'\nworker()\n'
            loader = 'import sys; exec(compile(sys.stdin.buffer.read(%d), "bt-helper", "exec"))' % len(program)
            cmd = ['/usr/bin/ssh', '-F', '/dev/null', '-T', '-oStrictHostKeyChecking=yes',
                   '-oPreferredAuthentications=password', '-oNumberOfPasswordPrompts=1',
                   '-oUpdateHostKeys=no', '-oConnectTimeout=8', '-oServerAliveInterval=10',
                   '-oServerAliveCountMax=2', '-l', user, ip, '/usr/bin/python3 -u -c ' + shlex.quote(loader)]
            env = askpass(password)
        self.replies = queue.Queue()
        self.timeout = False
        with env as environ:
            self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         env=environ, start_new_session=True)
            stack.callback(self.close)
            threading.Thread(target=self._read, daemon=True).start()
            if program:
                self.proc.stdin.write(program)
                self.proc.stdin.flush()
            self.addr = self.receive(25)
        if not re.fullmatch(r'([0-9A-F]{2}:){5}[0-9A-F]{2}', self.addr):
            raise RuntimeError(f'{name} returned an invalid Bluetooth address')
        print(f'{name:16} {self.addr}   RFCOMM socket available', flush=True)

    def _read(self):
        for line in self.proc.stdout:
            self.replies.put(line)
        self.replies.put(None)

    def send(self, *args):
        if self.timeout:
            raise RuntimeError(f'{self.name} timed out previously')
        self.proc.stdin.write((json.dumps(args) + '\n').encode())
        self.proc.stdin.flush()

    def receive(self, timeout=70):
        try:
            line = self.replies.get(timeout=timeout)
        except queue.Empty:
            self.timeout = True
            raise TimeoutError(f'{self.name} did not respond') from None
        if line is None:
            raise RuntimeError(f'{self.name} closed the connection. Check SSH and Python errors above.')
        result = json.loads(line)
        if 'error' in result:
            raise RuntimeError(f"{self.name} — {result['error']}")
        return result['value']

    def call(self, *args):
        self.send(*args)
        return self.receive()

    def close(self):
        with contextlib.suppress(OSError):
            self.proc.stdin.close()
        try:
            self.proc.wait(timeout=4)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            self.proc.wait(timeout=5)


def together(a, b, action, *extra):
    a.send(action, b.addr, *extra, False)
    b.send(action, a.addr, *extra, True)
    values = []
    errors = []
    for peer in (a, b):
        try:
            values.append(peer.receive())
        except Exception as exc:
            errors.append(str(exc))
    if errors:
        raise RuntimeError(' / '.join(errors))
    return values


def check_link(a, b, args):
    states = [a.call('status', b.addr), b.call('status', a.addr)]
    saved = [s['paired'] and s['bonded'] is not False for s in states]
    if not all(saved) and any(s['paired'] or s['bonded'] for s in states):
        raise RuntimeError('Inconsistent or temporary bond. Review both devices manually.')
    if not args.apply:
        state = 'paired' if all(saved) else 'unpaired'
        if all(saved) and any(s['bonded'] is None for s in states):
            state += ' (BlueZ did not report Bonded)'
        return state + '  trust=' + '/'.join('yes' if s['trusted'] else 'no' for s in states)

    def reset():
        try:
            b.call('reset')
        finally:
            a.call('reset')

    if not all(saved):
        try:
            b.call('register', a.addr, True)
            a.call('register', b.addr, False)
            first, second = together(a, b, 'compare')
            if first != second or not isinstance(first, int) or not 0 <= first <= 999999:
                raise RuntimeError('Bluetooth codes do not match. Rejecting both requests.')
            together(a, b, 'accept')
        finally:
            reset()
        for peer, other in ((a, b), (b, a)):
            s = peer.call('status', other.addr)
            if not s['paired'] or s['bonded'] is False:
                raise RuntimeError(f'{peer.name} has no saved pairing')
    try:
        channel = b.call('offer')
        together(a, b, 'exchange', channel, secrets.token_hex(32))
    finally:
        reset()
    if args.trust:
        for peer, other in ((a, b), (b, a)):
            if not peer.call('trust', other.addr):
                raise RuntimeError('Unable to verify trust on ' + peer.name)
    for peer, other in ((a, b), (b, a)):
        label = args.workstation_name if other.name == 'workstation' else other.name
        peer.call('alias', other.addr, label)
    state = 'already paired' if all(saved) else 'paired'
    return state + ', RFCOMM round trip OK' + (', trusted' if args.trust else '') + ', aliases verified'


def read_hosts(args):
    rows = []
    if args.hosts:
        for line in args.hosts.read_text().splitlines():
            fields = line.partition('#')[0].split()
            if fields:
                rows.append(fields)
    rows += [item.split('=') for item in args.pis]
    result = {}
    for row in rows:
        if len(row) != 2 or not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', row[0]):
            raise ValueError('Use NAME=IPv4 on the command line or NAME IPv4 in a hosts file')
        name, ip = row
        ip = str(ipaddress.IPv4Address(ip))
        if name.lower() in {'workstation', *(n.lower() for n in result)} or ip in result.values():
            raise ValueError('Duplicate name or IP, or reserved name workstation')
        result[name] = ip
    return result


def check_keys(hosts):
    path = Path.home() / '.ssh' / 'known_hosts'
    for name, ip in hosts.items():
        if not path.is_file() or subprocess.run(['/usr/bin/ssh-keygen', '-F', ip, '-f', str(path)],
                                                stdout=subprocess.DEVNULL).returncode:
            raise RuntimeError(f'No saved SSH key for {name} ({ip}). Verify its fingerprint in SSH first.')


def update_map(peers):
    path = Path.home() / '.config' / 'ida-bluetooth' / 'addresses.json'
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    values = json.loads(path.read_text()) if path.exists() else {}
    for p in peers:
        if p.name in values and values[p.name].upper() != p.addr.upper():
            raise ValueError(f'{p.name} changed Bluetooth address. Check {path} before pairing.')

    # Replace all previous names for the adapters in this run, including duplicates.
    active_addresses = {p.addr.upper() for p in peers}
    values = {name: addr for name, addr in values.items() if addr.upper() not in active_addresses}
    values.update({p.name: p.addr for p in peers})
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False) as temp:
        json.dump(values, temp, indent=2, sort_keys=True)
        temp.write('\n')
    os.replace(temp.name, path)
    print(f'Local Bluetooth address list: {path}')


def run():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('pis', nargs='*', metavar='NAME=IPv4')
    parser.add_argument('--hosts', type=Path, help='local file of Pi names and IPv4 addresses')
    parser.add_argument('--user', help='Pi SSH username (prompted if omitted)')
    parser.add_argument('--workstation-name', default='workstation',
                        help='Bluetooth label for this computer on each Pi (default: workstation)')
    parser.add_argument('--mesh', action='store_true', help='include Pi-to-Pi pairs')
    parser.add_argument('--apply', action='store_true',
                        help='pair, save the local address list, test RFCOMM and set peer aliases')
    parser.add_argument('--trust', action='store_true', help='also grant mutual BlueZ trust after each test')
    args = parser.parse_args()
    if args.trust and not args.apply:
        parser.error('--trust requires --apply')
    hosts = read_hosts(args)
    args.workstation_name = args.workstation_name.strip()
    if not args.workstation_name or not args.workstation_name.isprintable():
        parser.error('--workstation-name must be a nonempty display name')
    if any(name.casefold() == args.workstation_name.casefold() for name in hosts):
        parser.error('--workstation-name must differ from all Pi names')
    if args.apply and not hosts:
        parser.error('provide at least one Pi with --apply')
    if os.geteuid() == 0:
        parser.error('run as the normal workstation user who verified the SSH keys')
    print('Pair and test' if args.apply else 'Read-only check')
    with contextlib.ExitStack() as stack:
        local = Peer('workstation', stack)
        if not hosts:
            print('Local check complete. Specify NAME=IPv4 to include a Pi.')
            return 0
        check_keys(hosts)
        user = args.user if args.user is not None else input('Pi SSH username: ').strip()
        if not user:
            parser.error('a Pi SSH username is required')
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            password = getpass.getpass(f'Pi SSH password for {user}: ')
        peers = []
        try:
            for name, ip in hosts.items():
                peers.append(Peer(name, stack, ip, user, password))
        finally:
            del password
        nodes = [local] + peers
        if len({p.addr for p in nodes}) != len(nodes):
            raise RuntimeError('Duplicate Bluetooth adapter address. Check the host list.')
        if args.apply:
            update_map(nodes)
        links = [(local, p) for p in peers]
        if args.mesh:
            links.extend(itertools.combinations(peers, 2))
        failures = 0
        for a, b in links:
            print(f'{a.name} <-> {b.name}   ', end='', flush=True)
            try:
                print(check_link(a, b, args))
            except Exception as exc:
                print('FAILED:', exc)
                failures += 1
        print(f'{len(links) - failures}/{len(links)} links ' + ('tested' if args.apply else 'checked'))
        return int(bool(failures))


if __name__ == '__main__':
    if sys.argv[1:] == ['--worker']:
        worker()
    else:
        try:
            sys.exit(run())
        except KeyboardInterrupt:
            sys.exit('Interrupted')
        except Exception as exc:
            sys.exit(f'Stopped: {exc}')
