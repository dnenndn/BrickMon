"""HTTPS through a company firewall that inspects TLS: use the operating system's certificate store."""
import ssl
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from core import tls  # noqa: E402


def test_os_trust_injected():
    import truststore
    truststore.extract_from_ssl()           # another test may have imported brickmon.py, which injects it
    before = ssl.SSLContext
    try:
        assert tls.use_os_trust() is True
        assert ssl.SSLContext is not before and 'truststore' in ssl.SSLContext.__module__
    finally:
        import truststore
        truststore.extract_from_ssl()


def test_extra_ca_file_trusted(tmp_path):
    import subprocess
    key, crt = tmp_path / 'k.pem', tmp_path / 'company_ca.cer'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', str(key), '-out', str(crt),
                    '-days', '2', '-subj', '/CN=Company Firewall CA'], check=True, capture_output=True)
    orig_cdc, orig_https = ssl.create_default_context, ssl._create_default_https_context
    try:
        tls.add_ca_file(str(crt))
        ctx = ssl._create_default_https_context()
        names = [dict(x[0] for x in c['subject']).get('commonName') for c in ctx.get_ca_certs()]
        assert 'Company Firewall CA' in names
        assert 'Company Firewall CA' in [dict(x[0] for x in c['subject']).get('commonName')
                                         for c in ssl.create_default_context().get_ca_certs()]
    finally:
        ssl.create_default_context, ssl._create_default_https_context = orig_cdc, orig_https


def test_missing_ca_file_is_reported_not_fatal(tmp_path):
    assert tls.add_ca_file(str(tmp_path / 'nope.cer')) is False
