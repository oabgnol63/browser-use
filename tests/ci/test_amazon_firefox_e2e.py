from unittest.mock import AsyncMock, Mock, patch

from scripts import amazon_firefox_e2e


async def test_failed_judgement_returns_nonzero(monkeypatch):
	for name in ('GEMINI_API_KEY', 'AMAZON_EMAIL', 'AMAZON_PASSWORD'):
		monkeypatch.setenv(name, 'dummy-value')
	with patch.object(amazon_firefox_e2e, 'Agent') as agent, patch.object(amazon_firefox_e2e, 'GoogleModel'):
		run = AsyncMock(return_value=Mock())
		agent.return_value.run = run
		run.return_value.is_successful.return_value = True
		run.return_value.judgement.success = False
		assert await amazon_firefox_e2e.main() == 1
