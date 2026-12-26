"""Persistent Selenium WebDriver daemon speaking browser-harness IPC Protocol 2."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from browser_harness import _ipc as ipc

from browser_use.selenium.actions import SeleniumActions, is_macos_driver
from browser_use.selenium.dom_engine import DomEngine
from browser_use.selenium.iframe_handler import SeleniumIframeHandler
from browser_use.selenium.saucelabs import (
	connect_to_saucelabs_session,
	create_local_driver,
	create_remote_driver,
	create_saucelabs_session,
	update_session_status,
)

log = logging.getLogger(__name__)

# Explicit allow-list of CDP methods permitted in zero-DOM pixel mode.
_PIXEL_CDP_ALLOWLIST = frozenset(
	{
		'Page.navigate',
		'Page.reload',
		'Page.captureScreenshot',
		'Page.handleJavaScriptDialog',
		'Page.getFrameTree',
		'Input.dispatchMouseEvent',
		'Input.insertText',
		'Input.dispatchKeyEvent',
		'Browser.getVersion',
		'Target.getTargets',
		'Target.createTarget',
		'Target.activateTarget',
		'Target.closeTarget',
		'Target.attachToTarget',
		'Target.detachFromTarget',
		'Runtime.evaluate',  # restricted strictly to document.visibilityState inside _runtime_evaluate
	}
)


class SeleniumDaemon:
	"""Persistent Selenium WebDriver daemon speaking browser-harness IPC Protocol 2."""

	def __init__(
		self,
		driver: Any,
		*,
		name: str = 'default',
		browser_name: str = 'firefox',
		pixel_mode: bool = False,
		human_mouse: bool = False,
		dpr_override: float | None = None,
		saucelabs_cfg: dict[str, Any] | None = None,
		strict_clicks: bool = False,
	) -> None:
		self.driver = driver
		self.name = name
		self.browser_name = browser_name
		self.pixel_mode = bool(pixel_mode)
		self.saucelabs_cfg = saucelabs_cfg

		self.actions = SeleniumActions(
			driver,
			pixel_mode=self.pixel_mode,
			human_mouse=human_mouse,
			dpr_override=dpr_override,
		)
		self.iframes = SeleniumIframeHandler(driver)
		self.dom = DomEngine(
			driver,
			iframe_handler=self.iframes,
			actions=self.actions,
			strict_clicks=bool(strict_clicks),
		)

		self._lock = threading.Lock()
		self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='selenium-driver')

		self._events: list[dict[str, Any]] = []
		# Attachment ID -> (owning window, optional iframe target).
		self._sessions: dict[str, tuple[str, str | None]] = {}
		self._job_passed: bool | None = None
		self._quit_done = False
		self._stop_event: asyncio.Event | None = None

	def _safe_url(self) -> str:
		try:
			return str(self.driver.current_url or '')
		except Exception:
			return ''

	def _safe_title(self) -> str:
		try:
			return str(self.driver.title or '')
		except Exception:
			return ''

	def _window_handles(self) -> list[str]:
		try:
			return list(self.driver.window_handles)
		except Exception:
			return []

	def _quit_driver(self) -> None:
		if self._quit_done:
			return
		self._quit_done = True
		if self.saucelabs_cfg is not None and self._job_passed is not None:
			with contextlib.suppress(Exception):
				self._update_saucelabs_job_status()
		with contextlib.suppress(Exception):
			self.driver.quit()

	def dispatch(self, req: dict[str, Any]) -> dict[str, Any]:
		"""Synchronous request handler — runs serialized on the driver thread."""
		with self._lock:
			try:
				if 'meta' in req:
					return self._dispatch_meta(str(req['meta']), req)
				if 'method' in req:
					return self._dispatch_cdp(str(req['method']), req.get('params') or {}, req)
				return {'error': f'Unknown request shape: {list(req.keys())}'}
			except Exception as exc:
				return {'error': str(exc)}

	def _ping_response(self) -> dict[str, Any]:
		return {
			'pong': True,
			'pid': os.getpid(),
			'browser_kind': 'selenium',
			'protocol': ipc.PROTOCOL,
			'capabilities': {
				'dom': not self.pixel_mode,
				'pixel': True,
				'browser': self.browser_name,
			},
		}

	def _dispatch_meta(self, cmd: str, req: dict[str, Any]) -> dict[str, Any]:
		if cmd == 'secret_recipient':
			# Only top-level fields. An iframe's URL cannot be inferred from the tab.
			self.driver.switch_to.default_content()
			field = self.driver.switch_to.active_element
			if field.tag_name.lower() not in ('input', 'textarea') or not field.is_enabled():
				return {'url': ''}
			return {'url': self._safe_url()}

		if cmd == 'ping':
			return self._ping_response()

		if cmd == 'shutdown':
			self._quit_driver()
			return {'ok': True}

		if cmd == 'set_job_status':
			self._job_passed = bool(req.get('passed'))
			return {'ok': True}

		if cmd == 'tabs':
			handles = self._window_handles()
			current = self.driver.current_window_handle
			if len(handles) <= 1:
				h = handles[0] if handles else current
				return {'tabs': [{'targetId': h, 'url': self._safe_url(), 'title': self._safe_title(), 'owner': 'you'}]}
			tabs: list[dict[str, Any]] = []
			try:
				for h in handles:
					try:
						self.driver.switch_to.window(h)
						tabs.append({'targetId': h, 'url': self._safe_url(), 'title': self._safe_title(), 'owner': 'you'})
					except Exception:
						tabs.append({'targetId': h, 'url': '', 'title': '', 'owner': 'you'})
			finally:
				with contextlib.suppress(Exception):
					self.driver.switch_to.window(current)
			return {'tabs': tabs}

		if cmd == 'current_tab':
			h = self.driver.current_window_handle
			return {'targetId': h, 'url': self._safe_url(), 'title': self._safe_title()}

		if cmd == 'session':
			return {'session_id': f'se-tab-{self.driver.current_window_handle}'}

		if cmd == 'new_tab':
			current = self.driver.current_window_handle
			if req.get('reuse') and self._safe_url() in ('', 'about:blank'):
				return {'target_id': current}
			self.driver.switch_to.new_window('tab')
			return {'target_id': self.driver.current_window_handle}

		if cmd == 'switch_tab':
			tid = req['target_id']
			self.driver.switch_to.window(tid)
			h = self.driver.current_window_handle
			return {'session_id': f'se-tab-{h}', 'target_id': h}

		if cmd == 'close_tab':
			tid = req.get('target_id') or self.driver.current_window_handle
			self._close_tab(tid)
			return {'closed': tid}

		if cmd == 'drain_events':
			evs = list(self._events)
			self._events.clear()
			return {'events': evs}

		if cmd == 'pending_dialog':
			try:
				alert = self.driver.switch_to.alert
				msg = alert.text or ''
				return {'dialog': {'type': 'alert', 'message': msg}}
			except Exception:
				return {'dialog': None}

		if cmd == 'iframe_target':
			if self.pixel_mode:
				raise RuntimeError('Unsupported on Selenium in pixel mode: iframe_target is disabled')
			return {'target_id': self.iframes.find_iframe_target(str(req['url']))}

		if cmd == 'dom_state':
			if self.pixel_mode:
				raise RuntimeError('Unsupported on Selenium in pixel mode: dom_state is disabled')
			return self.dom.dom_state(max_chars=int(req.get('max', 3000)))

		if cmd == 'dom_act':
			if self.pixel_mode:
				raise RuntimeError('Unsupported on Selenium in pixel mode: dom_act is disabled')
			return self.dom.dom_act(
				str(req['op']),
				int(req['id']),
				text=str(req.get('text', '')),
				enter=bool(req.get('enter', False)),
			)

		# --- Pixel-mode normalized 0..999 commands (zero DOM / zero execute_script) ---

		if cmd == 'pixel_screenshot':
			return self.actions.capture_screenshot(
				fmt=str(req.get('format', 'jpeg')),
				quality=int(req.get('quality', 75)),
			)

		if cmd == 'pixel_viewport':
			w, h = self.actions.viewport_size()
			return {'width': w, 'height': h}

		if cmd == 'pixel_click':
			px, py = self.actions.norm_point(req['x'], req['y'])
			self.actions.click(px, py, button=str(req.get('button', 'left')), clicks=int(req.get('clicks', 1)))
			return {'ok': True, 'x': px, 'y': py}

		if cmd == 'pixel_type':
			px, py = self.actions.norm_point(req['x'], req['y'])
			self.actions.click(px, py)
			if req.get('clear', False):
				self.actions.select_all()
				self.actions.press_key('Backspace')
			self.actions.insert_text(str(req.get('text', '')))
			if req.get('submit', False):
				self.actions.press_key('Enter')
			return {'ok': True, 'x': px, 'y': py}

		if cmd == 'pixel_hover':
			px, py = self.actions.norm_point(req['x'], req['y'])
			self.actions.hover(px, py)
			return {'ok': True, 'x': px, 'y': py}

		if cmd == 'pixel_drag':
			x1, y1 = self.actions.norm_point(req['x1'], req['y1'])
			x2, y2 = self.actions.norm_point(req['x2'], req['y2'])
			self.actions.drag(x1, y1, x2, y2, button=str(req.get('button', 'left')))
			return {'ok': True}

		if cmd == 'pixel_scroll':
			px, py = self.actions.norm_point(req.get('x', 500), req.get('y', 500))
			self.actions.scroll(px, py, dx=float(req.get('dx', 0)), dy=float(req.get('dy', 600)))
			return {'ok': True}

		if cmd == 'pixel_back':
			self.actions.go_back()
			return {'ok': True}

		if cmd == 'pixel_forward':
			self.actions.go_forward()
			return {'ok': True}

		if cmd == 'pixel_reload':
			self.actions.reload()
			return {'ok': True}

		raise ValueError(f'Unknown meta command: {cmd}')

	def _close_tab(self, target: str) -> None:
		current = self.driver.current_window_handle
		remaining = [h for h in self.driver.window_handles if h != target]
		if current != target:
			self.driver.switch_to.window(target)
		try:
			self.driver.close()
		finally:
			if current != target:
				self.driver.switch_to.window(current)
		if current == target and remaining:
			self.driver.switch_to.window(remaining[-1])

	def _dispatch_cdp(self, method: str, params: dict[str, Any], req: dict[str, Any]) -> dict[str, Any]:
		# WebDriver has one selected window. Borrow it for a session-scoped command.
		sid = req.get('session_id')
		restore = None
		if sid and not method.startswith(('Target.', 'Browser.')):
			if sid.startswith('se-tab-'):
				target = sid.removeprefix('se-tab-')
			elif sid in self._sessions:
				target, _ = self._sessions[sid]
			else:
				raise ValueError(f'Unknown Selenium session: {sid}')
			current = self.driver.current_window_handle
			if current != target:
				self.driver.switch_to.window(target)
				restore = current
		try:
			return {'result': self._route_cdp(method, params, req)}
		finally:
			if restore is not None:
				self.driver.switch_to.window(restore)

	def _route_cdp(self, method: str, params: dict[str, Any], req: dict[str, Any]) -> Any:
		if self.pixel_mode and method not in _PIXEL_CDP_ALLOWLIST:
			raise RuntimeError(f'Unsupported on Selenium in pixel mode: {method}')
		if method == 'Page.navigate':
			self.actions.navigate(params['url'])
			return {'frameId': 'main'}

		if method == 'Page.reload':
			self.actions.reload()
			return {}

		if method == 'Page.captureScreenshot':
			return self.actions.capture_screenshot(
				fmt=str(params.get('format', 'jpeg')),
				quality=int(params.get('quality', 75)),
			)

		if method == 'Page.handleJavaScriptDialog':
			alert = self.driver.switch_to.alert
			if params.get('promptText') is not None:
				alert.send_keys(str(params['promptText']))
			if params.get('accept', True):
				alert.accept()
			else:
				alert.dismiss()
			return {}

		if method == 'Page.getFrameTree':
			return {'frameTree': {'frame': {'id': 'main', 'url': self._safe_url()}, 'childFrames': []}}

		if method == 'Input.dispatchMouseEvent':
			self.actions.mouse_event(
				str(params.get('type', '')),
				x=params.get('x', 0),
				y=params.get('y', 0),
				button=str(params.get('button', 'left')),
				click_count=int(params.get('clickCount', 1)),
				delta_x=params.get('deltaX', 0),
				delta_y=params.get('deltaY', 0),
			)
			return {}

		if method == 'Input.insertText':
			self.actions.insert_text(str(params.get('text', '')))
			return {}

		if method == 'Input.dispatchKeyEvent':
			self.actions.key_event(
				str(params.get('type', '')),
				key=str(params.get('key', '')),
				code=str(params.get('code', '')),
				text=str(params.get('text', '')),
				modifiers=int(params.get('modifiers', 0)),
				commands=params.get('commands'),
			)
			return {}

		if method == 'Browser.getVersion':
			return {'userAgent': self._get_user_agent()}

		if method == 'Target.getTargets':
			handles = self._window_handles()
			current = self.driver.current_window_handle
			if len(handles) <= 1:
				h = handles[0] if handles else current
				return {'targetInfos': [{'targetId': h, 'type': 'page', 'url': self._safe_url(), 'title': self._safe_title()}]}
			targets: list[dict[str, Any]] = []
			try:
				for h in handles:
					try:
						self.driver.switch_to.window(h)
						url, title = self._safe_url(), self._safe_title()
					except Exception:
						url, title = '', ''
					targets.append({'targetId': h, 'type': 'page', 'url': url, 'title': title})
			finally:
				with contextlib.suppress(Exception):
					self.driver.switch_to.window(current)
			return {'targetInfos': targets}

		if method == 'Target.createTarget':
			unsupported = params.keys() - {'url', 'background', 'newWindow'}
			if unsupported:
				raise ValueError(f'Unsupported Selenium target options: {sorted(unsupported)}')
			current = self.driver.current_window_handle
			self.driver.switch_to.new_window('window' if params.get('newWindow') else 'tab')
			try:
				tid = self.driver.current_window_handle
				url = params.get('url')
				if url and url != 'about:blank':
					self.actions.navigate(url)
				return {'targetId': tid}
			finally:
				if params.get('background'):
					self.driver.switch_to.window(current)

		if method == 'Target.activateTarget':
			self.driver.switch_to.window(params['targetId'])
			return {}

		if method == 'Target.closeTarget':
			tid = params.get('targetId', self.driver.current_window_handle)
			self._close_tab(tid)
			return {'success': True}

		if method == 'Target.attachToTarget':
			tid = str(params['targetId'])
			sid = f'se-att-{uuid.uuid4().hex}'
			if self.iframes.resolve_chain(tid):
				self._sessions[sid] = (self.driver.current_window_handle, tid)
			else:
				self._sessions[sid] = (tid, None)
			return {'sessionId': sid}

		if method == 'Target.detachFromTarget':
			self._sessions.pop(str(params.get('sessionId', '')), None)
			return {}

		if method == 'Runtime.evaluate':
			return self._runtime_evaluate(params, req)

		if method == 'Runtime.callFunctionOn':
			if self.pixel_mode:
				raise RuntimeError(f'Unsupported on Selenium in pixel mode: {method}')
			return self.dom.call_function_on(
				str(params['objectId']),
				str(params['functionDeclaration']),
				params.get('arguments'),
			)

		if method == 'Runtime.releaseObject':
			if self.pixel_mode:
				raise RuntimeError(f'Unsupported on Selenium in pixel mode: {method}')
			return self.dom.release_object(str(params.get('objectId', '')))

		if method == 'Accessibility.getFullAXTree':
			if self.pixel_mode:
				raise RuntimeError(f'Unsupported on Selenium in pixel mode: {method}')
			return self.dom.get_full_ax_tree()

		if method.startswith('DOM.'):
			if self.pixel_mode:
				raise RuntimeError(f'Unsupported on Selenium in pixel mode: {method}')
			return self._dispatch_dom_cdp(method, params)

		raise RuntimeError(f'Unsupported on Selenium: {method}')

	def _dispatch_dom_cdp(self, method: str, params: dict[str, Any]) -> Any:
		if method == 'DOM.getDocument':
			return {'root': {'nodeId': 0, 'backendNodeId': 0}}
		if method == 'DOM.querySelector':
			return self.dom.query_selector(str(params['selector']), all_=False)
		if method == 'DOM.querySelectorAll':
			return self.dom.query_selector(str(params['selector']), all_=True)
		if method == 'DOM.scrollIntoViewIfNeeded':
			return self.dom.scroll_into_view(int(params['backendNodeId']))
		if method == 'DOM.getBoxModel':
			return self.dom.get_box_model(int(params['backendNodeId']))
		if method == 'DOM.focus':
			return self.dom.focus(int(params['backendNodeId']))
		if method == 'DOM.describeNode':
			return self.dom.describe_node(params.get('backendNodeId'), params.get('nodeId'), params.get('objectId'))
		if method == 'DOM.resolveNode':
			return self.dom.resolve_node(params.get('backendNodeId'), params.get('nodeId'))
		if method == 'DOM.setFileInputFiles':
			return self.dom.set_file_input_files(
				params.get('files') or [],
				params.get('backendNodeId'),
				params.get('nodeId'),
				params.get('objectId'),
			)
		raise RuntimeError(f'Unsupported on Selenium: {method}')

	def _runtime_evaluate(self, params: dict[str, Any], req: dict[str, Any]) -> dict[str, Any]:
		expr = str(params.get('expression', ''))
		if self.pixel_mode:
			if expr.strip() == 'document.visibilityState':
				return {'result': {'type': 'string', 'value': 'visible'}}
			raise RuntimeError('Unsupported on Selenium in pixel mode: Runtime.evaluate is disabled (zero DOM access)')

		sid = req.get('session_id')
		target_id = self._sessions[sid][1] if sid in self._sessions else None
		frame_chain = self.iframes.resolve_chain(target_id)
		ctx = self.iframes.in_frame(frame_chain) if frame_chain else contextlib.nullcontext()
		with ctx:
			try:
				val = self.driver.execute_script('return eval(arguments[0]);', expr)
			except Exception as exc:
				msg = str(exc)
				lower = msg.lower()
				# Firefox reports 'SyntaxError: return not in function', Chrome 'SyntaxError: Illegal return statement'.
				if 'syntaxerror' in lower and ('illegal return' in lower or 'return not in function' in lower):
					try:
						val = self.driver.execute_script(f'return (function(){{\n{expr}\n}})();')
					except Exception as exc2:
						msg2 = str(exc2)
						return {
							'result': {'type': 'object', 'subtype': 'error', 'description': msg2},
							'exceptionDetails': {'text': msg2, 'exception': {'description': msg2}},
						}
				else:
					return {
						'result': {'type': 'object', 'subtype': 'error', 'description': msg},
						'exceptionDetails': {'text': msg, 'exception': {'description': msg}},
					}
			if val is None:
				return {'result': {'type': 'undefined'}}
			if isinstance(val, bool):
				type_name = 'boolean'
			elif isinstance(val, (int, float)):
				type_name = 'number'
			elif isinstance(val, str):
				type_name = 'string'
			else:
				type_name = 'object'
			return {'result': {'type': type_name, 'value': val}}

	def _get_user_agent(self) -> str:
		fallback = (
			'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)'
			if is_macos_driver(self.driver)
			else 'Mozilla/5.0 (X11; Linux x86_64)'
		)
		if self.pixel_mode:
			return fallback
		try:
			ua = self.driver.execute_script('return navigator.userAgent')
			return str(ua) if ua else fallback
		except Exception:
			return fallback

	def _update_saucelabs_job_status(self) -> None:
		if self.saucelabs_cfg is None or not getattr(self.driver, 'session_id', None):
			return
		from browser_use.selenium.saucelabs import parse_saucelabs_url

		_, _, url_region = parse_saucelabs_url(os.environ.get('SELENIUM_URL') or os.environ.get('SELENIUM_REMOTE_URL'))
		update_session_status(
			str(self.driver.session_id),
			passed=bool(self._job_passed),
			region=str(self.saucelabs_cfg.get('region') or url_region or 'us-west'),
			username=self.saucelabs_cfg.get('username'),
			access_key=self.saucelabs_cfg.get('access_key'),
		)


async def serve_daemon(daemon: SeleniumDaemon) -> None:
	"""Serve SeleniumDaemon over browser-harness IPC Protocol 2 until shutdown."""
	loop = asyncio.get_running_loop()
	stop_event = asyncio.Event()
	daemon._stop_event = stop_event

	async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
		try:
			try:
				line = await ipc.read_request(reader)
			except ipc.RequestTooLarge as e:
				writer.write((json.dumps({'error': str(e)}) + '\n').encode())
				await writer.drain()
				return
			if not line or not line.strip():
				return
			try:
				req = json.loads(line)
			except ValueError as e:
				writer.write((json.dumps({'error': f'Invalid JSON request: {e}'}) + '\n').encode())
				await writer.drain()
				return

			expected = ipc.expected_token()
			if expected and not hmac.compare_digest(str(req.get('token', '')), expected):
				writer.write((json.dumps({'error': 'unauthorized'}) + '\n').encode())
				await writer.drain()
				return

			try:
				if req.get('meta') == 'ping':
					resp = daemon._ping_response()
				else:
					resp = await loop.run_in_executor(daemon._executor, daemon.dispatch, req)
				writer.write((json.dumps(resp) + '\n').encode())
				await writer.drain()
			finally:
				if req.get('meta') == 'shutdown':
					stop_event.set()
		finally:
			writer.close()
			with contextlib.suppress(Exception):
				await writer.wait_closed()

	server_task = asyncio.create_task(ipc.serve(daemon.name, handler))
	try:
		await stop_event.wait()
	finally:
		server_task.cancel()
		with contextlib.suppress(asyncio.CancelledError):
			await server_task
		daemon._executor.shutdown(wait=False)
		ipc.cleanup_endpoint(daemon.name)


_SAUCELABS_KNOWN_KEYS = frozenset(
	{
		'region',
		'browser_version',
		'platform',
		'test_name',
		'username',
		'access_key',
		'prerun',
		'extension_path',
		'additional_capabilities',
		'firefox_preferences',
		'extended_debugging',
		'apply_default_firefox_prefs',
		'page_load_timeout',
		'script_timeout',
		'sauce_options',
		'session_id',
	}
)


def create_driver_from_config(cfg: dict[str, Any]) -> Any:
	"""Instantiate a Selenium WebDriver (SauceLabs, remote URL, or local) from daemon config."""
	browser = str(cfg.get('browser') or 'firefox')
	if cfg.get('saucelabs') is not None:
		sl = dict(cfg['saucelabs'])
		region = sl.get('region')
		if sl.get('session_id'):
			return connect_to_saucelabs_session(
				str(sl['session_id']),
				region=str(region or 'us-west'),
				username=sl.get('username'),
				access_key=sl.get('access_key'),
			)
		extra_sauce_options: dict[str, Any] = {k: v for k, v in sl.items() if k not in _SAUCELABS_KNOWN_KEYS}
		explicit_sauce_options = sl.get('sauce_options')
		if isinstance(explicit_sauce_options, dict):
			extra_sauce_options.update(explicit_sauce_options)
		session_kwargs: dict[str, Any] = {
			'browser': browser,
			'region': str(region) if region else None,
			'browser_version': str(sl.get('browser_version') or 'latest'),
			'platform': str(sl.get('platform') or 'Windows 11'),
			'test_name': str(sl.get('test_name') or 'browser-use-session'),
			'username': sl.get('username'),
			'access_key': sl.get('access_key'),
			'prerun': sl.get('prerun'),
			'extension_path': sl.get('extension_path'),
			'additional_capabilities': sl.get('additional_capabilities') or cfg.get('capabilities'),
			'firefox_preferences': sl.get('firefox_preferences') or cfg.get('firefox_preferences'),
			'extended_debugging': bool(sl.get('extended_debugging', False)),
			'apply_default_firefox_prefs': bool(sl.get('apply_default_firefox_prefs', False)),
			'sauce_options': extra_sauce_options or None,
		}
		if 'page_load_timeout' in sl:
			session_kwargs['page_load_timeout'] = sl['page_load_timeout']
		if 'script_timeout' in sl:
			session_kwargs['script_timeout'] = sl['script_timeout']
		return create_saucelabs_session(**session_kwargs)
	if cfg.get('remote_url'):
		return create_remote_driver(
			str(cfg['remote_url']),
			browser=browser,
			capabilities=cfg.get('capabilities'),
			firefox_preferences=cfg.get('firefox_preferences'),
		)
	return create_local_driver(
		browser=browser,
		headless=bool(cfg.get('headless', True)),
		firefox_preferences=cfg.get('firefox_preferences'),
		executable_path=cfg.get('executable_path'),
	)


def main() -> None:
	name = os.environ.get('BU_NAME') or 'default'
	cfg_path = os.environ.get('BU_SELENIUM_CONFIG')
	if not cfg_path:
		raise RuntimeError('BU_SELENIUM_CONFIG must point to a JSON config file.')
	with open(cfg_path, encoding='utf-8') as f:
		cfg = json.load(f)
	if os.environ.get('BU_SELENIUM_CLEANUP_CONFIG') == '1':
		with contextlib.suppress(OSError):
			os.unlink(cfg_path)

	driver = create_driver_from_config(cfg)
	daemon = SeleniumDaemon(
		driver,
		name=name,
		browser_name=str(cfg.get('browser') or 'firefox'),
		pixel_mode=bool(cfg.get('pixel_mode', False)),
		strict_clicks=bool(cfg.get('strict_clicks', False)),
		human_mouse=bool(cfg.get('human_mouse', False)),
		dpr_override=cfg.get('dpr'),
		saucelabs_cfg=cfg.get('saucelabs'),
	)
	try:
		asyncio.run(serve_daemon(daemon))
	finally:
		daemon._quit_driver()
		ipc.cleanup_endpoint(name)


if __name__ == '__main__':
	main()
