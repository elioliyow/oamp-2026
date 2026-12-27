"""
tools/make_central_cert.py — buat sertifikat TLS self-signed untuk Central Biometric Host (PC 1).

    python tools/make_central_cert.py --ip 192.168.1.10 [--ip 192.168.1.11] [--dns pc1.lan] [--out certs]

Hasil (folder --out):
    central.crt   sertifikat PUBLIK  → salin ke PC 1 (CENTRAL_TLS_CERT) dan ke tiap stasiun client (CENTRAL_CA_CERT)
    central.key   kunci PRIVAT       → HANYA di PC 1 (CENTRAL_TLS_KEY). Jangan disalin ke PC 2 / git.

Alamat di CENTRAL_URL stasiun client HARUS salah satu --ip/--dns di sini (SAN), kalau tidak koneksi ditolak.
Sertifikat dipercaya HANYA oleh PC yang menerima file central.crt (verifikasi TLS tidak dimatikan).
Kunci tidak diberi password agar aplikasi bisa start tanpa input; lindungi foldernya (izin file/ACL).
"""
import argparse
import datetime
import ipaddress
import os
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ip", action="append", default=[], help="IP LAN PC 1 (boleh berulang)")
    ap.add_argument("--dns", action="append", default=[], help="nama host PC 1 (opsional)")
    ap.add_argument("--out", default="certs")
    ap.add_argument("--days", type=int, default=825)
    a = ap.parse_args()
    if not a.ip and not a.dns:
        ap.error("isi minimal satu --ip atau --dns (alamat yang dipakai stasiun client)")

    sans = [x509.IPAddress(ipaddress.ip_address(i)) for i in a.ip]
    sans += [x509.DNSName(d) for d in a.dns]
    sans += [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "OAMP Central Biometric Host")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=a.days))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, key_encipherment=False,
                                     content_commitment=False, data_encipherment=False, key_agreement=False,
                                     crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(key.public_key()), critical=False)
        .sign(key, hashes.SHA256())
    )
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "central.crt").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keyfile = out / "central.key"
    keyfile.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                          serialization.NoEncryption()))
    try:
        os.chmod(keyfile, 0o600)
    except OSError:
        pass
    print(f"Dibuat di {out.resolve()}:\n  central.crt  (publik — salin ke PC 1 dan PC 2)\n  central.key  (PRIVAT — hanya PC 1)")
    print("SAN:", ", ".join([*a.ip, *a.dns, "localhost", "127.0.0.1"]))
    print(f"Berlaku sampai: {(now + datetime.timedelta(days=a.days)).date()}")


if __name__ == "__main__":
    main()
