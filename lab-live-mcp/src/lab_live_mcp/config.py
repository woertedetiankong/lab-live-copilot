from __future__ import annotations

import datetime
import io
import ipaddress
import os
import socket
from dataclasses import dataclass
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from dotenv import load_dotenv
import segno


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _load_env() -> None:
    env_file = PROJECT_ROOT / ".env"
    if env_file.exists():
        load_dotenv(env_file)
    else:
        load_dotenv()


def _is_tun_or_ignored_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip_str)
    except ValueError:
        return True
    if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified:
        return True
    # Skip Clash/Mihomo TUN Fake-IP range (198.18.0.0/15)
    if addr in ipaddress.IPv4Network("198.18.0.0/15"):
        return True
    return False


def get_lan_ip() -> str:
    """Best-effort detection of the machine's real LAN IPv4 address (skipping VPN/TUN virtual adapters)."""
    candidates: list[str] = []

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = str(info[4][0])
            if not _is_tun_or_ignored_ip(ip) and ip not in candidates:
                candidates.append(ip)
    except OSError:
        pass

    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ip = s.getsockname()[0]
            if not _is_tun_or_ignored_ip(ip) and ip not in candidates:
                candidates.insert(0, ip)
    except OSError:
        pass

    # Prefer standard LAN subnets: 192.168.x.x -> 172.16-31.x.x -> 10.x.x.x
    for net in (
        ipaddress.IPv4Network("192.168.0.0/16"),
        ipaddress.IPv4Network("172.16.0.0/12"),
        ipaddress.IPv4Network("10.0.0.0/8"),
    ):
        for ip in candidates:
            if ipaddress.IPv4Address(ip) in net:
                return ip

    return candidates[0] if candidates else "127.0.0.1"


@dataclass(slots=True)
class LabConfig:
    gemini_api_key: str
    gemini_live_model: str
    gemini_live_voice: str
    gemini_thinking_level: str
    bridge_host: str
    bridge_port: int
    bridge_https: bool
    runs_dir: Path
    certs_dir: Path
    phone_pwa_dir: Path
    mcp_app_html_path: Path
    lan_ip: str

    @property
    def scheme(self) -> str:
        return "https" if self.bridge_https else "http"

    @property
    def phone_url(self) -> str:
        return f"{self.scheme}://{self.lan_ip}:{self.bridge_port}/"

    @property
    def local_url(self) -> str:
        return f"{self.scheme}://127.0.0.1:{self.bridge_port}/"

    @property
    def has_api_key(self) -> bool:
        return bool(self.gemini_api_key.strip())

    @classmethod
    def from_env(cls) -> "LabConfig":
        _load_env()
        runs_raw = os.getenv("LAB_RUNS_DIR", str(PROJECT_ROOT / "lab_runs"))
        runs_dir = Path(runs_raw)
        if not runs_dir.is_absolute():
            runs_dir = (PROJECT_ROOT / runs_dir).resolve()

        app_html_raw = os.getenv(
            "LAB_MCP_APP_HTML",
            str(PROJECT_ROOT / "mcp_app_ui" / "dist" / "index.html"),
        )
        return cls(
            gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
            gemini_live_model=os.getenv("GEMINI_LIVE_MODEL", "gemini-4-live").strip(),
            gemini_live_voice=os.getenv("GEMINI_LIVE_VOICE", "Aoede").strip(),
            gemini_thinking_level=os.getenv("GEMINI_LIVE_THINKING_LEVEL", "MINIMAL").strip().upper(),
            bridge_host=os.getenv("LAB_BRIDGE_HOST", "0.0.0.0").strip(),
            bridge_port=int(os.getenv("LAB_BRIDGE_PORT", "8765")),
            bridge_https=os.getenv("LAB_BRIDGE_HTTPS", "1").strip() not in ("0", "false", "False"),
            runs_dir=runs_dir,
            certs_dir=(PROJECT_ROOT / "certs").resolve(),
            phone_pwa_dir=(PROJECT_ROOT / "phone_pwa").resolve(),
            mcp_app_html_path=Path(app_html_raw).resolve(),
            lan_ip=os.getenv("LAB_PUBLIC_HOST", "").strip() or get_lan_ip(),
        )


def ensure_self_signed_cert(certs_dir: Path, lan_ip: str) -> tuple[Path, Path]:
    """Generate a local self-signed TLS certificate valid for localhost and LAN IP."""
    certs_dir.mkdir(parents=True, exist_ok=True)
    cert_path = certs_dir / "cert.pem"
    key_path = certs_dir / "key.pem"
    ip_marker = certs_dir / "lan_ip.txt"

    if (
        cert_path.exists()
        and key_path.exists()
        and ip_marker.exists()
        and ip_marker.read_text(encoding="utf-8").strip() == lan_ip
    ):
        return cert_path, key_path

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, f"lab-live-mcp ({lan_ip})"),
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "Lab Live MCP Local"),
        ]
    )

    san_entries: list[x509.GeneralName] = [
        x509.DNSName("localhost"),
        x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
    ]
    try:
        parsed_ip = ipaddress.ip_address(lan_ip)
        if str(parsed_ip) != "127.0.0.1":
            san_entries.append(x509.IPAddress(parsed_ip))
    except ValueError:
        san_entries.append(x509.DNSName(lan_ip))

    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
        .sign(key, hashes.SHA256())
    )

    key_path.write_bytes(
        key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.TraditionalOpenSSL,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    ip_marker.write_text(lan_ip, encoding="utf-8")
    return cert_path, key_path


def generate_qr_svg(url: str) -> str:
    """Return a responsive inline SVG QR code with viewBox and 4-module quiet zone."""
    qr = segno.make(url, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", xmldecl=False, omitsize=True, border=4, dark="#000000", light="#ffffff")
    return buf.getvalue().decode("utf-8")
