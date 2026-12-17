"""Exercise the current Higgsfield login panel without using real accounts."""
import unittest

from playwright.sync_api import sync_playwright

from app.services.higgsfield_login import has_higgsfield_login_dialog, start_higgsfield_microsoft_fallback


VIDEO = 'https://higgsfield.ai/ai/video?model=genjutsu-lite'
DEST = 'https://login.microsoftonline.com/common/oauth2/v2.0/authorize?state=test'


class MicrosoftFallbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(headless=True)

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.playwright.stop()

    def setUp(self):
        self.page = self.browser.new_page()
        self.page.route('**/*', lambda route: route.fulfill(content_type='text/html', body='<main></main>'))
        self.page.goto(VIDEO)
        self.page.set_content('''<div role="dialog"><h2>Get started with Higgsfield</h2>
          <button>Continue with Google</button><button>Continue with ChatGPT</button>
          <label><input type="checkbox">I agree to the Terms of Use</label></div>''')

    def tearDown(self):
        self.page.close()

    def install_clerk(self, *, enabled=True, target=DEST, loaded=True):
        self.page.evaluate('''([enabled, target, loaded]) => {
          window.calls = [];
          window.Clerk = {loaded, __internal_environment: {userSettings: {social: {oauth_microsoft: {enabled, authenticatable: true}}}},
            client: {signIn: {create: async options => {
              window.calls.push(options);
              return {firstFactorVerification: {externalVerificationRedirectURL: target ? new URL(target) : null}};
            }}}};
        }''', [enabled, target, loaded])

    def test_creates_fresh_request_and_opens_microsoft(self):
        self.install_clerk()
        self.page.route('https://login.microsoftonline.com/**', lambda route: route.fulfill(
            content_type='text/html', body='<p>Microsoft mock</p>'))
        self.assertTrue(has_higgsfield_login_dialog(self.page))
        # Capture request options before navigation clears the document.
        calls = []
        self.page.expose_function('recordOptions', lambda options: calls.append(options))
        self.page.evaluate('''() => { const original = Clerk.client.signIn.create;
            Clerk.client.signIn.create = async options => { await window.recordOptions(options); return original(options); }; }''')
        self.assertEqual(start_higgsfield_microsoft_fallback(self.page), 'started')
        self.assertTrue(self.page.url.startswith('https://login.microsoftonline.com/'))
        self.assertEqual(calls, [{'strategy': 'oauth_microsoft', 'redirectUrl': '/auth/sso-callback',
                                  'actionCompleteRedirectUrl': VIDEO}])

    def test_existing_button_takes_precedence(self):
        self.install_clerk()
        self.page.locator('[role=dialog]').evaluate("e => e.insertAdjacentHTML('beforeend', '<button>Continue with Microsoft</button>')")
        self.assertEqual(start_higgsfield_microsoft_fallback(self.page), 'button')
        self.assertEqual(self.page.evaluate('window.calls.length'), 0)

    def test_waits_when_clerk_is_not_ready_or_microsoft_disabled(self):
        self.assertEqual(start_higgsfield_microsoft_fallback(self.page), 'not_ready')
        self.install_clerk(enabled=False)
        self.assertEqual(start_higgsfield_microsoft_fallback(self.page), 'unavailable')
        self.assertEqual(self.page.evaluate('window.calls.length'), 0)

    def test_rejects_untrusted_redirects_without_navigation(self):
        for target in ('http://login.microsoftonline.com/common/oauth2/v2.0/authorize',
                       'https://login.microsoftonline.com.evil.test/common/oauth2/v2.0/authorize',
                       'https://login.microsoftonline.com/other', None):
            with self.subTest(target=target):
                self.install_clerk(target=target)
                self.assertEqual(start_higgsfield_microsoft_fallback(self.page), 'invalid')
                self.assertEqual(self.page.url, VIDEO)

    def test_missing_panel_or_clerk_failure_does_not_navigate(self):
        self.install_clerk()
        self.page.set_content('<button>Continue with Google</button>')
        self.assertEqual(start_higgsfield_microsoft_fallback(self.page), 'not_ready')
        self.page.set_content('<h2>Get started with Higgsfield</h2><button>Continue with Google</button>')
        self.page.evaluate('''() => { Clerk.client.signIn.create = async () => { throw Error('sensitive'); }; }''')
        self.assertEqual(start_higgsfield_microsoft_fallback(self.page), 'error')
        self.assertEqual(self.page.url, VIDEO)


if __name__ == '__main__':
    unittest.main()
