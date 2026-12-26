"""W3C WebDriver input, navigation, and DPR-calibrated screenshot actions for Selenium."""

from __future__ import annotations

import base64
import io
import math
import struct
from typing import Any

_PNG_SIGNATURE = b'\x89PNG\r\n\x1a\n'

NAMED_KEYS_LIST = (
	'Enter',
	'Tab',
	'Escape',
	'Backspace',
	'Delete',
	'Space',
	' ',
	'ArrowLeft',
	'ArrowUp',
	'ArrowRight',
	'ArrowDown',
	'Home',
	'End',
	'PageUp',
	'PageDown',
)


def png_dimensions(png_bytes: bytes) -> tuple[int, int]:
	"""Extract (width, height) from PNG bytes via IHDR header (bytes 16..24), with PIL fallback."""
	if len(png_bytes) >= 24 and png_bytes[:8] == _PNG_SIGNATURE and png_bytes[12:16] == b'IHDR':
		w, h = struct.unpack('>II', png_bytes[16:24])
		if w > 0 and h > 0:
			return int(w), int(h)
	from PIL import Image

	with Image.open(io.BytesIO(png_bytes)) as img:
		return int(img.width), int(img.height)


def compute_viewport(
	img_w: int,
	img_h: int,
	window_w: int | float | None,
	window_h: int | float | None,
	dpr_override: float | None = None,
) -> tuple[int, int, float]:
	"""Compute logical CSS viewport (width, height) and DPR from screenshot & window dimensions.

	Because WebDriver `get_screenshot_as_png()` captures the viewport (not browser chrome),
	`round(img_w / window_w)` accurately recovers the integer DPR (1x, 2x Retina, 3x) without
	executing any JavaScript in the page.
	"""
	if dpr_override is not None:
		dpr = float(dpr_override)
	elif window_w and window_w > 0 and img_w > 0:
		dpr = float(max(1, round(img_w / float(window_w))))
	else:
		dpr = 1.0
	return (max(1, round(img_w / dpr)), max(1, round(img_h / dpr)), dpr)


def norm_to_viewport(nx: float, ny: float, vp_w: float, vp_h: float) -> tuple[int, int]:
	"""Convert normalized coordinates (0..999) to viewport CSS pixel coordinates."""
	nx = max(0.0, min(999.0, float(nx)))
	ny = max(0.0, min(999.0, float(ny)))
	return (round(nx / 1000.0 * vp_w), round(ny / 1000.0 * vp_h))


def png_to_jpeg(png_bytes: bytes, quality: int = 75) -> bytes:
	"""Convert PNG bytes to JPEG, compositing transparency onto a white background."""
	from PIL import Image

	with Image.open(io.BytesIO(png_bytes)) as img:
		if img.mode in ('RGBA', 'LA', 'PA') or (img.mode == 'P' and 'transparency' in img.info):
			rgba = img.convert('RGBA')
			bg = Image.new('RGB', rgba.size, (255, 255, 255))
			bg.paste(rgba, mask=rgba.split()[3])
			rgb = bg
		elif img.mode != 'RGB':
			rgb = img.convert('RGB')
		else:
			rgb = img
		buf = io.BytesIO()
		rgb.save(buf, format='JPEG', quality=quality)
		return buf.getvalue()


def is_macos_driver(driver: Any) -> bool:
	"""Detect whether the Selenium driver targets macOS."""
	try:
		caps = getattr(driver, 'capabilities', None)
		if isinstance(caps, dict):
			platform = str(caps.get('platformName') or caps.get('platform') or '').lower()
			return 'mac' in platform or 'darwin' in platform
	except Exception:
		pass
	return False


class SeleniumActions:
	"""W3C WebDriver input, navigation, and screenshot actions for Pixel & DOM modes."""

	def __init__(
		self,
		driver: Any,
		*,
		pixel_mode: bool = False,
		human_mouse: bool = False,
		dpr_override: float | None = None,
	):
		self.driver = driver
		self.pixel_mode = bool(pixel_mode)
		self.human_mouse = bool(human_mouse)
		self.dpr_override = dpr_override
		self._viewport: tuple[int, int] | None = None
		self._dpr: float = 1.0
		self._pending_press: tuple[int, int, str, int] | None = None
		self._skip_char: str | None = None

	def _window_size(self) -> tuple[int | float | None, int | float | None]:
		for method in ('get_window_rect', 'get_window_size'):
			fn = getattr(self.driver, method, None)
			if fn is None:
				continue
			try:
				rect = fn()
				if isinstance(rect, dict) and rect.get('width') and rect.get('height'):
					return rect['width'], rect['height']
			except Exception:
				continue
		return None, None

	def _calibrate_viewport(self, img_w: int, img_h: int) -> tuple[int, int]:
		window_w, window_h = self._window_size()
		vp_w, vp_h, self._dpr = compute_viewport(img_w, img_h, window_w, window_h, self.dpr_override)
		self._viewport = (vp_w, vp_h)
		return self._viewport

	def capture_screenshot(self, fmt: str = 'jpeg', quality: int = 75) -> dict[str, Any]:
		"""Capture a screenshot via W3C WebDriver and calibrate CSS viewport dimensions without JS."""
		png_bytes: bytes = self.driver.get_screenshot_as_png()
		img_w, img_h = png_dimensions(png_bytes)
		vp_w, vp_h = self._calibrate_viewport(img_w, img_h)

		if fmt.lower() in ('jpeg', 'jpg'):
			image_bytes = png_to_jpeg(png_bytes, quality=quality)
		else:
			image_bytes = png_bytes

		return {
			'data': base64.b64encode(image_bytes).decode('ascii'),
			'width': vp_w,
			'height': vp_h,
			'dpr': self._dpr,
			'img_width': img_w,
			'img_height': img_h,
		}

	def viewport_size(self) -> tuple[int, int]:
		"""Return logical viewport CSS dimensions (width, height). Never calls execute_script in pixel_mode."""
		if self._viewport:
			return self._viewport
		if self.pixel_mode:
			# The outer window includes browser chrome even before the first agent screenshot.
			return self._calibrate_viewport(*png_dimensions(self.driver.get_screenshot_as_png()))
		else:
			try:
				result = self.driver.execute_script('return [window.innerWidth, window.innerHeight]')
				if result and len(result) >= 2 and result[0] and result[1]:
					self._viewport = (int(result[0]), int(result[1]))
					return self._viewport
			except Exception:
				pass
		w, h = self._window_size()
		return (int(w) if w else 1280, int(h) if h else 720)

	def norm_point(self, nx: float, ny: float) -> tuple[int, int]:
		"""Convert normalized 0..999 coordinates to viewport CSS pixels."""
		vp_w, vp_h = self.viewport_size()
		return norm_to_viewport(nx, ny, vp_w, vp_h)

	def _bezier_points(self, x1: int, y1: int, x2: int, y2: int, steps: int = 8) -> list[tuple[int, int]]:
		dx = x2 - x1
		dy = y2 - y1
		cx1 = x1 + dx * 0.3 + dy * 0.1
		cy1 = y1 + dy * 0.3 - dx * 0.1
		cx2 = x1 + dx * 0.7 - dy * 0.1
		cy2 = y1 + dy * 0.7 + dx * 0.1

		points: list[tuple[int, int]] = []
		for i in range(1, steps + 1):
			t = i / steps
			u = 1.0 - t
			bx = u**3 * x1 + 3 * u**2 * t * cx1 + 3 * u * t**2 * cx2 + t**3 * x2
			by = u**3 * y1 + 3 * u**2 * t * cy1 + 3 * u * t**2 * cy2 + t**3 * y2
			points.append((max(0, int(round(bx))), max(0, int(round(by)))))
		return points

	def _resolve_button(self, name: str | int) -> Any:
		from selenium.webdriver.common.actions.mouse_button import MouseButton

		if isinstance(name, int):
			return name
		lut = {
			'left': MouseButton.LEFT,
			'middle': MouseButton.MIDDLE,
			'right': MouseButton.RIGHT,
		}
		return lut.get(str(name).lower(), MouseButton.LEFT)

	def click(self, x: float, y: float, button: str = 'left', clicks: int = 1) -> None:
		"""Click at viewport CSS pixel coordinates (x, y) in one atomic W3C action sequence."""
		from selenium.webdriver.common.actions.action_builder import ActionBuilder

		px, py = int(round(x)), int(round(y))
		btn = self._resolve_button(button)
		ab = ActionBuilder(self.driver, duration=50)

		if self.human_mouse:
			vp_w, vp_h = self.viewport_size()
			for pt in self._bezier_points(vp_w // 2, vp_h // 2, px, py):
				ab.pointer_action.move_to_location(pt[0], pt[1])
		else:
			ab.pointer_action.move_to_location(px, py)

		for _ in range(max(1, int(clicks))):
			ab.pointer_action.pointer_down(button=btn)
			ab.pointer_action.pointer_up(button=btn)

		ab.perform()

	def hover(self, x: float, y: float) -> None:
		"""Move pointer to viewport CSS coordinates (x, y)."""
		from selenium.webdriver.common.actions.action_builder import ActionBuilder

		ab = ActionBuilder(self.driver, duration=50)
		ab.pointer_action.move_to_location(int(round(x)), int(round(y)))
		ab.perform()

	def drag(self, x1: float, y1: float, x2: float, y2: float, button: str = 'left') -> None:
		"""Drag from (x1, y1) to (x2, y2) in one atomic W3C action sequence."""
		from selenium.webdriver.common.actions.action_builder import ActionBuilder

		btn = self._resolve_button(button)
		ab = ActionBuilder(self.driver, duration=50)
		ab.pointer_action.move_to_location(int(round(x1)), int(round(y1)))
		ab.pointer_action.pointer_down(button=btn)
		ab.pointer_action.move_to_location(int(round(x2)), int(round(y2)))
		ab.pointer_action.pointer_up(button=btn)
		ab.perform()

	def scroll(self, x: float, y: float, dx: float = 0, dy: float = 600) -> None:
		"""Scroll at viewport coordinates (x, y), with Safari W3C wheel fallback."""
		from selenium.webdriver.common.actions.action_builder import ActionBuilder

		ix, iy, idx, idy = int(round(x)), int(round(y)), int(round(dx)), int(round(dy))
		try:
			ab = ActionBuilder(self.driver, duration=50)
			ab.wheel_action.scroll(x=ix, y=iy, delta_x=idx, delta_y=idy, duration=0, origin='viewport')
			ab.perform()
			return
		except Exception:
			pass

		if self.pixel_mode:
			from selenium.webdriver.common.keys import Keys

			ab = ActionBuilder(self.driver, duration=50)
			if idy != 0:
				if abs(idy) < 250:
					key = Keys.ARROW_DOWN if idy > 0 else Keys.ARROW_UP
				else:
					key = Keys.PAGE_DOWN if idy > 0 else Keys.PAGE_UP
				ab.key_action.send_keys(key)
			elif idx != 0:
				key = Keys.ARROW_RIGHT if idx > 0 else Keys.ARROW_LEFT
				ab.key_action.send_keys(key)
			ab.perform()
		else:
			self.driver.execute_script('window.scrollBy(arguments[0], arguments[1])', idx, idy)

	def mouse_event(
		self,
		event_type: str,
		x: float = 0,
		y: float = 0,
		button: str = 'left',
		click_count: int = 1,
		delta_x: float = 0,
		delta_y: float = 0,
	) -> None:
		"""Translate CDP Input.dispatchMouseEvent into atomic W3C WebDriver actions."""
		ix, iy = int(round(x)), int(round(y))
		if event_type == 'mousePressed':
			self._pending_press = (ix, iy, button, max(1, int(click_count or 1)))
		elif event_type == 'mouseMoved':
			if self._pending_press is None:
				self.hover(ix, iy)
		elif event_type == 'mouseReleased':
			pending = self._pending_press
			self._pending_press = None
			if pending is not None:
				px, py, btn, cc = pending
				if math.hypot(ix - px, iy - py) > 4:
					self.drag(px, py, ix, iy, button=btn)
				else:
					self.click(ix, iy, button=btn, clicks=cc)
		elif event_type == 'mouseWheel':
			self.scroll(ix, iy, dx=delta_x, dy=delta_y)

	def insert_text(self, text: str) -> None:
		"""Type text into the focused element via W3C key actions, splitting newlines into Enter."""
		if not text:
			return
		from selenium.webdriver.common.actions.action_builder import ActionBuilder
		from selenium.webdriver.common.keys import Keys

		parts = text.replace('\r\n', '\n').split('\n')
		ab = ActionBuilder(self.driver, duration=20)
		for i, part in enumerate(parts):
			if part:
				ab.key_action.send_keys(part)
			if i < len(parts) - 1:
				ab.key_action.send_keys(Keys.ENTER)
		ab.perform()

	def select_all(self) -> None:
		"""Select all text in the focused element (Cmd+A on macOS, Ctrl+A elsewhere)."""
		from selenium.webdriver.common.actions.action_builder import ActionBuilder
		from selenium.webdriver.common.keys import Keys

		mod = Keys.COMMAND if is_macos_driver(self.driver) else Keys.CONTROL
		ab = ActionBuilder(self.driver, duration=20)
		ab.key_action.key_down(mod)
		ab.key_action.send_keys('a')
		ab.key_action.key_up(mod)
		ab.perform()

	def press_key(self, key: str, modifiers: int = 0) -> None:
		"""Press a named or literal key, holding modifier bitmask (1=Alt, 2=Ctrl, 4=Meta, 8=Shift)."""
		from selenium.webdriver.common.actions.action_builder import ActionBuilder
		from selenium.webdriver.common.keys import Keys

		key_map: dict[str, str] = {
			'Enter': Keys.ENTER,
			'Tab': Keys.TAB,
			'Escape': Keys.ESCAPE,
			'Backspace': Keys.BACKSPACE,
			'Delete': Keys.DELETE,
			'Space': Keys.SPACE,
			' ': Keys.SPACE,
			'ArrowLeft': Keys.ARROW_LEFT,
			'ArrowUp': Keys.ARROW_UP,
			'ArrowRight': Keys.ARROW_RIGHT,
			'ArrowDown': Keys.ARROW_DOWN,
			'Home': Keys.HOME,
			'End': Keys.END,
			'PageUp': Keys.PAGE_UP,
			'PageDown': Keys.PAGE_DOWN,
		}
		mod_map: list[tuple[int, str]] = [
			(1, Keys.ALT),
			(2, Keys.CONTROL),
			(4, Keys.COMMAND),
			(8, Keys.SHIFT),
		]
		resolved_key = key_map.get(key, key)
		if not resolved_key:
			return

		ab = ActionBuilder(self.driver, duration=20)
		held_mods: list[str] = []
		for bit, mod_key in mod_map:
			if modifiers & bit:
				ab.key_action.key_down(mod_key)
				held_mods.append(mod_key)
		ab.key_action.send_keys(resolved_key)
		for mod_key in reversed(held_mods):
			ab.key_action.key_up(mod_key)
		ab.perform()

	def key_event(
		self,
		event_type: str,
		key: str = '',
		code: str = '',
		text: str = '',
		modifiers: int = 0,
		commands: list[Any] | None = None,
	) -> None:
		"""Translate CDP Input.dispatchKeyEvent into W3C keyboard actions without duplicate typing."""
		if commands:
			for cmd in commands:
				if str(cmd).lower() == 'selectall':
					self.select_all()
					self._skip_char = 'a'
					return

		if event_type in ('keyDown', 'rawKeyDown'):
			if key in NAMED_KEYS_LIST or (modifiers & 7):
				self.press_key(key, modifiers)
				# A raw keydown can omit the text sent by the following char event.
				self._skip_char = text or {'Enter': '\r', 'Tab': '\t', 'Space': ' '}.get(key, key)
				return
			if text:
				self.insert_text(text)
				self._skip_char = text
				return
			self._skip_char = None
		elif event_type == 'char':
			if text and text != self._skip_char:
				self.insert_text(text)
			self._skip_char = None
		elif event_type == 'keyUp':
			self._skip_char = None

	def navigate(self, url: str) -> None:
		"""Navigate the browser to url."""
		self.driver.get(url)

	def reload(self) -> None:
		"""Reload the current page."""
		self.driver.refresh()

	def go_back(self) -> None:
		"""Navigate back in browser history."""
		self.driver.back()

	def go_forward(self) -> None:
		"""Navigate forward in browser history."""
		self.driver.forward()
