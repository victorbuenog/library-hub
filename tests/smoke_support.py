"""Temporary HTTPS portal harness for native-browser synthetic acceptance."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import ipaddress
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def synthetic_portal(bootstrap, secrets=()):
    scratch = Path(os.environ.get('TMPDIR', Path.home()/'.hermes/cache/scratch'))
    scratch.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='household-https-', dir=scratch) as folder:
        temporary = Path(folder)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'Synthetic household test')])
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(datetime.now(timezone.utc)-timedelta(minutes=1))
            .not_valid_after(datetime.now(timezone.utc)+timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address('127.0.0.1'))]), False)
            .sign(key, hashes.SHA256()))
        keyfile, certfile = temporary/'test.key', temporary/'test.crt'
        keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
        certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        keyfile.chmod(0o600)
        certfile.chmod(0o600)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            listener.listen(16)
            origin = f'https://127.0.0.1:{listener.getsockname()[1]}'
            env = {**os.environ, 'LIBRARY_HUB_DATA_DIR':str(temporary/'state'),
                   'LIBRARY_HUB_SMOKE_ORIGIN':origin, 'PYTHONDONTWRITEBYTECODE':'1'}
            server = subprocess.Popen([sys.executable, '-c', bootstrap, str(listener.fileno()), str(keyfile), str(certfile)],
                cwd=ROOT, env=env, pass_fds=(listener.fileno(),), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            with httpx.Client(base_url=origin, verify=False, trust_env=False, timeout=10) as client:
                deadline = time.monotonic()+25
                while True:
                    try:
                        if client.get('/healthz').status_code == 200:
                            break
                    except httpx.TransportError:
                        pass
                    assert server.poll() is None, 'Synthetic HTTPS portal exited during startup'
                    assert time.monotonic() < deadline, 'Synthetic HTTPS startup timeout'
                    time.sleep(.1)
                assert client.get('/api/items').status_code == 401
            yield origin, temporary/'state'
        finally:
            server.terminate()
            output, errors = server.communicate(timeout=15)
            assert all(secret.encode() not in output+errors for secret in secrets), 'Synthetic credential logged'
            assert server.returncode in (0, -15), 'Synthetic server shutdown failed'
            assert b'Application shutdown complete.' in errors, 'Synthetic lifespan did not close'
