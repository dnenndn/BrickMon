"""HTTPS behind a company firewall that inspects encrypted traffic (it shows its own certificate, which IT has put in
the Windows certificate store): Python's own certificate list does not know it and refuses the connection
("self-signed certificate in certificate chain"). truststore makes Python check certificates with the operating
system, like the browser does. Used for Telegram, e-mail over TLS, the AI assistant and WhatsApp."""
import logging

log = logging.getLogger('tls')


def use_os_trust():
    try:
        import truststore
    except ImportError:
        log.warning('package truststore not installed: HTTPS uses Python\'s own certificate list '
                    '(behind a TLS-inspecting firewall run: python -m pip install truststore)')
        return False
    truststore.inject_into_ssl()
    return True


def add_ca_file(path):
    """[tls] ca_file = the company firewall's root certificate (.cer/.pem, Base64), exported from the browser:
    trusted in addition to the normal list, for every HTTPS connection BrickMon makes."""
    import os
    import ssl
    if not path or not os.path.exists(path):
        log.warning('[tls] ca_file %s not found – ignored', path)
        return False
    orig = ssl.create_default_context

    def with_company_ca(*a, **k):
        ctx = orig(*a, **k)
        try:
            ctx.load_verify_locations(cafile=path)
        except Exception as e:  # noqa: BLE001 - a bad file must not stop BrickMon
            log.warning('[tls] ca_file %s could not be loaded: %s', path, e)
        return ctx
    ssl.create_default_context = with_company_ca
    ssl._create_default_https_context = with_company_ca
    log.info('HTTPS: company certificate %s trusted', path)
    return True
