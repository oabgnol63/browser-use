"""Daemon-side DOM engine backed by dom_tree_js/index.js and Selenium WebDriver."""

from __future__ import annotations

import os
import re
import time
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


@dataclass
class ElementEntry:
	"""A registered DOM element reachable by integer backendNodeId."""

	id: int
	xpath: str
	frame_chain: tuple[int, ...]
	tag: str
	role: str
	name: str
	value: str
	rect: dict[str, float]
	attributes: dict[str, str]
	options: list[str] = field(default_factory=list)
	states: list[str] = field(default_factory=list)
	is_interactive: bool = False


_HEADING_TAGS: frozenset[str] = frozenset({'h1', 'h2', 'h3', 'h4', 'h5', 'h6'})

_INPUT_TYPE_ROLE_MAP: dict[str, str] = {
	'checkbox': 'checkbox',
	'radio': 'radio',
	'file': 'file',
	'submit': 'button',
	'button': 'button',
	'reset': 'button',
	'image': 'button',
	'range': 'slider',
	'search': 'searchbox',
	'email': 'textbox',
	'url': 'textbox',
	'tel': 'textbox',
	'number': 'spinbutton',
	'date': 'textbox',
	'datetime-local': 'textbox',
	'time': 'textbox',
	'month': 'textbox',
	'week': 'textbox',
	'color': 'textbox',
	'password': 'textbox',
	'text': 'textbox',
}

_TAG_ROLE_MAP: dict[str, str] = {
	'a': 'link',
	'button': 'button',
	'select': 'select',
	'textarea': 'textbox',
	'summary': 'button',
	'option': 'option',
}

_MAX_SELECT_OPTIONS = 60
_SHOWN_SELECT_OPTIONS = 40  # Amazon's category <select> has ~30 entries; 5 hid the one the task needed
_XPATH_FOR_ELEMENT_JS = """
const el = arguments[0];
if (!el) return {tag: '', xpath: '', attrs: {}, text: '', rect: {x: 0, y: 0, width: 0, height: 0}};
function getXPath(e) {
	if (e.id && !e.id.includes('"')) return '//*[@id="' + e.id + '"]';
	if (e.id && !e.id.includes("'")) return "//*[@id='" + e.id + "']";
	const parts = [];
	let cur = e;
	while (cur && cur.nodeType === 1) {
		let idx = 1;
		let same = false;
		const t = cur.tagName.toLowerCase();
		for (let s = cur.previousSibling; s; s = s.previousSibling) {
			if (s.nodeType === 1 && s.tagName.toLowerCase() === t) { idx++; same = true; }
		}
		for (let s = cur.nextSibling; s && !same; s = s.nextSibling) {
			if (s.nodeType === 1 && s.tagName.toLowerCase() === t) same = true;
		}
		parts.unshift(same ? t + '[' + idx + ']' : t);
		cur = cur.parentNode;
	}
	return '/' + parts.join('/');
}
const attrs = {};
for (const a of (el.attributes || [])) attrs[a.name] = a.value;
const r = el.getBoundingClientRect();
return {
	tag: (el.tagName || '').toLowerCase(),
	xpath: getXPath(el),
	attrs,
	text: (el.innerText || el.textContent || '').trim().slice(0, 150),
	value: el.value !== undefined ? String(el.value) : '',
	rect: {x: r.left, y: r.top, width: r.width, height: r.height},
};
"""


def _norm(text: Any) -> str:
	if text is None:
		return ''
	return re.sub(r'[ \t\n\r\f]+', ' ', str(text)).strip()


def _clip(text: str, limit: int) -> str:
	return f'{text[:limit]}…' if len(text) > limit else text


def _xpath_for_id(id_val: str) -> str:
	if '"' not in id_val:
		return f'//*[@id="{id_val}"]'
	if "'" not in id_val:
		return f"//*[@id='{id_val}']"
	return '//*[@id=concat(' + ", '\"', ".join(f'"{p}"' for p in id_val.split('"')) + ')]'


class DomEngine:
	"""Daemon-side DOM engine powering bu.state()/bu.click()/bu.type() and Tier-1/2 CDP DOM calls."""

	def __init__(
		self,
		driver: Any,
		iframe_handler: Any = None,
		actions: Any = None,
		strict_clicks: bool = False,
	) -> None:
		self._driver = driver
		self._iframe_handler = iframe_handler
		self._actions = actions
		self._strict_clicks = bool(strict_clicks)
		self._js_code = self._load_js()
		self._registry: dict[int, ElementEntry] = {}
		self._objects: dict[str, int] = {}
		self._next_id: int = 1
		self._key_map: dict[tuple[tuple[int, ...], str], int] = {}
		self._last_ids: set[int] = set()
		self._current_ids: set[int] = set()
		self._frame_offsets: dict[tuple[int, ...], tuple[float, float]] = {}

	def _load_js(self) -> str:
		js_path = Path(__file__).resolve().parent / 'dom_tree_js' / 'index.js'
		raw = js_path.read_text(encoding='utf-8-sig').strip()
		if raw.endswith(';'):
			raw = raw[:-1]
		return raw

	def _default_options(self) -> dict[str, Any]:
		options: dict[str, Any] = {
			'doHighlightElements': False,
			'compactMode': False,
			'viewportExpansion': 500,
			'includeCrossOriginIframes': True,
		}
		if self._iframe_handler is not None:
			options['maxIframes'] = 0
		return options

	def _run_index_js(self) -> dict[str, Any]:
		result = self._driver.execute_script(
			f'return ({self._js_code})(arguments[0]);',
			self._default_options(),
		)
		if isinstance(result, dict):
			return result
		return {'map': {}, 'rootId': None, 'iframeNodes': []}

	@staticmethod
	def _node_lookup(node_map: dict[Any, Any], node_id: Any) -> dict[str, Any] | None:
		if node_id is None:
			return None
		node = node_map.get(node_id)
		if node is None:
			node = node_map.get(str(node_id))
		return node if isinstance(node, dict) else None

	def _compute_role(self, node: dict[str, Any]) -> str:
		attrs = node.get('attributes') or {}
		aria_role = node.get('role') or attrs.get('role') or ''
		if aria_role:
			return str(aria_role).lower().strip()
		tag = (node.get('tagName') or '').lower()
		if tag == 'input':
			input_type = str(attrs.get('type') or 'text').lower()
			return _INPUT_TYPE_ROLE_MAP.get(input_type, 'textbox')
		if tag in _TAG_ROLE_MAP:
			return _TAG_ROLE_MAP[tag]
		if tag in _HEADING_TAGS:
			return 'heading'
		return tag or 'generic'

	def _compute_name(self, node: dict[str, Any]) -> str:
		attrs = node.get('attributes') or {}
		for candidate in (
			node.get('ariaLabel'),
			attrs.get('aria-label'),
			node.get('text'),
			attrs.get('placeholder'),
			node.get('title'),
			attrs.get('title'),
			attrs.get('name'),
			attrs.get('id'),
		):
			cleaned = _norm(candidate)
			if cleaned:
				return _clip(cleaned, 150)
		return ''

	def _compute_value(self, node: dict[str, Any], tag: str) -> str:
		attrs = node.get('attributes') or {}
		for candidate in (attrs.get('value'), attrs.get('aria-valuenow')):
			if candidate is not None and str(candidate) != '':
				return _clip(_norm(candidate), 100)
		if tag == 'textarea':
			txt = _norm(node.get('text'))
			if txt:
				return _clip(txt, 100)
		return ''

	def _compute_states(self, node: dict[str, Any]) -> list[str]:
		states: list[str] = []
		attrs = node.get('attributes') or {}
		if 'disabled' in attrs or str(attrs.get('aria-disabled', '')).lower() == 'true':
			states.append('disabled')
		if 'checked' in attrs or str(attrs.get('aria-checked', '')).lower() == 'true':
			states.append('checked')
		elif str(attrs.get('aria-checked', '')).lower() == 'false':
			states.append('unchecked')
		if 'selected' in attrs or str(attrs.get('aria-selected', '')).lower() == 'true':
			states.append('selected')
		expanded = str(attrs.get('aria-expanded', '')).lower()
		if expanded == 'true':
			states.append('expanded')
		elif expanded == 'false':
			states.append('collapsed')
		if 'readonly' in attrs:
			states.append('readonly')
		return states

	def _collect_select_options(self, node: dict[str, Any], node_map: dict[Any, Any]) -> list[str]:
		if (node.get('tagName') or '').lower() != 'select':
			return []
		# Preferred source: labels attached to the <select> node by dom_tree_js.
		# Child <option> nodes are zero-height/invisible and may be pruned or
		# deduped away, which previously dropped options from long lists.
		raw_options = node.get('selectOptions')
		if isinstance(raw_options, list):
			labels = [_clip(_norm(opt), 80) for opt in raw_options if isinstance(opt, str) and _norm(opt)]
			if labels:
				return labels[:_MAX_SELECT_OPTIONS]

		options: list[str] = []

		def gather(children: list[Any]) -> None:
			for cid in children:
				child = self._node_lookup(node_map, cid)
				if not child:
					continue
				ctag = (child.get('tagName') or '').lower()
				if ctag == 'option':
					label = _norm(child.get('text') or (child.get('attributes') or {}).get('value'))
					if not label:
						parts = []
						for gcid in child.get('children') or []:
							gc = self._node_lookup(node_map, gcid)
							if gc and gc.get('type') == 'TEXT_NODE':
								parts.append(_norm(gc.get('text')))
						label = _norm(' '.join(parts))
					if label:
						options.append(_clip(label, 80))
				elif ctag == 'optgroup':
					gather(child.get('children') or [])

		gather(node.get('children') or [])
		return options

	def _register_node(
		self,
		node: dict[str, Any],
		node_map: dict[Any, Any],
		frame_chain: tuple[int, ...],
		offset_x: float = 0.0,
		offset_y: float = 0.0,
	) -> ElementEntry:
		tag = (node.get('tagName') or '').lower()
		xpath = str(node.get('xpath') or '')
		attrs = {str(k): str(v) for k, v in (node.get('attributes') or {}).items()}
		if not xpath and attrs.get('id'):
			xpath = _xpath_for_id(attrs['id'])

		key = (frame_chain, xpath) if xpath else None
		if key is not None and key in self._key_map:
			eid = self._key_map[key]
		else:
			eid = self._next_id
			self._next_id += 1
			if key is not None:
				self._key_map[key] = eid

		vp = node.get('viewport') or {}
		x = float(vp.get('x', 0)) + offset_x
		y = float(vp.get('y', 0)) + offset_y
		w = float(vp.get('width', 0))
		h = float(vp.get('height', 0))

		entry = ElementEntry(
			id=eid,
			xpath=xpath,
			frame_chain=frame_chain,
			tag=tag,
			role=self._compute_role(node),
			name=self._compute_name(node),
			value=self._compute_value(node, tag),
			rect={'x': x, 'y': y, 'width': w, 'height': h},
			attributes=attrs,
			options=self._collect_select_options(node, node_map),
			states=self._compute_states(node),
			is_interactive=bool(node.get('isInteractive')),
		)
		self._registry[eid] = entry
		self._objects[f'se-obj-{eid}'] = eid
		self._current_ids.add(eid)
		return entry

	def _register_webelement(self, element: Any, frame_chain: tuple[int, ...] = ()) -> int:
		info = self._driver.execute_script(_XPATH_FOR_ELEMENT_JS, element) or {}
		tag = str(info.get('tag') or '').lower()
		xpath = str(info.get('xpath') or '')
		attrs = {str(k): str(v) for k, v in (info.get('attrs') or {}).items()}
		rect = info.get('rect') or {'x': 0.0, 'y': 0.0, 'width': 0.0, 'height': 0.0}
		ox, oy = self._frame_offsets.get(frame_chain, (0.0, 0.0))

		key = (frame_chain, xpath) if xpath else None
		if key is not None and key in self._key_map:
			eid = self._key_map[key]
		else:
			eid = self._next_id
			self._next_id += 1
			if key is not None:
				self._key_map[key] = eid

		entry = ElementEntry(
			id=eid,
			xpath=xpath,
			frame_chain=frame_chain,
			tag=tag,
			role=self._compute_role({'tagName': tag, 'attributes': attrs}),
			name=_clip(_norm(attrs.get('aria-label') or info.get('text') or attrs.get('name') or attrs.get('id')), 150),
			value=_clip(_norm(info.get('value') or attrs.get('value')), 100),
			rect={
				'x': float(rect.get('x', 0)) + ox,
				'y': float(rect.get('y', 0)) + oy,
				'width': float(rect.get('width', 0)),
				'height': float(rect.get('height', 0)),
			},
			attributes=attrs,
			is_interactive=True,
		)
		self._registry[eid] = entry
		self._objects[f'se-obj-{eid}'] = eid
		return eid

	def _walk_nodemap(
		self,
		data: dict[str, Any],
		frame_chain: tuple[int, ...],
		offset_x: float = 0.0,
		offset_y: float = 0.0,
	) -> list[str]:
		node_map = data.get('map') or {}
		root_id = data.get('rootId')
		if not node_map or root_id is None:
			return []

		lines: list[str] = []
		text_buf: list[str] = []
		visited: set[Any] = set()

		def flush_text() -> None:
			if text_buf:
				combined = _norm(' '.join(text_buf))
				if combined:
					lines.append(combined)
				text_buf.clear()

		def walk(nid: Any, inside_lower: str) -> None:
			if nid in visited:
				return
			visited.add(nid)
			node = self._node_lookup(node_map, nid)
			if not node:
				return

			if node.get('type') == 'TEXT_NODE':
				if node.get('isVisible', True):
					txt = _norm(node.get('text'))
					if txt and txt.lower() not in inside_lower:
						text_buf.append(txt)
				return

			tag = (node.get('tagName') or '').lower()
			attrs = node.get('attributes') or {}
			children = node.get('children') or []

			if tag in _HEADING_TAGS and node.get('isVisible', True):
				heading = _norm(node.get('text'))
				if not heading:
					parts = [
						_norm(c.get('text'))
						for cid in children
						if (c := self._node_lookup(node_map, cid)) and c.get('type') == 'TEXT_NODE'
					]
					heading = _norm(' '.join(parts))
				if heading:
					flush_text()
					lines.append(f'## {_clip(heading, 150)}')
					for cid in children:
						walk(cid, heading.lower())
					return

			hl_index = node.get('highlightIndex')
			is_file = tag == 'input' and str(attrs.get('type', '')).lower() == 'file'
			is_control = (hl_index is not None and isinstance(hl_index, int) and hl_index >= 0) or is_file

			if is_control:
				flush_text()
				entry = self._register_node(node, node_map, frame_chain, offset_x, offset_y)
				if lines and entry.name and lines[-1].lower() == entry.name.lower():
					lines.pop()
				star = '*' if self._last_ids and entry.id not in self._last_ids else ''
				more = (
					f' | … {len(entry.options) - _SHOWN_SELECT_OPTIONS} more'
					if len(entry.options) > _SHOWN_SELECT_OPTIONS
					else ''
				)
				opts = f'  options: {" | ".join(entry.options[:_SHOWN_SELECT_OPTIONS])}{more}' if entry.options else ''
				hidden_tag = ' (hidden)' if is_file and not node.get('isVisible', True) else ''
				line = (
					f'{star}[{entry.id}] {entry.role}'
					+ (f' "{entry.name}"' if entry.name else '')
					+ (f' = "{entry.value}"' if entry.value else '')
					+ (' ' + ' '.join(entry.states) if entry.states else '')
					+ hidden_tag
					+ opts
				)
				lines.append(line)
				if tag == 'select':
					return
				next_inside = f'{inside_lower} {entry.name.lower()} {entry.value.lower()}'
				for cid in children:
					walk(cid, next_inside)
				flush_text()
				return

			for cid in children:
				walk(cid, inside_lower)
			if tag in ('p', 'li', 'tr', 'div', 'section', 'article'):
				flush_text()

		walk(root_id, '')
		flush_text()

		# Also include same-origin iframe subtrees already attached in data['iframeNodes']
		# (only when iframes are not handled natively by the daemon-side iframe handler)
		if self._iframe_handler is None:
			for iframe_node in data.get('iframeNodes') or []:
				if not isinstance(iframe_node, dict):
					continue
				if (iframe_node.get('attributes') or {}).get('data-iframe-type') == 'same-origin':
					start_len = len(lines)
					for cid in iframe_node.get('children') or []:
						walk(cid, '')
					flush_text()
					if len(lines) > start_len:
						src = (iframe_node.get('attributes') or {}).get('src') or 'same-origin'
						lines.insert(start_len, f'--- frame {src} ---')

		return lines

	def dom_state(self, max_chars: int = 3000) -> dict[str, Any]:
		"""Extract page state across main frame and same-origin and cross-origin iframes in 1.0 ultrafast format."""
		self._current_ids = set()
		self._frame_offsets = {(): (0.0, 0.0)}
		all_lines: list[str] = []

		main_data = self._run_index_js()
		all_lines.extend(self._walk_nodemap(main_data, frame_chain=()))

		if self._iframe_handler is not None:
			try:
				frames = self._iframe_handler.list_frames()
			except Exception:
				frames = []
			for frame in frames:
				self._frame_offsets[frame.frame_chain] = (frame.offset_x, frame.offset_y)
				try:
					with self._iframe_handler.in_frame(frame.frame_chain):
						frame_data = self._run_index_js()
						frame_lines = self._walk_nodemap(
							frame_data,
							frame_chain=frame.frame_chain,
							offset_x=frame.offset_x,
							offset_y=frame.offset_y,
						)
						if frame_lines:
							all_lines.append(f'--- frame {frame.url or frame.src or frame.target_id} ---')
							all_lines.extend(frame_lines)
				except Exception:
					continue

		title = self._safe_title()
		url = self._safe_url()
		body_lines = all_lines or ['(no interactive elements found; screenshot() to inspect visually)']

		def fit(src: list[str], budget: float) -> int:
			size = 0
			for i, line in enumerate(src):
				size += len(line) + 1
				if size > budget:
					return i
			return len(src)

		if fit(body_lines, max_chars) < len(body_lines):
			head = fit(body_lines, max_chars * 0.8)
			tail = fit(body_lines[::-1], max_chars * 0.2)
			tail = min(tail, max(0, len(body_lines) - head))
			cut = max(0, len(body_lines) - head - tail)
			if cut > 0:
				tail_slice = body_lines[len(body_lines) - tail :] if tail else []
				body_lines = [
					*body_lines[:head],
					f'... {cut} lines cut here (bu.state(max=30000) or js(...))',
					*tail_slice,
				]

		state_text = f'[state] {title} | {url}\n' + '\n'.join(body_lines) + '\n[/state]'
		self._last_ids = set(self._current_ids)
		return {'text': state_text, 'url': url, 'title': title, 'count': len(self._current_ids)}

	def _locate_entry(self, entry: ElementEntry) -> Any:
		from selenium.webdriver.common.by import By

		if entry.xpath:
			try:
				return self._driver.find_element(By.XPATH, entry.xpath)
			except Exception:
				pass
		id_val = entry.attributes.get('id')
		if id_val:
			try:
				return self._driver.find_element(By.ID, id_val)
			except Exception:
				pass
		raise RuntimeError(f'Cannot locate element [{entry.id}] xpath={entry.xpath!r}')

	def _frame_ctx(self, frame_chain: tuple[int, ...]) -> Any:
		if frame_chain and self._iframe_handler is not None:
			return self._iframe_handler.in_frame(frame_chain)
		return nullcontext()

	def _settle(self, max_wait_s: float = 1.5) -> None:
		deadline = time.monotonic() + max_wait_s
		while time.monotonic() < deadline:
			try:
				ready = self._driver.execute_script('return document.readyState')
				if ready != 'loading':
					return
			except Exception:
				return
			time.sleep(0.05)

	def _w3c_pointer_click(self, el: Any) -> bool:
		"""Fallback for opacity:0 styled inputs (e.g. Amazon a-button-input): real W3C pointer click at element center."""
		box = self._driver.execute_script(
			"""
			const r = arguments[0].getBoundingClientRect();
			return {
				x: r.left + r.width / 2,
				y: r.top + r.height / 2,
				width: r.width,
				height: r.height,
				vw: window.innerWidth || document.documentElement.clientWidth || 0,
				vh: window.innerHeight || document.documentElement.clientHeight || 0,
			};
			""",
			el,
		)
		if not isinstance(box, dict):
			return False
		width = float(box.get('width', 0) or 0)
		height = float(box.get('height', 0) or 0)
		vw = float(box.get('vw', 0) or 0)
		vh = float(box.get('vh', 0) or 0)
		x = float(box.get('x', -1) if box.get('x') is not None else -1)
		y = float(box.get('y', -1) if box.get('y') is not None else -1)
		if width <= 0 or height <= 0 or vw <= 0 or vh <= 0:
			return False
		if not (0 <= x < vw and 0 <= y < vh):
			return False
		px, py = int(round(x)), int(round(y))
		if self._actions is not None:
			self._actions.click(px, py)
			return True
		from selenium.webdriver.common.actions.action_builder import ActionBuilder

		ab = ActionBuilder(self._driver)
		ab.pointer_action.move_to_location(px, py)
		ab.pointer_action.click()
		ab.perform()
		return True

	def dom_act(self, op: str, id: int, text: str = '', enter: bool = False) -> dict[str, Any]:
		"""Execute bu.click(id) or bu.type(id, text, enter=...) against the registered element."""
		from selenium.common.exceptions import ElementClickInterceptedException, ElementNotInteractableException
		from selenium.webdriver.common.keys import Keys

		entry = self._registry.get(int(id))
		if entry is None:
			raise RuntimeError(f'Element [{id}] not found; call bu.state() first to refresh element IDs.')

		before_url = self._safe_url()
		detail = ''

		with self._frame_ctx(entry.frame_chain):
			el = self._locate_entry(entry)
			self._driver.execute_script(
				"arguments[0].scrollIntoView({block:'center',inline:'center',behavior:'instant'});",
				el,
			)
			if op == 'click':
				if entry.tag == 'input' and entry.attributes.get('type', '').lower() == 'file':
					raise RuntimeError('File input: clicking opens the OS file chooser; use upload_file(...) instead')
				if self._strict_clicks:
					try:
						el.click()
					except ElementClickInterceptedException:
						raise
					except ElementNotInteractableException:
						if not self._w3c_pointer_click(el):
							raise
				else:
					try:
						el.click()
					except Exception:
						self._driver.execute_script('arguments[0].click()', el)
			elif op == 'type':
				if entry.tag == 'select':
					matched = self._driver.execute_script(
						"""
						const el = arguments[0];
						const want = String(arguments[1]).replace(/\\s+/g, ' ').trim().toLowerCase();
						const opts = Array.from(el.options || []).filter(o => !o.disabled);
						const norm = s => String(s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
						let hit = opts.find(o => norm(o.label || o.textContent) === want || norm(o.value) === want);
						if (!hit) {
							const pre = opts.filter(o => norm(o.label || o.textContent).startsWith(want));
							if (pre.length === 1) hit = pre[0];
						}
						if (!hit) {
							throw new Error('No option matched ' + JSON.stringify(arguments[1]) + '. Options: ' +
								opts.slice(0, 30).map(o => (o.label || o.textContent || '').trim()).join(' | '));
						}
						el.value = hit.value;
						el.dispatchEvent(new Event('input', {bubbles: true}));
						el.dispatchEvent(new Event('change', {bubbles: true}));
						return (hit.label || hit.textContent || '').trim();
						""",
						el,
						text,
					)
					detail = f' = "{matched}"'
				else:
					if self._strict_clicks:
						el.click()
					else:
						try:
							el.click()
						except Exception:
							self._driver.execute_script('arguments[0].focus();', el)
					cleared = False
					if self._actions is not None:
						try:
							self._actions.select_all()
							el.send_keys(Keys.BACKSPACE)
							cleared = True
						except Exception:
							pass
					if not cleared:
						try:
							el.clear()
						except Exception:
							self._driver.execute_script('arguments[0].value = "";', el)
					if text:
						el.send_keys(text)
					if enter:
						el.send_keys(Keys.ENTER)
					detail = f' = "{_clip(text, 60)}"'
			else:
				raise ValueError(f'Unknown dom_act op: {op!r}')

		self._settle()
		after_url = self._safe_url()
		change = f'navigated to {after_url}' if after_url != before_url else 'page changed'
		name_part = f' "{entry.name}"' if entry.name else ''
		return {
			'ok': True,
			'line': f'[ok] {op} [{entry.id}] {entry.role}{name_part}{detail} -> {change}',
			'url': after_url,
		}

	# --- Tier-1 / Tier-2 CDP DOM & Accessibility Translators ---

	def _resolve_eid(
		self,
		backend_node_id: int | None = None,
		node_id: int | str | None = None,
		object_id: str | None = None,
	) -> int:
		eid: int | None = int(backend_node_id) if backend_node_id is not None else None
		if eid is None and node_id is not None:
			eid = int(node_id)
		if eid is None and object_id is not None:
			eid = self._objects.get(object_id)
		if eid is None or eid not in self._registry:
			raise RuntimeError(
				f'Node not found in Selenium registry (backendNodeId={backend_node_id}, nodeId={node_id}, objectId={object_id})'
			)
		return eid

	def get_full_ax_tree(self) -> dict[str, Any]:
		self.dom_state()
		nodes = [
			{
				'nodeId': str(e.id),
				'role': {'value': e.role},
				'name': {'value': e.name},
				'value': {'value': e.value},
				'backendDOMNodeId': e.id,
			}
			for e in self._registry.values()
			if e.id in self._last_ids
		]
		return {'nodes': nodes}

	def scroll_into_view(self, backend_node_id: int) -> dict[str, Any]:
		entry = self._registry[self._resolve_eid(backend_node_id=backend_node_id)]
		with self._frame_ctx(entry.frame_chain):
			el = self._locate_entry(entry)
			self._driver.execute_script(
				"arguments[0].scrollIntoView({block:'center',inline:'center',behavior:'instant'});",
				el,
			)
		return {}

	def get_box_model(self, backend_node_id: int) -> dict[str, Any]:
		entry = self._registry[self._resolve_eid(backend_node_id=backend_node_id)]
		with self._frame_ctx(entry.frame_chain):
			el = self._locate_entry(entry)
			rect = self._driver.execute_script(
				'const r = arguments[0].getBoundingClientRect(); return {x: r.left, y: r.top, width: r.width, height: r.height};',
				el,
			)
		ox, oy = self._frame_offsets.get(entry.frame_chain, (0.0, 0.0))
		x = float(rect['x']) + ox
		y = float(rect['y']) + oy
		w = float(rect['width'])
		h = float(rect['height'])
		return {'model': {'content': [x, y, x + w, y, x + w, y + h, x, y + h], 'width': w, 'height': h}}

	def focus(self, backend_node_id: int) -> dict[str, Any]:
		entry = self._registry[self._resolve_eid(backend_node_id=backend_node_id)]
		with self._frame_ctx(entry.frame_chain):
			el = self._locate_entry(entry)
			self._driver.execute_script('arguments[0].focus();', el)
		return {}

	def describe_node(
		self,
		backend_node_id: int | None = None,
		node_id: int | str | None = None,
		object_id: str | None = None,
	) -> dict[str, Any]:
		eid = self._resolve_eid(backend_node_id=backend_node_id, node_id=node_id, object_id=object_id)
		entry = self._registry[eid]
		flat_attrs: list[str] = []
		for k, v in entry.attributes.items():
			flat_attrs.extend((k, str(v)))
		return {
			'node': {
				'nodeId': eid,
				'backendNodeId': eid,
				'nodeName': entry.tag.upper(),
				'attributes': flat_attrs,
			}
		}

	def resolve_node(
		self,
		backend_node_id: int | None = None,
		node_id: int | str | None = None,
	) -> dict[str, Any]:
		eid = self._resolve_eid(backend_node_id=backend_node_id, node_id=node_id)
		obj_id = f'se-obj-{eid}'
		self._objects[obj_id] = eid
		return {'object': {'objectId': obj_id}}

	def release_object(self, object_id: str) -> dict[str, Any]:
		self._objects.pop(object_id, None)
		return {}

	def query_selector(self, selector: str, all_: bool = False, frame_chain: tuple[int, ...] = ()) -> dict[str, Any]:
		from selenium.webdriver.common.by import By

		with self._frame_ctx(frame_chain):
			if all_:
				els = self._driver.find_elements(By.CSS_SELECTOR, selector)
				return {'nodeIds': [self._register_webelement(el, frame_chain) for el in els]}
			els = self._driver.find_elements(By.CSS_SELECTOR, selector)
			if not els:
				return {'nodeId': 0}
			return {'nodeId': self._register_webelement(els[0], frame_chain)}

	def set_file_input_files(
		self,
		files: list[str],
		backend_node_id: int | None = None,
		node_id: int | str | None = None,
		object_id: str | None = None,
	) -> dict[str, Any]:
		eid = self._resolve_eid(backend_node_id=backend_node_id, node_id=node_id, object_id=object_id)
		entry = self._registry[eid]
		with self._frame_ctx(entry.frame_chain):
			el = self._locate_entry(entry)
			el.send_keys('\n'.join(os.path.abspath(f) for f in files))
		return {}

	def call_function_on(
		self,
		object_id: str,
		function_declaration: str,
		arguments: list[dict[str, Any]] | None = None,
	) -> dict[str, Any]:
		eid = self._resolve_eid(object_id=object_id)
		entry = self._registry[eid]
		arg_values = [a.get('value') for a in (arguments or [])]
		with self._frame_ctx(entry.frame_chain):
			el = self._locate_entry(entry)
			script = f'return ({function_declaration}).apply(arguments[0], arguments[1]);'
			val = self._driver.execute_script(script, el, arg_values)
		return {'result': {'value': val}}

	def _safe_url(self) -> str:
		try:
			return str(self._driver.current_url or '')
		except Exception:
			return ''

	def _safe_title(self) -> str:
		try:
			return str(self._driver.title or '')
		except Exception:
			return ''
