"""Contrato del cliente LLM con un endpoint compatible con OpenAI (servidor HTTP local)."""

import email.utils
import json
import time
import unittest
from unittest import mock

from lib import llm_client as llm
from tests.support import FakeLLMServer, Reply

MESSAGES = [{"role": "user", "content": "hola"}]


class LLMClientTests(unittest.TestCase):
    def setUp(self):
        # Los reintentos esperan 2**n segundos; aquí no aportan nada al comportamiento.
        patcher = mock.patch.object(llm.time, "sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def serve(self, responder):
        server = FakeLLMServer(responder).start()
        self.addCleanup(server.stop)
        return server

    def client(self, server, **overrides):
        options = dict(base_url=server.base_url, api_key="secret", model="fake-model",
                       temperature=0.2, max_tokens=500, timeout=5)
        options.update(overrides)
        return llm.LLMClient(**options)

    # --- Petición ------------------------------------------------------------

    def test_sends_an_openai_compatible_request(self):
        server = self.serve(lambda req: "respuesta")
        content, usage = self.client(server).chat(MESSAGES)

        self.assertEqual(content, "respuesta")
        self.assertEqual(usage["total_tokens"], 15)
        request = server.requests[0]
        self.assertEqual(request["path"], "/v1/chat/completions")
        self.assertEqual(request["headers"]["authorization"], "Bearer secret")
        self.assertEqual(request["json"]["model"], "fake-model")
        self.assertEqual(request["json"]["messages"], MESSAGES)
        self.assertEqual(request["json"]["temperature"], 0.2)
        self.assertEqual(request["json"]["max_tokens"], 500)

    def test_optional_fields_are_sent_only_when_configured(self):
        server = self.serve(lambda req: "ok")
        self.client(server, api_key="", reasoning_effort=None).chat(MESSAGES)
        self.client(server, reasoning_effort="low").chat(MESSAGES)

        plain, with_effort = (r for r in server.requests)
        self.assertNotIn("authorization", plain["headers"])
        self.assertNotIn("reasoning_effort", plain["json"])
        self.assertEqual(with_effort["json"]["reasoning_effort"], "low")

    def test_streaming_joins_all_chunks(self):
        text = "public void m() {\n    int a = 1;\n}"
        server = self.serve(lambda req: Reply(content=text, chunks=5))
        content, usage = self.client(server).chat(MESSAGES, stream=True)
        self.assertEqual(content, text)
        self.assertEqual(usage["total_tokens"], 15)
        self.assertTrue(server.requests[0]["json"]["stream"])

    def test_streaming_asks_for_the_token_usage_if_the_provider_allows_it(self):
        server = self.serve(lambda req: "ok")
        self.client(server).chat(MESSAGES, stream=True)
        self.assertEqual(server.requests[0]["json"]["stream_options"], {"include_usage": True})

        def without_options(req):
            return Reply(status=400) if "stream_options" in req else "ok"
        server = self.serve(without_options)
        client = self.client(server)
        for _ in range(2):   # se aprende a la primera
            self.assertEqual(client.chat(MESSAGES, stream=True)[0], "ok")
        self.assertEqual(["stream_options" in r["json"] for r in server.requests],
                         [True, False, False])

    # --- Errores y reintentos ------------------------------------------------

    def test_transient_errors_are_retried(self):
        for status in (429, 503):
            with self.subTest(status=status):
                replies = iter([Reply(status=status), Reply(content="ok")])
                server = self.serve(lambda req: next(replies))
                self.assertEqual(self.client(server).chat(MESSAGES)[0], "ok")
                self.assertEqual(len(server.requests), 2)

    def test_client_errors_are_not_retried(self):
        server = self.serve(lambda req: Reply(status=400, raw_body="modelo desconocido"))
        with self.assertRaisesRegex(llm.LLMError, "400"):
            self.client(server).chat(MESSAGES)
        self.assertEqual(len(server.requests), 1)

    def test_gives_up_after_the_retry_budget(self):
        server = self.serve(lambda req: Reply(status=503))
        with self.assertRaises(llm.LLMError):
            self.client(server).chat(MESSAGES)
        self.assertEqual(len(server.requests), llm.MAX_RETRIES + 1)

    def test_waits_between_attempts_but_not_after_the_last_one(self):
        server = self.serve(lambda req: Reply(status=503))
        with self.assertRaises(llm.LLMError):
            self.client(server).chat(MESSAGES)
        self.assertEqual([c.args[0] for c in self.sleep.call_args_list], [1, 2])

    def test_retry_after_is_respected(self):
        in_one_minute = email.utils.formatdate(time.time() + 60, usegmt=True)
        for value, expected in (("7", 7), (in_one_minute, 60), ("mañana", 1)):
            with self.subTest(retry_after=value):
                self.sleep.reset_mock()
                replies = iter([Reply(status=429, headers={"Retry-After": value.encode("utf-8")
                                                           .decode("latin-1")}), "ok"])
                self.client(self.serve(lambda req: next(replies))).chat(MESSAGES)
                self.assertAlmostEqual(self.sleep.call_args.args[0], expected, delta=2)

    def test_a_very_long_retry_after_is_an_error(self):
        server = self.serve(lambda req: Reply(status=429, headers={"Retry-After": "18000"}))
        with self.assertRaisesRegex(llm.LLMError, "429"):
            self.client(server).chat(MESSAGES)
        self.assertEqual(len(server.requests), 1)
        self.sleep.assert_not_called()

    def test_only_known_remote_providers_require_a_key(self):
        for url, required in (("https://api.openai.com/v1", True), ("https://opencode.ai/zen", True),
                              ("http://localhost:11434/v1", False), ("http://10.0.0.5/v1", False)):
            with self.subTest(url=url):
                self.assertEqual(llm.LLMClient(base_url=url, api_key="").missing_required_key, required)
                self.assertFalse(llm.LLMClient(base_url=url, api_key="k").missing_required_key)

    def test_unexpected_200_body_is_an_llm_error(self):
        server = self.serve(lambda req: Reply(raw_body="<html>gateway</html>"))
        with self.assertRaises(llm.LLMError):
            self.client(server).chat(MESSAGES)

    def test_unreachable_endpoint_is_an_llm_error(self):
        client = llm.LLMClient(base_url="http://127.0.0.1:9/v1", api_key="k", timeout=2)
        with self.assertRaises(llm.LLMError):
            client.chat(MESSAGES)

    # --- Respuestas JSON -----------------------------------------------------

    def test_chat_json_extracts_the_object_from_surrounding_text(self):
        payload = {"main_method": "void m() { String s = \"}\"; }", "new_methods": []}
        server = self.serve(lambda req: f"Aquí tienes:\n```json\n{json.dumps(payload)}\n```\nSaludos")
        data, _ = self.client(server).chat_json(MESSAGES)
        self.assertEqual(data, payload)
        self.assertEqual(server.requests[0]["json"]["response_format"], {"type": "json_object"})

    def test_chat_json_retries_without_response_format_if_unsupported(self):
        def responder(req):
            if "response_format" in req:
                return Reply(status=400, raw_body='{"error": "response_format not supported"}')
            return '{"ok": true}'
        server = self.serve(responder)
        data, _ = self.client(server).chat_json(MESSAGES)
        self.assertEqual(data, {"ok": True})
        self.assertNotIn("response_format", server.requests[-1]["json"])

    def test_chat_json_without_an_object_is_an_llm_error(self):
        for content in ("no hay json", '{"sin": "cerrar"'):
            with self.subTest(content=content):
                server = self.serve(lambda req: content)
                with self.assertRaises(llm.LLMError) as error:
                    self.client(server).chat_json(MESSAGES)
                self.assertEqual(error.exception.usage["total_tokens"], 15)

    # --- Respuestas en streaming incompletas o con errores ---------------------

    def test_streaming_respects_the_total_deadline(self):
        server = self.serve(lambda req: Reply(content="x" * 20, chunks=20, chunk_delay=0.1))
        start = time.monotonic()
        with self.assertRaisesRegex(llm.LLMError, "tiempo de espera"):
            self.client(server).chat(MESSAGES, stream=True, timeout=0.5)
        self.assertLess(time.monotonic() - start, 1.5)
        self.assertEqual(len(server.requests), 1)   # repetirla tardaría lo mismo

    def test_truncated_responses_are_errors(self):
        server = self.serve(lambda req: Reply(content="public void m() {", finish_reason="length"))
        for stream in (True, False):
            with self.subTest(stream=stream):
                server.requests.clear()
                with self.assertRaisesRegex(llm.LLMError, "finish_reason=length") as error:
                    self.client(server).chat(MESSAGES, stream=stream)
                self.assertFalse(error.exception.retryable)
                self.assertEqual(error.exception.usage["total_tokens"], 15)
                self.assertEqual(len(server.requests), 1)

    def test_a_broken_stream_is_retried(self):
        start = 'data: {"choices": [{"delta": {"content": "public vo"}}]}\n\n'
        broken = {
            "error del proveedor": Reply(sse=start + 'data: {"error": {"message": "overloaded"}}\n\n'),
            "conexión": Reply(sse=start, headers={"Content-Length": "9999"}),
            "se cortó": Reply(sse=start),
        }
        for reason, reply in broken.items():
            with self.subTest(reason=reason):
                replies = iter([reply, Reply(content="ok")])
                server = self.serve(lambda req: next(replies))
                self.assertEqual(self.client(server).chat(MESSAGES, stream=True)[0], "ok")
                server = self.serve(lambda req: reply)
                with self.assertRaisesRegex(llm.LLMError, reason):
                    self.client(server).chat(MESSAGES, stream=True)

    def test_streams_are_read_as_utf8(self):
        text = 'String s = "año\u2028";'   # \u2028 es un salto de línea para str.splitlines()
        chunk = json.dumps({"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]},
                           ensure_ascii=False)
        server = self.serve(lambda req: Reply(sse=f"data: {chunk}\n\ndata: [DONE]\n\n"))
        self.assertEqual(self.client(server).chat(MESSAGES, stream=True)[0], text)


if __name__ == "__main__":
    unittest.main()
