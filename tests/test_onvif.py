"""Exercise the fixed SOAP bridge entirely in memory, with no live NAS or camera."""

import unittest
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

if __package__:
    from . import onvif as api
else:
    import onvif as api


HTTP = "http://127.0.0.1:18990"
RTSP = "rtsp://127.0.0.1:18991/camera01"
NS = {
    "m": api.MEDIA,
    "m2": api.MEDIA2,
    "d": api.DEVICE,
    "i": api.IO,
    "t": api.TT,
    "s": api.SOAP,
    "a": api.WSA,
}


def envelope(ns, method, args="", soap=api.SOAP, header=""):
    return (
        f'<s:Envelope xmlns:s="{soap}" xmlns:wsa="{api.WSA}" '
        f'xmlns:c="{ns}" xmlns:tt="{api.TT}"><s:Header>{header}</s:Header>'
        f"<s:Body><c:{method}>{args}</c:{method}></s:Body></s:Envelope>"
    ).encode()


def request(raw):
    status, xml = api.respond(raw, HTTP + "/", RTSP, 1920, 1080, 20)
    return status, ET.fromstring(xml)


class OnvifTest(unittest.TestCase):
    def test_synology_audio_fallback(self):
        with patch.dict(api.os.environ, {"SS_G711_FALLBACK": "1"}):
            m2 = self.call(api.MEDIA2, "GetAudioEncoderConfigurationOptions")
            self.assertEqual(len(m2), 0)
            m1 = self.call(api.MEDIA, "GetAudioEncoderConfigurationOptions")
            self.assertIsNotNone(m1.find(".//t:Encoding[.='G711']", NS))
            decoder = self.call(api.MEDIA2, "GetAudioDecoderConfigurationOptions")
            self.assertIsNotNone(decoder.find(".//t:Encoding[.='PCMU']", NS))

    def setUp(self):
        self.enterContext(
            patch.dict(
                api._profiles, {api.PROFILE: (api.PROFILE, frozenset(api.CONFIGS))}, clear=True
            )
        )

    def call(self, ns, method, args=""):
        status, doc = request(envelope(ns, method, args))
        self.assertEqual(status, 200, (method, ET.tostring(doc)))
        result = doc.find("s:Body", NS)[0]
        self.assertEqual(result.tag, f"{{{ns}}}{method}Response")
        return result

    def test_discovery(self):
        out = self.call(
            api.DEVICE, "GetServices", "<c:IncludeCapability>true</c:IncludeCapability>"
        )
        services = {x.findtext("d:Namespace", namespaces=NS): x for x in out}
        for ns, route in (
            (api.DEVICE, "device"),
            (api.MEDIA, "media"),
            (api.MEDIA2, "media2"),
            (api.IO, "deviceio"),
        ):
            self.assertEqual(
                services[ns].findtext("d:XAddr", namespaces=NS),
                HTTP + "/onvif/" + route + "_service",
            )
            direct = self.call(ns, "GetServiceCapabilities")[0]
            self.assertEqual(
                ET.tostring(services[ns].find("d:Capabilities", NS)[0]), ET.tostring(direct)
            )
        io = self.call(api.IO, "GetServiceCapabilities")[0]
        self.assertEqual(io.get("AudioOutputs"), "1")
        self.assertEqual(io.get("RelayOutputs"), "0")
        caps = self.call(api.DEVICE, "GetCapabilities", "<c:Category>All</c:Category>")[0]
        self.assertEqual(caps.findtext("t:Extension/t:DeviceIO/t:AudioOutputs", namespaces=NS), "1")
        self.assertEqual(
            caps.findtext("t:Media/t:StreamingCapabilities/t:RTP_RTSP_TCP", namespaces=NS), "true"
        )
        self.assertIsNone(caps.find("t:PTZ", NS))
        self.assertIsNone(caps.find("t:Events", NS))
        self.assertEqual(self.call(api.DEVICE, "GetNetworkProtocols")[1][-1].text, "18991")
        for method in (
            "GetSystemDateAndTime",
            "GetDeviceInformation",
            "GetEndpointReference",
            "GetHostname",
            "GetNetworkInterfaces",
            "GetDiscoveryMode",
            "GetDNS",
            "GetNTP",
            "GetNetworkDefaultGateway",
            "GetScopes",
        ):
            self.assertGreater(len(self.call(api.DEVICE, method)), 0)

    def test_media1_profile_and_device_io(self):
        p = self.call(api.MEDIA, "GetProfiles")[0]
        self.assertEqual(p.get("token"), "camera01")
        self.assertEqual(p.findtext("t:Name", namespaces=NS), "camera01")
        self.assertEqual(
            p.findtext("t:AudioEncoderConfiguration/t:Encoding", namespaces=NS), "G711"
        )
        self.assertEqual(p.findtext("t:AudioEncoderConfiguration/t:SampleRate", namespaces=NS), "8")
        ext = p.find("t:Extension", NS)
        sink = ext.find("t:AudioOutputConfiguration", NS)
        self.assertIsNotNone(ext.find("t:AudioDecoderConfiguration", NS))
        token = sink.findtext("t:OutputToken", namespaces=NS)
        self.assertEqual(token, self.call(api.MEDIA, "GetAudioOutputs")[0].get("token"))
        self.assertEqual(
            token, self.call(api.IO, "GetAudioOutputs").findtext("i:Token", namespaces=NS)
        )
        args = f"<c:AudioOutputToken>{token}</c:AudioOutputToken>"
        opts = self.call(api.IO, "GetAudioOutputConfigurationOptions", args)
        self.assertEqual(
            opts.findtext("i:AudioOutputOptions/t:OutputTokensAvailable", namespaces=NS), token
        )
        self.assertEqual(
            self.call(api.IO, "GetAudioOutputConfiguration", args)[0].attrib, sink.attrib
        )
        opts = self.call(api.MEDIA, "GetAudioDecoderConfigurationOptions")
        self.assertEqual(
            opts.findtext("m:Options/t:G711DecOptions/t:Bitrate/t:Items", namespaces=NS), "64"
        )
        self.assertEqual(
            opts.findtext("m:Options/t:G711DecOptions/t:SampleRateRange/t:Items", namespaces=NS),
            "8",
        )
        for kind in ("VideoSource", "AudioSource", "AudioOutput"):
            self.assertEqual(
                self.call(api.MEDIA, "Get" + kind + "s")[0].get("token"),
                self.call(api.IO, "Get" + kind + "s")[0].text,
            )

    def test_media2_profile(self):
        p = self.call(api.MEDIA2, "GetProfiles", "<c:Type>All</c:Type>")[0]
        self.assertEqual(p.findtext("m2:Name", namespaces=NS), "camera01")
        configs = p.find("m2:Configurations", NS)
        video = configs.find("m2:VideoEncoder", NS)
        self.assertEqual(video.findtext("t:Encoding", namespaces=NS), "H265")
        self.assertEqual([e.text for e in video.find("t:Resolution", NS)], ["1920", "1080"])
        self.assertEqual(video.findtext("t:RateControl/t:FrameRateLimit", namespaces=NS), "20")
        self.assertEqual(video.get("Profile"), "Main")
        self.assertEqual(video.find("t:RateControl", NS).get("ConstantBitRate"), "false")
        for service in (api.MEDIA, api.MEDIA2):
            config = self.call(service, "GetVideoEncoderConfigurations")[0]
            options = self.call(service, "GetVideoEncoderConfigurationOptions")[0]
            bitrate = int(config.findtext("t:RateControl/t:BitrateLimit", namespaces=NS))
            self.assertGreater(bitrate, 0)
            self.assertEqual(
                [int(e.text) for e in options.find(".//t:BitrateRange", NS)], [bitrate, bitrate]
            )
            if service == api.MEDIA2:
                self.assertEqual(options.get("ProfilesSupported"), "Main")
                self.assertEqual(options.get("FrameRatesSupported"), "20")
        self.assertEqual(configs.findtext("m2:AudioEncoder/t:Encoding", namespaces=NS), "PCMA")
        self.assertIsNotNone(configs.find("m2:AudioOutput", NS))
        self.assertIsNotNone(configs.find("m2:AudioDecoder", NS))
        self.assertIsNone(configs.find("m2:PTZ", NS))
        supported = self.call(api.MEDIA2, "GetAudioDecoderConfigurationOptions")
        self.assertEqual(
            [o.findtext("t:Encoding", namespaces=NS) for o in supported], ["PCMA", "PCMU"]
        )
        self.assertEqual(
            [o.findtext("t:SampleRateList/t:Items", namespaces=NS) for o in supported], ["8", "8"]
        )
        selected = self.call(api.MEDIA2, "GetProfiles", "<c:Type>AudioOutput</c:Type>")[0]
        self.assertEqual(len(selected.find("m2:Configurations", NS)), 1)

    def test_media1_profile_lifecycle(self):
        first = "<c:Name>Synology &amp; cam</c:Name><c:Token>Syno-1</c:Token>"
        for _ in range(2):
            p = self.call(api.MEDIA, "CreateProfile", first)[0]
            self.assertEqual(p.attrib, {"token": "Syno-1", "fixed": "false"})
            self.assertEqual(p.findtext("t:Name", namespaces=NS), "Synology & cam")
            self.assertEqual(
                p.findtext("t:VideoEncoderConfiguration/t:Encoding", namespaces=NS), "H265"
            )
            self.assertIsNotNone(p.find("t:Extension/t:AudioDecoderConfiguration", NS))
        args = "<c:ProfileToken>Syno-1</c:ProfileToken>"
        self.assertEqual(len(self.call(api.MEDIA, "GetProfiles")), 2)
        self.assertEqual(self.call(api.MEDIA, "GetProfile", args)[0].get("token"), "Syno-1")
        self.assertEqual(self.call(api.MEDIA, "GetStreamUri", args).findtext(".//{*}Uri"), RTSP)
        for _ in range(2):
            self.call(api.MEDIA, "RemoveAudioOutputConfiguration", args)
        p = self.call(api.MEDIA, "GetProfile", args)[0]
        self.assertIsNone(p.find("t:Extension/t:AudioOutputConfiguration", NS))
        self.assertIsNotNone(p.find("t:Extension/t:AudioDecoderConfiguration", NS))
        for _ in range(2):
            self.call(
                api.MEDIA,
                "AddAudioOutputConfiguration",
                args + "<c:ConfigurationToken>ao1</c:ConfigurationToken>",
            )
        p = self.call(api.MEDIA, "GetProfile", args)[0]
        self.assertEqual(
            p.findtext("t:Extension/t:AudioOutputConfiguration/t:UseCount", namespaces=NS), "2"
        )
        self.call(api.MEDIA, "DeleteProfile", args)
        self.assertEqual(len(self.call(api.MEDIA, "GetProfiles")), 1)
        self.assertGreaterEqual(request(envelope(api.MEDIA, "GetStreamUri", args))[0], 400)

    def test_media2_alias_bindings_are_transactional(self):
        info = "<c:Name>Synology</c:Name>"
        token = self.call(api.MEDIA2, "CreateProfile", info)[0].text
        self.assertNotEqual(token, api.PROFILE)
        self.assertEqual(self.call(api.MEDIA2, "CreateProfile", info)[0].text, token)
        args = f"<c:ProfileToken>{token}</c:ProfileToken>"
        selection = f"<c:Token>{token}</c:Token><c:Type>All</c:Type>"
        remove = "<c:Configuration><c:Type>AudioDecoder</c:Type></c:Configuration>"
        sink = (
            "<c:Configuration><c:Type>AudioOutput</c:Type><c:Token>ao1</c:Token></c:Configuration>"
        )
        for _ in range(2):
            self.call(api.MEDIA2, "RemoveConfiguration", args + remove + sink)
        p = self.call(api.MEDIA2, "GetProfiles", selection)
        self.assertEqual(len(p), 1)
        self.assertIsNone(p.find(".//m2:AudioOutput", NS))
        self.assertIsNone(p.find(".//m2:AudioDecoder", NS))
        bad = sink + sink.replace("ao1", "unrelated")
        self.assertGreaterEqual(
            request(envelope(api.MEDIA2, "AddConfiguration", args + bad))[0], 400
        )
        self.assertIsNone(
            self.call(api.MEDIA2, "GetProfiles", selection).find(".//m2:AudioOutput", NS)
        )
        for _ in range(2):
            self.call(api.MEDIA2, "AddConfiguration", args + remove + sink)
        self.assertEqual(self.call(api.MEDIA2, "GetStreamUri", args)[0].text, RTSP)
        self.assertIsNotNone(
            self.call(api.MEDIA, "GetProfile", args).find(".//t:AudioOutputConfiguration", NS)
        )
        self.call(api.MEDIA2, "DeleteProfile", args)
        self.assertEqual(len(self.call(api.MEDIA2, "GetProfiles")), 1)

    def test_maximum_profiles_and_fixed_base(self):
        def create(i):
            return request(envelope(api.MEDIA, "CreateProfile", f"<c:Name>profile{i}</c:Name>"))[0]

        with ThreadPoolExecutor(max_workers=4) as pool:
            statuses = list(pool.map(create, range(10)))
        self.assertEqual(statuses.count(200), 3)
        self.assertEqual(len(self.call(api.MEDIA, "GetProfiles")), 4)
        for ns in (api.MEDIA, api.MEDIA2):
            self.assertEqual(
                self.call(ns, "GetServiceCapabilities")[0][0].get("MaximumNumberOfProfiles"), "4"
            )
        base = "<c:ProfileToken>camera01</c:ProfileToken>"
        for action in ("DeleteProfile", "RemoveAudioOutputConfiguration"):
            self.assertGreaterEqual(request(envelope(api.MEDIA, action, base))[0], 400)
        self.assertIsNotNone(
            self.call(api.MEDIA, "GetProfile", base).find(".//t:AudioOutputConfiguration", NS)
        )
        self.call(api.MEDIA, "DeleteProfile", "<c:ProfileToken>camera02</c:ProfileToken>")
        self.assertEqual(create(99), 200)

    def test_urls_and_fixed_configurations(self):
        args = "<c:ProfileToken>camera01</c:ProfileToken>"
        for ns in (api.MEDIA, api.MEDIA2):
            for method, expected in (
                ("GetStreamUri", RTSP),
                ("GetSnapshotUri", HTTP + "/snapshot.jpg"),
            ):
                uri = self.call(ns, method, args)
                self.assertEqual(uri.findtext(".//{*}Uri"), expected)
            for kind in api.CONFIGS:
                label = kind + "Configuration"
                cfg = self.call(ns, "Get" + label + "s")[0]
                self.assertTrue(cfg.get("token"))
                self.assertGreater(len(self.call(ns, "Get" + label + "Options")), 0)
                if ns == api.MEDIA:
                    compatible = self.call(ns, "GetCompatible" + label + "s", args)[0]
                    self.assertEqual(compatible.get("token"), cfg.get("token"))
                cfg.tag = f"{{{ns}}}Configuration"
                self.call(ns, "Set" + label, ET.tostring(cfg, encoding="unicode"))
                if kind == "AudioOutput":
                    cfg.find("t:OutputLevel", NS).text = "50"
                    status, _ = request(
                        envelope(ns, "Set" + label, ET.tostring(cfg, encoding="unicode"))
                    )
                    self.assertGreaterEqual(status, 400)

    def test_reject_unknown_controls_tokens_and_malformed_xml(self):
        valid = envelope(api.DEVICE, "GetCapabilities")
        for raw in (
            b"",
            b"<broken>",
            b"\x00" + valid,
            bytes(api.MAX_XML + 1),
            b'<!DOCTYPE x [<!ENTITY a "xyz">]>' + valid,
            envelope(api.DEVICE, "GetServices", "<x>" * 22 + "</x>" * 22),
            envelope(api.DEVICE, "GetServices", "<x/>" * 550),
            envelope(api.MEDIA, "GetProfile", "<c:ProfileToken>bad</c:ProfileToken>"),
            envelope(api.DEVICE, "SystemReboot"),
            envelope(api.MEDIA, "SetVideoEncoderConfiguration", "<c:Configuration/>"),
            envelope("http://www.onvif.org/ver20/ptz/wsdl", "ContinuousMove"),
            valid.replace(b"</s:Body>", b"<c:GetServices/></s:Body>"),
        ):
            with self.subTest(raw=raw[:64]):
                status, doc = request(raw)
                self.assertGreaterEqual(status, 400)
                self.assertIsNotNone(doc.find("s:Body/s:Fault", NS))

    def test_soap11_and_message_id(self):
        status, root = request(envelope(api.DEVICE, "GetScopes", soap=api.SOAP11))
        self.assertEqual(status, 200)
        self.assertEqual(root.tag, f"{{{api.SOAP11}}}Envelope")
        header = "<wsa:MessageID>urn:uuid:abc</wsa:MessageID>"
        status, root = request(envelope(api.MEDIA2, "GetProfiles", header=header))
        self.assertEqual(status, 200)
        self.assertEqual(root.findtext("s:Header/a:RelatesTo", namespaces=NS), "urn:uuid:abc")


if __name__ == "__main__":
    unittest.main()
