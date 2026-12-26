"""Pixel-only (zero DOM) REPL namespace and auto-screenshot state tracker."""

from __future__ import annotations

import base64
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from browser_use.selenium.actions import norm_to_viewport


class PixelState:
	"""Tracks whether a cell mutated the page and whether a screenshot was captured afterward."""

	def __init__(self) -> None:
		self.acted: bool = False
		self.shot_taken: bool = False

	def reset_cell(self) -> None:
		self.acted = False
		self.shot_taken = False

	def mark_acted(self) -> None:
		self.acted = True
		self.shot_taken = False

	def mark_shot(self) -> None:
		self.shot_taken = True


def build_pixel_namespace(
	*,
	backend: str,
	ipc_send: Callable[..., Any],
	cdp: Callable[..., Any],
	raw_cdp: Callable[..., Any],
	helpers: Any,
	shots: Path,
	add_image: Callable[[bytes, str], bool],
	checkpoint: Callable[..., Any],
	show_image: Callable[..., Any],
	type_secret_pixel: Callable[..., Any],
	secret_names: Callable[..., Any],
	check_url: Callable[[Any], None],
) -> tuple[dict[str, Any], PixelState]:
	"""Build the restricted pixel-only REPL namespace (no js, cdp, bu, or DOM helpers)."""
	state = PixelState()
	shots.mkdir(parents=True, exist_ok=True)
	viewport: list[int | None] = [None, None]

	def _ensure_viewport() -> tuple[int, int]:
		if viewport[0] and viewport[1]:
			return viewport[0], viewport[1]
		if backend == 'selenium':
			try:
				r = ipc_send({'meta': 'pixel_viewport'}, response_timeout=15.0)
				viewport[0], viewport[1] = int(r['width']), int(r['height'])
				return viewport[0], viewport[1]
			except Exception:
				return 1280, 720
		try:
			metrics = raw_cdp('Page.getLayoutMetrics')
			css = metrics.get('cssVisualViewport') or metrics.get('layoutViewport') or {}
			viewport[0] = int(css.get('clientWidth') or 1440)
			viewport[1] = int(css.get('clientHeight') or 900)
			return viewport[0], viewport[1]
		except Exception:
			return 1440, 900

	def _scale(x: float, y: float) -> tuple[int, int]:
		vw, vh = _ensure_viewport()
		return norm_to_viewport(x, y, vw, vh)

	def _cdp_click(px: int, py: int, button: str = 'left', clicks: int = 1) -> None:
		for i in range(max(1, int(clicks))):
			cdp('Input.dispatchMouseEvent', type='mousePressed', x=px, y=py, button=button, clickCount=i + 1)
			cdp('Input.dispatchMouseEvent', type='mouseReleased', x=px, y=py, button=button, clickCount=i + 1)

	def screenshot() -> str:
		"""Capture the current viewport as JPEG and show it to the model. Returns the file path."""
		shots.mkdir(parents=True, exist_ok=True)
		if backend == 'selenium':
			r = ipc_send({'meta': 'pixel_screenshot', 'format': 'jpeg', 'quality': 75}, response_timeout=60.0)
			if r.get('width') and r.get('height'):
				viewport[0], viewport[1] = int(r['width']), int(r['height'])
			data = base64.b64decode(r['data'])
		else:
			r = raw_cdp('Page.captureScreenshot', format='jpeg', quality=75, _response_timeout=60.0)
			data = base64.b64decode(r['data'])
		path = shots / f'{len(list(shots.iterdir())):04d}.jpg'
		path.write_bytes(data)
		add_image(data, 'image/jpeg')
		state.mark_shot()
		return str(path)

	def click(x: float, y: float, button: str = 'left', clicks: int = 1) -> None:
		"""Click normalized 0-999 coordinates (x, y)."""
		state.mark_acted()
		if backend == 'selenium':
			ipc_send({'meta': 'pixel_click', 'x': x, 'y': y, 'button': button, 'clicks': clicks}, response_timeout=30.0)
		else:
			px, py = _scale(x, y)
			_cdp_click(px, py, button=button, clicks=clicks)

	def type_at(x: float, y: float, text: str, submit: bool = False, clear: bool = False) -> None:
		"""Click normalized 0-999 coordinates (x, y) to focus, optionally clear, type text, optionally submit."""
		state.mark_acted()
		if backend == 'selenium':
			ipc_send(
				{
					'meta': 'pixel_type',
					'x': x,
					'y': y,
					'text': str(text),
					'submit': bool(submit),
					'clear': bool(clear),
				},
				response_timeout=30.0,
			)
		else:
			px, py = _scale(x, y)
			_cdp_click(px, py)
			if clear:
				a = {'key': 'a', 'code': 'KeyA', 'windowsVirtualKeyCode': 65, 'modifiers': 2}
				cdp('Input.dispatchKeyEvent', type='rawKeyDown', **a, commands=['selectAll'])
				cdp('Input.dispatchKeyEvent', type='keyUp', **a)
				helpers.press_key('Backspace')
			cdp('Input.insertText', text=str(text))
			if submit:
				helpers.press_key('Enter')

	def hover(x: float, y: float) -> None:
		"""Move pointer to normalized 0-999 coordinates (x, y)."""
		state.mark_acted()
		if backend == 'selenium':
			ipc_send({'meta': 'pixel_hover', 'x': x, 'y': y}, response_timeout=30.0)
		else:
			px, py = _scale(x, y)
			cdp('Input.dispatchMouseEvent', type='mouseMoved', x=px, y=py)

	def drag(x1: float, y1: float, x2: float, y2: float, button: str = 'left') -> None:
		"""Drag from normalized (x1, y1) to (x2, y2)."""
		state.mark_acted()
		if backend == 'selenium':
			ipc_send({'meta': 'pixel_drag', 'x1': x1, 'y1': y1, 'x2': x2, 'y2': y2, 'button': button}, response_timeout=30.0)
		else:
			sx, sy = _scale(x1, y1)
			ex, ey = _scale(x2, y2)
			cdp('Input.dispatchMouseEvent', type='mousePressed', x=sx, y=sy, button=button, clickCount=1)
			cdp('Input.dispatchMouseEvent', type='mouseMoved', x=ex, y=ey, button=button)
			cdp('Input.dispatchMouseEvent', type='mouseReleased', x=ex, y=ey, button=button, clickCount=1)

	def scroll(
		x: float = 500,
		y: float = 500,
		dy: float | None = None,
		dx: float = 0,
		*,
		down: bool | None = None,
		pages: float | None = None,
	) -> None:
		"""Scroll at normalized (x, y). Default to a small step unless given CSS pixels or viewport pages."""
		state.mark_acted()
		if pages is not None:
			_, height = _ensure_viewport()
			dy = round(float(pages) * height)
		elif dy is None:
			# Keep nearby items visible between screenshots, even in a short menu.
			dy = 0 if dx else min(120, max(1, round(_ensure_viewport()[1] * 0.2)))
		if down is not None:
			dy = abs(dy) if down else -abs(dy)
		if backend == 'selenium':
			ipc_send({'meta': 'pixel_scroll', 'x': x, 'y': y, 'dx': dx, 'dy': dy}, response_timeout=30.0)
		else:
			px, py = _scale(x, y)
			cdp('Input.dispatchMouseEvent', type='mouseWheel', x=px, y=py, deltaX=dx, deltaY=dy)

	def press_key(key: str, modifiers: int = 0) -> None:
		"""Press a named or single key (modifiers: 1=Alt, 2=Ctrl, 4=Meta, 8=Shift)."""
		state.mark_acted()
		helpers.press_key(key, modifiers=modifiers)

	def type_text(text: str) -> None:
		"""Type text into the currently focused element."""
		state.mark_acted()
		cdp('Input.insertText', text=str(text))

	def click_at_xy(x: float, y: float, button: str = 'left', clicks: int = 1) -> None:
		"""Click at viewport CSS pixel coordinates (x, y)."""
		state.mark_acted()
		helpers.click_at_xy(x, y, button=button, clicks=clicks)

	def goto_url(url: str) -> dict[str, Any]:
		"""Navigate the current tab to url."""
		check_url(url)
		state.mark_acted()
		return cdp('Page.navigate', url=url)

	def go_back() -> None:
		"""Navigate back in browser history."""
		state.mark_acted()
		if backend == 'selenium':
			ipc_send({'meta': 'pixel_back'}, response_timeout=30.0)
		else:
			hist = cdp('Page.getNavigationHistory')
			idx = hist.get('currentIndex', 0)
			if idx > 0:
				cdp('Page.navigateToHistoryEntry', entryId=hist['entries'][idx - 1]['id'])

	def go_forward() -> None:
		"""Navigate forward in browser history."""
		state.mark_acted()
		if backend == 'selenium':
			ipc_send({'meta': 'pixel_forward'}, response_timeout=30.0)
		else:
			hist = cdp('Page.getNavigationHistory')
			idx = hist.get('currentIndex', 0)
			entries = hist.get('entries') or []
			if idx + 1 < len(entries):
				cdp('Page.navigateToHistoryEntry', entryId=entries[idx + 1]['id'])

	def refresh() -> None:
		"""Reload the current page."""
		state.mark_acted()
		if backend == 'selenium':
			ipc_send({'meta': 'pixel_reload'}, response_timeout=30.0)
		else:
			cdp('Page.reload')

	def wait(seconds: float = 1.0) -> None:
		"""Sleep for seconds."""
		time.sleep(float(seconds))

	def new_tab(url: str = 'about:blank') -> str:
		"""Open a new tab and optionally navigate to url."""
		check_url(url)
		state.mark_acted()
		return helpers.new_tab(url)

	def list_tabs() -> list[dict[str, Any]]:
		"""List open browser tabs."""
		return helpers.list_tabs()

	def current_tab() -> dict[str, Any]:
		"""Return metadata for the current tab."""
		return helpers.current_tab()

	def switch_tab(target: Any) -> Any:
		"""Switch to another tab by target ID or tab dict."""
		state.mark_acted()
		return helpers.switch_tab(target)

	def close_tab(target: Any = None) -> Any:
		"""Close a tab (current tab by default)."""
		state.mark_acted()
		return helpers.close_tab(target)

	ns: dict[str, Any] = {
		'screenshot': screenshot,
		'click': click,
		'type_at': type_at,
		'hover': hover,
		'drag': drag,
		'scroll': scroll,
		'press_key': press_key,
		'type_text': type_text,
		'click_at_xy': click_at_xy,
		'goto_url': goto_url,
		'go_back': go_back,
		'go_forward': go_forward,
		'refresh': refresh,
		'wait': wait,
		'new_tab': new_tab,
		'list_tabs': list_tabs,
		'current_tab': current_tab,
		'switch_tab': switch_tab,
		'close_tab': close_tab,
		'checkpoint': checkpoint,
		'show_image': show_image,
		'type_secret': type_secret_pixel,
		'secret_names': secret_names,
	}
	return ns, state
