"""Send audit lines to a remote syslog server (RFC 5424, over UDP or TCP).

Configured from settings (AUDIT_SYSLOG_*; see config/settings/base.py) and
attached to the 'bindmanager.audit' logger only. Built so that syslog can
never take the app down or hold up a request for long:

- nothing connects at startup, so an unreachable server can't stop the app
  from starting; the first message opens the connection;
- every connect and send has a short timeout;
- after a failure, messages are dropped for RETRY_AFTER seconds instead of
  each one waiting for the timeout again, and one warning per outage goes to
  stderr (the container log).

Messages lost while the server is unreachable are still in the database
audit log (Manage -> Audit Log), which stays the full record.

Pure stdlib: logging is configured before Django loads the apps.
"""
import socket
import sys
import time
from datetime import datetime, timezone
from logging import Handler
from logging.handlers import SysLogHandler

DEFAULT_PORT = 514
TIMEOUT = 2.0          # seconds, for connect and send
RETRY_AFTER = 30.0     # seconds to drop messages after a failure


def parse_address(value: str) -> tuple[str, int]:
    """'host', 'host:port', '[2001:db8::1]:port' or a bare IPv6 address."""
    value = value.strip()
    if value.startswith('['):
        host, _, rest = value[1:].partition(']')
        port = rest.lstrip(':')
    elif value.count(':') == 1:
        host, _, port = value.partition(':')
    else:
        host, port = value, ''
    if not host:
        raise ValueError(f'AUDIT_SYSLOG_ADDRESS "{value}" has no host')
    try:
        port_no = int(port) if port else DEFAULT_PORT
    except ValueError:
        raise ValueError(f'AUDIT_SYSLOG_ADDRESS "{value}" has an invalid port') from None
    if not 0 < port_no < 65536:
        raise ValueError(f'AUDIT_SYSLOG_ADDRESS "{value}" has an invalid port')
    return host, port_no


class AuditSyslogHandler(Handler):
    def __init__(self, address: str, protocol: str = 'udp', facility: str = 'local0',
                 hostname: str = '', app_name: str = 'bindmanager'):
        super().__init__()
        self.sock = None            # first: close() must work even if a check below fails
        self.address = parse_address(address)
        protocol = (protocol or 'udp').strip().lower()
        if protocol not in ('udp', 'tcp'):
            raise ValueError(f'AUDIT_SYSLOG_PROTOCOL must be udp or tcp, not "{protocol}"')
        self.socktype = socket.SOCK_DGRAM if protocol == 'udp' else socket.SOCK_STREAM
        facility = (facility or 'local0').strip().lower()
        if facility not in SysLogHandler.facility_names:
            raise ValueError(f'AUDIT_SYSLOG_FACILITY "{facility}" is not a syslog facility '
                             f'(e.g. local0 … local7, user, auth)')
        self.facility = SysLogHandler.facility_names[facility]
        # RFC 5424 HOSTNAME: no spaces, at most 255 printable characters.
        self.hostname = ''.join((hostname or socket.gethostname()).split())[:255] or '-'
        self.app_name = app_name
        self._down_until = 0.0
        self._warned = False

    # -- socket ----------------------------------------------------------

    def _connect(self):
        host, port = self.address
        error = None
        for family, socktype, proto, _, sockaddr in socket.getaddrinfo(
                host, port, 0, self.socktype):
            sock = socket.socket(family, socktype, proto)
            sock.settimeout(TIMEOUT)
            try:
                sock.connect(sockaddr)   # UDP: just fixes the destination
                return sock
            except OSError as exc:
                error = exc
                sock.close()
        raise error or OSError(f'cannot resolve {host}')

    def _drop_socket(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    # -- logging.Handler ---------------------------------------------------

    def frame(self, record) -> bytes:
        """One RFC 5424 message: <PRI>1 TIMESTAMP HOST APP - MSGID - MSG."""
        severity = SysLogHandler.priority_names.get(record.levelname.lower(),
                                                    SysLogHandler.LOG_INFO)
        pri = (self.facility << 3) | severity
        stamp = datetime.fromtimestamp(record.created, timezone.utc).isoformat(
            timespec='milliseconds').replace('+00:00', 'Z')
        line = f'<{pri}>1 {stamp} {self.hostname} {self.app_name} - audit - {self.format(record)}'
        data = line.encode('utf-8')
        if self.socktype == socket.SOCK_STREAM:
            data += b'\n'    # TCP framing that rsyslog and syslog-ng expect by default
        return data

    def emit(self, record):
        if time.monotonic() < self._down_until:
            return
        try:
            data = self.frame(record)
            try:
                if self.sock is None:
                    self.sock = self._connect()
                self.sock.sendall(data) if self.socktype == socket.SOCK_STREAM \
                    else self.sock.send(data)
            except OSError:
                # A TCP connection the server closed: reconnect once.
                self._drop_socket()
                self.sock = self._connect()
                self.sock.sendall(data) if self.socktype == socket.SOCK_STREAM \
                    else self.sock.send(data)
            if self._warned:
                self._warned = False
                sys.stderr.write('bindmanager audit syslog: sending again\n')
        except Exception as exc:   # never let syslog break the request
            self._drop_socket()
            self._down_until = time.monotonic() + RETRY_AFTER
            if not self._warned:
                self._warned = True
                host, port = self.address
                sys.stderr.write(
                    f'bindmanager audit syslog: cannot send to {host}:{port} ({exc}); '
                    f'dropping audit lines for {int(RETRY_AFTER)}s at a time until it '
                    f'works again (they are still in the database audit log)\n')

    def close(self):
        self._drop_socket()
        super().close()
