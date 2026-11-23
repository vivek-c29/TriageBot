"""One-off setup script: creates 20 sample bugs in Jira so the duplicate check has history to search.

Run once from the project folder: python scripts/seed_jira.py
Running it again is safe: bugs whose summary already exists in Jira are skipped.
"""

import logging
import sys
from pathlib import Path

# This file lives in scripts/, but the triagebot package lives in the project folder one level up.
# Python only looks for imports next to the script being run, so add the project folder too.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from triagebot.services import jira_client  # imported after the sys.path line on purpose

# 20 fake bugs: login, payments, search, crashes and slow pages.
# Near-duplicate groups (same problem, different wording):
#   login 401 on Android (1 and 2), valid cards declined (3 and 4), iOS profile photo crash (5 and 6).
SAMPLE_BUGS = [
    {
        "summary": "Login fails with error 401 on Android after entering password",
        "priority": "High",
        "problem": "Users on the Android app cannot log in. After entering a correct email and password, "
        "the app shows 'Error 401: Unauthorized' and stays on the login screen.",
        "steps": ["Open the Android app", "Enter a valid email and password", "Tap Log in"],
        "expected": "The user is logged in and sees the home screen.",
        "actual": "An 'Error 401: Unauthorized' message appears and the login screen stays open.",
        "environment": "Android 14, app version 5.2.0, Pixel 7",
    },
    {
        "summary": "Android app rejects correct password with 401 Unauthorized since update 5.2.0",
        "priority": "High",
        "problem": "Since updating to 5.2.0 the app no longer accepts my password, although the same "
        "password works on the website. The app only says '401 Unauthorized'.",
        "steps": ["Update the app to 5.2.0", "Type your usual email and password", "Press the Log in button"],
        "expected": "Logging in works like it did before the update.",
        "actual": "'401 Unauthorized' is shown every time.",
        "environment": "Android 13, app version 5.2.0, Samsung Galaxy A54",
    },
    {
        "summary": "Checkout rejects valid credit cards with 'Card declined' (code PAY-4002)",
        "priority": "Highest",
        "problem": "Customers with valid Visa and Mastercard cards cannot pay. Checkout shows "
        "'Card declined (PAY-4002)' even though their bank shows no declined transaction.",
        "steps": ["Add any item to the cart", "Go to checkout and enter a valid Visa card", "Click Pay now"],
        "expected": "The payment succeeds and the order confirmation page opens.",
        "actual": "'Card declined (PAY-4002)' appears and the order is not placed.",
        "environment": "Web checkout, Chrome 131 and Firefox 133, production",
    },
    {
        "summary": "Payment fails at checkout even though the card works on other websites",
        "priority": "Highest",
        "problem": "Several customers told support that their card is refused in our shop, while the same "
        "card works fine in other online shops. They see 'Your card was declined' at the last step.",
        "steps": ["Fill the cart and open checkout", "Pay with a Mastercard that works elsewhere", "Submit the payment"],
        "expected": "The order is paid and confirmed.",
        "actual": "'Your card was declined' is shown and the customer cannot finish the order.",
        "environment": "Web shop on desktop and mobile browsers",
    },
    {
        "summary": "iOS app crashes when choosing a profile photo from the gallery",
        "priority": "High",
        "problem": "The app crashes as soon as a photo is selected from the gallery on the Edit profile screen.",
        "steps": ["Open Profile and tap Edit profile", "Tap Change photo, then From gallery", "Select any photo"],
        "expected": "The selected photo becomes the new profile picture.",
        "actual": "The app closes immediately and the photo is not saved.",
        "environment": "iOS 18.1, iPhone 15, app version 5.2.0",
    },
    {
        "summary": "App closes immediately after picking a new avatar on iPhone",
        "priority": "High",
        "problem": "Trying to update my avatar makes the whole app shut down. "
        "It happens every time, with both old and new pictures.",
        "steps": ["Go to account settings", "Tap the avatar to replace it", "Pick an image from the photo library"],
        "expected": "The new avatar is shown.",
        "actual": "The app quits back to the phone's home screen.",
        "environment": "iPhone 13 mini, iOS 18.0, app version 5.1.4",
    },
    {
        "summary": "Password reset email never arrives",
        "priority": "High",
        "problem": "Users who request a password reset do not receive the email, so they cannot get back "
        "into their account. Nothing is in the spam folder either.",
        "steps": ["On the login page click 'Forgot password?'", "Enter a registered email address",
                  "Wait 30 minutes and check the inbox and spam folder"],
        "expected": "A reset email arrives within a few minutes.",
        "actual": "No email arrives at all.",
        "environment": "Web app, tested with Gmail and Outlook addresses",
    },
    {
        "summary": "Users are logged out every 5 minutes on the web app",
        "priority": "High",
        "problem": "The session ends after about 5 minutes even while the user is actively working, "
        "so they have to log in again and unsaved form data is lost.",
        "steps": ["Log in to the web app", "Keep working normally, e.g. editing a form", "Wait about 5 minutes"],
        "expected": "The session stays active while the user is working.",
        "actual": "The user is sent back to the login page and unsaved changes are lost.",
        "environment": "Web app, Chrome 131 and Edge 131",
    },
    {
        "summary": "Two-factor code is rejected as expired right after it is sent",
        "priority": "High",
        "problem": "The 6-digit two-factor code sent by SMS is refused with 'Code expired' "
        "even when it is typed in within 10 seconds.",
        "steps": ["Log in with email and password on an account with two-factor enabled",
                  "Receive the SMS code", "Type the code immediately"],
        "expected": "The code is accepted and the user is logged in.",
        "actual": "'Code expired' is shown. A new code fails the same way.",
        "environment": "Web app and Android app 5.2.0",
    },
    {
        "summary": "Customer charged twice when refreshing the payment confirmation page",
        "priority": "Highest",
        "problem": "If the customer refreshes the page while the payment is processing, the card is "
        "charged a second time and two identical orders are created.",
        "steps": ["Pay for an order at checkout", "While 'Processing payment...' is shown, press F5",
                  "Check the order list and the card statement"],
        "expected": "Only one charge and one order.",
        "actual": "Two charges for the same amount and two identical orders.",
        "environment": "Web checkout, all browsers",
    },
    {
        "summary": "Coupon code is accepted but the discount is not applied to the total",
        "priority": "Medium",
        "problem": "Entering a valid coupon shows 'Coupon applied', but the order total does not change. "
        "Removing and re-adding the coupon works as a workaround.",
        "steps": ["Add items worth more than 50 EUR to the cart", "Enter coupon code SAVE10 and click Apply",
                  "Look at the order total"],
        "expected": "The total is reduced by 10%.",
        "actual": "'Coupon applied' is shown but the total stays the same.",
        "environment": "Web shop, Safari 18 and Chrome 131",
    },
    {
        "summary": "Invoice PDF shows the wrong VAT amount for EU customers",
        "priority": "Medium",
        "problem": "For customers in Germany and France the VAT line on the invoice PDF is too high, "
        "because shipping is taxed twice. The amount actually charged is correct.",
        "steps": ["Place an order with a German delivery address", "Open Orders and click Download invoice",
                  "Compare the VAT line with the order total"],
        "expected": "The VAT on the invoice matches the amount charged.",
        "actual": "The invoice shows a higher VAT amount than was charged.",
        "environment": "Web app, invoice generator, production",
    },
    {
        "summary": "Search returns no results when the query contains quotes",
        "priority": "Medium",
        "problem": "Any search that includes a quote character returns 'No results', even for product "
        "names that exist. Searching without the quotes works.",
        "steps": ["Open the search bar", 'Search for "red shoes" including the quote marks', "Look at the results"],
        "expected": "Products matching red shoes are listed.",
        "actual": "The page says 'No results'.",
        "environment": "Web app, all browsers",
    },
    {
        "summary": "Search results repeat the same products on page 2 and page 3",
        "priority": "Low",
        "problem": "When paging through search results, many products from page 2 appear again on page 3, "
        "and some products never show up at all.",
        "steps": ["Search for 'jacket'", "Go to page 2 and note the products", "Go to page 3"],
        "expected": "Every page shows different products.",
        "actual": "About half of page 3 repeats page 2.",
        "environment": "Web app and Android app 5.2.0",
    },
    {
        "summary": "Search takes 8 to 10 seconds for queries with more than three words",
        "priority": "Medium",
        "problem": "Short searches are fast, but searches with four or more words take 8-10 seconds "
        "before any results appear.",
        "steps": ["Open the search bar", "Search for 'blue waterproof hiking jacket men'",
                  "Measure the time until results appear"],
        "expected": "Results appear within 1-2 seconds.",
        "actual": "Results appear after 8-10 seconds.",
        "environment": "Web app, production, any browser",
    },
    {
        "summary": "Dashboard takes over 15 seconds to load for accounts with many projects",
        "priority": "High",
        "problem": "For accounts with more than 50 projects the dashboard shows a spinner for 15-20 seconds "
        "before anything appears. Smaller accounts load quickly.",
        "steps": ["Log in with an account that has 50+ projects", "Open the Dashboard", "Wait for the widgets to load"],
        "expected": "The dashboard loads in under 3 seconds.",
        "actual": "A loading spinner is shown for 15-20 seconds.",
        "environment": "Web app, Chrome 131, production",
    },
    {
        "summary": "Order history page fails with 504 Gateway Timeout",
        "priority": "High",
        "problem": "Customers with a long order history cannot open the Order history page. "
        "After about 30 seconds the browser shows '504 Gateway Timeout'.",
        "steps": ["Log in as a customer with more than 200 orders", "Open Account > Order history", "Wait"],
        "expected": "The list of past orders is shown.",
        "actual": "'504 Gateway Timeout' after about 30 seconds.",
        "environment": "Web app, production",
    },
    {
        "summary": "Android app crashes when rotating the phone during video playback",
        "priority": "High",
        "problem": "Turning the phone sideways while a product video is playing crashes the app.",
        "steps": ["Open any product with a video", "Start the video", "Rotate the phone to landscape"],
        "expected": "The video continues in full screen.",
        "actual": "The app crashes and restarts on the home screen.",
        "environment": "Android 14, app version 5.2.0, Samsung Galaxy S23",
    },
    {
        "summary": "Exporting orders to CSV fails with 500 Internal Server Error for large date ranges",
        "priority": "Medium",
        "problem": "Exporting orders for a full year fails with an error page. "
        "Exporting one month at a time works, so there is a workaround.",
        "steps": ["Open Admin > Orders", "Select a date range of 12 months", "Click Export to CSV"],
        "expected": "A CSV file with all orders is downloaded.",
        "actual": "The page shows '500 Internal Server Error' and no file is downloaded.",
        "environment": "Admin web app, production",
    },
    {
        "summary": "Text is unreadable in dark mode on the Settings page",
        "priority": "Low",
        "problem": "In dark mode, the labels on the Settings page are dark grey on a black background "
        "and very hard to read.",
        "steps": ["Turn on dark mode in the app", "Open Settings", "Look at the section labels"],
        "expected": "Labels are light colored and easy to read.",
        "actual": "Labels are dark grey on black.",
        "environment": "Android app 5.2.0 and iOS app 5.2.0",
    },
]


def build_description(bug):
    """Turn one sample bug into a multi-line description that reads like a real ticket."""
    lines = [bug["problem"], "Steps to reproduce:"]
    for number, step in enumerate(bug["steps"], start=1):
        lines.append(f"{number}. {step}")
    lines.append(f"Expected: {bug['expected']}")
    lines.append(f"Actual: {bug['actual']}")
    lines.append(f"Environment: {bug['environment']}")
    return "\n".join(lines)


def main():
    """Create every sample bug in Jira, skipping any whose summary already exists there."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # httpx logs every request at INFO; too noisy

    existing_summaries = {issue["summary"] for issue in jira_client.get_all_issues()}
    created = 0
    for bug in SAMPLE_BUGS:
        if bug["summary"] in existing_summaries:
            print(f"skipped (already in Jira): {bug['summary']}")
            continue
        jira_client.create_issue(bug["summary"], build_description(bug), bug["priority"], labels=[])
        created += 1
    print(f"done: created {created}, skipped {len(SAMPLE_BUGS) - created}")


if __name__ == "__main__":
    main()
