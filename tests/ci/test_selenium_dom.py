"""CI tests for Selenium backend DOM mode (index.js, bu.*, cross-origin iframes, Tier-1 CDP, and live Firefox)."""

from __future__ import annotations

import asyncio
import functools
import http.server
import os
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import pytest
from browser_harness import _ipc as ipc
from selenium.webdriver.common.by import By

from browser_use import Agent, Browser
from browser_use.selenium.daemon import SeleniumDaemon, serve_daemon
from browser_use.selenium.dom_engine import DomEngine
from browser_use.selenium.iframe_handler import SeleniumIframeHandler
from tests.ci.conftest import script


class _FakeElement:
	def __init__(
		self,
		xpath: str,
		tag: str,
		*,
		id_attr: str = '',
		attrs: dict[str, str] | None = None,
		text: str = '',
		rect: dict[str, float] | None = None,
	) -> None:
		self.xpath = xpath
		self.tag_name = tag
		self.id_attr = id_attr
		self.attrs = dict(attrs or {})
		if id_attr:
			self.attrs.setdefault('id', id_attr)
		self.text = text
		self.rect = rect or {'x': 20.0, 'y': 40.0, 'width': 100.0, 'height': 30.0}
		self.clicks = 0
		self.sent_keys: list[str] = []
		self.cleared = False
		self.focused = False
		self.scrolled = False
		self.selected_value: str | None = None

	def get_attribute(self, name: str) -> str | None:
		return self.attrs.get(name)

	def click(self) -> None:
		self.clicks += 1

	def send_keys(self, *vals: Any) -> None:
		self.sent_keys.extend(str(v) for v in vals)

	def clear(self) -> None:
		self.cleared = True


class _FakeIframeElement(_FakeElement):
	def __init__(self, src: str, location: dict[str, int], size: dict[str, int]) -> None:
		super().__init__('//iframe', 'iframe', attrs={'src': src, 'id': 'pay-frame'})
		self.location = location
		self.size = size


class _FakeDomSwitchTo:
	def __init__(self, driver: FakeDomWebDriver) -> None:
		self._driver = driver

	def default_content(self) -> None:
		self._driver.frame_stack = ()

	def frame(self, frame: Any) -> None:
		self._driver.frame_stack = self._driver.frame_stack + (0,)

	def parent_frame(self) -> None:
		if self._driver.frame_stack:
			self._driver.frame_stack = self._driver.frame_stack[:-1]

	def window(self, handle: str) -> None:
		self._driver.current_window_handle = handle

	def new_window(self, hint: str = 'tab') -> str:
		h = f'h{len(self._driver.window_handles) + 1}'
		self._driver.window_handles.append(h)
		self._driver.current_window_handle = h
		return h

	@property
	def alert(self) -> Any:
		raise RuntimeError('No alert present')


class FakeDomWebDriver:
	"""Fake WebDriver serving realistic index.js nodeMaps, cross-origin iframes, and JS error cases."""

	def __init__(self) -> None:
		self.capabilities: dict[str, Any] = {'platformName': 'Linux'}
		self.session_id = 'fake-dom-1'
		self.window_handles = ['h1']
		self.current_window_handle = 'h1'
		self.current_url = 'https://shop.test/'
		self.title = 'Shop'
		self.frame_stack: tuple[int, ...] = ()
		self.state_calls = 0
		self.quit_called = False
		self.switch_to = _FakeDomSwitchTo(self)

		self.elements: dict[str, _FakeElement] = {
			'//*[@id="search-btn"]': _FakeElement('//*[@id="search-btn"]', 'button', id_attr='search-btn', text='Search'),
			'//*[@id="q"]': _FakeElement('//*[@id="q"]', 'input', id_attr='q', attrs={'type': 'text'}),
			'//*[@id="country"]': _FakeElement('//*[@id="country"]', 'select', id_attr='country'),
			'//*[@id="checkout"]': _FakeElement('//*[@id="checkout"]', 'button', id_attr='checkout', text='Checkout'),
			'//*[@id="cv"]': _FakeElement('//*[@id="cv"]', 'input', id_attr='cv', attrs={'type': 'file'}),
			'//*[@id="pay"]': _FakeElement('//*[@id="pay"]', 'button', id_attr='pay', text='Pay Now'),
		}
		self.iframe_el = _FakeIframeElement(
			src='https://pay.other.test/card',
			location={'x': 10, 'y': 200},
			size={'width': 400, 'height': 200},
		)

	def get(self, url: str) -> None:
		self.current_url = url

	def quit(self) -> None:
		self.quit_called = True

	def execute(self, command: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
		return {'value': None}

	def find_element(self, by: str, value: str) -> _FakeElement:
		if by == By.XPATH and value in self.elements:
			return self.elements[value]
		if by == By.ID:
			for el in self.elements.values():
				if el.id_attr == value:
					return el
		if by == By.CSS_SELECTOR:
			els = self.find_elements(by, value)
			if els:
				return els[0]
		raise RuntimeError(f'No element found for {by}={value!r}')

	def find_elements(self, by: str, value: str) -> list[Any]:
		if by == By.TAG_NAME and value == 'iframe':
			return [self.iframe_el] if not self.frame_stack else []
		if by == By.CSS_SELECTOR:
			if value.startswith('#'):
				target = value[1:]
				return [el for el in self.elements.values() if el.id_attr == target]
			if value == 'input[type=file]':
				return [self.elements['//*[@id="cv"]']]
		return []

	def execute_script(self, script: str, *args: Any) -> Any:
		if 'Browser-Use DOM' in script or (args and isinstance(args[0], dict) and 'doHighlightElements' in args[0]):
			return self._fake_index_js()
		if script == 'return window.location.href':
			return 'https://pay.other.test/card' if self.frame_stack else self.current_url
		if script == 'return document.title':
			return 'Payment Frame' if self.frame_stack else self.title
		if script == 'return document.readyState':
			return 'complete'
		if script == 'return navigator.userAgent':
			return 'Mozilla/5.0 (X11; Linux x86_64) Gecko/20100101 Firefox/135.0'
		if 'scrollIntoView' in script and args:
			args[0].scrolled = True
			return None
		if 'arguments[0].focus()' in script and args:
			args[0].focused = True
			return None
		if 'getBoundingClientRect' in script and args:
			if 'getXPath' in script:
				el = args[0]
				return {'tag': el.tag_name, 'xpath': el.xpath, 'attrs': el.attrs, 'text': el.text, 'value': '', 'rect': el.rect}
			return dict(args[0].rect)
		if 'Array.from(el.options' in script and len(args) >= 2:
			el, want = args[0], str(args[1]).strip().lower()
			for opt in ('Canada', 'France'):
				if opt.lower() == want or opt.lower().startswith(want):
					el.selected_value = opt
					return opt
			raise RuntimeError(f'No option matched {args[1]!r}')
		if '.apply(arguments[0], arguments[1])' in script and args:
			return f'called-on-{args[0].id_attr}'
		if script == 'return eval(arguments[0]);':
			expr = str(args[0])
			if expr == 'throw new Error("boom")':
				raise RuntimeError('JavascriptError: boom')
			if expr == 'const x = 40; return x + 2':
				raise RuntimeError('SyntaxError: return not in function')
			if expr == 'document.title':
				return 'Payment Frame' if self.frame_stack else self.title
			return expr
		if script.startswith('return (function(){') and 'const x = 40; return x + 2' in script:
			return 42
		return None

	def _fake_index_js(self) -> dict[str, Any]:
		if self.frame_stack:
			return {
				'rootId': 1,
				'iframeNodes': [],
				'map': {
					'1': {'tagName': 'body', 'children': [2], 'isVisible': True, 'isInteractive': False, 'attributes': {}},
					'2': {
						'tagName': 'button',
						'children': [],
						'attributes': {'id': 'pay'},
						'xpath': '//*[@id="pay"]',
						'isVisible': True,
						'isInteractive': True,
						'highlightIndex': 0,
						'viewport': {'x': 10, 'y': 10, 'width': 100, 'height': 40},
						'text': 'Pay Now',
					},
				},
			}
		self.state_calls += 1
		body_children = [2, 3, 4, 5, 8]
		node_map: dict[str, Any] = {
			'1': {'tagName': 'body', 'children': body_children, 'isVisible': True, 'isInteractive': False, 'attributes': {}},
			'2': {
				'tagName': 'h1',
				'children': [],
				'isVisible': True,
				'isInteractive': False,
				'text': 'Welcome Shop',
				'attributes': {},
			},
			'3': {
				'tagName': 'button',
				'children': [],
				'attributes': {'id': 'search-btn'},
				'xpath': '//*[@id="search-btn"]',
				'isVisible': True,
				'isInteractive': True,
				'highlightIndex': 0,
				'viewport': {'x': 20, 'y': 40, 'width': 100, 'height': 30},
				'text': 'Search',
			},
			'4': {
				'tagName': 'input',
				'children': [],
				'attributes': {'id': 'q', 'type': 'text', 'placeholder': 'Query'},
				'xpath': '//*[@id="q"]',
				'isVisible': True,
				'isInteractive': True,
				'highlightIndex': 1,
				'viewport': {'x': 20, 'y': 80, 'width': 200, 'height': 30},
				'text': '',
			},
			'5': {
				'tagName': 'select',
				'children': [6, 7],
				'attributes': {'id': 'country', 'aria-label': 'Country'},
				'xpath': '//*[@id="country"]',
				'isVisible': True,
				'isInteractive': True,
				'highlightIndex': 2,
				'viewport': {'x': 20, 'y': 120, 'width': 160, 'height': 30},
				'text': '',
			},
			'6': {'tagName': 'option', 'children': [], 'attributes': {'value': 'ca'}, 'text': 'Canada', 'isVisible': True},
			'7': {'tagName': 'option', 'children': [], 'attributes': {'value': 'fr'}, 'text': 'France', 'isVisible': True},
			'8': {
				'tagName': 'input',
				'children': [],
				'attributes': {'id': 'cv', 'type': 'file', 'aria-label': 'Resume'},
				'xpath': '//*[@id="cv"]',
				'isVisible': False,
				'isInteractive': False,
				'highlightIndex': None,
				'viewport': {'x': 0, 'y': 0, 'width': 0, 'height': 0},
				'text': '',
			},
		}
		if self.state_calls >= 2:
			body_children.append(9)
			node_map['9'] = {
				'tagName': 'button',
				'children': [],
				'attributes': {'id': 'checkout'},
				'xpath': '//*[@id="checkout"]',
				'isVisible': True,
				'isInteractive': True,
				'highlightIndex': 3,
				'viewport': {'x': 20, 'y': 160, 'width': 120, 'height': 35},
				'text': 'Checkout',
			}
		return {'rootId': 1, 'iframeNodes': [], 'map': node_map}


def _start_dom_daemon(driver: FakeDomWebDriver) -> tuple[str, threading.Thread]:
	name = f'busd{uuid.uuid4().hex[:8]}'
	daemon = SeleniumDaemon(driver, name=name, browser_name='firefox', pixel_mode=False)
	thread = threading.Thread(target=lambda: asyncio.run(serve_daemon(daemon)), daemon=True)
	thread.start()
	deadline = time.monotonic() + 10.0
	while time.monotonic() < deadline:
		if ipc.ping(name, timeout=0.5):
			return name, thread
		time.sleep(0.05)
	raise RuntimeError('Fake DOM Selenium daemon failed to start')


def _send_ipc(name: str, req: dict[str, Any]) -> dict[str, Any]:
	c, token = ipc.connect(name, timeout=5.0)
	try:
		c.settimeout(10.0)
		return ipc.request(c, token, req)
	finally:
		c.close()


# --- 1. DomEngine & Iframe & Action Unit Tests ---


def test_dom_state_new_id_marking_and_cross_origin_iframe() -> None:
	driver = FakeDomWebDriver()
	iframes = SeleniumIframeHandler(driver)
	dom = DomEngine(driver, iframe_handler=iframes)

	first = dom.dom_state()['text']
	assert '[state] Shop | https://shop.test/' in first
	assert '## Welcome Shop' in first
	assert '[1] button "Search"' in first
	assert '[2] textbox "Query"' in first
	assert '[3] select "Country"  options: Canada | France' in first
	assert '[4] file "Resume" (hidden)' in first
	assert '--- frame https://pay.other.test/card ---' in first
	assert '[5] button "Pay Now"' in first

	# Second state capture: newly appeared Checkout button gets '*' prefix; existing IDs stay stable
	second = dom.dom_state()['text']
	assert '*[6] button "Checkout"' in second
	assert '\n[1] button "Search"' in second


def test_dom_act_click_type_select_and_file_guard() -> None:
	driver = FakeDomWebDriver()
	iframes = SeleniumIframeHandler(driver)
	dom = DomEngine(driver, iframe_handler=iframes)
	dom.dom_state()

	res_click = dom.dom_act('click', 1)
	assert res_click['ok'] is True
	assert driver.elements['//*[@id="search-btn"]'].clicks == 1

	res_type = dom.dom_act('type', 2, text='boots', enter=True)
	assert res_type['ok'] is True
	assert 'boots' in driver.elements['//*[@id="q"]'].sent_keys

	res_select = dom.dom_act('type', 3, text='Can')
	assert res_select['ok'] is True
	assert driver.elements['//*[@id="country"]'].selected_value == 'Canada'

	# Clicking cross-origin iframe button switches into frame and restores default_content
	res_pay = dom.dom_act('click', 5)
	assert res_pay['ok'] is True
	assert driver.elements['//*[@id="pay"]'].clicks == 1
	assert driver.frame_stack == ()

	# Clicking a file input is rejected with a clear message
	with pytest.raises(RuntimeError, match='upload_file'):
		dom.dom_act('click', 4)


# --- 2. Live IPC Daemon Tier-1 CDP, JS Error Propagation & Unsupported Method Tests ---


def test_cdp_tier1_js_errors_and_unsupported_error(tmp_path: Path) -> None:
	driver = FakeDomWebDriver()
	name, thread = _start_dom_daemon(driver)
	sample = tmp_path / 'resume.txt'
	sample.write_text('hello', encoding='utf-8')
	try:
		ax_resp = _send_ipc(name, {'method': 'Accessibility.getFullAXTree', 'params': {}})
		nodes = ax_resp['result']['nodes']
		assert any(n['name']['value'] == 'Search' and n['backendDOMNodeId'] == 1 for n in nodes)

		_send_ipc(name, {'method': 'DOM.scrollIntoViewIfNeeded', 'params': {'backendNodeId': 1}})
		assert driver.elements['//*[@id="search-btn"]'].scrolled is True

		box = _send_ipc(name, {'method': 'DOM.getBoxModel', 'params': {'backendNodeId': 1}})['result']
		assert box['model']['width'] == 100.0
		# Cross-origin iframe element box model adds iframe offset (10, 200)
		pay_box = _send_ipc(name, {'method': 'DOM.getBoxModel', 'params': {'backendNodeId': 5}})['result']
		assert pay_box['model']['content'][0] == 30.0
		assert pay_box['model']['content'][1] == 240.0

		_send_ipc(name, {'method': 'DOM.focus', 'params': {'backendNodeId': 2}})
		assert driver.elements['//*[@id="q"]'].focused is True

		desc = _send_ipc(name, {'method': 'DOM.describeNode', 'params': {'backendNodeId': 1}})['result']['node']
		assert desc['nodeName'] == 'BUTTON'

		obj_id = _send_ipc(name, {'method': 'DOM.resolveNode', 'params': {'backendNodeId': 1}})['result']['object']['objectId']
		call_res = _send_ipc(
			name,
			{
				'method': 'Runtime.callFunctionOn',
				'params': {'objectId': obj_id, 'functionDeclaration': 'function(){return this.id}'},
			},
		)['result']
		assert call_res['result']['value'] == 'called-on-search-btn'

		# File upload through DOM.setFileInputFiles
		_send_ipc(name, {'method': 'DOM.setFileInputFiles', 'params': {'backendNodeId': 4, 'files': [str(sample)]}})
		assert str(sample.resolve()) in driver.elements['//*[@id="cv"]'].sent_keys[0]

		# JS exception propagates as exceptionDetails (not swallowed!)
		err_eval = _send_ipc(name, {'method': 'Runtime.evaluate', 'params': {'expression': 'throw new Error("boom")'}})['result']
		assert 'exceptionDetails' in err_eval
		assert 'boom' in err_eval['exceptionDetails']['text']

		# Firefox top-level return SyntaxError falls back cleanly to IIFE -> 42
		ok_eval = _send_ipc(name, {'method': 'Runtime.evaluate', 'params': {'expression': 'const x = 40; return x + 2'}})[
			'result'
		]
		assert ok_eval['result']['value'] == 42

		# Cross-origin iframe js(expr, target_id=iframe_target('pay.other.test'))
		tid = _send_ipc(name, {'meta': 'iframe_target', 'url': 'pay.other.test'})['target_id']
		sid = _send_ipc(name, {'method': 'Target.attachToTarget', 'params': {'targetId': tid}})['result']['sessionId']
		frame_title = _send_ipc(
			name,
			{'method': 'Runtime.evaluate', 'session_id': sid, 'params': {'expression': 'document.title'}},
		)['result']['result']['value']
		assert frame_title == 'Payment Frame'

		# Unsupported CDP method returns real error (no silent {})
		unsup = _send_ipc(name, {'method': 'Fetch.enable', 'params': {}})
		assert 'error' in unsup and 'Unsupported on Selenium' in unsup['error']
	finally:
		_send_ipc(name, {'meta': 'shutdown'})
		thread.join(timeout=5)
	assert driver.quit_called is True


# --- 3. End-to-End Agent + Real REPL Worker + Selenium Ultrafast Mode ---


async def test_agent_selenium_ultrafast_repl_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	driver = FakeDomWebDriver()
	name, thread = _start_dom_daemon(driver)
	browser = Browser('selenium', selenium_browser='firefox')
	upload_file_path = tmp_path / 'doc.txt'
	upload_file_path.write_text('payload', encoding='utf-8')

	async def fake_start(self: Browser) -> dict[str, str]:
		self.name = name
		return {'BU_NAME': name, 'BU_BACKEND': 'selenium', 'BU_OWN_BROWSER': '1'}

	async def fake_stop(self: Browser, downloads_dir: Any = None) -> list[Any]:
		return []

	monkeypatch.setattr(Browser, 'start', fake_start)
	monkeypatch.setattr(Browser, 'stop', fake_stop)

	model, seen = script(
		(
			'python',
			{
				'code': (
					'bu.state()\n'
					'bu.click(1)\n'
					"bu.type(2, 'boots', enter=True)\n"
					"assert js('const x = 40; return x + 2') == 42\n"
					'try:\n'
					'    js(\'throw new Error("boom")\')\n'
					"    raise AssertionError('JS error was swallowed!')\n"
					'except RuntimeError as e:\n'
					"    assert 'boom' in str(e)\n"
					f"upload_file('#cv', {str(upload_file_path)!r})\n"
				)
			},
		),
		('finish', {'result': 'dom-ok', 'success': True}),
	)

	try:
		agent = Agent('Test Selenium DOM mode', llm=model, browser=browser, workspace=tmp_path)
		assert agent.mode == 'ultrafast'
		result = await agent.run(max_steps=5)
		assert result.status == 'completed'
		assert result.final_result() == 'dom-ok'
		assert driver.elements['//*[@id="search-btn"]'].clicks == 1
		assert 'boots' in driver.elements['//*[@id="q"]'].sent_keys
		assert str(upload_file_path.resolve()) in driver.elements['//*[@id="cv"]'].sent_keys[0]
		# Auto-state printed after mutating bu.* cell, showing the newly appeared Checkout button with '*'
		assert '*[6] button "Checkout"' in str(seen[1])
	finally:
		_send_ipc(name, {'meta': 'shutdown'})
		thread.join(timeout=5)


# --- 4. Real Headless Firefox Integration Test (skipped if Firefox not installed) ---


def _find_firefox() -> str | None:
	candidates = [
		os.environ.get('FIREFOX'),
		'/Applications/Firefox.app/Contents/MacOS/firefox',
		r'C:\Program Files\Mozilla Firefox\firefox.exe',
		shutil.which('firefox'),
	]
	return next((c for c in candidates if c and Path(c).exists()), None)


@pytest.mark.firefox
async def test_firefox_live_pixel_and_dom_fixtures(tmp_path: Path) -> None:
	if not _find_firefox():
		pytest.skip('Firefox not installed')

	fixtures_dir = Path(__file__).resolve().parent / 'fixtures' / 'dom_tree_js'
	handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(fixtures_dir))
	server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler)
	port = server.server_address[1]
	srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
	srv_thread.start()
	url = f'http://127.0.0.1:{port}/covered_button.html'

	try:
		# DOM ultrafast mode on real headless Firefox
		dom_model, _ = script(
			('python', {'code': f'goto_url({url!r}); bu.state()'}),
			('finish', {'result': 'firefox-dom-ok', 'success': True}),
		)
		dom_agent = Agent(
			'Inspect fixture in Firefox DOM mode',
			llm=dom_model,
			browser=Browser('selenium', selenium_browser='firefox', headless=True),
			mode='ultrafast',
			workspace=tmp_path / 'dom',
		)
		dom_res = await dom_agent.run(max_steps=4)
		assert dom_res.status == 'completed'
		assert dom_res.final_result() == 'firefox-dom-ok'

		# Pixel mode on real headless Firefox
		px_model, _ = script(
			('python', {'code': f'goto_url({url!r}); screenshot()'}),
			('finish', {'result': 'firefox-pixel-ok', 'success': True}),
		)
		px_agent = Agent(
			'Inspect fixture in Firefox Pixel mode',
			llm=px_model,
			browser=Browser('selenium', selenium_browser='firefox', headless=True),
			mode='pixel',
			workspace=tmp_path / 'pixel',
		)
		px_res = await px_agent.run(max_steps=4)
		assert px_res.status == 'completed'
		assert px_res.final_result() == 'firefox-pixel-ok'
	finally:
		server.shutdown()
		server.server_close()


def test_same_origin_iframe_registers_frame_chain_and_clicks() -> None:
	driver = FakeDomWebDriver()
	driver.iframe_el.attrs['src'] = 'https://shop.test/frame'
	driver.frame_url = 'https://shop.test/frame'

	iframes = SeleniumIframeHandler(driver)
	frames = iframes.list_frames()
	assert len(frames) == 1 and frames[0].is_cross_origin is False

	dom = DomEngine(driver, iframe_handler=iframes)
	res = dom.dom_state()
	assert 'Pay Now' in res['text']

	entry = next(e for e in dom._registry.values() if e.name == 'Pay Now')
	assert entry.frame_chain == (0,)

	dom.dom_act('click', entry.id)
	assert driver.elements['//*[@id="pay"]'].clicks == 1
	assert driver.frame_stack == ()


def test_xpath_escaping_for_ids_with_quotes() -> None:
	from browser_use.selenium.dom_engine import _XPATH_FOR_ELEMENT_JS, _xpath_for_id

	assert _xpath_for_id('plain') == '//*[@id="plain"]'
	assert _xpath_for_id('a"b') == "//*[@id='a\"b']"
	assert _xpath_for_id('a"b\'c').startswith('//*[@id=concat(')

	dom = DomEngine(FakeDomWebDriver())
	entry = dom._register_node(
		{'tagName': 'button', 'attributes': {'id': 'a"b'}, 'isInteractive': True},
		{},
		frame_chain=(),
	)
	assert entry.xpath == "//*[@id='a\"b']"
	assert "!e.id.includes('\"')" in _XPATH_FOR_ELEMENT_JS


def test_iframe_handler_no_duplicate_record_on_post_append_error() -> None:
	driver = FakeDomWebDriver()
	handler = SeleniumIframeHandler(driver)
	orig = handler._enumerate_frames

	def boom_on_nested(*args: Any, **kwargs: Any) -> None:
		depth = kwargs.get('current_depth', args[2] if len(args) > 2 else 0)
		if depth == 1:
			raise RuntimeError('boom')
		orig(*args, **kwargs)

	handler._enumerate_frames = boom_on_nested  # type: ignore[method-assign]
	frames = handler.list_frames()
	assert len(frames) == 1


def test_saucelabs_connect_uses_client_config_not_url_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
	from selenium import webdriver

	from browser_use.selenium.saucelabs import connect_to_saucelabs_session

	captured: dict[str, Any] = {}

	def fake_init(self: Any, **kwargs: Any) -> None:
		captured.update(kwargs)

	monkeypatch.setattr(webdriver.Remote, '__init__', fake_init)
	driver = connect_to_saucelabs_session('sess-123', region='us-west', username='alice', access_key='secret-key')
	assert driver.session_id == 'sess-123'
	assert 'alice' not in str(captured['command_executor'])
	assert 'secret-key' not in str(captured['command_executor'])
	assert captured['client_config'].username == 'alice'
	assert captured['client_config'].password == 'secret-key'


def test_saucelabs_create_session_quits_driver_on_addon_install_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	from selenium import webdriver

	from browser_use.selenium.saucelabs import create_saucelabs_session

	xpi = tmp_path / 'ext.xpi'
	xpi.write_bytes(b'PK')

	class _FakeRemoteDriver:
		def __init__(self) -> None:
			self.command_executor = type('E', (), {'_commands': {}})()
			self.quit_called = False

		def execute(self, cmd: str, params: dict[str, Any]) -> None:
			raise RuntimeError('addon failed')

		def quit(self) -> None:
			self.quit_called = True

	fake_driver = _FakeRemoteDriver()
	monkeypatch.setattr(webdriver, 'Remote', lambda *args, **kwargs: fake_driver)

	with pytest.raises(RuntimeError, match='addon failed'):
		create_saucelabs_session(browser='firefox', username='u', access_key='k', extension_path=str(xpi))
	assert fake_driver.quit_called is True


def test_firefox_profile_docstrings_and_index_js_finally() -> None:
	from browser_use.selenium.firefox_profile import apply_firefox_preferences, get_firefox_preferences

	assert 'include_stealth' not in (get_firefox_preferences.__doc__ or '')
	assert 'include_stealth' not in (apply_firefox_preferences.__doc__ or '')

	js_path = Path(__file__).resolve().parents[2] / 'browser_use' / 'selenium' / 'dom_tree_js' / 'index.js'
	js_text = js_path.read_text(encoding='utf-8')
	fn_start = js_text.index('function processIframe(')
	fn_end = js_text.index('function processAllIframes(')
	fn_body = js_text[fn_start:fn_end]
	assert 'finally {' in fn_body
	assert 'iframeOffsetX = prevOffsetX;' in fn_body


def test_strict_ui_validation_and_mode_defaults() -> None:
	model, _ = script(('finish', {'result': 'ok', 'success': True}))

	a = Agent('t', llm=model, browser=Browser('chromium'), strict_ui=True)
	assert a.strict_ui is True
	assert a.mode == 'ultrafast'

	p = Agent('t', llm=model, browser=Browser('selenium'), mode='pixel', strict_ui=True)
	assert p.strict_ui is True
	assert p.mode == 'pixel'

	with pytest.raises(ValueError, match='strict_ui'):
		Agent('t', llm=model, browser=Browser('chromium'), mode='default', strict_ui=True)

	with pytest.raises(TypeError, match='strict_ui'):
		Agent('t', llm=model, browser=Browser('chromium'), strict_ui='yes')  # type: ignore[arg-type]


def test_dom_engine_strict_clicks_disables_js_fallback() -> None:
	driver = FakeDomWebDriver()
	driver.elements['//*[@id="search-btn"]'].click = lambda: (_ for _ in ()).throw(RuntimeError('element click intercepted'))  # type: ignore[method-assign]

	js_clicks: list[Any] = []
	orig_exec = driver.execute_script

	def tracking_exec(script: str, *args: Any) -> Any:
		if script == 'arguments[0].click()':
			js_clicks.append(script)
			return None
		return orig_exec(script, *args)

	driver.execute_script = tracking_exec  # type: ignore[method-assign]

	dom_strict = DomEngine(driver, strict_clicks=True)
	dom_strict.dom_state()
	search_entry = next(e for e in dom_strict._registry.values() if e.name == 'Search')
	with pytest.raises(RuntimeError, match='element click intercepted'):
		dom_strict.dom_act('click', search_entry.id)
	assert js_clicks == []

	dom_lax = DomEngine(driver, strict_clicks=False)
	dom_lax.dom_state()
	search_entry2 = next(e for e in dom_lax._registry.values() if e.name == 'Search')
	dom_lax.dom_act('click', search_entry2.id)
	assert len(js_clicks) == 1


async def test_agent_strict_ui_removes_js_cdp_and_adds_prompt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
	driver = FakeDomWebDriver()
	name, thread = _start_dom_daemon(driver)
	try:
		browser = Browser('selenium', selenium_browser='firefox', headless=True)

		async def fake_start(self: Any) -> dict[str, str]:
			self.name = name
			return {'BU_NAME': name, 'BU_BACKEND': 'selenium', 'BU_OWN_BROWSER': '1'}

		async def fake_stop(self: Any, **kwargs: Any) -> list[Any]:
			return []

		monkeypatch.setattr(browser, 'start', fake_start.__get__(browser, Browser))
		monkeypatch.setattr(browser, 'stop', fake_stop.__get__(browser, Browser))

		model, _ = script(
			('python', {'code': "res = ('js' in globals(), 'cdp' in globals(), 'http_get' in globals(), 'bu' in globals())"}),
			('finish_from_repl', {'expression': 'str(res)', 'success': True}),
		)
		agent = Agent('Check strict_ui REPL', llm=model, browser=browser, workspace=tmp_path, strict_ui=True, judge=False)
		result = await agent.run(max_steps=4)

		assert result.final_result() == '(False, False, False, True)'
		assert any('Strict UI testing mode' in str(i) for i in agent._agent._instructions)
	finally:
		_send_ipc(name, {'meta': 'shutdown'})
		thread.join(timeout=5)


class _SelectOptionsDomDriver(FakeDomWebDriver):
	"""Fake WebDriver whose index.js payload ships a <select> with selectOptions and no <option> children."""

	def __init__(self, select_options: list[Any]) -> None:
		super().__init__()
		self._select_options = select_options

	def _fake_index_js(self) -> dict[str, Any]:
		return {
			'rootId': 1,
			'iframeNodes': [],
			'map': {
				'1': {'tagName': 'body', 'children': [2], 'isVisible': True, 'isInteractive': False, 'attributes': {}},
				'2': {
					'tagName': 'select',
					'children': [],
					'attributes': {'id': 'searchDropdownBox', 'aria-label': 'Departments'},
					'xpath': '//*[@id="searchDropdownBox"]',
					'isVisible': True,
					'isInteractive': True,
					'highlightIndex': 0,
					'viewport': {'x': 20, 'y': 40, 'width': 160, 'height': 30},
					'text': '',
					'selectOptions': self._select_options,
				},
			},
		}


def test_dom_engine_select_options_prefers_js_list_and_caps() -> None:
	from browser_use.selenium.dom_engine import _MAX_SELECT_OPTIONS, _SHOWN_SELECT_OPTIONS

	# 1. 30 options with no child <option> nodes are all surfaced (previously truncated at 5)
	opts_30: list[Any] = [f'Category {i}' for i in range(30)]
	opts_30[15] = 'Clothing, Shoes & Jewelry'
	driver_30 = _SelectOptionsDomDriver(opts_30)
	dom_30 = DomEngine(driver_30, iframe_handler=SeleniumIframeHandler(driver_30))
	text_30 = dom_30.dom_state(max_chars=10_000)['text']
	assert 'Clothing, Shoes & Jewelry' in text_30
	assert 'Category 29' in text_30
	assert '… ' not in text_30

	# 2. Non-string / blank entries are safely ignored
	driver_dirty = _SelectOptionsDomDriver([None, '', '   ', 42, {'bad': 1}, 'Books', 'Electronics'])
	dom_dirty = DomEngine(driver_dirty, iframe_handler=SeleniumIframeHandler(driver_dirty))
	text_dirty = dom_dirty.dom_state(max_chars=10_000)['text']
	assert 'options: Books | Electronics' in text_dirty

	# 3. Lists exceeding _MAX_SELECT_OPTIONS are capped and show `… N more` past _SHOWN_SELECT_OPTIONS
	opts_70: list[Any] = [f'Dept {i}' for i in range(70)]
	driver_70 = _SelectOptionsDomDriver(opts_70)
	dom_70 = DomEngine(driver_70, iframe_handler=SeleniumIframeHandler(driver_70))
	text_70 = dom_70.dom_state(max_chars=10_000)['text']
	assert f'Dept {_SHOWN_SELECT_OPTIONS - 1}' in text_70
	assert f'Dept {_SHOWN_SELECT_OPTIONS}' not in text_70
	assert f'… {_MAX_SELECT_OPTIONS - _SHOWN_SELECT_OPTIONS} more' in text_70


def test_dom_tree_js_select_options_scroll_clip_and_popup_guards() -> None:
	js_path = Path(__file__).resolve().parents[2] / 'browser_use' / 'selenium' / 'dom_tree_js' / 'index.js'
	js_text = js_path.read_text(encoding='utf-8')

	# 1. <select> nodes serialize selectOptions directly
	assert "selectOptions: node.tagName === 'SELECT'" in js_text

	# 2. isElementVisible only hard-clips on hidden/clip, keeping auto/scroll drawers reachable
	vis_start = js_text.index('function isElementVisible(')
	vis_end = js_text.index('function isElementInteractive(')
	vis_body = js_text[vis_start:vis_end]
	assert "v === 'hidden' || v === 'clip'" in vis_body
	assert 'hardClip(clipStyle.overflowX) || hardClip(clipStyle.overflowY)' in vis_body

	# 3. maybeCollectPopup ignores transparent and off-screen closed overlay layers
	pop_start = js_text.index('function maybeCollectPopup(')
	pop_end = js_text.index('const INTERACTIVE_SELECTORS')
	pop_body = js_text[pop_start:pop_end]
	assert 'parseFloat(style.opacity) === 0' in pop_body
	assert 'rect.bottom <= 0 || rect.right <= 0 || rect.left >= viewW || rect.top >= viewH' in pop_body


def test_dom_engine_strict_clicks_w3c_fallback_for_non_interactable_button() -> None:
	from selenium.common.exceptions import ElementClickInterceptedException, ElementNotInteractableException

	# 1. Visible-rect opacity:0 styled input raising ElementNotInteractableException falls back to W3C pointer click (no JS .click())
	driver = FakeDomWebDriver()
	driver.elements['//*[@id="search-btn"]'].click = lambda: (_ for _ in ()).throw(
		ElementNotInteractableException('element not interactable')
	)  # type: ignore[method-assign]

	js_clicks: list[str] = []
	pointer_clicks: list[tuple[float, float]] = []
	orig_exec = driver.execute_script

	def exec_with_rect(script: str, *args: Any) -> Any:
		if script == 'arguments[0].click()':
			js_clicks.append(script)
			return None
		if 'const r = arguments[0].getBoundingClientRect();' in script:
			return {'x': 120.0, 'y': 60.0, 'width': 80.0, 'height': 32.0, 'vw': 1280.0, 'vh': 800.0}
		return orig_exec(script, *args)

	driver.execute_script = exec_with_rect  # type: ignore[method-assign]

	class _FakeActions:
		def click(self, x: float, y: float) -> None:
			pointer_clicks.append((x, y))

	dom = DomEngine(driver, actions=_FakeActions(), strict_clicks=True)
	dom.dom_state()
	search_entry = next(e for e in dom._registry.values() if e.name == 'Search')
	res = dom.dom_act('click', search_entry.id)
	assert res['ok'] is True
	assert pointer_clicks == [(120, 60)]
	assert js_clicks == []

	# 2. Zero-size hidden element still raises ElementNotInteractableException
	def exec_zero_rect(script: str, *args: Any) -> Any:
		if 'const r = arguments[0].getBoundingClientRect();' in script:
			return {'x': 0.0, 'y': 0.0, 'width': 0.0, 'height': 0.0, 'vw': 1280.0, 'vh': 800.0}
		return orig_exec(script, *args)

	driver.execute_script = exec_zero_rect  # type: ignore[method-assign]
	with pytest.raises(ElementNotInteractableException):
		dom.dom_act('click', search_entry.id)
	assert len(pointer_clicks) == 1

	# 3. ElementClickInterceptedException (covered by overlay) MUST still raise without coordinate fallback
	driver.elements['//*[@id="search-btn"]'].click = lambda: (_ for _ in ()).throw(
		ElementClickInterceptedException('element click intercepted')
	)  # type: ignore[method-assign]
	driver.execute_script = exec_with_rect  # type: ignore[method-assign]
	with pytest.raises(ElementClickInterceptedException):
		dom.dom_act('click', search_entry.id)
	assert len(pointer_clicks) == 1
