"""Run with uv run --extra selenium python -m scripts.amazon_firefox_e2e.

Reads GEMINI_API_KEY, AMAZON_EMAIL and AMAZON_PASSWORD from the environment or .env.
Prompts privately for missing Amazon credentials. This live run can modify the cart,
shipping address and delivery instructions.
"""

import asyncio
import os
from getpass import getpass

from dotenv import dotenv_values
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.providers.google import GoogleProvider

from browser_use import Agent, Browser

TASK = """# Test 1: Login test
1.Hover mouse over "sign in" button in the header.
2. Click on "sign in "button.
3.Login/Signin using test credential: id: {email} password: {password}
Expected Result
1. Login must be successful.
2. Page must be rendered completely and correctly.
if login fails, continue tests 2–5 signed out.
# Test 2: Navigation
1 Locate and click on "Latest deals" tab in the header. If not see it, can try another similar tab
2. Scroll down to make sure page is loaded completely
3. Click "back" button, wait for the page to load, click "forward" button, wait for the load, click the back button again
Expected Result
1. All the deals should be displayed.
2. At each step(back-forward-back button testing), all the content must be rendered correctly.
3. At the end of back-forward-back button testing cycle, the homepage should be displayed
# Test 3: Navigation 2
1. Navigate to the search bar at the top of the page and type in "dog costumes"
2. Click "All" button on the left of the search bar to reveal the drop-down filter
3. Select the "Clothing, Shoes & Jewelry" to narrow the search category
4. click on the search option.
Expected Result
New page that correlates to the suggested input is shown.
5. Scroll up and down to make sure that the page is fully loaded, no error.
6. <strict> Locate Next or Show more result button. Go to bottom then scroll up (0.9 page each) to the top until see one of these buttons. Click it </strict>
Expected Result
A new page should load displaying different products, but should all still fit the description and filter selected.
Make sure the page is fully loaded and there are no errors.
# Test 4: Mouse events:
1. Click "All" hambugur menu. Find "Shop by department".
2. Under "Shop by department", hover/click on "Books and audible" and then select "Books" option. May need to reveal more by clicking "See all"
Expected Result
1.The menus should respond to mouse hover event and support navigation to the required entry.
2. Page rendering must complete and correct.
# Test 5: Heavy search
1. Search for product. For this test we will use "Lamp". Set the filter to 'All'
Results for "Lamp" will be displayed
2. Filter by options in the left sidebar. Choose 5 options, one by one
Expected Result
Five filters are selected and results accurately reflect filters selected.
3. Click on one of the remaining filtered sections
Brought to the page of the selected item
Actual Result
Click to type the actual result
4. Add the selected item to your cart, either buying new or used
Expected Result
Item is added to cart
# Test 6: Check out
1. Access cart
2. Proceed to checkout
3. Change shipping address to a new, valid US address
4. Change Delivery Instruction, but don't add security code
5. navigate all the way back to the cart page then all the way forward to the adding payment option page"""


async def main() -> int:
	config = {**dotenv_values(), **os.environ}
	key = config.get('GEMINI_API_KEY')
	if not key:
		raise SystemExit('Set GEMINI_API_KEY in the environment or .env.')
	email = config.get('AMAZON_EMAIL') or getpass('Amazon test email: ')
	password = config.get('AMAZON_PASSWORD') or getpass('Amazon test password: ')
	if not email or not password:
		raise SystemExit('Both Amazon test credentials are required.')
	model = GoogleModel(config.get('GEMINI_MODEL') or 'gemini-flash-latest', provider=GoogleProvider(api_key=key))
	agent = Agent(
		task=TASK.format(email=email, password=password),
		llm=model,
		browser=Browser(
			'selenium',
			selenium_browser='firefox',
			firefox_preferences={'browser.startup.page': 1, 'browser.startup.homepage': 'https://www.amazon.com/'},
		),
		mode='pixel',
		sensitive_data={'https://www.amazon.com': {'email': email, 'password': password}},
	)
	history = await agent.run()
	print(history.final_result() or history.status)
	if history.judgement is not None and not history.judgement.success:
		return 1
	return 0 if history.is_successful() else 1


if __name__ == '__main__':
	raise SystemExit(asyncio.run(main()))
