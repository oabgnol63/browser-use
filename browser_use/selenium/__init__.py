"""Selenium WebDriver backend (DOM + Pixel modes) for browser-use 1.0."""

from browser_use.selenium.actions import SeleniumActions, compute_viewport, is_macos_driver, norm_to_viewport, png_dimensions
from browser_use.selenium.daemon import SeleniumDaemon, serve_daemon
from browser_use.selenium.dom_engine import DomEngine
from browser_use.selenium.iframe_handler import FrameRecord, SeleniumIframeHandler
from browser_use.selenium.saucelabs import (
	SAUCELABS_HUB_URL,
	SAUCELABS_REGIONS,
	build_saucelabs_options,
	connect_to_saucelabs_session,
	create_local_driver,
	create_remote_driver,
	create_saucelabs_session,
	get_session_status,
	resolve_region,
	update_session_status,
)

__all__ = [
	'DomEngine',
	'FrameRecord',
	'SAUCELABS_HUB_URL',
	'SAUCELABS_REGIONS',
	'SeleniumActions',
	'SeleniumDaemon',
	'SeleniumIframeHandler',
	'build_saucelabs_options',
	'compute_viewport',
	'connect_to_saucelabs_session',
	'create_local_driver',
	'create_remote_driver',
	'create_saucelabs_session',
	'get_session_status',
	'is_macos_driver',
	'norm_to_viewport',
	'png_dimensions',
	'resolve_region',
	'serve_daemon',
	'update_session_status',
]
