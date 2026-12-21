"""SauceLabs integration utilities for Selenium-based browser sessions."""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import os
import urllib.error
import urllib.request
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote, urlparse

from browser_use.utils import tls_context

if TYPE_CHECKING:
	from selenium.webdriver.remote.webdriver import WebDriver

logger = logging.getLogger(__name__)

SAUCELABS_HUB_URL = 'https://ondemand.{region}.saucelabs.com:443/wd/hub'
SAUCELABS_REGIONS = {
	'us-west': 'us-west-1',
	'eu-central': 'eu-central-1',
	'apac-southeast': 'apac-southeast-1',
}
SUPPORTED_BROWSERS = ('firefox', 'safari', 'chrome', 'edge')

# Preferences that are safe to apply on SauceLabs-hosted browsers: they only silence
# telemetry, updates, crash reporting/restore, beforeunload prompts, notifications and
# the welcome page. Strict ETP, first-party isolation, cookie behaviour 5 and download
# folder overrides are intentionally excluded so remote logins/OAuth flows keep working.
SAUCELABS_SAFE_FIREFOX_PREFS: dict[str, bool | int | str] = {
	'toolkit.telemetry.enabled': False,
	'toolkit.telemetry.archive.enabled': False,
	'toolkit.telemetry.unified': False,
	'toolkit.telemetry.shutdownPingSender.enabled': False,
	'datareporting.healthreport.uploadEnabled': False,
	'app.shield.additional_optout': True,
	'browser.shell.checkDefaultBrowser': False,
	'browser.startup.homepage_override.mstone': 'ignore',
	'startup.homepage_welcome_url': '',
	'browser.tabs.crashReporting.sendReport': False,
	'browser.crashReports.unsubmittedCheck.autoSubmit': False,
	'browser.sessionstore.resume_from_crash': False,
	'breakpad.reportURL': '',
	'dom.disable_beforeunload': True,
	'browser.tabs.warnOnClose': False,
	'browser.warnOnQuit': False,
	'dom.webnotifications.enabled': False,
	'permissions.default.desktop-notification': 2,
}

_SAFARI_VERSION_MAP = {
	'15': ('macOS 15', '18'),
	'sequoia': ('macOS 15', '18'),
	'14': ('macOS 14', '17'),
	'sonoma': ('macOS 14', '17'),
}


def resolve_region(region: str = 'us-west') -> str:
	"""Resolve a SauceLabs region alias into its full region code."""
	if not region or not str(region).strip():
		raise ValueError('A SauceLabs region must be provided.')
	region_key = str(region).strip().lower()
	if region_key in SAUCELABS_REGIONS:
		return SAUCELABS_REGIONS[region_key]
	if region_key in SAUCELABS_REGIONS.values():
		return region_key
	raise ValueError(
		f'Unsupported SauceLabs region {region_key!r}. '
		f'Valid regions: {", ".join(sorted(SAUCELABS_REGIONS))} or {", ".join(sorted(SAUCELABS_REGIONS.values()))}.'
	)


def parse_saucelabs_url(url: str | None) -> tuple[str | None, str | None, str | None]:
	"""Extract (username, access_key, region) from a SauceLabs WebDriver hub URL, if applicable."""
	if not url or not str(url).strip():
		return None, None, None
	parsed = urlparse(str(url).strip())
	host = (parsed.hostname or '').lower()
	if not host.endswith('.saucelabs.com'):
		return None, None, None
	username = unquote(parsed.username) if parsed.username else None
	access_key = unquote(parsed.password) if parsed.password else None
	region: str | None = None
	if host.startswith('ondemand.'):
		parts = host.split('.')
		if len(parts) >= 4:
			region = parts[1]
	return username, access_key, region


def _env_saucelabs_url() -> str | None:
	return os.environ.get('SELENIUM_URL') or os.environ.get('SELENIUM_REMOTE_URL')


def get_saucelabs_credentials(username: str | None = None, access_key: str | None = None) -> tuple[str, str]:
	"""Return SauceLabs credentials from arguments or environment variables."""
	url_user, url_key, _ = parse_saucelabs_url(_env_saucelabs_url())
	resolved_username = (
		username or os.environ.get('SAUCE_USERNAME') or os.environ.get('SAUCELABS_USERNAME') or url_user or ''
	).strip()
	resolved_access_key = (
		access_key or os.environ.get('SAUCE_ACCESS_KEY') or os.environ.get('SAUCELABS_PRIVATEKEY') or url_key or ''
	).strip()
	if not resolved_username or not resolved_access_key:
		raise ValueError(
			'SauceLabs credentials are required. Provide username/access_key or set '
			'SAUCE_USERNAME/SAUCE_ACCESS_KEY (or SAUCELABS_USERNAME/SAUCELABS_PRIVATEKEY, or SELENIUM_URL) '
			'environment variables.'
		)
	return resolved_username, resolved_access_key


def build_saucelabs_options(
	browser: str = 'firefox',
	*,
	browser_version: str = 'latest',
	platform: str = 'Windows 11',
	test_name: str = 'browser-use-session',
	username: str | None = None,
	access_key: str | None = None,
	prerun: str | dict[str, Any] | None = None,
	additional_capabilities: dict[str, Any] | None = None,
	firefox_preferences: dict[str, bool | int | str] | None = None,
	extended_debugging: bool = False,
	sauce_options: dict[str, Any] | None = None,
	apply_default_firefox_prefs: bool = False,
) -> Any:
	"""Build Selenium options configured for the SauceLabs W3C WebDriver grid."""
	from selenium.webdriver import ChromeOptions, EdgeOptions, FirefoxOptions, SafariOptions

	browser_key = str(browser or 'firefox').strip().lower()
	if browser_key not in SUPPORTED_BROWSERS:
		raise ValueError(f'Unsupported browser {browser!r}. Supported browsers: {", ".join(SUPPORTED_BROWSERS)}.')

	user, key = get_saucelabs_credentials(username, access_key)

	platform_name = str(platform or '').strip() or 'Windows 11'
	version = str(browser_version or 'latest').strip() or 'latest'

	if browser_key == 'safari':
		if 'mac' not in platform_name.lower():
			platform_name = 'macOS 15'
		if version.lower() in ('latest', ''):
			for token, resolved in _SAFARI_VERSION_MAP.items():
				if token in platform_name.lower():
					platform_name, version = resolved
					break
			else:
				platform_name, version = 'macOS 15', '18'
		options: Any = SafariOptions()
	elif browser_key == 'chrome':
		options = ChromeOptions()
	elif browser_key == 'edge':
		options = EdgeOptions()
	else:
		options = FirefoxOptions()

	options.browser_version = version
	options.platform_name = platform_name
	options.set_capability('pageLoadStrategy', 'eager')

	resolved_sauce_options: dict[str, Any] = {
		'username': user,
		'accessKey': key,
		'name': test_name,
		'build': 'browser-use',
		'idleTimeout': 300,
		'maxDuration': 1800,
	}
	if prerun is not None:
		resolved_sauce_options['prerun'] = prerun
	if extended_debugging and browser_key in ('firefox', 'chrome'):
		resolved_sauce_options['extendedDebugging'] = True
	if sauce_options:
		resolved_sauce_options.update(sauce_options)
		if not resolved_sauce_options.get('username'):
			resolved_sauce_options['username'] = user
		if not resolved_sauce_options.get('accessKey'):
			resolved_sauce_options['accessKey'] = key
	options.set_capability('sauce:options', resolved_sauce_options)

	if additional_capabilities:
		for capability_name, capability_value in additional_capabilities.items():
			options.set_capability(str(capability_name), capability_value)

	if browser_key == 'firefox':
		if apply_default_firefox_prefs:
			from browser_use.selenium.firefox_profile import apply_firefox_preferences

			apply_firefox_preferences(options, additional_prefs=firefox_preferences)
		else:
			prefs: dict[str, bool | int | str] = dict(SAUCELABS_SAFE_FIREFOX_PREFS)
			if firefox_preferences:
				prefs.update(firefox_preferences)
			for pref_name, pref_value in prefs.items():
				options.set_preference(pref_name, pref_value)

	return options


def create_saucelabs_session(
	browser: str = 'firefox',
	*,
	region: str | None = None,
	extension_path: str | list[str] | None = None,
	page_load_timeout: float | None = 60.0,
	script_timeout: float | None = 60.0,
	**option_kwargs: Any,
) -> WebDriver:
	"""Create a new WebDriver session on the SauceLabs grid."""
	from selenium import webdriver
	from selenium.webdriver.remote.file_detector import LocalFileDetector

	_, _, url_region = parse_saucelabs_url(_env_saucelabs_url())
	region_code = resolve_region(region or url_region or 'us-west')
	hub_url = SAUCELABS_HUB_URL.format(region=region_code)

	username, access_key = get_saucelabs_credentials(
		option_kwargs.pop('username', None),
		option_kwargs.pop('access_key', None),
	)
	options = build_saucelabs_options(browser, username=username, access_key=access_key, **option_kwargs)

	driver = webdriver.Remote(command_executor=hub_url, options=options, file_detector=LocalFileDetector())

	if page_load_timeout is not None and hasattr(driver, 'set_page_load_timeout'):
		with contextlib.suppress(Exception):
			driver.set_page_load_timeout(float(page_load_timeout))
	if script_timeout is not None and hasattr(driver, 'set_script_timeout'):
		with contextlib.suppress(Exception):
			driver.set_script_timeout(float(script_timeout))

	if extension_path and str(browser or '').strip().lower() == 'firefox':
		try:
			paths = [str(p) for p in (extension_path if isinstance(extension_path, (list, tuple)) else [extension_path]) if p]
			for path in paths:
				if not os.path.isfile(path):
					logger.warning('Firefox extension not found: %s', path)
					continue
				with open(path, 'rb') as f:
					addon_b64 = base64.b64encode(f.read()).decode('ascii')
				executor: Any = driver.command_executor
				executor._commands['INSTALL_ADDON'] = ('POST', '/session/$sessionId/moz/addon/install')
				driver.execute('INSTALL_ADDON', {'addon': addon_b64, 'temporary': True})
		except Exception:
			with contextlib.suppress(Exception):
				driver.quit()
			raise

	return driver


def connect_to_saucelabs_session(
	session_id: str,
	*,
	region: str = 'us-west',
	username: str | None = None,
	access_key: str | None = None,
) -> WebDriver:
	"""Attach to an existing SauceLabs session without spawning a dummy session."""
	from selenium import webdriver
	from selenium.webdriver.remote.client_config import ClientConfig
	from selenium.webdriver.remote.file_detector import LocalFileDetector

	if not session_id:
		raise ValueError('A SauceLabs session_id is required to attach to an existing session.')
	region_code = resolve_region(region)
	user, key = get_saucelabs_credentials(username, access_key)
	hub_url = SAUCELABS_HUB_URL.format(region=region_code)
	client_config = ClientConfig(remote_server_addr=hub_url, username=user, password=key)

	class _AttachedRemote(webdriver.Remote):
		def start_session(self, capabilities: Any) -> None:
			self.session_id = session_id
			self.caps = {}

	driver = _AttachedRemote(
		command_executor=hub_url,
		options=webdriver.FirefoxOptions(),
		file_detector=LocalFileDetector(),
		client_config=client_config,
	)
	driver.session_id = session_id
	driver.caps = {}
	return driver


def create_local_driver(
	browser: str = 'firefox',
	*,
	headless: bool = True,
	firefox_preferences: dict[str, bool | int | str] | None = None,
	executable_path: str | None = None,
) -> WebDriver:
	"""Create a local Selenium WebDriver (primarily headless Firefox for dev/CI)."""
	from selenium import webdriver

	browser_key = str(browser or 'firefox').strip().lower()
	if browser_key == 'firefox':
		from browser_use.selenium.firefox_profile import apply_firefox_preferences

		options = webdriver.FirefoxOptions()
		if headless:
			options.add_argument('-headless')
		if executable_path:
			options.binary_location = executable_path
		options.set_capability('pageLoadStrategy', 'eager')
		apply_firefox_preferences(options, additional_prefs=firefox_preferences)
		return webdriver.Firefox(options=options)
	if browser_key == 'chrome':
		options = webdriver.ChromeOptions()
		if headless:
			options.add_argument('--headless=new')
		if executable_path:
			options.binary_location = executable_path
		options.set_capability('pageLoadStrategy', 'eager')
		return webdriver.Chrome(options=options)
	if browser_key == 'edge':
		options = webdriver.EdgeOptions()
		if headless:
			options.add_argument('--headless=new')
		if executable_path:
			options.binary_location = executable_path
		options.set_capability('pageLoadStrategy', 'eager')
		return webdriver.Edge(options=options)
	if browser_key == 'safari':
		options = webdriver.SafariOptions()
		options.set_capability('pageLoadStrategy', 'eager')
		return webdriver.Safari(options=options)
	raise ValueError(f'Unsupported Selenium browser {browser!r}. Supported: {", ".join(SUPPORTED_BROWSERS)}.')


def create_remote_driver(
	remote_url: str,
	browser: str = 'firefox',
	*,
	capabilities: dict[str, Any] | None = None,
	firefox_preferences: dict[str, bool | int | str] | None = None,
) -> WebDriver:
	"""Create a Selenium Remote WebDriver pointing at a custom WebDriver hub URL."""
	url_user, url_key, url_region = parse_saucelabs_url(remote_url)
	if url_region is not None or (url_user and url_key):
		extra_caps = dict(capabilities) if capabilities else {}
		sauce_opts = extra_caps.pop('sauce:options', None)
		return create_saucelabs_session(
			browser=browser,
			region=url_region,
			username=url_user,
			access_key=url_key,
			sauce_options=sauce_opts if isinstance(sauce_opts, dict) else None,
			additional_capabilities=extra_caps or None,
			firefox_preferences=firefox_preferences,
		)

	from selenium import webdriver
	from selenium.webdriver.remote.file_detector import LocalFileDetector

	browser_key = str(browser or 'firefox').strip().lower()
	if browser_key == 'firefox':
		from browser_use.selenium.firefox_profile import apply_firefox_preferences

		options: Any = webdriver.FirefoxOptions()
		apply_firefox_preferences(options, additional_prefs=firefox_preferences)
	elif browser_key == 'chrome':
		options = webdriver.ChromeOptions()
	elif browser_key == 'edge':
		options = webdriver.EdgeOptions()
	elif browser_key == 'safari':
		options = webdriver.SafariOptions()
	else:
		raise ValueError(f'Unsupported Selenium browser {browser!r}. Supported: {", ".join(SUPPORTED_BROWSERS)}.')

	options.set_capability('pageLoadStrategy', 'eager')
	if capabilities:
		for k, v in capabilities.items():
			options.set_capability(str(k), v)
	return webdriver.Remote(command_executor=remote_url, options=options, file_detector=LocalFileDetector())


def _session_api_url(region: str, username: str, session_id: str) -> str:
	host = f'api.{resolve_region(region)}.saucelabs.com'
	return f'https://{host}/rest/v1/{quote(str(username), safe="")}/jobs/{quote(str(session_id), safe="")}'


def _rest_request(
	url: str,
	username: str,
	access_key: str,
	method: str = 'GET',
	payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
	"""Perform an authenticated request against the SauceLabs REST API."""
	data = json.dumps(payload).encode('utf-8') if payload is not None else None
	request = urllib.request.Request(url, data=data, method=method)
	credentials = base64.b64encode(f'{username}:{access_key}'.encode('utf-8')).decode('ascii')
	request.add_header('Authorization', f'Basic {credentials}')
	if data is not None:
		request.add_header('Content-Type', 'application/json')
	request.add_header('Accept', 'application/json')

	with urllib.request.urlopen(request, context=tls_context(), timeout=60) as response:
		body = response.read().decode('utf-8')
	return json.loads(body) if body.strip() else {}


def get_session_status(
	session_id: str,
	*,
	region: str = 'us-west',
	username: str | None = None,
	access_key: str | None = None,
) -> dict[str, Any]:
	"""Return the SauceLabs REST job details for a session."""
	if not session_id:
		raise ValueError('A SauceLabs session_id is required.')
	user, key = get_saucelabs_credentials(username, access_key)
	url = _session_api_url(region, user, session_id)
	try:
		return _rest_request(url, user, key, method='GET')
	except urllib.error.HTTPError as error:
		raise RuntimeError(f'Failed to retrieve SauceLabs session status ({error.code}): {error.reason}') from error


def update_session_status(
	session_id: str,
	passed: bool,
	*,
	region: str = 'us-west',
	username: str | None = None,
	access_key: str | None = None,
) -> dict[str, Any]:
	"""Update the SauceLabs REST job pass/fail status for a session."""
	if not session_id:
		raise ValueError('A SauceLabs session_id is required.')
	user, key = get_saucelabs_credentials(username, access_key)
	url = _session_api_url(region, user, session_id)
	try:
		return _rest_request(url, user, key, method='PUT', payload={'passed': bool(passed)})
	except urllib.error.HTTPError as error:
		raise RuntimeError(f'Failed to update SauceLabs session status ({error.code}): {error.reason}') from error
