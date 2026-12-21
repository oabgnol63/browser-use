"""Synchronous iframe manager for the Selenium daemon."""

from __future__ import annotations

import re
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse


@dataclass
class FrameRecord:
	"""A single enumerated iframe."""

	target_id: str
	frame_chain: tuple[int, ...]
	src: str | None = None
	name: str | None = None
	id: str | None = None
	url: str | None = None
	title: str | None = None
	is_cross_origin: bool = False
	offset_x: float = 0.0
	offset_y: float = 0.0


class SeleniumIframeHandler:
	"""Synchronous iframe manager for the Selenium daemon (runs in WebDriver thread)."""

	def __init__(self, driver: Any) -> None:
		self._driver = driver
		self._targets: dict[str, tuple[int, ...]] = {}

	@contextmanager
	def in_frame(self, frame_chain: tuple[int, ...]) -> Generator[None, None, None]:
		"""Switch into the iframe identified by frame_chain, yield, then always restore default_content."""
		from selenium.webdriver.common.by import By

		self._driver.switch_to.default_content()
		try:
			for idx in frame_chain:
				iframes = self._driver.find_elements(By.TAG_NAME, 'iframe')
				if idx < 0 or idx >= len(iframes):
					raise IndexError(f'iframe index {idx} out of range (found {len(iframes)} iframes)')
				self._driver.switch_to.frame(iframes[idx])
			yield
		finally:
			try:
				self._driver.switch_to.default_content()
			except Exception:
				pass

	def list_frames(self, max_depth: int = 4, max_frames: int = 50) -> list[FrameRecord]:
		"""Recursively enumerate visible iframes up to max_depth / max_frames."""
		results: list[FrameRecord] = []
		self._driver.switch_to.default_content()
		try:
			self._enumerate_frames(
				results,
				frame_chain=(),
				current_depth=0,
				max_depth=max_depth,
				max_frames=max_frames,
				parent_url=self._safe_frame_url(),
				parent_offset_x=0.0,
				parent_offset_y=0.0,
			)
		finally:
			try:
				self._driver.switch_to.default_content()
			except Exception:
				pass
		return results

	def _enumerate_frames(
		self,
		results: list[FrameRecord],
		frame_chain: tuple[int, ...],
		current_depth: int,
		max_depth: int,
		max_frames: int,
		parent_url: str | None,
		parent_offset_x: float,
		parent_offset_y: float,
	) -> None:
		from selenium.webdriver.common.by import By

		if current_depth >= max_depth or len(results) >= max_frames:
			return

		try:
			iframe_elements = self._driver.find_elements(By.TAG_NAME, 'iframe')
		except Exception:
			return

		for idx, element in enumerate(iframe_elements):
			if len(results) >= max_frames:
				break
			try:
				location = element.location or {}
				size = element.size or {}
			except Exception:
				continue
			if size.get('width', 0) <= 10 or size.get('height', 0) <= 10:
				continue

			src = self._safe_attr(element, 'src')
			name = self._safe_attr(element, 'name')
			attr_id = self._safe_attr(element, 'id')
			child_chain = frame_chain + (idx,)
			target_id = self._chain_to_target_id(child_chain)
			is_cross_origin = self._detect_cross_origin(parent_url, src)
			ox = parent_offset_x + float(location.get('x', 0))
			oy = parent_offset_y + float(location.get('y', 0))

			record = FrameRecord(
				target_id=target_id,
				frame_chain=child_chain,
				src=src,
				name=name,
				id=attr_id,
				is_cross_origin=is_cross_origin,
				offset_x=ox,
				offset_y=oy,
			)

			appended = False
			switched = False
			try:
				self._driver.switch_to.frame(element)
				switched = True
				record.url = self._safe_frame_url() or src
				record.title = self._safe_frame_title()
				results.append(record)
				appended = True
				self._targets[target_id] = child_chain

				self._enumerate_frames(
					results,
					frame_chain=child_chain,
					current_depth=current_depth + 1,
					max_depth=max_depth,
					max_frames=max_frames,
					parent_url=record.url or parent_url,
					parent_offset_x=ox,
					parent_offset_y=oy,
				)
			except Exception:
				if not appended:
					results.append(record)
				self._targets[target_id] = child_chain
			finally:
				if switched:
					try:
						self._driver.switch_to.parent_frame()
					except Exception:
						pass

	def find_iframe_target(self, url_substr: str) -> str:
		"""Return target_id of the first frame whose url or src contains url_substr."""
		frames = self.list_frames()
		lower = url_substr.lower()
		for record in frames:
			if (record.url and lower in record.url.lower()) or (record.src and lower in record.src.lower()):
				self._targets[record.target_id] = record.frame_chain
				return record.target_id
		raise RuntimeError(f'No iframe found matching url substring: {url_substr!r}')

	def resolve_chain(self, target_or_session_id: str | None) -> tuple[int, ...]:
		"""Resolve a target/session identifier to an iframe frame chain; () for main page."""
		if not target_or_session_id:
			return ()
		if target_or_session_id in self._targets:
			return self._targets[target_or_session_id]
		match = re.match(r'^iframe:(.+)$', target_or_session_id)
		if match:
			parts_str = match.group(1)
			if parts_str:
				try:
					return tuple(int(p) for p in parts_str.split('/') if p)
				except ValueError:
					pass
		return ()

	def find_element(self, xpath: str) -> Any:
		"""Locate an element by XPath inside the current browsing context."""
		from selenium.webdriver.common.by import By

		return self._driver.find_element(By.XPATH, xpath)

	@staticmethod
	def _chain_to_target_id(frame_chain: tuple[int, ...]) -> str:
		if not frame_chain:
			return 'iframe'
		return 'iframe:' + '/'.join(str(i) for i in frame_chain)

	@staticmethod
	def _detect_cross_origin(parent_url: str | None, src: str | None) -> bool:
		if not parent_url or not src:
			return False
		try:
			p = urlparse(parent_url)
			s = urlparse(src)
			if not s.scheme:
				return False
			return (p.scheme, p.netloc) != (s.scheme, s.netloc)
		except Exception:
			return False

	@staticmethod
	def _safe_attr(element: Any, attr: str) -> str | None:
		try:
			return element.get_attribute(attr)
		except Exception:
			return None

	def _safe_frame_url(self) -> str | None:
		try:
			url = self._driver.execute_script('return window.location.href')
			if url:
				return str(url)
		except Exception:
			pass
		try:
			return str(self._driver.current_url)
		except Exception:
			return None

	def _safe_frame_title(self) -> str | None:
		try:
			title = self._driver.execute_script('return document.title')
			if title is not None:
				return str(title)
		except Exception:
			pass
		try:
			return str(self._driver.title)
		except Exception:
			return None


IframeHandler = SeleniumIframeHandler
