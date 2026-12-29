import type { Page } from '@playwright/test';

export async function mockBootstrap(page: Page) {
  await page.route('https://challenges.cloudflare.com/turnstile/v0/api.js*', route =>
    route.fulfill({
      contentType: 'application/javascript',
      body: 'window.turnstile = { render: () => "mock-widget", reset: () => {}, remove: () => {} };',
    })
  );
  await page.route('**/api/v1/me/quota', route => {
    const auth = route.request().headers()['authorization'];
    if (!auth) {
      return route.fulfill({
        status: 401,
        json: { success: false, error: 'Authentication required.' },
      });
    }
    return route.fulfill({
      status: 200,
      json: {
        role: 'registered', limit: 50, used: 0, remaining: 50,
        reset_at: new Date(Date.now() + 86400000).toISOString(),
      },
    });
  });
}
