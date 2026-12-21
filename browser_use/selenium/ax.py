"""Ultrafast `bu` helpers backed by the Selenium daemon's dom_state / dom_act IPC commands."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from browser_use.ax import Printed


class SeleniumAxHelpers:
	"""Lightweight sibling of AxHelpers exposed as `bu` in Selenium ultrafast mode."""

	def __init__(
		self,
		ipc_send: Callable[..., Any],
		log: Callable[[str], None] = print,
		on_event: Callable[[dict[str, Any]], None] | None = None,
	) -> None:
		self._ipc = ipc_send
		self.log = log
		self._on_event = on_event
		self.acted: bool = False

	def state(self, max: int = 3000) -> Printed:
		"""Extract and print the current page state in 1.0 ultrafast format."""
		self.acted = False
		r = self._ipc({'meta': 'dom_state', 'max': max}, response_timeout=30.0)
		text = str(r.get('text') or '')
		self.log(text)
		return Printed(text)

	def click(self, id: int) -> Printed:
		"""Click the element identified by id from the latest bu.state()."""
		self.acted = True
		r = self._ipc({'meta': 'dom_act', 'op': 'click', 'id': int(id)}, response_timeout=30.0)
		line = str(r.get('line') or f'[ok] click [{id}]')
		self.log(line)
		return Printed(line)

	def type(self, id: int, text: str, enter: bool = False) -> Printed:
		"""Type text into the element (or pick a native <select> option) identified by id."""
		self.acted = True
		r = self._ipc(
			{'meta': 'dom_act', 'op': 'type', 'id': int(id), 'text': str(text), 'enter': bool(enter)},
			response_timeout=30.0,
		)
		line = str(r.get('line') or f'[ok] type [{id}]')
		self.log(line)
		return Printed(line)

	def drain_events(self) -> list[dict[str, Any]]:
		"""Drain buffered daemon events and forward them to on_event if set."""
		events: list[dict[str, Any]] = self._ipc({'meta': 'drain_events'}).get('events') or []
		if self._on_event is not None:
			for event in events:
				self._on_event(event)
		return events

	def _pump(self) -> None:
		"""Best-effort event drain for worker.py compatibility."""
		try:
			self.drain_events()
		except Exception:
			pass
