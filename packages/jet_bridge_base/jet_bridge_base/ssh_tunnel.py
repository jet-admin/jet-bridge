import ipaddress
import os
import random
import re
import socket
import tempfile
import threading
import time
from subprocess import Popen, PIPE

from jet_bridge_base.logger import logger

# Must start with an alphanumeric/underscore, so a value can never begin with "-"
SSH_USER_RE = re.compile(r'^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,63}$')
HOSTNAME_RE = re.compile(
    r'^(?=.{1,253}$)'
    r'[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?'
    r'(?:\.[A-Za-z0-9](?:[A-Za-z0-9\-]{0,61}[A-Za-z0-9])?)*$'
)


def validate_host(value, field):
    """Return a normalized hostname or IP string, or raise ValueError."""
    if not isinstance(value, str) or not value:
        raise ValueError('{} must be a non-empty string'.format(field))

    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass

    if not HOSTNAME_RE.fullmatch(value):
        raise ValueError('{} is not a valid hostname or IP address'.format(field))
    return value


def validate_port(value, field):
    try:
        port = int(value)
    except (TypeError, ValueError):
        raise ValueError('{} must be an integer'.format(field))
    if isinstance(value, bool) or not (1 <= port <= 65535):
        raise ValueError('{} must be between 1 and 65535'.format(field))
    return port


def validate_user(value, field='ssh_user'):
    if not isinstance(value, str) or not SSH_USER_RE.fullmatch(value):
        raise ValueError('{} contains invalid characters'.format(field))
    return value


def format_forward_host(host):
    # IPv6 literals must be bracketed inside -L specs
    try:
        if ipaddress.ip_address(host).version == 6:
            return '[{}]'.format(host)
    except ValueError:
        pass
    return host


class SSHTunnel(object):
    local_bind_host = '127.0.0.1'
    local_bind_port = None
    process = None
    check_thread = None
    tunnel_timeout = 10.0

    def __init__(
        self,
        name,
        ssh_host,
        ssh_port,
        ssh_user,
        ssh_private_key,
        remote_host,
        remote_port,
        on_close=None
    ):
        self.name = name
        self.ssh_host = validate_host(ssh_host, 'ssh_host')
        self.ssh_port = validate_port(ssh_port, 'ssh_port') if ssh_port else None
        self.ssh_user = validate_user(ssh_user)
        if not isinstance(ssh_private_key, str) or not ssh_private_key.strip():
            raise ValueError('ssh_private_key must be a non-empty string')
        self.ssh_private_key = ssh_private_key
        self.remote_host = validate_host(remote_host, 'remote_host')
        self.remote_port = validate_port(remote_port, 'remote_port')
        self.on_close = on_close

    def is_tunnel_alive(self):
        connect_to = (self.local_bind_host, self.local_bind_port)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(self.tunnel_timeout)

        try:
            s.connect(connect_to)
            s.sendall('Hello, world'.encode('utf-8'))
            s.recv(1024)

            return True
        except socket.error:
            return False
        finally:
            s.close()

    def build_command(self, keyfile):
        listen = '{}:{}:{}:{}'.format(
            self.local_bind_host,
            self.local_bind_port,
            format_forward_host(self.remote_host),
            self.remote_port
        )

        command = [
            'ssh',
            '-F', '/dev/null', # ignore user/system ssh config
            '-N',
            '-L', listen,
            '-i', keyfile,
            '-o', 'IdentitiesOnly=yes',
            '-o', 'BatchMode=yes',
            '-o', 'StrictHostKeyChecking=no',
            '-o', 'ExitOnForwardFailure=yes',
            '-o', 'ProxyCommand=none',
        ]

        if self.ssh_port:
            command.extend(['-p', str(self.ssh_port)])

        # "--" ends option parsing: whatever follows can only be the destination
        command.extend(['--', '{}@{}'.format(self.ssh_user, self.ssh_host)])

        return command

    def run_ssh_tunnel_process(self):
        with tempfile.NamedTemporaryFile(delete=False) as f:
            keyfile = f.name
            f.write(self.ssh_private_key.encode('utf-8'))

        try:
            command = self.build_command(keyfile)

            logger.debug('Running SSH tunnel: {}'.format(command))

            try:
                process = Popen(
                    command,
                    stdin=PIPE,
                    stdout=PIPE,
                    stderr=PIPE
                )
            except FileNotFoundError:
                raise Exception('SSH is not installed')

            output = process.stdout.readlines()
            logger.debug('SSH run output: {}'.format(output))
        finally:
            try:
                os.unlink(keyfile)
            except OSError:
                pass

        return_code = process.poll()

        if return_code is not None:
            error_output = process.stderr.readlines()
            logger.debug('SSH terminated with error: {}'.format(error_output))

            error = '\n'.join(map(lambda x: x.decode('utf-8'), error_output))
            raise Exception(error)

        return process

    def execute_check_thread(self, process):
        while True:
            time.sleep(5)
            return_code = process.poll()

            if return_code is not None:
                logger.info('SSH tunnel is terminated (CODE:{})'.format(return_code))
                break
            elif not self.is_tunnel_alive():
                logger.info('SSH tunnel is dropped')
                process.kill()
                break

        if self.on_close:
            self.on_close()

    @property
    def is_active(self):
        return self.is_tunnel_alive()

    def is_port_used(self, port):
        connect_to = (self.local_bind_host, port)
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)

        try:
            if s.connect_ex(connect_to) == 0:
                return True
            else:
                return False
        finally:
            s.close()

    def get_unused_port(self):
        while True:
            port = random.randint(10000, 65535)
            if not self.is_port_used(port):
                return port

    def start(self):
        self.local_bind_port = self.get_unused_port()
        self.process = self.run_ssh_tunnel_process()

        self.check_thread = threading.Thread(
            target=self.execute_check_thread,
            args=(self.process,),
            name='Tunnel-check-{}'.format(self.name)
        )
        self.check_thread.start()

    def close(self):
        if self.process:
            self.process.kill()
