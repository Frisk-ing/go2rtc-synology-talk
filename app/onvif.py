"""SOAP adapter for one loopback-only H.265/PCMA bridge.

Only describes one source. No device access, multicast, WS-Discovery or accounts.
The HTTP listener must enforce loopback binding and its request length limit.
"""

import datetime
import ipaddress
import os
import re
import threading
import uuid
import xml.etree.ElementTree as ET
from urllib.parse import urlsplit

from settings import PROFILE

SOAP = "http://www.w3.org/2003/05/soap-envelope"
SOAP11 = "http://schemas.xmlsoap.org/soap/envelope/"
WSA = "http://www.w3.org/2005/08/addressing"
TT = "http://www.onvif.org/ver10/schema"
DEVICE = "http://www.onvif.org/ver10/device/wsdl"
MEDIA = "http://www.onvif.org/ver10/media/wsdl"
MEDIA2 = "http://www.onvif.org/ver20/media/wsdl"
IO = "http://www.onvif.org/ver10/deviceIO/wsdl"
ERROR = "http://www.onvif.org/ver10/error"
for prefix, uri in (
    ("s", SOAP),
    ("soap", SOAP11),
    ("wsa", WSA),
    ("tt", TT),
    ("tds", DEVICE),
    ("trt", MEDIA),
    ("tr2", MEDIA2),
    ("tmd", IO),
):
    ET.register_namespace(prefix, uri)

SERVICES = {DEVICE: "device", MEDIA: "media", MEDIA2: "media2", IO: "deviceio"}

SOURCES = {"VideoSource": "video1", "AudioSource": "audio1", "AudioOutput": "speaker1"}
CONFIGS = {
    "VideoSource": "vs1",
    "AudioSource": "as1",
    "VideoEncoder": "ve1",
    "AudioEncoder": "ae1",
    "AudioOutput": "ao1",
    "AudioDecoder": "ad1",
}
COUNTS = dict(
    VideoSources="1", VideoOutputs="0", AudioSources="1", AudioOutputs="1", RelayOutputs="0"
)
MAX_XML = 65536
# Aliases live only in this bridge process. There is one physical encoder,
# regardless of how many profiles a client creates while probing it.
MAX_PROFILES = 4
_lock = threading.Lock()
_profiles = {PROFILE: (PROFILE, frozenset(CONFIGS))}
# Profile metadata for clients that require a positive bandwidth estimate.
# The bridge passes HEVC through and never sets or enforces a camera bitrate.
NOMINAL_KBPS = 2048


def _add(parent, name, value=None, ns=TT, **attrs):
    child = ET.SubElement(parent, f"{{{ns}}}{name}", attrs)
    if value is not None:
        child.text = str(value)
    return child


def _fields(parent, ns=TT, **fields):
    for key, value in fields.items():
        _add(parent, key, value, ns)


def _get(node, name):
    return (node.findtext("{*}" + name) or "").strip()


def _fault(soap, code, message, status=400):
    env = ET.Element(f"{{{soap}}}Envelope", {"xmlns:ter": ERROR})
    fault = _add(_add(env, "Body", ns=soap), "Fault", ns=soap)
    if soap == SOAP:
        item = _add(fault, "Code", ns=soap)
        _add(item, "Value", "s:Sender", soap)
        _add(_add(item, "Subcode", ns=soap), "Value", "ter:" + code, soap)
        reason = _add(fault, "Reason", ns=soap)
        _add(reason, "Text", message, soap, **{"xml:lang": "en"})
    else:
        ET.SubElement(fault, "faultcode").text = "soap:Client"
        ET.SubElement(fault, "faultstring").text = message
    return status, ET.tostring(env, encoding="utf-8", xml_declaration=True)


def _parse(body):
    # Only UTF-8 SOAP. Reject DTDs, entity declarations and alternate byte
    # encodings before parsing, then bound the number and depth of elements.
    if not body or len(body) > MAX_XML or b"\x00" in body or b"<!" in body:
        raise ValueError
    raw = body.decode("utf-8-sig")
    root = ET.fromstring(raw)
    pending = [(root, 1)]
    count = 0
    while pending:
        elem, depth = pending.pop()
        count += 1
        if depth > 20 or count > 512 or len(elem.attrib) > 32:
            raise ValueError
        pending.extend((child, depth + 1) for child in elem)
    if root.tag not in (f"{{{SOAP}}}Envelope", f"{{{SOAP11}}}Envelope"):
        raise ValueError
    soap = root.tag[1:].split("}")[0]
    wrappers = root.findall(f"{{{soap}}}Body")
    if len(wrappers) != 1 or len(wrappers[0]) != 1:
        raise ValueError
    op = wrappers[0][0]
    if not op.tag.startswith("{"):
        raise ValueError
    ns, method = op.tag[1:].split("}", 1)
    message_id = root.findtext(f"{{{soap}}}Header/{{{WSA}}}MessageID")
    if message_id and len(message_id) > 512:
        raise ValueError
    return soap, ns, method, op, message_id


def _capabilities(parent, ns):
    caps = _add(parent, "Capabilities", ns=ns)
    if ns == DEVICE:
        _add(
            caps,
            "Network",
            ns=ns,
            IPFilter="false",
            ZeroConfiguration="false",
            IPVersion6="false",
            DynDNS="false",
        )
        _add(
            caps,
            "Security",
            ns=ns,
            UsernameToken="false",
            HttpDigest="false",
            OnboardKeyGeneration="false",
            AccessPolicyConfig="false",
        )
        _add(
            caps,
            "System",
            ns=ns,
            DiscoveryNotSupported="true",
            NetworkConfigNotSupported="true",
            UserConfigNotSupported="true",
            DiscoveryResolve="false",
            DiscoveryBye="false",
            RemoteDiscovery="false",
            SystemBackup="false",
            SystemLogging="false",
        )
    elif ns == IO:
        caps.attrib.update(COUNTS, SerialPorts="0", DigitalInputs="0")
    else:
        caps.attrib.update(
            SnapshotUri="true", Rotation="false", VideoSourceMode="false", OSD="false"
        )
        profile = _add(
            caps, "ProfileCapabilities", ns=ns, MaximumNumberOfProfiles=str(MAX_PROFILES)
        )
        stream = _add(
            caps,
            "StreamingCapabilities",
            ns=ns,
            RTPMulticast="false",
            RTP_RTSP_TCP="true",
            NonAggregateControl="false",
        )
        if ns == MEDIA2:
            profile.set("ConfigurationsSupported", " ".join(CONFIGS))
            stream.set("RTSPStreaming", "true")
        else:
            stream.attrib.update(RTP_TCP="false", NoRTSPStreaming="false")


def _legacy_capabilities(parent, op, urls):
    caps = _add(parent, "Capabilities", ns=DEVICE)
    kinds = {e.text for e in op.findall("{*}Category")} - {None, "", "All"}
    if not kinds or "Device" in kinds:
        device = _add(caps, "Device")
        _add(device, "XAddr", urls[DEVICE])
        _fields(
            _add(device, "Network"),
            IPFilter="false",
            ZeroConfiguration="false",
            IPVersion6="false",
            DynDNS="false",
        )
        system = _add(device, "System")
        _fields(
            system,
            DiscoveryResolve="false",
            DiscoveryBye="false",
            RemoteDiscovery="false",
            SystemBackup="false",
            SystemLogging="false",
            FirmwareUpgrade="false",
        )
        _fields(_add(system, "SupportedVersions"), Major=2, Minor=60)
        _fields(_add(device, "IO"), InputConnectors=0, RelayOutputs=0)
        security = _add(device, "Security")
        for key in (
            "TLS1.1",
            "TLS1.2",
            "OnboardKeyGeneration",
            "AccessPolicyConfig",
            "X.509Token",
            "SAMLToken",
            "KerberosToken",
            "RELToken",
        ):
            _add(security, key, "false")
    if not kinds or "Media" in kinds:
        media = _add(caps, "Media")
        _add(media, "XAddr", urls[MEDIA])
        _fields(
            _add(media, "StreamingCapabilities"),
            RTPMulticast="false",
            RTP_TCP="false",
            RTP_RTSP_TCP="true",
        )
        _add(
            _add(_add(media, "Extension"), "ProfileCapabilities"),
            "MaximumNumberOfProfiles",
            MAX_PROFILES,
        )
    if not kinds or kinds.intersection(("Device", "Media", "DeviceIO")):
        _fields(_add(_add(caps, "Extension"), "DeviceIO"), XAddr=urls[IO], **COUNTS)


def _device(out, method, op, base, rtsp_url):
    urls = {ns: base + "/onvif/" + key + "_service" for ns, key in SERVICES.items()}
    if method == "GetServices":
        for ns, url in urls.items():
            service = _add(out, "Service", ns=DEVICE)
            _fields(service, DEVICE, Namespace=ns, XAddr=url)
            if _get(op, "IncludeCapability").lower() in ("true", "1"):
                _capabilities(_add(service, "Capabilities", ns=DEVICE), ns)
            _fields(_add(service, "Version", ns=DEVICE), Major=2, Minor=60)
    elif method == "GetCapabilities":
        _legacy_capabilities(out, op, urls)
    elif method == "GetDeviceInformation":
        _fields(
            out,
            DEVICE,
            Manufacturer="Local",
            Model="go2rtc talkback bridge",
            FirmwareVersion="1.0",
            SerialNumber=PROFILE,
            HardwareId="software",
        )
    elif method == "GetEndpointReference":
        _add(out, "GUID", uuid.uuid5(uuid.NAMESPACE_URL, base + "/" + PROFILE).urn, DEVICE)
    elif method == "GetSystemDateAndTime":
        now = datetime.datetime.now(datetime.timezone.utc)
        info = _add(out, "SystemDateAndTime", ns=DEVICE)
        _fields(info, DateTimeType="Manual", DaylightSavings="false")
        _add(_add(info, "TimeZone"), "TZ", "UTC0")
        for which in ("UTCDateTime", "LocalDateTime"):
            node = _add(info, which)
            _fields(_add(node, "Time"), Hour=now.hour, Minute=now.minute, Second=now.second)
            _fields(_add(node, "Date"), Year=now.year, Month=now.month, Day=now.day)
    elif method == "GetScopes":
        for suffix in (
            "type/video_encoder",
            "type/audio_encoder",
            "name/" + PROFILE,
            "hardware/rtsp_bridge",
        ):
            _fields(
                _add(out, "Scopes", ns=DEVICE),
                ScopeDef="Fixed",
                ScopeItem="onvif://www.onvif.org/" + suffix,
            )
    elif method in ("GetDiscoveryMode", "GetRemoteDiscoveryMode"):
        _add(out, "DiscoveryMode", "NonDiscoverable", DEVICE)
    elif method == "GetHostname":
        _fields(_add(out, "HostnameInformation", ns=DEVICE), FromDHCP="false", Name=PROFILE)
    elif method == "GetNetworkProtocols":
        for label, target, fallback in (("HTTP", base, 80), ("RTSP", rtsp_url, 554)):
            _fields(
                _add(out, "NetworkProtocols", ns=DEVICE),
                Name=label,
                Enabled="true",
                Port=urlsplit(target).port or fallback,
            )
    elif method == "GetNetworkInterfaces":
        host = ipaddress.ip_address(urlsplit(base).hostname)
        if host.version != 4:
            return False
        interface = _add(out, "NetworkInterfaces", ns=DEVICE, token="lo")
        _add(interface, "Enabled", "true")
        ip = _add(interface, "IPv4")
        _add(ip, "Enabled", "true")
        cfg = _add(ip, "Config")
        _fields(_add(cfg, "Manual"), Address=str(host), PrefixLength=8 if host.is_loopback else 32)
        _add(cfg, "DHCP", "false")
    elif method in ("GetDNS", "GetNTP"):
        _add(_add(out, method[3:] + "Information", ns=DEVICE), "FromDHCP", "false")
    elif method == "GetNetworkDefaultGateway":
        _add(out, "NetworkGateway", ns=DEVICE)
    elif method not in ("GetRelayOutputs", "GetUsers", "GetDPAddresses"):
        return False
    return True


def _fixed(parent, key, value):
    _fields(_add(parent, key), Min=value, Max=value)


def _multicast_off(node):
    multicast = _add(node, "Multicast")
    _fields(_add(multicast, "Address"), Type="IPv4", IPv4Address="0.0.0.0")
    _fields(multicast, Port=0, TTL=1, AutoStart="false")
    _add(node, "SessionTimeout", "PT60S")


def _configuration(parent, ns, label, kind, size, v2):
    width, height, fps = size
    node = _add(parent, label, ns=ns, token=CONFIGS[kind])
    _fields(node, Name=kind, UseCount=sum(kind in bound for _, bound in _profiles.values()))
    if kind in ("VideoSource", "AudioSource"):
        _add(node, "SourceToken", SOURCES[kind])
        if kind == "VideoSource":
            _add(node, "Bounds", x="0", y="0", width=str(width), height=str(height))
    elif kind == "VideoEncoder":
        # Media1 predates HEVC. Use the actual codec as a vendor extension
        # rather than mislabelling the unmodified stream as AVC.
        _add(node, "Encoding", "H265")
        _fields(_add(node, "Resolution"), Width=width, Height=height)
        if v2:
            node.set("Profile", "Main")
        else:
            _add(node, "Quality", 1)
        rate = _add(node, "RateControl")
        if v2:
            rate.set("ConstantBitRate", "false")
        _add(rate, "FrameRateLimit", fps)
        if not v2:
            _add(rate, "EncodingInterval", 1)
        _add(rate, "BitrateLimit", NOMINAL_KBPS)
        if v2:
            _add(node, "Quality", 1)
        else:
            _multicast_off(node)
    elif kind == "AudioEncoder":
        _fields(node, Encoding="PCMA" if v2 else "G711", Bitrate=64, SampleRate=8)
        if not v2:
            _multicast_off(node)
    elif kind == "AudioOutput":
        # No gain adjustment, no half-duplex primacy switch.
        _fields(node, OutputToken=SOURCES[kind], OutputLevel=100)
    # AudioDecoderConfiguration inherits only Name, UseCount and token.
    return node


def _audio_options(node, encoding):
    _add(node, "Encoding", encoding)
    _add(_add(node, "BitrateList"), "Items", 64)
    _add(_add(node, "SampleRateList"), "Items", 8)


def _options(parent, ns, kind, size):
    width, height, fps = size
    v2 = ns == MEDIA2
    # SS 9.3/Device Pack 6.3.1 fails during discovery if given the Media2
    # PCMA option. An empty option list makes SS request G711 from Media1.
    # Keep the Media2 HEVC profile and audio decoder intact.
    if kind == "AudioEncoder" and v2 and os.getenv("SS_G711_FALLBACK") == "1":
        return
    label = "Options"
    if ns == IO:
        label = "VideoSourceConfigurationOptions" if kind == "VideoSource" else kind + "Options"
    node = _add(parent, label, ns=ns)
    if kind == "VideoSource":
        node.set("MaximumNumberOfProfiles", str(MAX_PROFILES))
        bounds = _add(node, "BoundsRange")
        for key, value in (("X", 0), ("Y", 0), ("Width", width), ("Height", height)):
            _fixed(bounds, key + "Range", value)
        _add(node, "VideoSourceTokensAvailable", SOURCES[kind])
    elif kind == "AudioSource":
        _add(node, "InputTokensAvailable", SOURCES[kind])
    elif kind == "AudioOutput":
        _add(node, "OutputTokensAvailable", SOURCES[kind])
        _fixed(node, "OutputLevelRange", 100)
    elif kind == "AudioDecoder":
        if v2:
            _audio_options(node, "PCMA")
            _audio_options(_add(parent, label, ns=ns), "PCMU")
        else:
            codec = _add(node, "G711DecOptions")
            _add(_add(codec, "Bitrate"), "Items", 64)
            _add(_add(codec, "SampleRateRange"), "Items", 8)
    elif kind == "AudioEncoder":
        _audio_options(node if v2 else _add(node, "Options"), "PCMA" if v2 else "G711")
    elif kind == "VideoEncoder":
        if v2:
            node.attrib.update(
                FrameRatesSupported=str(fps),
                ProfilesSupported="Main",
                ConstantBitRateSupported="false",
            )
            _add(node, "Encoding", "H265")
        _fixed(node, "QualityRange", 1)
        enc = node if v2 else _add(_add(node, "Extension"), "H265")
        _fields(_add(enc, "ResolutionsAvailable"), Width=width, Height=height)
        if not v2:
            _fixed(enc, "FrameRateRange", fps)
            _fixed(enc, "EncodingIntervalRange", 1)
        _fixed(enc, "BitrateRange", NOMINAL_KBPS)


def _profile(out, ns, method, op, size, token):
    name, bound = _profiles[token]
    label = "Profiles" if method == "GetProfiles" else "Profile"
    node = _add(out, label, ns=ns, token=token, fixed="true" if token == PROFILE else "false")
    if ns == MEDIA2:
        _add(node, "Name", name, ns)
        selected = {_type.text for _type in op.findall("{*}Type")}
        configs = _add(node, "Configurations", ns=ns)
        for kind in CONFIGS:
            if kind in bound and (not selected or "All" in selected or kind in selected):
                _configuration(configs, ns, kind, kind, size, True)
    else:
        _add(node, "Name", name)
        for kind in CONFIGS:
            if kind not in bound:
                continue
            if kind in ("AudioOutput", "AudioDecoder") and node.tag != f"{{{TT}}}Extension":
                node = _add(node, "Extension")
            _configuration(node, TT, kind + "Configuration", kind, size, False)


def _references(op, removing=False):
    """Validate the complete Media2 change before modifying any bindings."""
    kinds = set()
    for ref in op.findall("{*}Configuration"):
        kind, token = _get(ref, "Type"), _get(ref, "Token")
        if kind == "All":
            if removing:
                kinds.update(CONFIGS)
            continue
        if kind not in CONFIGS or token not in ("", CONFIGS[kind]):
            raise ValueError
        kinds.add(kind)
    return kinds


def _create_profile(out, ns, op, size):
    name = _get(op, "Name")
    token = _get(op, "Token")
    if not name or len(name) > 128 or (token and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,64}", token)):
        raise ValueError
    if ns == MEDIA2:
        _references(op)
    if not token:
        # Retries without a caller-specified token must not exhaust the slots.
        token = next((t for t, (n, _) in _profiles.items() if t != PROFILE and n == name), "")
    if token == PROFILE:
        raise ValueError
    if token in _profiles:
        if _profiles[token][0] != name:
            raise ValueError
    else:
        if len(_profiles) >= MAX_PROFILES:
            raise ValueError
        if not token:
            token = next(
                t for i in range(2, MAX_PROFILES + 1) if (t := f"camera{i:02d}") not in _profiles
            )
        # An alias starts as a full view of the single available stream.
        _profiles[token] = (name, frozenset(CONFIGS))
    if ns == MEDIA2:
        _add(out, "Token", token, ns)
    else:
        _profile(out, ns, "CreateProfile", op, size, token)


def _bind(token, kinds, removing, name=""):
    if token not in _profiles or len(name) > 128:
        raise ValueError
    old_name, old = _profiles[token]
    new = (name or old_name, old - kinds if removing else old | kinds)
    if token == PROFILE and new != _profiles[token]:
        raise ValueError
    _profiles[token] = new


def _same_config(given, expected):
    # Only acknowledge unchanged parameters. Clients may omit read-only fields.
    if given is None or given.get("token") != expected.get("token") or not len(given):
        return False

    def matches(a, b):
        if any(b.get(key) != value for key, value in a.attrib.items()):
            return False
        if (a.text or "").strip() != (b.text or "").strip():
            return False
        if len({child.tag for child in a}) != len(a):
            return False
        for child in a:
            other = b.find(child.tag)
            if other is None or not matches(child, other):
                return False
        return True

    return matches(given, expected)


def _media(out, ns, method, op, size, base, rtsp_url):
    width, height, fps = size
    v2 = ns == MEDIA2
    token = _get(op, "ProfileToken")
    if token and token not in _profiles:
        raise ValueError
    if method == "CreateProfile" and ns != IO:
        _create_profile(out, ns, op, size)
    elif method == "DeleteProfile" and ns != IO:
        token = token or _get(op, "Token")
        if token == PROFILE or token not in _profiles:
            raise ValueError
        del _profiles[token]
    elif method in ("AddConfiguration", "RemoveConfiguration") and v2:
        removing = method == "RemoveConfiguration"
        kinds = _references(op, removing)
        if removing and not kinds:
            raise ValueError
        _bind(token, kinds, removing, "" if removing else _get(op, "Name"))
    elif method in ("GetProfiles", "GetProfile") and ns != IO:
        token = token or _get(op, "Token")
        if token and token not in _profiles:
            raise ValueError
        if method == "GetProfile":
            token = token or PROFILE
        for selected in [token] if token else _profiles:
            _profile(out, ns, method, op, size, selected)
    elif method in ("GetStreamUri", "GetSnapshotUri") and ns != IO:
        uri = rtsp_url if method == "GetStreamUri" else base + "/snapshot.jpg"
        if v2:
            _add(out, "Uri", uri, ns)
        else:
            _fields(
                _add(out, "MediaUri", ns=ns),
                Uri=uri,
                InvalidAfterConnect="false",
                InvalidAfterReboot="false",
                Timeout="PT0S",
            )
    elif method in ("GetVideoSources", "GetAudioSources", "GetAudioOutputs"):
        kind = method[3:-1]
        if ns == IO:
            _add(out, "Token", SOURCES[kind], ns)
        else:
            source = _add(out, kind + "s", ns=ns, token=SOURCES[kind])
            if kind == "VideoSource":
                _add(source, "Framerate", fps)
                _fields(_add(source, "Resolution"), Width=width, Height=height)
            elif kind == "AudioSource":
                _add(source, "Channels", 1)
    elif (
        method
        in (
            "GetVideoSourceModes",
            "GetGuaranteedNumberOfVideoEncoderInstances",
            "GetVideoEncoderInstances",
        )
        and ns != IO
    ):
        if method == "GetVideoSourceModes":
            mode = _add(out, "VideoSourceModes", ns=ns, token="native", Enabled="true")
            _add(mode, "MaxFramerate", fps, ns)
            _fields(_add(mode, "MaxResolution", ns=ns), Width=width, Height=height)
            _fields(mode, ns, Encodings="H265", Reboot="false")
        elif v2:
            info = _add(out, "Info", ns=ns)
            _fields(_add(info, "Codec", ns=ns), ns, Encoding="H265", Number=1)
            _add(info, "Total", 1, ns)
        else:
            _add(out, "TotalNumber", 1, ns)
    elif method in (
        "GetVideoOutputs",
        "GetDigitalInputs",
        "GetRelayOutputs",
        "GetSerialPorts",
        "GetOSDs",
        "GetMetadataConfigurations",
        "GetVideoAnalyticsConfigurations",
        "GetAnalyticsConfigurations",
        "GetCompatibleMetadataConfigurations",
        "GetCompatibleVideoAnalyticsConfigurations",
    ):
        pass  # Valid empty lists. No PTZ, events, analytics or GPIO.
    else:
        m = re.fullmatch(
            r"(GetCompatible|Get|Set|Add|Remove)([A-Za-z]+)Configuration(s|Options)?", method
        )
        if not m or m[2] not in CONFIGS:
            return False
        action, kind, suffix = m.groups()
        if ns == IO and kind not in SOURCES:
            return False
        if _get(op, "ConfigurationToken") not in ("", CONFIGS[kind]):
            raise ValueError
        if ns == IO and _get(op, kind + "Token") not in ("", SOURCES[kind]):
            raise ValueError
        if action == "Set" and not suffix:
            current = _configuration(ET.Element("x"), ns, "Configuration", kind, size, v2)
            if not _same_config(op.find("{*}Configuration"), current):
                raise ValueError
        elif action in ("Add", "Remove") and not suffix and ns == MEDIA:
            if action == "Add" and _get(op, "ConfigurationToken") != CONFIGS[kind]:
                raise ValueError
            _bind(token, {kind}, action == "Remove")
        elif action not in ("Get", "GetCompatible"):
            return False
        elif suffix == "Options":
            _options(out, ns, kind, size)
        else:
            label = kind + "Configuration" if ns == IO else "Configuration" + (suffix or "")
            _configuration(out, ns, label, kind, size, v2)
    return True


def respond(
    body: bytes, http_base: str, rtsp_url: str, width: int, height: int, fps: int
) -> tuple[int, bytes]:
    """Return an HTTP status and a UTF-8 SOAP envelope without accessing devices."""
    try:
        soap, ns, method, op, message_id = _parse(body)
    except (ET.ParseError, ValueError, LookupError):
        return _fault(SOAP, "InvalidArgVal", "Malformed SOAP request")
    if ns not in SERVICES or not re.fullmatch(r"[A-Za-z]{1,96}", method):
        return _fault(soap, "ActionNotSupported", "Unknown ONVIF operation")
    env = ET.Element(f"{{{soap}}}Envelope")
    if message_id:
        header = _add(env, "Header", ns=soap)
        _add(header, "Action", ns + "/" + method + "Response", WSA)
        _add(header, "RelatesTo", message_id, WSA)
    out = _add(_add(env, "Body", ns=soap), method + "Response", ns=ns)
    base = http_base.rstrip("/")
    try:
        if method == "GetServiceCapabilities":
            _capabilities(out, ns)
            supported = True
        elif ns == DEVICE:
            supported = _device(out, method, op, base, rtsp_url)
        else:
            with _lock:
                supported = _media(out, ns, method, op, (width, height, fps), base, rtsp_url)
    except ValueError:
        return _fault(soap, "InvalidArgVal", "Unknown token or fixed configuration")
    if not supported:
        return _fault(soap, "ActionNotSupported", "Unsupported operation")
    return 200, ET.tostring(env, encoding="utf-8", xml_declaration=True)
