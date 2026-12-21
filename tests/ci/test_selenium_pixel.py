"""CI tests for Selenium backend Pixel mode, DPR calibration, SauceLabs helpers, and IPC Protocol 2."""

from __future__ import annotations

import asyncio
import io
import json
import threading
import time
import uuid
from typing import Any
from unittest.mock import MagicMock

import pytest
from browser_harness import _ipc as ipc
from pydantic_ai.messages import BinaryContent, ModelRequest, ToolReturnPart

from browser_use import Agent, Browser
from browser_use.selenium.actions import (
	compute_viewport,
	is_macos_driver,
	norm_to_viewport,
	png_dimensions,
	png_to_jpeg,
)
from browser_use.selenium.daemon import SeleniumDaemon, serve_daemon
from browser_use.selenium.saucelabs import (
	build_saucelabs_options,
	connect_to_saucelabs_session,
	get_saucelabs_credentials,
	resolve_region,
	update_session_status,
)
from tests.ci.conftest import script


def _make_png(width: int = 200, height: int = 100, mode: str = 'RGB') -> bytes:
	from PIL import Image

	buf = io.BytesIO()
	color = (255, 0, 0, 128) if mode == 'RGBA' else (255, 0, 0)
	img = Image.new(mode, (width, height), color=color)
	img.save(buf, format='PNG')
	return buf.getvalue()


class _FakeAlertError(Exception):
	pass


class _FakeSwitchTo:
	def __init__(self, driver: FakeWebDriver) -> None:
		self._driver = driver

	def window(self, handle: str) -> None:
		if handle not in self._driver.window_handles:
			raise ValueError(f'Unknown window handle: {handle}')
		self._driver.current_window_handle = handle

	def new_window(self, hint: str = 'tab') -> str:
		h = f'tab-{len(self._driver.window_handles) + 1}'
		self._driver.window_handles.append(h)
		self._driver.current_window_handle = h
		self._driver.tab_urls[h] = 'about:blank'
		self._driver.tab_titles[h] = ''
		return h

	def default_content(self) -> None:
		pass

	def parent_frame(self) -> None:
		pass

	def frame(self, frame: Any) -> None:
		pass

	@property
	def alert(self) -> Any:
		raise _FakeAlertError('No alert present')


class FakeWebDriver:
	"""In-memory WebDriver fake that records W3C actions and asserts zero execute_script calls."""

	def __init__(self, *, fail_wheel: bool = False, platform: str = 'macOS 15') -> None:
		self.capabilities: dict[str, Any] = {'platformName': platform}
		self.session_id = 'fake-pixel-1'
		self.window_handles: list[str] = ['tab-1']
		self.current_window_handle = 'tab-1'
		self.tab_urls: dict[str, str] = {'tab-1': 'https://example.test/'}
		self.tab_titles: dict[str, str] = {'tab-1': 'Example'}
		self.execute_script_calls: list[str] = []
		self.actions_log: list[dict[str, Any]] = []
		self.nav_history: list[str] = ['https://example.test/']
		self.quit_called = False
		self.fail_wheel = fail_wheel
		self.switch_to = _FakeSwitchTo(self)

	@property
	def current_url(self) -> str:
		return self.tab_urls.get(self.current_window_handle, '')

	@property
	def title(self) -> str:
		return self.tab_titles.get(self.current_window_handle, '')

	def execute_script(self, script: str, *args: Any) -> Any:
		self.execute_script_calls.append(script)
		return None

	def execute(self, command: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
		if params and 'actions' in params:
			if self.fail_wheel and any(a.get('type') == 'wheel' for a in params['actions']):
				raise RuntimeError('safaridriver does not support wheel actions')
			self.actions_log.append(params)
		return {'value': None}

	def get_screenshot_as_png(self) -> bytes:
		return _make_png(200, 100)

	def get_window_rect(self) -> dict[str, int]:
		# Outer window height (130) includes browser chrome; width (100) vs img width (200) -> DPR 2x, viewport (100, 50)
		return {'x': 0, 'y': 0, 'width': 100, 'height': 130}

	def get(self, url: str) -> None:
		self.tab_urls[self.current_window_handle] = url
		self.nav_history.append(url)

	def refresh(self) -> None:
		self.nav_history.append('reload')

	def back(self) -> None:
		self.nav_history.append('back')

	def forward(self) -> None:
		self.nav_history.append('forward')

	def close(self) -> None:
		h = self.current_window_handle
		if h in self.window_handles:
			self.window_handles.remove(h)
		if self.window_handles:
			self.current_window_handle = self.window_handles[-1]

	def quit(self) -> None:
		self.quit_called = True


def _start_fake_daemon(driver: Any, *, pixel_mode: bool = True) -> tuple[str, threading.Thread]:
	name = f'buse{uuid.uuid4().hex[:8]}'
	daemon = SeleniumDaemon(driver, name=name, browser_name='safari', pixel_mode=pixel_mode)
	thread = threading.Thread(target=lambda: asyncio.run(serve_daemon(daemon)), daemon=True)
	thread.start()
	deadline = time.monotonic() + 10.0
	while time.monotonic() < deadline:
		if ipc.ping(name, timeout=0.5):
			return name, thread
		time.sleep(0.05)
	raise RuntimeError('Fake Selenium daemon failed to start')


def _send_ipc(name: str, req: dict[str, Any]) -> dict[str, Any]:
	c, token = ipc.connect(name, timeout=5.0)
	try:
		c.settimeout(10.0)
		return ipc.request(c, token, req)
	finally:
		c.close()


# --- 1. DPR & Pixel Math Unit Tests ---


def test_png_dimensions_and_jpeg_conversion() -> None:
	png = _make_png(2880, 1600)
	assert png_dimensions(png) == (2880, 1600)

	rgba_png = _make_png(64, 32, mode='RGBA')
	jpg = png_to_jpeg(rgba_png, quality=75)
	assert jpg[:2] == b'\xff\xd8'


def test_compute_viewport_retina_safari_and_overrides() -> None:
	# Retina 2x Safari: screenshot 2880x1600, outer window 1440x860 (60px chrome) -> dpr=2.0, viewport=(1440, 800)
	vp_w, vp_h, dpr = compute_viewport(2880, 1600, 1440, 860)
	assert (vp_w, vp_h, dpr) == (1440, 800, 2.0)

	# Standard 1x
	assert compute_viewport(1280, 720, 1280, 760) == (1280, 720, 1.0)

	# Explicit DPR override
	assert compute_viewport(2880, 1600, 1440, 860, dpr_override=3.0) == (960, 533, 3.0)


def test_norm_to_viewport_and_clamping() -> None:
	assert norm_to_viewport(500, 500, 1440, 800) == (720, 400)
	assert norm_to_viewport(0, 0, 1440, 800) == (0, 0)
	assert norm_to_viewport(-10, 1500, 1440, 800) == (0, 799)


def test_is_macos_driver() -> None:
	mac = MagicMock(capabilities={'platformName': 'macOS 15'})
	win = MagicMock(capabilities={'platformName': 'Windows 11'})
	assert is_macos_driver(mac) is True
	assert is_macos_driver(win) is False


# --- 2. SauceLabs Helper Unit Tests ---


def test_saucelabs_regions_and_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
	assert resolve_region('us-west') == 'us-west-1'
	assert resolve_region('eu-central-1') == 'eu-central-1'
	with pytest.raises(ValueError):
		resolve_region('mars-1')

	monkeypatch.delenv('SAUCE_USERNAME', raising=False)
	monkeypatch.delenv('SAUCE_ACCESS_KEY', raising=False)
	with pytest.raises(ValueError):
		get_saucelabs_credentials()


def test_saucelabs_options_safari_normalization() -> None:
	opts = build_saucelabs_options(
		'safari',
		platform='Windows 11',
		browser_version='latest',
		username='alice',
		access_key='secret',
	)
	caps = opts.to_capabilities()
	assert caps['platformName'] == 'macOS 15'
	assert caps['browserVersion'] == '18'
	assert caps['pageLoadStrategy'] == 'eager'
	assert caps['sauce:options']['username'] == 'alice'
	assert caps['sauce:options']['accessKey'] == 'secret'


def test_connect_to_saucelabs_session_no_dummy_http() -> None:
	driver = connect_to_saucelabs_session('sess-xyz', username='alice', access_key='secret')
	assert driver.session_id == 'sess-xyz'


def test_update_session_status_rest(monkeypatch: pytest.MonkeyPatch) -> None:
	captured: list[dict[str, Any]] = []

	class FakeResp:
		def read(self) -> bytes:
			return b'{"passed": true}'

		def __enter__(self) -> FakeResp:
			return self

		def __exit__(self, *args: Any) -> bool:
			return False

	def fake_urlopen(req: Any, **kwargs: Any) -> FakeResp:
		captured.append(
			{
				'url': req.full_url,
				'method': req.get_method(),
				'auth': req.get_header('Authorization'),
				'body': json.loads(req.data.decode()),
			}
		)
		return FakeResp()

	monkeypatch.setattr('urllib.request.urlopen', fake_urlopen)
	res = update_session_status('sess-xyz', True, username='alice', access_key='secret')
	assert res == {'passed': True}
	assert captured[0]['method'] == 'PUT'
	assert captured[0]['body'] == {'passed': True}
	assert captured[0]['auth'].startswith('Basic ')


# --- 3. Browser('selenium') & Agent Validation Tests ---


def test_browser_selenium_validation() -> None:
	b = Browser('selenium', selenium_browser='firefox', headless=True)
	assert b.kind == 'selenium'
	assert b.selenium_browser == 'firefox'

	with pytest.raises(ValueError, match='not both'):
		Browser('selenium', saucelabs={'region': 'us-west'}, remote_url='http://localhost:4444')
	with pytest.raises(ValueError, match='selenium_browser'):
		Browser('selenium', selenium_browser='opera')  # type: ignore[arg-type]
	with pytest.raises(ValueError, match='saucelabs'):
		Browser('cloud', saucelabs={'region': 'us-west'})


def test_agent_selenium_defaults_and_pixel_vision_guard() -> None:
	with pytest.raises(ValueError, match="mode='pixel' requires vision"):
		Agent('task', llm='openai:gpt-4o', browser=Browser('selenium'), mode='pixel', use_vision=False)

	a = Agent('task', llm='openai:gpt-4o', browser=Browser('selenium'))
	assert a.mode == 'ultrafast'
	assert a.highlight_actions is False


# --- 4. Live IPC Protocol 2 Daemon + FakeWebDriver Tests ---


def test_ipc_daemon_pixel_mode_zero_js_and_wheel_fallback() -> None:
	fake = FakeWebDriver(fail_wheel=True, platform='macOS 15')
	name, thread = _start_fake_daemon(fake, pixel_mode=True)
	try:
		pong = _send_ipc(name, {'meta': 'ping'})
		assert pong['pong'] is True
		assert pong['browser_kind'] == 'selenium'
		assert pong['protocol'] == ipc.PROTOCOL
		assert pong['capabilities'] == {'dom': False, 'pixel': True, 'browser': 'safari'}

		# Tabs lifecycle
		assert len(_send_ipc(name, {'meta': 'tabs'})['tabs']) == 1
		new_tid = _send_ipc(name, {'meta': 'new_tab', 'reuse': False})['target_id']
		assert new_tid == 'tab-2'
		assert len(_send_ipc(name, {'meta': 'tabs'})['tabs']) == 2
		_send_ipc(name, {'meta': 'switch_tab', 'target_id': 'tab-1'})
		assert _send_ipc(name, {'meta': 'current_tab'})['targetId'] == 'tab-1'
		_send_ipc(name, {'meta': 'close_tab', 'target_id': new_tid})
		assert len(_send_ipc(name, {'meta': 'tabs'})['tabs']) == 1

		# Pixel screenshot calibrates Retina 2x viewport (200x100 img, 100x130 win -> 100x50 vp)
		shot = _send_ipc(name, {'meta': 'pixel_screenshot'})
		assert (shot['width'], shot['height'], shot['dpr']) == (100, 50, 2.0)

		# Pixel click maps normalized (500, 500) -> (50, 25)
		click_res = _send_ipc(name, {'meta': 'pixel_click', 'x': 500, 'y': 500})
		assert (click_res['x'], click_res['y']) == (50, 25)

		# Pixel scroll triggers Safari wheel fallback -> key action (PageDown)
		before_actions = len(fake.actions_log)
		_send_ipc(name, {'meta': 'pixel_scroll', 'x': 500, 'y': 500, 'dy': 600})
		assert len(fake.actions_log) == before_actions + 1
		assert fake.actions_log[-1]['actions'][0]['type'] == 'key'

		# Visibility probe succeeds without JS; other Runtime.evaluate fails cleanly
		vis = _send_ipc(name, {'method': 'Runtime.evaluate', 'params': {'expression': 'document.visibilityState'}})
		assert vis['result']['result']['value'] == 'visible'
		blocked = _send_ipc(name, {'method': 'Runtime.evaluate', 'params': {'expression': 'document.title'}})
		assert 'error' in blocked and 'pixel mode' in blocked['error']

		# Unsupported CDP method returns explicit error (no silent {})
		unsup = _send_ipc(name, {'method': 'Emulation.setDeviceMetricsOverride', 'params': {}})
		assert 'error' in unsup and 'Unsupported on Selenium' in unsup['error']

		# Strictly ZERO execute_script calls!
		assert fake.execute_script_calls == []
	finally:
		_send_ipc(name, {'meta': 'shutdown'})
		thread.join(timeout=5)
	assert fake.quit_called is True


# --- 5. End-to-End Agent + Real REPL Worker + Scripted FunctionModel (Pixel Mode) ---


async def test_agent_pixel_mode_repl_isolation_and_auto_screenshot(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
	fake = FakeWebDriver(fail_wheel=False, platform='macOS 15')
	name, thread = _start_fake_daemon(fake, pixel_mode=True)
	browser = Browser('selenium', selenium_browser='safari')

	async def fake_start(self: Browser) -> dict[str, str]:
		self.name = name
		return {
			'BU_NAME': name,
			'BU_BACKEND': 'selenium',
			'BU_OWN_BROWSER': '1',
			'BU_PIXEL_SETTLE_S': '0',
		}

	async def fake_stop(self: Browser, downloads_dir: Any = None) -> list[Any]:
		return []

	monkeypatch.setattr(Browser, 'start', fake_start)
	monkeypatch.setattr(Browser, 'stop', fake_stop)

	model, seen = script(
		(
			'python',
			{
				'code': (
					"for forbidden in ('js', 'cdp', 'bu', 'page_info', 'upload_file', 'iframe_target'):\n"
					'    assert forbidden not in globals(), f"{forbidden} must not exist in pixel mode"\n'
					"for required in ('click', 'type_at', 'hover', 'drag', 'scroll', 'press_key', 'screenshot', 'goto_url', 'go_back', 'go_forward', 'refresh'):\n"
					'    assert required in globals(), f"{required} missing from pixel mode"\n'
					"goto_url('https://example.test/shop')\n"
					'click(500, 500)\n'
					"type_at(500, 500, 'shoes', submit=True)\n"
					"'pixel-ok'\n"
				)
			},
		),
		('finish', {'result': 'completed pixel task', 'success': True}),
	)

	try:
		agent = Agent('Shop in pixel mode', llm=model, browser=browser, mode='pixel', workspace=tmp_path)
		result = await agent.run(max_steps=5)
		assert result.status == 'completed'
		assert result.final_result() == 'completed pixel task'
		assert result.is_successful() is True

		# Verify auto-screenshot was attached to the tool return of Turn 1 even though the cell never called screenshot()
		turn2_messages = seen[1]
		tool_returns = [
			part
			for m in turn2_messages
			if isinstance(m, ModelRequest)
			for part in m.parts
			if isinstance(part, ToolReturnPart) and part.tool_name == 'python'
		]
		assert tool_returns
		content = tool_returns[-1].content
		assert isinstance(content, list)
		assert any(isinstance(item, BinaryContent) and item.media_type == 'image/jpeg' for item in content)
		assert 'pixel-ok' in str(content[0])

		# Zero execute_script calls throughout the entire run!
		assert fake.execute_script_calls == []
		assert 'https://example.test/shop' in fake.nav_history
	finally:
		_send_ipc(name, {'meta': 'shutdown'})
		thread.join(timeout=5)
