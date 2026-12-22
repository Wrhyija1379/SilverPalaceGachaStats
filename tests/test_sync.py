import json
import unittest
from unittest.mock import patch

from spe_gacha import he_sdk as sdk


def response(body, status=200, headers=None):
    result = sdk.requests.Response()
    result.status_code = status
    result.headers.update(headers or {})
    result._content = json.dumps(body).encode()
    return result


def page(count, cursor=None):
    row = dict(item_name="sample", date="2026-01-01 00:00:00", level=0)
    return response(dict(code=0, data=dict(log_data=[row] * count, next_cursor=cursor)))


class PoolFetchTests(unittest.TestCase):
    @patch.object(sdk.time, "sleep")
    @patch.object(sdk, "_sdk_authorize", return_value="mock")
    @patch.object(sdk, "_get_pool_token", return_value="mock")
    def test_multi_pool_busy(self, token, authorize, sleep):
        busy = response({"code": -7429, "desc": "network_busy"})
        pages = [page(100), busy, page(2), page(10, "next"),
                 response(None, 429, {"Retry-After": "4"})]
        pages += [page(10, str(i)) for i in range(3, 17)] + [page(10), page(3), page(0)]
        with patch.object(sdk.requests, "get", side_effect=pages) as get:
            result = sdk.sync_all(None)
        self.assertEqual([len(rows) for rows in result["pools"].values()], [100, 2, 160, 3, 0])
        for call in get.call_args_list[4:6]:
            params = call.kwargs["params"]
            self.assertEqual((params["page"], params["cursor"]), ("2", "next"))
        self.assertTrue(any(call.args[0] >= 4 for call in sleep.call_args_list))

    def test_persistent_busy_and_other_errors(self):
        for reply, message, attempts in [
            (response({"code": "-7429"}), "繁忙", 5),
            (response({"code": 7, "message": "network_busy"}), "繁忙", 5),
            (response({"code": 123, "desc": "private-demo"}), "123", 1),
            (response(None, 503), "503", 1),
            (response([]), "格式", 1),
            (response({"code": 9, "desc": "pool_unavailable"}), "卡池不可用", 1),
            (sdk.requests.Timeout("private-demo"), "超时", 1),
        ]:
            with self.subTest(message=message), patch.object(sdk.time, "sleep"), \
                    patch.object(sdk.requests, "get", side_effect=[reply] * attempts) as get:
                with self.assertRaisesRegex(sdk.SessionError, message) as error:
                    sdk._fetch_page("private-demo", 3)
                self.assertNotIn("private-demo", str(error.exception))
                self.assertEqual(get.call_count, attempts)
