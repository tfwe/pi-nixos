"""Unit tests for scripts/verify-pi-ui.py (Issue #63)."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = REPO_ROOT / "scripts" / "verify-pi-ui.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("verify_pi_ui", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


verify_pi_ui = _load_module()


class _FakeResponse:
    def __init__(self, status: int) -> None:
        self.status = status


class _FakeLocator:
    def __init__(self, visible: bool = True, text: str = "Dashboard") -> None:
        self._visible = visible
        self._text = text

    @property
    def first(self) -> _FakeLocator:
        return self

    def is_visible(self) -> bool:
        return self._visible

    def inner_text(self) -> str:
        return self._text


class _FakeMessage:
    def __init__(self, msg_type: str, text: str) -> None:
        self.type = msg_type
        self.text = text


class _FakePage:
    def __init__(
        self,
        *,
        status: int = 200,
        title: str = "Pi App",
        visible_selectors: set[str] | None = None,
        body_text: str = "Loaded",
        console_messages: list[_FakeMessage] | None = None,
        page_errors: list[str] | None = None,
    ) -> None:
        self._status = status
        self._title = title
        self._visible_selectors = visible_selectors or {"main"}
        self._body_text = body_text
        self._console_messages = console_messages or []
        self._page_errors = page_errors or []
        self._handlers: dict[str, list] = {}
        self.last_goto: tuple[str, str, int] | None = None

    def on(self, event: str, handler) -> None:
        self._handlers.setdefault(event, []).append(handler)

    def goto(self, url: str, wait_until: str = "networkidle", timeout: int = 15000):
        self.last_goto = (url, wait_until, timeout)
        for msg in self._console_messages:
            for handler in self._handlers.get("console", []):
                handler(msg)
        for err in self._page_errors:
            for handler in self._handlers.get("pageerror", []):
                handler(err)
        return _FakeResponse(self._status)

    def title(self) -> str:
        return self._title

    def locator(self, selector: str) -> _FakeLocator:
        if selector == "body":
            return _FakeLocator(visible=True, text=self._body_text)
        return _FakeLocator(visible=(selector in self._visible_selectors), text=self._body_text)

    def screenshot(self, path: str, full_page: bool = True) -> None:
        Path(path).write_bytes(b"PNG")


class _FakeContext:
    def __init__(self, page: _FakePage) -> None:
        self._page = page
        self.closed = False

    def new_page(self) -> _FakePage:
        return self._page

    def close(self) -> None:
        self.closed = True


class _FakeBrowser:
    def __init__(self, pages: dict[str, _FakePage]) -> None:
        self._pages = pages
        self.contexts_kwargs: list[dict] = []

    def new_context(self, **kwargs) -> _FakeContext:
        self.contexts_kwargs.append(kwargs)
        creds = kwargs.get("http_credentials")
        key = "hermes-dashboard" if creds else next(iter(self._pages))
        return _FakeContext(self._pages.get(key, next(iter(self._pages.values()))))


class VerifyPiUiTests(unittest.TestCase):
    def test_resolve_targets_requires_runtime_env(self) -> None:
        with self.assertRaises(ValueError):
            verify_pi_ui.resolve_targets(["hermes-dashboard"], env={})

    def test_resolve_targets_uses_pi_ui_host_and_basic_auth(self) -> None:
        env = {
            "PI_UI_HOST": "pi-example.invalid",
            "PI_UI_HERMES_USER": "admin",
            "PI_UI_HERMES_PASS": "secret-token",
        }
        targets = verify_pi_ui.resolve_targets(
            ["hermes-dashboard", "digest-board", "jobsearch-serve", "photoprism"],
            env=env,
        )
        urls = {t.name: t.url for t in targets}
        self.assertEqual(urls["hermes-dashboard"], "http://pi-example.invalid:9119/")
        self.assertEqual(urls["digest-board"], "http://pi-example.invalid:9130/")
        self.assertEqual(urls["jobsearch-serve"], "http://pi-example.invalid:8770/")
        self.assertEqual(urls["photoprism"], "http://pi-example.invalid:2342/")
        self.assertEqual(targets[0].username, "admin")
        self.assertEqual(targets[0].password, "secret-token")

    def test_resolve_targets_rejects_partial_basic_auth(self) -> None:
        env = {"PI_UI_HOST": "pi-example.invalid", "PI_UI_HERMES_USER": "admin"}
        with self.assertRaises(ValueError):
            verify_pi_ui.resolve_targets(["hermes-dashboard"], env=env)

    def test_dry_run_validates_without_browser(self) -> None:
        env = {"PI_UI_HOST": "pi-example.invalid"}
        with tempfile.TemporaryDirectory() as tmp:
            report = verify_pi_ui.run_verification(
                app_names=["jobsearch-serve", "photoprism"],
                output_dir=Path(tmp),
                dry_run=True,
                env=env,
            )
        self.assertTrue(report["dry_run"])
        self.assertTrue(report["passed"])
        self.assertEqual(len(report["targets"]), 2)

    def test_check_single_target_passes_and_writes_screenshot(self) -> None:
        page = _FakePage(status=200, visible_selectors={"main"}, body_text="Jobsearch OK")
        browser = _FakeBrowser({"jobsearch-serve": page})
        target = verify_pi_ui.ResolvedTarget(
            name="jobsearch-serve",
            url="http://pi-example.invalid:8770/",
            landmark_selectors=("main", "h1"),
        )
        with tempfile.TemporaryDirectory() as tmp:
            shot = Path(tmp) / "20261208T000000Z_jobsearch-serve.png"
            res = verify_pi_ui._check_single_target_with_browser(
                browser=browser,
                target=target,
                screenshot_path=shot,
                timeout_ms=5000,
                wait_until="networkidle",
            )
            self.assertTrue(res.ok)
            self.assertEqual(res.status_code, 200)
            self.assertEqual(res.matched_landmark, "main")
            self.assertTrue(shot.is_file())

    def test_check_single_target_fails_on_http_error_or_console_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad_http = _FakePage(status=502, visible_selectors={"main"})
            res_http = verify_pi_ui._check_single_target_with_browser(
                browser=_FakeBrowser({"digest-board": bad_http}),
                target=verify_pi_ui.ResolvedTarget(
                    name="digest-board",
                    url="http://pi-example.invalid:9130/",
                    landmark_selectors=("main",),
                ),
                screenshot_path=Path(tmp) / "http.png",
                timeout_ms=5000,
                wait_until="networkidle",
            )
            self.assertFalse(res_http.ok)
            self.assertIn("HTTP 200", res_http.error or "")

            bad_console = _FakePage(
                status=200,
                visible_selectors={"main"},
                console_messages=[_FakeMessage("error", "Uncaught TypeError: boom")],
            )
            res_console = verify_pi_ui._check_single_target_with_browser(
                browser=_FakeBrowser({"digest-board": bad_console}),
                target=verify_pi_ui.ResolvedTarget(
                    name="digest-board",
                    url="http://pi-example.invalid:9130/",
                    landmark_selectors=("main",),
                ),
                screenshot_path=Path(tmp) / "console.png",
                timeout_ms=5000,
                wait_until="networkidle",
            )
            self.assertFalse(res_console.ok)
            self.assertIn("console error", res_console.error or "")

            missing_landmark = _FakePage(status=200, visible_selectors={"footer"})
            res_landmark = verify_pi_ui._check_single_target_with_browser(
                browser=_FakeBrowser({"digest-board": missing_landmark}),
                target=verify_pi_ui.ResolvedTarget(
                    name="digest-board",
                    url="http://pi-example.invalid:9130/",
                    landmark_selectors=("main", "h1"),
                ),
                screenshot_path=Path(tmp) / "landmark.png",
                timeout_ms=5000,
                wait_until="networkidle",
            )
            self.assertFalse(res_landmark.ok)
            self.assertIn("landmark", res_landmark.error or "")


class VisionGradingTests(unittest.TestCase):
    """Offline tests for opt-in --vision multimodal screenshot grading (Issue #89)."""

    def setUp(self) -> None:
        self._tmp = tempfile.mkdtemp()

    def _screenshot(self, name: str = "shot.png") -> Path:
        shot = Path(self._tmp) / name
        shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 64)
        return shot

    def _env(self) -> dict[str, str]:
        return {"PI_UI_HERMES_DASHBOARD_URL": "http://pi-example.invalid:9119/"}

    def _runner(self, screenshot: Path):
        def _run(targets, output_dir, ts, timeout_ms, wait_until):
            return [
                verify_pi_ui.AppCheckResult(
                    name="hermes-dashboard",
                    url="http://pi-example.invalid:9119/",
                    ok=True,
                    screenshot_path=str(screenshot),
                )
            ]

        return _run

    def _patch_urlopen(self, body: bytes) -> None:
        class _Resp:
            def read(self) -> bytes:
                return body

            def __enter__(self) -> _Resp:
                return self

            def __exit__(self, *args: object) -> None:
                return None

        patcher = mock.patch.object(
            verify_pi_ui.urllib.request,
            "urlopen",
            lambda req, timeout=None: _Resp(),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _completion_body(self, content: str) -> bytes:
        return json.dumps({"choices": [{"message": {"content": content}}]}).encode()

    def test_vision_disabled_by_default(self):
        report = verify_pi_ui.run_verification(
            app_names=["hermes-dashboard"],
            output_dir=Path(self._tmp),
            env=self._env(),
            runner=self._runner(self._screenshot()),
        )
        self.assertNotIn("vision", report)
        self.assertTrue(report["passed"])

    def test_vision_pass(self):
        content = json.dumps(
            {"verdict": "PASS", "summary": "layout ok", "findings": []}
        )
        self._patch_urlopen(self._completion_body(content))
        report = verify_pi_ui.run_verification(
            app_names=["hermes-dashboard"],
            output_dir=Path(self._tmp),
            env={**self._env(), verify_pi_ui.VISION_API_KEY_ENV: "test-dummy-key"},
            runner=self._runner(self._screenshot()),
            vision=True,
        )
        self.assertIn("vision", report)
        self.assertEqual(report["vision"][0]["verdict"], "PASS")
        self.assertTrue(report["passed"])

    def test_vision_fail(self):
        content = json.dumps(
            {
                "verdict": "FAIL",
                "summary": "blank render",
                "findings": [{"issue": "blank"}],
            }
        )
        self._patch_urlopen(self._completion_body(content))
        report = verify_pi_ui.run_verification(
            app_names=["hermes-dashboard"],
            output_dir=Path(self._tmp),
            env={**self._env(), verify_pi_ui.VISION_API_KEY_ENV: "test-dummy-key"},
            runner=self._runner(self._screenshot()),
            vision=True,
        )
        self.assertEqual(report["vision"][0]["verdict"], "FAIL")
        self.assertFalse(report["passed"])

    def test_missing_api_key(self):
        report = verify_pi_ui.run_verification(
            app_names=["hermes-dashboard"],
            output_dir=Path(self._tmp),
            env=self._env(),
            runner=self._runner(self._screenshot()),
            vision=True,
        )
        self.assertIn("vision", report)
        self.assertTrue(any("error" in v for v in report["vision"]))
        self.assertFalse(report["passed"])

    def test_malformed_response(self):
        self._patch_urlopen(self._completion_body("not valid json"))
        report = verify_pi_ui.run_verification(
            app_names=["hermes-dashboard"],
            output_dir=Path(self._tmp),
            env={**self._env(), verify_pi_ui.VISION_API_KEY_ENV: "test-dummy-key"},
            runner=self._runner(self._screenshot()),
            vision=True,
        )
        self.assertEqual(report["vision"][0]["verdict"], "FAIL")
        self.assertIsNotNone(report["vision"][0].get("error"))

    def test_govee_lights_app_spec_and_defaults(self):
        spec = verify_pi_ui.APP_SPEC_MAP["govee-lights"]
        self.assertEqual(spec.default_port, 8900)
        self.assertEqual(spec.url_env, "PI_UI_GOVEE_LIGHTS_URL")
        self.assertEqual(spec.port_env, "PI_UI_GOVEE_LIGHTS_PORT")
        apps = verify_pi_ui._parse_apps(None)
        self.assertIn("govee-lights", apps)

        targets = verify_pi_ui.resolve_targets(
            ["govee-lights"],
            env={"PI_UI_HOST": "pi-example.invalid"},
        )
        self.assertEqual(targets[0].url, "http://pi-example.invalid:8900/")

        targets_port = verify_pi_ui.resolve_targets(
            ["govee-lights"],
            env={"PI_UI_HOST": "pi-example.invalid", "PI_UI_GOVEE_LIGHTS_PORT": "8999"},
        )
        self.assertEqual(targets_port[0].url, "http://pi-example.invalid:8999/")

        targets_url = verify_pi_ui.resolve_targets(
            ["govee-lights"],
            env={
                "PI_UI_HOST": "pi-example.invalid",
                "PI_UI_GOVEE_LIGHTS_URL": "http://custom-govee.invalid:9999/",
            },
        )
        self.assertEqual(targets_url[0].url, "http://custom-govee.invalid:9999/")

    def test_main_missing_api_key_exit_code(self):
        with (
            mock.patch.dict("os.environ", self._env(), clear=True),
            mock.patch("sys.argv", ["verify-pi-ui.py", "--app", "hermes-dashboard", "--vision"]),
            mock.patch.object(
                verify_pi_ui,
                "_default_browser_runner",
                return_value=[
                    verify_pi_ui.AppCheckResult(
                        name="hermes-dashboard",
                        url="http://pi-example.invalid:9119/",
                        ok=True,
                        status_code=200,
                        title="OK",
                    )
                ],
            ),
        ):
            code = verify_pi_ui.main()
        self.assertEqual(code, 1)

    def test_vision_markdown_fenced_json_response(self):
        for fenced in (
            '```json\n{"verdict": "PASS", "summary": "Looks great", "findings": []}\n```',
            '```\n{"verdict": "PASS", "summary": "Looks great", "findings": []}\n```',
        ):
            self._patch_urlopen(self._completion_body(fenced))
            report = verify_pi_ui.run_verification(
                app_names=["hermes-dashboard"],
                output_dir=Path(self._tmp),
                env={**self._env(), verify_pi_ui.VISION_API_KEY_ENV: "test-dummy-key"},
                runner=self._runner(self._screenshot()),
                vision=True,
            )
            self.assertEqual(report["vision"][0]["verdict"], "PASS")
            self.assertTrue(report["passed"])


if __name__ == "__main__":
    unittest.main()
