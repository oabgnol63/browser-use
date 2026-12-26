"""CI tests for Selenium backend Pixel mode, DPR calibration, SauceLabs helpers, and IPC Protocol 2."""

from __future__ import annotations

import asyncio
import io
import json
import threading
import time
import uuid
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from browser_harness import _ipc as ipc
from pydantic_ai.messages import BinaryContent, ModelRequest, ToolReturnPart

from browser_use import Agent, Browser
from browser_use.selenium.actions import (
	SeleniumActions,
	compute_viewport,
	is_macos_driver,
	norm_to_viewport,
	png_dimensions,
	png_to_jpeg,
)
from browser_use.selenium.ax import SeleniumAxHelpers
from browser_use.selenium.daemon import SeleniumDaemon, create_driver_from_config, serve_daemon
from browser_use.selenium.saucelabs import (
	SAUCELABS_SAFE_FIREFOX_PREFS,
	build_saucelabs_options,
	connect_to_saucelabs_session,
	create_remote_driver,
	create_saucelabs_session,
	get_saucelabs_credentials,
	parse_saucelabs_url,
	resolve_region,
	update_session_status,
)
from tests.ci.conftest import script


def test_enter_char_after_raw_keydown_does_not_type_twice() -> None:
	actions = SeleniumActions(MagicMock())
	with patch.object(actions, 'press_key') as press, patch.object(actions, 'insert_text') as insert:
		actions.key_event('rawKeyDown', key='Enter')
		actions.key_event('char', text='\r')
		actions.key_event('keyUp', key='Enter')
		press.assert_called_once_with('Enter', 0)
		insert.assert_not_called()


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


@pytest.mark.parametrize('background', [True, False])
def test_create_target_navigates_new_tab_without_scripts(background: bool) -> None:
	driver = FakeWebDriver()
	daemon = SeleniumDaemon(driver, name='tabs', browser_name='chrome', pixel_mode=True)
	params = {'url': 'https://example.test/new', 'background': background}
	assert daemon.dispatch({'method': 'Target.createTarget', 'params': params}) == {'result': {'targetId': 'tab-2'}}
	assert driver.tab_urls['tab-2'] == params['url']
	assert driver.current_window_handle == ('tab-1' if background else 'tab-2')
	assert driver.execute_script_calls == []


def test_activate_missing_target_reports_failure() -> None:
	driver = FakeWebDriver()
	daemon = SeleniumDaemon(driver, name='tabs', browser_name='chrome', pixel_mode=True)
	assert 'error' in daemon.dispatch({'method': 'Target.activateTarget', 'params': {'targetId': 'missing'}})
	assert driver.current_window_handle == 'tab-1'


def test_attached_tab_evaluation_preserves_current_tab() -> None:
	driver = FakeWebDriver()
	daemon = SeleniumDaemon(driver, name='tabs', browser_name='chrome', pixel_mode=False)
	driver.switch_to.new_window()
	sid = daemon.dispatch({'method': 'Target.attachToTarget', 'params': {'targetId': 'tab-1'}})['result']['sessionId']
	request = {'method': 'Runtime.evaluate', 'session_id': sid, 'params': {'expression': 'location.href'}}
	with patch.object(driver, 'execute_script', side_effect=lambda *_: driver.current_url):
		assert daemon.dispatch(request)['result']['result']['value'] == 'https://example.test/'
	assert driver.current_window_handle == 'tab-2'
	daemon.dispatch({'method': 'Target.detachFromTarget', 'params': {'sessionId': sid}})
	assert 'error' in daemon.dispatch(request)


def test_detaching_one_session_keeps_other_attachment_alive() -> None:
	driver = FakeWebDriver()
	daemon = SeleniumDaemon(driver, name='tabs', browser_name='chrome', pixel_mode=False)
	request = {'method': 'Target.attachToTarget', 'params': {'targetId': 'tab-1'}}
	first = daemon.dispatch(request)['result']['sessionId']
	second = daemon.dispatch(request)['result']['sessionId']
	daemon.dispatch({'method': 'Target.detachFromTarget', 'params': {'sessionId': first}})
	assert 'result' in daemon.dispatch({'method': 'Page.reload', 'session_id': second})


def test_attached_frame_stays_in_its_original_window() -> None:
	driver = FakeWebDriver()
	daemon = SeleniumDaemon(driver, name='tabs', browser_name='chrome', pixel_mode=False)
	sid = daemon.dispatch({'method': 'Target.attachToTarget', 'params': {'targetId': 'iframe:0'}})['result']['sessionId']
	driver.switch_to.new_window()
	with (
		patch.object(daemon.iframes, 'in_frame') as frame,
		patch.object(driver, 'execute_script', side_effect=lambda *_: driver.title),
	):
		response = daemon.dispatch({'method': 'Runtime.evaluate', 'session_id': sid, 'params': {'expression': 'document.title'}})
		assert response['result']['result']['value'] == 'Example'
		frame.assert_called_once_with((0,))
	assert driver.current_window_handle == 'tab-2'


def test_tab_session_navigation_restores_focus_on_error() -> None:
	driver = FakeWebDriver()
	daemon = SeleniumDaemon(driver, name='tabs', browser_name='chrome', pixel_mode=True)
	sid = daemon.dispatch({'meta': 'session'})['session_id']
	driver.switch_to.new_window()
	request = {'method': 'Page.navigate', 'session_id': sid, 'params': {'url': 'https://example.test/next'}}
	assert 'result' in daemon.dispatch(request)
	assert driver.tab_urls['tab-1'] == 'https://example.test/next'
	with patch.object(driver, 'get', side_effect=RuntimeError('navigation failed')):
		assert daemon.dispatch(request) == {'error': 'navigation failed'}
	assert driver.current_window_handle == 'tab-2'
	assert driver.execute_script_calls == []


@pytest.mark.parametrize('cdp', [False, True])
def test_closing_background_tab_keeps_current_tab(cdp: bool) -> None:
	driver = FakeWebDriver()
	daemon = SeleniumDaemon(driver, name='tabs', browser_name='chrome', pixel_mode=True)
	driver.switch_to.new_window()
	driver.switch_to.new_window()
	driver.switch_to.window('tab-1')
	if cdp:
		assert daemon.dispatch({'method': 'Target.closeTarget', 'params': {'targetId': 'tab-2'}}) == {'result': {'success': True}}
	else:
		assert daemon.dispatch({'meta': 'close_tab', 'target_id': 'tab-2'}) == {'closed': 'tab-2'}
	assert driver.window_handles == ['tab-1', 'tab-3']
	assert driver.current_window_handle == 'tab-1'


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
	monkeypatch.delenv('SAUCELABS_USERNAME', raising=False)
	monkeypatch.delenv('SAUCELABS_PRIVATEKEY', raising=False)
	monkeypatch.delenv('SELENIUM_URL', raising=False)
	monkeypatch.delenv('SELENIUM_REMOTE_URL', raising=False)
	with pytest.raises(ValueError):
		get_saucelabs_credentials()


def test_saucelabs_url_parsing_and_remote_routing(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.delenv('SAUCE_USERNAME', raising=False)
	monkeypatch.delenv('SAUCE_ACCESS_KEY', raising=False)
	monkeypatch.delenv('SAUCELABS_USERNAME', raising=False)
	monkeypatch.delenv('SAUCELABS_PRIVATEKEY', raising=False)
	monkeypatch.delenv('SELENIUM_REMOTE_URL', raising=False)

	url = 'https://alice:secret%2Bkey@ondemand.eu-central-1.saucelabs.com:443/wd/hub'
	assert parse_saucelabs_url(url) == ('alice', 'secret+key', 'eu-central-1')
	assert parse_saucelabs_url('http://localhost:4444/wd/hub') == (None, None, None)

	monkeypatch.setenv('SELENIUM_URL', url)
	assert get_saucelabs_credentials() == ('alice', 'secret+key')

	captured: dict[str, Any] = {}

	def fake_create(**kwargs: Any) -> str:
		captured.update(kwargs)
		return 'routed-driver'

	monkeypatch.setattr('browser_use.selenium.saucelabs.create_saucelabs_session', fake_create)
	assert create_remote_driver(url, browser='firefox') == 'routed-driver'
	assert captured['region'] == 'eu-central-1'
	assert captured['username'] == 'alice'
	assert captured['access_key'] == 'secret+key'

	# Empty saucelabs={} is still treated as a remote SauceLabs config, not local Firefox
	monkeypatch.setattr('browser_use.selenium.daemon.create_saucelabs_session', fake_create)
	captured.clear()
	assert create_driver_from_config({'browser': 'firefox', 'saucelabs': {}}) == 'routed-driver'
	assert captured['browser'] == 'firefox'
	assert captured['region'] is None

	b = Browser('selenium', saucelabs={})
	assert b.saucelabs == {}
	with pytest.raises(ValueError, match='not both'):
		Browser('selenium', saucelabs={}, remote_url='http://localhost:4444')


def test_saucelabs_credentials_legacy_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.delenv('SAUCE_USERNAME', raising=False)
	monkeypatch.delenv('SAUCE_ACCESS_KEY', raising=False)
	monkeypatch.setenv('SAUCELABS_USERNAME', 'legacy-user')
	monkeypatch.setenv('SAUCELABS_PRIVATEKEY', 'legacy-key')
	assert get_saucelabs_credentials() == ('legacy-user', 'legacy-key')

	monkeypatch.setenv('SAUCE_USERNAME', 'primary-user')
	monkeypatch.setenv('SAUCE_ACCESS_KEY', 'primary-key')
	assert get_saucelabs_credentials() == ('primary-user', 'primary-key')


def test_saucelabs_firefox_safe_prefs_and_opt_in() -> None:
	opts = build_saucelabs_options(
		'firefox',
		username='alice',
		access_key='secret',
		firefox_preferences={'custom.pref': 1},
	)
	prefs = opts.to_capabilities()['moz:firefoxOptions']['prefs']
	for key, val in SAUCELABS_SAFE_FIREFOX_PREFS.items():
		assert prefs[key] == val
	assert prefs['custom.pref'] == 1
	assert 'privacy.firstparty.isolate' not in prefs
	assert 'browser.contentblocking.category' not in prefs
	assert 'network.cookie.cookieBehavior' not in prefs
	assert 'browser.download.folderList' not in prefs

	strict_opts = build_saucelabs_options(
		'firefox',
		username='alice',
		access_key='secret',
		apply_default_firefox_prefs=True,
	)
	strict_prefs = strict_opts.to_capabilities()['moz:firefoxOptions']['prefs']
	assert strict_prefs['privacy.firstparty.isolate'] is True


def test_saucelabs_extra_options_and_daemon_config_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
	opts = build_saucelabs_options(
		'firefox',
		username='alice',
		access_key='secret',
		sauce_options={
			'seleniumVersion': '4.41.0',
			'tunnelName': 'my-tunnel',
			'screenResolution': '1920x1080',
			'build': 'ci-42',
		},
	)
	sl_caps = opts.to_capabilities()['sauce:options']
	assert sl_caps['username'] == 'alice'
	assert sl_caps['accessKey'] == 'secret'
	assert sl_caps['seleniumVersion'] == '4.41.0'
	assert sl_caps['tunnelName'] == 'my-tunnel'
	assert sl_caps['screenResolution'] == '1920x1080'
	assert sl_caps['build'] == 'ci-42'

	captured: dict[str, Any] = {}

	def fake_create(**kwargs: Any) -> str:
		captured.update(kwargs)
		return 'fake-driver'

	monkeypatch.setattr('browser_use.selenium.daemon.create_saucelabs_session', fake_create)
	driver = create_driver_from_config(
		{
			'browser': 'firefox',
			'saucelabs': {
				'region': 'eu-central',
				'username': 'alice',
				'access_key': 'secret',
				'seleniumVersion': '4.41.0',
				'tunnelName': 'corp-tunnel',
				'sauce_options': {'screenResolution': '1440x900'},
				'apply_default_firefox_prefs': True,
				'page_load_timeout': 45,
				'script_timeout': 30,
			},
		}
	)
	assert driver == 'fake-driver'
	assert captured['region'] == 'eu-central'
	assert captured['apply_default_firefox_prefs'] is True
	assert captured['page_load_timeout'] == 45
	assert captured['script_timeout'] == 30
	assert captured['sauce_options'] == {
		'seleniumVersion': '4.41.0',
		'tunnelName': 'corp-tunnel',
		'screenResolution': '1440x900',
	}


def test_saucelabs_create_session_applies_remote_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
	from selenium import webdriver

	class _TimeoutDriver:
		def __init__(self) -> None:
			self.page_load: float | None = None
			self.script: float | None = None

		def set_page_load_timeout(self, timeout: float) -> None:
			self.page_load = timeout

		def set_script_timeout(self, timeout: float) -> None:
			self.script = timeout

	drivers: list[_TimeoutDriver] = []

	def fake_remote(*args: Any, **kwargs: Any) -> _TimeoutDriver:
		d = _TimeoutDriver()
		drivers.append(d)
		return d

	monkeypatch.setattr(webdriver, 'Remote', fake_remote)

	create_saucelabs_session(browser='firefox', username='u', access_key='k')
	assert (drivers[-1].page_load, drivers[-1].script) == (60.0, 60.0)

	create_saucelabs_session(browser='firefox', username='u', access_key='k', page_load_timeout=45.0, script_timeout=30.0)
	assert (drivers[-1].page_load, drivers[-1].script) == (45.0, 30.0)


def test_selenium_ax_helpers_remote_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
	recorded: list[tuple[str, float]] = []

	def fake_ipc(req: dict[str, Any], *, response_timeout: float = 0.0) -> dict[str, Any]:
		recorded.append((str(req.get('meta')), response_timeout))
		return {'text': 'ok', 'line': 'ok'}

	monkeypatch.delenv('BU_REMOTE_BROWSER', raising=False)
	local_ax = SeleniumAxHelpers(fake_ipc, log=lambda _: None)
	local_ax.state()
	local_ax.click(1)
	local_ax.type(2, 'hi')
	assert recorded == [('dom_state', 30.0), ('dom_act', 30.0), ('dom_act', 30.0)]

	recorded.clear()
	monkeypatch.setenv('BU_REMOTE_BROWSER', '1')
	remote_ax = SeleniumAxHelpers(fake_ipc, log=lambda _: None)
	remote_ax.state()
	remote_ax.click(1)
	remote_ax.type(2, 'hi')
	assert recorded == [('dom_state', 90.0), ('dom_act', 60.0), ('dom_act', 60.0)]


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


def test_daemon_ping_not_blocked_by_slow_webdriver_call() -> None:
	started = threading.Event()
	release = threading.Event()

	class _SlowFakeDriver(FakeWebDriver):
		def get(self, url: str) -> None:
			started.set()
			release.wait(timeout=5.0)
			super().get(url)

	fake = _SlowFakeDriver(platform='Windows 11')
	name, thread = _start_fake_daemon(fake, pixel_mode=False)
	nav_result: dict[str, Any] = {}

	def run_nav() -> None:
		nav_result.update(_send_ipc(name, {'method': 'Page.navigate', 'params': {'url': 'https://slow.test'}}))

	nav_thread = threading.Thread(target=run_nav, daemon=True)
	try:
		nav_thread.start()
		assert started.wait(timeout=3.0), 'slow navigate did not enter driver.get()'

		# Ping must succeed immediately even while driver.get() holds the worker thread & lock
		assert ipc.ping(name, timeout=1.0) is True
		assert not release.is_set()
	finally:
		release.set()
		nav_thread.join(timeout=5.0)
		_send_ipc(name, {'meta': 'shutdown'})
		thread.join(timeout=5.0)

	assert nav_result.get('result') == {'frameId': 'main'}
	assert 'https://slow.test' in fake.nav_history


async def test_pixel_secret_requires_matching_site_and_focused_input(tmp_path, monkeypatch):
	from browser_use.repl import Repl

	fake = FakeWebDriver()
	field = MagicMock(tag_name='input')
	monkeypatch.setattr(fake.switch_to, 'active_element', field, raising=False)
	name, thread = _start_fake_daemon(fake, pixel_mode=True)
	repl = Repl(
		tmp_path,
		env={'BU_NAME': name, 'BU_BACKEND': 'selenium'},
		mode='pixel',
		secrets={'https://shop.test': {'login': 'sample123'}},
	)
	try:
		code = "type_secret('login')"
		assert 'PermissionError' in str((await repl.call('exec', code, 30))['error'])
		fake.get('https://shop.test/login')
		field.tag_name = 'iframe'
		assert (await repl.call('exec', code, 30))['error']
		assert not fake.actions_log
		field.tag_name = 'input'
		assert (await repl.call('exec', code, 30))['error'] is None
		assert fake.actions_log
	finally:
		await repl.close()
		_send_ipc(name, {'meta': 'shutdown'})
		thread.join(timeout=5)


def test_pixel_viewport_excludes_browser_chrome_before_first_screenshot():
	fake = FakeWebDriver()
	actions = SeleniumActions(fake, pixel_mode=True)
	assert actions.viewport_size() == (100, 50)
	assert not fake.execute_script_calls


async def test_pixel_page_scroll_uses_css_viewport_height(tmp_path):
	from browser_use.repl import Repl

	fake = FakeWebDriver()
	name, thread = _start_fake_daemon(fake, pixel_mode=True)
	repl = Repl(tmp_path, env={'BU_NAME': name, 'BU_BACKEND': 'selenium'}, mode='pixel')
	try:
		result = await repl.call(
			'exec', 'screenshot()\nscroll(down=False, pages=0.9)\nscroll(down=True, pages=1.0)\nscroll(dy=120)', 30
		)
		assert result['error'] is None
		deltas = [
			event['deltaY']
			for batch in fake.actions_log
			for source in batch['actions']
			for event in source['actions']
			if event['type'] == 'scroll'
		]
		# A 100-pixel-high screenshot at DPR 2 represents 50 CSS pixels.
		assert deltas == [-45, 50, 120]
	finally:
		await repl.close()
		_send_ipc(name, {'meta': 'shutdown'})
		thread.join(timeout=5)


@pytest.mark.parametrize(('height', 'step'), [(400, 80), (900, 120)])
def test_pixel_scroll_default_preserves_context(tmp_path, height, step):
	from browser_use.repl.pixel import build_pixel_namespace

	ipc = MagicMock(return_value={'width': 1200, 'height': height})
	ns, _ = build_pixel_namespace(
		backend='selenium',
		ipc_send=ipc,
		shots=tmp_path,
		cdp=MagicMock(),
		raw_cdp=MagicMock(),
		helpers=MagicMock(),
		add_image=MagicMock(),
		checkpoint=MagicMock(),
		show_image=MagicMock(),
		type_secret_pixel=MagicMock(),
		secret_names=MagicMock(),
		check_url=MagicMock(),
	)
	scroll = ns['scroll']
	scroll(125, 500)
	scroll(125, 500, down=False)
	scroll(dx=40)
	scroll(dy=-500)
	scroll(down=False, pages=0.9)
	events = [call.args[0] for call in ipc.call_args_list if call.args[0]['meta'] == 'pixel_scroll']
	assert events[0]['x'] == 125
	assert [event['dy'] for event in events] == [step, -step, 0, -500, -round(height * 0.9)]
