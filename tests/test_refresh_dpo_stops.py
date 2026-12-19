import contextlib
import http.client
import io
import json
import os
from pathlib import Path
import runpy
import ssl
import tempfile
import unittest
from unittest import mock
import urllib.error


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "refresh_dpo_stops.py"
URL = "https://dashboard.dpo.cz/api/server"
KNOWN = ("Z50160S1", "Z25444S1", "Z25397S1", "Z57216S1")


def stop(sid, name="Zastavka", lat=49.83, lon=18.28):
    return {"id": sid, "name": name, "geoPosition": {"lat": lat, "lon": lon}}


def valid_stops():
    return [stop(f"Z{100000 + i}S1") for i in range(4996)] + [stop(sid) for sid in KNOWN]


def response(stops=None, status="ok", err_code=0):
    return io.BytesIO(json.dumps({"status": status, "err_code": err_code,
                                  "data": {"stops": valid_stops() if stops is None else stops}}).encode())


def http_error(code=502):
    return urllib.error.HTTPError(URL, code, "Test HTTP error", {}, io.BytesIO(b""))


class CatalogRefreshTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.target = Path(self.directory.name) / "dpo-stops.json"
        old_stops = valid_stops()
        old_stops[0]["name"] = "Previous catalog"
        self.previous = json.dumps({"stops": old_stops}).encode()
        self.target.write_bytes(self.previous)
        self.sleep = self.enterContext(mock.patch("time.sleep"))
        self.urlopen = self.enterContext(mock.patch("urllib.request.urlopen"))
        self.enterContext(mock.patch.dict(os.environ, {"CATALOG_DEST": str(self.target)}))
        self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def run_refresh(self, *effects):
        self.urlopen.side_effect = effects
        runpy.run_path(str(SCRIPT), run_name="__main__")

    def assert_preserved(self):
        self.assertEqual(self.target.read_bytes(), self.previous)
        self.assertEqual(list(self.target.parent.iterdir()), [self.target])

    def assert_catalog(self):
        self.assertNotEqual(self.target.read_bytes(), self.previous)
        data = json.loads(self.target.read_bytes())
        self.assertEqual(set(data), {"stops"})
        self.assertEqual(len(data["stops"]), 5000)
        self.assertEqual(data["stops"], sorted(valid_stops(), key=lambda s: s["id"]))

    def test_success_without_retry(self):
        self.run_refresh(response())
        self.assert_catalog()
        self.urlopen.assert_called_once()
        self.assertEqual(self.urlopen.call_args.kwargs, {"timeout": 170})
        request = self.urlopen.call_args.args[0]
        self.assertEqual(request.full_url, URL)
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(json.loads(request.data)["endpoint"], "navi/stop/list")
        self.sleep.assert_not_called()

    def test_502_then_success(self):
        self.run_refresh(http_error(), response())
        self.assert_catalog()
        self.assertEqual(self.urlopen.call_count, 2)
        self.sleep.assert_called_once_with(30)

    def test_success_on_last_attempt(self):
        self.run_refresh(http_error(502), http_error(503), http_error(504), response())
        self.assert_catalog()
        self.assertEqual(self.urlopen.call_count, 4)
        self.assertEqual(self.sleep.call_args_list, [mock.call(30), mock.call(90), mock.call(180)])

    def test_retry_limit_preserves_catalog(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.run_refresh(*(http_error() for _ in range(4)))
        self.assertEqual(error.exception.code, 502)
        self.assertEqual(self.urlopen.call_count, 4)
        self.assertEqual(self.sleep.call_args_list, [mock.call(30), mock.call(90), mock.call(180)])
        self.assert_preserved()

    def test_permanent_http_error_is_not_retried(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.run_refresh(http_error(404))
        self.assertEqual(error.exception.code, 404)
        self.urlopen.assert_called_once()
        self.sleep.assert_not_called()
        self.assert_preserved()

    def test_rate_limit_is_not_retried(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.run_refresh(http_error(429))
        self.assertEqual(error.exception.code, 429)
        self.urlopen.assert_called_once()
        self.sleep.assert_not_called()
        self.assert_preserved()

    def test_network_errors_then_success(self):
        self.run_refresh(urllib.error.URLError(TimeoutError("timeout")),
                         ConnectionResetError("reset"), TimeoutError("read timeout"), response())
        self.assert_catalog()
        self.assertEqual(self.urlopen.call_count, 4)
        self.assertEqual(self.sleep.call_args_list, [mock.call(30), mock.call(90), mock.call(180)])

    def test_interrupted_response_read_is_retried(self):
        broken = mock.MagicMock()
        broken.__enter__.return_value.read.side_effect = http.client.IncompleteRead(b"partial")
        self.run_refresh(broken, response())
        self.assert_catalog()
        broken.__exit__.assert_called_once()
        self.sleep.assert_called_once_with(30)

    def test_certificate_error_is_not_retried(self):
        with self.assertRaises(urllib.error.URLError):
            self.run_refresh(urllib.error.URLError(ssl.SSLCertVerificationError("certificate")))
        self.urlopen.assert_called_once()
        self.sleep.assert_not_called()
        self.assert_preserved()

    def test_invalid_api_status_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "status is not OK"):
            self.run_refresh(response(status="error", err_code=1))
        self.urlopen.assert_called_once()
        self.sleep.assert_not_called()
        self.assert_preserved()

    def test_invalid_stop_list_type_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Invalid DPO stop list"):
            self.run_refresh(response(stops={}))
        self.assert_preserved()

    def test_partial_catalog_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "Refusing partial DPO stop list"):
            self.run_refresh(response(stops=valid_stops()[:-1]))
        self.assert_preserved()

    def test_required_ostrava_stop_is_missing(self):
        stops = valid_stops()[:-1] + [stop("Z200000S1")]
        with self.assertRaisesRegex(ValueError, "Required Ostrava stops missing"):
            self.run_refresh(response(stops=stops))
        self.assert_preserved()

    def test_invalid_and_duplicate_entries_are_filtered(self):
        stops = valid_stops()
        stops += [stops[0], stop("bad"), stop("Z200000S1", name=""),
                  stop("Z200001S1", lat=47), stop("Z200002S1", lon=21),
                  stop("Z200003S1", lat="49.8")]
        self.run_refresh(response(stops=stops))
        self.assert_catalog()

    def test_malformed_json_is_rejected(self):
        with self.assertRaises(json.JSONDecodeError):
            self.run_refresh(io.BytesIO(b"<html>Bad Gateway</html>"))
        self.urlopen.assert_called_once()
        self.sleep.assert_not_called()
        self.assert_preserved()

    def test_atomic_replace_failure_preserves_catalog(self):
        with mock.patch("os.replace", side_effect=OSError("test write failure")):
            with self.assertRaisesRegex(OSError, "test write failure"):
                self.run_refresh(response())
        self.assert_preserved()

    def test_replacement_preserves_existing_permissions(self):
        self.target.chmod(0o640)
        self.run_refresh(response())
        self.assert_catalog()
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o640)


if __name__ == "__main__":
    unittest.main()
