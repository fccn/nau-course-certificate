import pytest

from nau.course.certificate.request_policy import (
    InvalidCertificatePath,
    RequestPolicy,
    is_valid_language,
    validate_certificate_path,
)

_UUID = "0123456789abcdef0123456789abcdef"


class TestValidateCertificatePath:
    @pytest.mark.parametrize("path", ["certificates/" + _UUID, "certificates/" + _UUID + "/"])
    def test_accepts_the_path_of_an_issued_certificate(self, path):
        assert validate_certificate_path(path) == path

    @pytest.mark.parametrize(
        "path",
        [
            "",
            "heartbeat",
            "admin/login/",
            "certificates/abc123",
            "certificates/" + _UUID.upper(),
            "certificates/" + _UUID + "/extra",
            "certificates/" + _UUID + "\n",
            "certificates/../" + _UUID,
            "static/certificates/" + _UUID,
            "@cms:8000/certificates/" + _UUID,
        ],
    )
    def test_rejects_any_other_path(self, path):
        with pytest.raises(InvalidCertificatePath):
            validate_certificate_path(path)


class TestIsValidLanguage:
    @pytest.mark.parametrize("language", ["pt", "en", "pt-pt", "pt_PT", "zh-Hans-CN"])
    def test_accepts_language_codes(self, language):
        assert is_valid_language(language)

    @pytest.mark.parametrize("language", ["", "p", "pt\r\nX-Header: 1", "pt;q=0.9", "pt pt", "../x"])
    def test_rejects_anything_else(self, language):
        assert not is_valid_language(language)


class TestRequestPolicy:
    @pytest.fixture
    def policy(self):
        return RequestPolicy(
            "https://lms.nau.edu.pt",
            ["uploads.static.prod.nau.fccn.pt", "rgw.nau.fccn.pt", "*.rgw.nau.fccn.pt"],
        )

    @pytest.mark.parametrize(
        "url",
        [
            "https://lms.nau.edu.pt/certificates/" + _UUID,
            "https://LMS.nau.edu.pt./static/a.css",
            "http://lms.nau.edu.pt/static/a.css",
            "https://uploads.static.prod.nau.fccn.pt/org/logo.png",
            "https://rgw.nau.fccn.pt/bucket/file.png",
            "https://nau-prod-openedx-app-static-assets.rgw.nau.fccn.pt/static/a.css",
            "data:image/png;base64,AAAA",
            "blob:https://lms.nau.edu.pt/1234",
            "about:blank",
        ],
    )
    def test_allows_the_lms_and_the_listed_hosts(self, policy, url):
        assert policy.is_allowed(url)

    @pytest.mark.parametrize(
        "url",
        [
            "http://cms:8000/heartbeat",
            "http://localhost/",
            "http://127.0.0.1/",
            "http://[::1]/",
            "http://10.0.0.1/",
            "http://172.22.1.21:9200/",
            "http://169.254.169.254/latest/meta-data/",
            "http://meilisearch:7700/",
            "https://example.com/",
            "https://lms.nau.edu.pt:8443/",
            "https://lms.nau.edu.pt@evil.example/",
            "https://lms.nau.edu.pt.evil.example/",
            "https://evil-rgw.nau.fccn.pt/",
            "https://nau.fccn.pt/",
            "file:///etc/passwd",
            "ftp://lms.nau.edu.pt/",
            "ws://lms.nau.edu.pt/",
            "javascript:alert(1)",
            "https:///no-host",
            "",
        ],
    )
    def test_blocks_everything_else(self, policy, url):
        assert not policy.is_allowed(url)

    def test_a_wildcard_never_matches_an_ip_address(self):
        policy = RequestPolicy("https://lms.example.test", ["*.0.0.1"])

        assert not policy.is_allowed("http://127.0.0.1/")

    def test_an_ip_address_is_allowed_when_listed(self):
        policy = RequestPolicy("https://lms.example.test", ["10.1.2.3"])

        assert policy.is_allowed("http://10.1.2.3/a")

    def test_the_port_of_the_lms_url_is_allowed(self):
        policy = RequestPolicy("http://lms.example.test:8000")

        assert policy.is_allowed("http://lms.example.test:8000/a")
        assert not policy.is_allowed("http://lms.example.test:9000/a")

    def test_an_lms_url_without_host_is_rejected(self):
        with pytest.raises(ValueError):
            RequestPolicy("not a url")
