"""Guide the user through pairing and save the necessary files."""

import asyncio
import contextlib
import functools
import logging
import ssl
import tempfile
from typing import AsyncIterator, Callable, Optional, Tuple, TypedDict

import meteorjson
from cryptography import x509
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID  # type: ignore

from .assets import LAP_CA_PEM, LAP_CERT_PEM, LAP_KEY_PEM, LUTRON_ROOT_CA_PEM
from .utils import asyncio_timeout, make_tls_context

LOGGER = logging.getLogger(__name__)

CERT_COMMON_NAME = "pylutron_caseta"

SOCKET_TIMEOUT = 10
BUTTON_PRESS_TIMEOUT = 180
CERT_SUBJECT = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, CERT_COMMON_NAME)])

PAIR_KEY = "key"
PAIR_CERT = "cert"
PAIR_CA = "ca"
PAIR_VERSION = "version"


class PairingData(TypedDict):
    """The certificate information from a successful pairing operation."""

    key: str
    cert: str
    ca: str
    version: str


class JsonSocket:
    """A socket that reads and writes json objects."""

    def __init__(self, reader, writer):
        """Create a JsonSocket wrapping the provided socket."""
        self._writer = writer
        self._reader = reader

    async def async_read_json(self, timeout):
        """Read an object."""
        async with asyncio_timeout(timeout):
            buffer = await self._reader.readline()
        if buffer == b"":
            return None

        LOGGER.debug("received: %s", buffer)
        return meteorjson.loads(buffer)

    async def async_write_json(self, obj):
        """Write an object."""
        buffer = meteorjson.dumps(obj)
        self._writer.writelines((buffer, b"\r\n"))
        LOGGER.debug("sent: %s", buffer)

    def __del__(self):
        """Cleanup when the object is deleted."""
        self._writer.close()


async def async_pair(
    server_addr: str, ready: Optional[Callable[[], None]] = None
) -> PairingData:
    """Pair with a lutron bridge."""
    csr, key_bytes_pem, ssl_context = await _generate_csr_with_ssl_context()

    try:
        cert_pem, ca_pem = await _async_generate_certificate(
            server_addr, ssl_context, csr, ready
        )
    except ssl.SSLCertVerificationError:
        # SSL certificate verification error - might be an RA3 processor,
        # try to connect using the lutron-root certificate instead of LAP_CA
        ssl_context.load_verify_locations(cadata=LUTRON_ROOT_CA_PEM)
        cert_pem, ca_pem = await _async_generate_certificate(
            server_addr, ssl_context, csr, ready
        )
        # Generate certificates worked with RA3 lutron-root so bridge is RA3.
        # Discard the ca_pem for caseta and replace with LUTRON_ROOT_CA_PEM
        ca_pem = LUTRON_ROOT_CA_PEM

    signed_ssl_context = await _generate_signed_ssl_context(
        key_bytes_pem, cert_pem, ca_pem
    )

    leap_response = await _async_verify_certificate(server_addr, signed_ssl_context)

    version = leap_response["Body"]["PingResponse"]["LEAPVersion"]

    LOGGER.debug(
        "Successfully connected to bridge, running LEAP Server version %s", version
    )

    return {
        "key": key_bytes_pem.decode("ASCII"),
        "cert": cert_pem,
        "ca": ca_pem,
        "version": version,
    }


async def _async_generate_certificate(
    server_addr: str,
    ssl_context: ssl.SSLContext,
    csr: x509.CertificateSigningRequest,
    ready: Optional[Callable[[], None]],
) -> Tuple[str, str]:
    async with asyncio_timeout(SOCKET_TIMEOUT):
        reader, writer = await asyncio.open_connection(
            server_addr,
            8083,
            server_hostname="",
            ssl=ssl_context,
            happy_eyeballs_delay=0.25,
        )

    json_socket = JsonSocket(reader, writer)
    LOGGER.info("Press the small black button on the back of the Caseta bridge...")
    if ready is not None:
        ready()
    while True:
        message = await json_socket.async_read_json(BUTTON_PRESS_TIMEOUT)
        if message.get("Header", {}).get("ContentType", "").startswith(
            "status;"
        ) and "PhysicalAccess" in (
            message.get("Body", {}).get("Status", {}).get("Permissions", [])
        ):
            break

    LOGGER.debug("Getting my certificate...")
    csr_text = csr.public_bytes(serialization.Encoding.PEM).decode("ASCII")
    await json_socket.async_write_json(
        {
            "Header": {
                "RequestType": "Execute",
                "Url": "/pair",
                "ClientTag": "get-cert",
            },
            "Body": {
                "CommandType": "CSR",
                "Parameters": {
                    "CSR": csr_text,
                    "DisplayName": CERT_COMMON_NAME,
                    "DeviceUID": "000000000000",
                    "Role": "Admin",
                },
            },
        }
    )
    while True:
        message = await json_socket.async_read_json(SOCKET_TIMEOUT)
        if message.get("Header", {}).get("ClientTag") == "get-cert":
            break
    signing_result = message["Body"]["SigningResult"]
    LOGGER.debug("Got certificates")
    return signing_result["Certificate"], signing_result["RootCertificate"]


async def _generate_private_key():
    LOGGER.info("Generating a new private key...")
    return await asyncio.get_running_loop().run_in_executor(
        None,
        functools.partial(
            rsa.generate_private_key,
            public_exponent=65537,
            key_size=2048,
            backend=default_backend(),
        ),
    )


def _convert_private_key_to_pem(private_key) -> bytes:
    return private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )


def _generate_csr(private_key) -> x509.CertificateSigningRequest:
    return (
        x509.CertificateSigningRequestBuilder()
        .subject_name(CERT_SUBJECT)
        .sign(private_key, hashes.SHA256(), default_backend())
    )


async def _async_verify_certificate(server_addr, signed_ssl_context):
    async with asyncio_timeout(SOCKET_TIMEOUT):
        reader, writer = await asyncio.open_connection(
            server_addr,
            8081,
            server_hostname="",
            ssl=signed_ssl_context,
            happy_eyeballs_delay=0.25,
        )
    json_socket = JsonSocket(reader, writer)

    await json_socket.async_write_json(
        {
            "CommuniqueType": "ReadRequest",
            "Header": {"Url": "/server/1/status/ping"},
        }
    )

    while True:
        leap_response = await json_socket.async_read_json(SOCKET_TIMEOUT)
        if leap_response.get("CommuniqueType") == "ReadResponse":
            return leap_response


@contextlib.asynccontextmanager
async def _temp_files(*contents: bytes) -> AsyncIterator[Tuple[str, ...]]:
    """
    Writes the provided values to temp files and returns their paths.
    """

    def _make_files(*contents: bytes) -> Tuple[contextlib.ExitStack, Tuple[str, ...]]:
        paths: list[str] = []
        with contextlib.ExitStack() as stack:
            for content in contents:
                file = tempfile.NamedTemporaryFile()
                stack.push(file)
                file.write(content)
                file.flush()
                paths.append(file.name)

            new_stack = stack.pop_all()

        return (
            new_stack,
            tuple(paths),
        )

    loop = asyncio.get_running_loop()

    stack, paths = await loop.run_in_executor(None, _make_files, *contents)

    try:
        yield paths
    finally:
        await loop.run_in_executor(None, lambda: stack.close())


async def _generate_csr_with_ssl_context() -> (
    Tuple[x509.CertificateSigningRequest, bytes, ssl.SSLContext]
):
    async with _temp_files(
        LAP_KEY_PEM.encode("ASCII"),
        LAP_CERT_PEM.encode("ASCII"),
        LAP_CA_PEM.encode("ASCII"),
    ) as (key, cert, ca):
        private_key = await _generate_private_key()
        key_bytes_pem = _convert_private_key_to_pem(private_key)

        csr = _generate_csr(private_key)

        ssl_context = await make_tls_context(
            key,
            cert,
            ca,
        )

        return csr, key_bytes_pem, ssl_context


async def _generate_signed_ssl_context(
    key_bytes_pem, cert_pem, ca_pem
) -> ssl.SSLContext:
    async with _temp_files(
        key_bytes_pem, cert_pem.encode("ASCII"), ca_pem.encode("ASCII")
    ) as (key, cert, ca):
        return await make_tls_context(key, cert, ca)
