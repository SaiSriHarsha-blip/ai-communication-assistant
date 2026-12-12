import { test, expect, type Page } from '@playwright/test';

const MOCK_TURNSTILE_SCRIPT = `
window.__turnstileRenderCount = 0;
window.turnstile = {
  render: function(container, options) {
    window.__turnstileRenderCount += 1;
    window.__turnstileOptions = options;
    container.innerHTML = '';
    const verifyBtn = document.createElement('button');
    verifyBtn.type = 'button';
    verifyBtn.textContent = 'Mock Turnstile Verify';
    verifyBtn.onclick = function() {
      options.callback('mock-cf-turnstile-token-' + window.__turnstileRenderCount);
    };
    const expireBtn = document.createElement('button');
    expireBtn.type = 'button';
    expireBtn.textContent = 'Mock Turnstile Expire';
    expireBtn.onclick = function() {
      options['expired-callback']();
    };
    container.appendChild(verifyBtn);
    container.appendChild(expireBtn);
    return 'mock-widget-' + window.__turnstileRenderCount;
  },
  reset: function() {},
  remove: function() {}
};
`;

const MOCK_SUCCESS_GENERATION = {
  original_message: 'Can we meet tomorrow at 10 AM to discuss?',
  messages: [
    { style: 'Professional', text: 'Hi, could we meet tomorrow at 10 AM?' },
    { style: 'Friendly', text: 'Hey! Free tomorrow at 10 AM?' },
    { style: 'Short', text: 'Meet tomorrow at 10 AM?' },
  ],
  detected_platform: 'whatsapp',
  detected_relationship: 'colleague',
  detected_language: 'english',
  detected_tone: 'professional',
};

async function mockTurnstileScript(page: Page) {
  await page.route(
    'https://challenges.cloudflare.com/turnstile/v0/api.js*',
    async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/javascript',
        body: MOCK_TURNSTILE_SCRIPT,
      });
    }
  );
}

test.describe('MessagePilot Guest Auth & Quota Integration', () => {
  test('should verify guest via Turnstile, set HttpOnly cookie, display quota, and refresh after generation', async ({
    page,
  }) => {
    let hasGuestCookie = false;
    let guestUsed = 0;
    let guestSessionCalls = 0;
    let capturedTurnstileBody: Record<string, unknown> | null = null;

    await mockTurnstileScript(page);

    await page.route('**/api/v1/auth/guest-session', async (route) => {
      guestSessionCalls += 1;
      capturedTurnstileBody = route.request().postDataJSON() as Record<
        string,
        unknown
      >;
      hasGuestCookie = true;
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        headers: {
          'Set-Cookie': 'mp_guest=mock-signed-jwt; Path=/; HttpOnly; SameSite=Lax',
        },
        body: JSON.stringify({
          authenticated: true,
          role: 'guest',
          guest_id: 'guest-e2e-1',
          expires_in: 86400,
        }),
      });
    });

    await page.route('**/api/v1/me/quota', async (route) => {
      const cookieHeader = route.request().headers()['cookie'] || '';
      if (!hasGuestCookie && !cookieHeader.includes('mp_guest=')) {
        await route.fulfill({
          status: 401,
          contentType: 'application/json',
          body: JSON.stringify({ success: false, error: 'Authentication required.' }),
        });
        return;
      }

      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          role: 'guest',
          limit: 5,
          used: guestUsed,
          remaining: 5 - guestUsed,
          reset_at: '2026-11-30T00:00:00Z',
        }),
      });
    });

    await page.route('**/api/v1/generate-message', async (route) => {
      guestUsed += 1;
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify(MOCK_SUCCESS_GENERATION),
      });
    });

    await page.goto('/');

    // 1. Unauthenticated guest sees Turnstile verification card
    await expect(page.getByTestId('guest-verification-card')).toBeVisible();
    await expect(page.getByTestId('turnstile-widget')).toBeVisible();

    // 2. Complete mocked Turnstile challenge
    await page.getByRole('button', { name: 'Mock Turnstile Verify' }).click();

    // 3 & 4. Guest session created and quota fetched & displayed
    await expect(page.getByTestId('quota-status-banner')).toBeVisible();
    await expect(page.getByTestId('quota-usage-text')).toHaveText(
      '0 / 5 used (5 remaining)'
    );
    await expect(
      page.getByRole('link', { name: 'Create an account for 50/day' })
    ).toBeVisible();
    expect(capturedTurnstileBody).toEqual({
      turnstile_token: 'mock-cf-turnstile-token-1',
    });
    expect(guestSessionCalls).toBe(1);

    // 5. Generate message and verify quota refreshes from API
    const rawMessage = page.getByLabel('Raw Message');
    await rawMessage.fill('Can we meet tomorrow at 10 AM to discuss?');
    await expect(rawMessage).toHaveValue(
      'Can we meet tomorrow at 10 AM to discuss?'
    );
    await page.getByRole('button', { name: /Generate/ }).last().click();

    await expect(
      page.getByText('Messages Generated Successfully!')
    ).toBeVisible();
    await expect(page.getByTestId('quota-usage-text')).toHaveText(
      '1 / 5 used (4 remaining)'
    );

    // 6. Reloading reuses existing valid guest cookie without calling guest-session again
    await page.reload();
    await expect(page.getByTestId('quota-usage-text')).toHaveText(
      '1 / 5 used (4 remaining)'
    );
    expect(guestSessionCalls).toBe(1);
  });

  test('should handle expired Turnstile token and require a fresh challenge', async ({
    page,
  }) => {
    await mockTurnstileScript(page);

    await page.route('**/api/v1/me/quota', async (route) => {
      await route.fulfill({
        status: 401,
        contentType: 'application/json',
        body: JSON.stringify({ success: false, error: 'Authentication required.' }),
      });
    });

    await page.goto('/');
    await expect(page.getByTestId('guest-verification-card')).toBeVisible();

    await page.getByRole('button', { name: 'Mock Turnstile Expire' }).click();

    await expect(
      page.getByText('Verification expired. Please complete the challenge again.')
    ).toBeVisible();
    await expect(page.getByTestId('guest-verification-card')).toBeVisible();
  });

  test('should display quota exhaustion state and disable generation when remaining is 0', async ({
    page,
  }) => {
    await mockTurnstileScript(page);

    await page.route('**/api/v1/me/quota', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          role: 'guest',
          limit: 5,
          used: 5,
          remaining: 0,
          reset_at: '2026-11-30T00:00:00Z',
        }),
      });
    });

    await page.goto('/');

    await expect(page.getByTestId('quota-usage-text')).toHaveText(
      '5 / 5 used (0 remaining)'
    );
    await expect(
      page.getByText('You have reached your daily guest limit.')
    ).toBeVisible();
    await expect(page.getByRole('button', { name: /Generate/ }).last()).toBeDisabled();
  });

  test('registered user retains Bearer auth, sees 50/day quota, and never triggers guest-session', async ({
    page,
  }) => {
    let guestSessionCalled = false;
    let quotaAuthHeader: string | undefined;

    await page.route('**/auth/v1/token*', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          access_token: 'registered.jwt.token',
          token_type: 'bearer',
          expires_in: 3600,
          expires_at: Math.floor(Date.now() / 1000) + 3600,
          refresh_token: 'mock-refresh',
          user: {
            id: '00000000-0000-0000-0000-000000000123',
            aud: 'authenticated',
            role: 'authenticated',
            email: 'pro@example.com',
          },
        }),
      });
    });

    await page.route('**/api/v1/auth/guest-session', async (route) => {
      guestSessionCalled = true;
      await route.abort();
    });

    await page.route('**/api/v1/me/quota', async (route) => {
      quotaAuthHeader = route.request().headers()['authorization'];
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          role: 'registered',
          limit: 50,
          used: 3,
          remaining: 47,
          reset_at: '2026-11-30T00:00:00Z',
        }),
      });
    });

    await page.goto('/login');
    const emailInput = page.getByLabel('Email');
    await expect(async () => {
      await emailInput.fill('pro@example.com');
      await expect(emailInput).toHaveValue('pro@example.com');
    }).toPass({ timeout: 10000 });
    await page.getByLabel('Password').fill('password123');
    await page.getByRole('button', { name: 'Log in' }).click();

    await page.waitForURL('**/');
    await expect(page.getByTestId('quota-usage-text')).toHaveText(
      '3 / 50 used (47 remaining)'
    );
    await expect(page.getByTestId('guest-verification-card')).toBeHidden();
    expect(quotaAuthHeader).toBe('Bearer registered.jwt.token');
    expect(guestSessionCalled).toBe(false);
  });

  test('should complete full guest generation with context controls, loading, copy, and error retry', async ({
    page,
  }) => {
    let guestUsed = 0;
    let generateCalls = 0;
    let capturedBody: Record<string, unknown> | null = null;

    await mockTurnstileScript(page);

    await page.route('**/api/v1/auth/guest-session', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        headers: {
          'Set-Cookie': 'mp_guest=mock-signed-jwt; Path=/; HttpOnly; SameSite=Lax',
        },
        body: JSON.stringify({
          authenticated: true,
          role: 'guest',
          guest_id: 'guest-full-flow',
          expires_in: 86400,
        }),
      });
    });

    await page.route('**/api/v1/me/quota', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          role: 'guest',
          limit: 5,
          used: guestUsed,
          remaining: 5 - guestUsed,
          reset_at: '2026-11-30T00:00:00Z',
        }),
      });
    });

    await page.route('**/api/v1/generate-message', async (route) => {
      generateCalls += 1;
      capturedBody = route.request().postDataJSON() as Record<string, unknown>;

      if (generateCalls === 1) {
        await new Promise((resolve) => setTimeout(resolve, 150));
        await route.fulfill({
          status: 500,
          contentType: 'application/json',
          body: JSON.stringify({
            success: false,
            error: 'Temporary generation error.',
          }),
        });
        return;
      }

      guestUsed += 1;
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          original_message: 'Could we reschedule our 1:1 to tomorrow?',
          messages: [
            {
              style: 'Professional',
              text: 'Hi, could we reschedule our 1:1 to tomorrow?',
            },
            {
              style: 'Friendly',
              text: 'Hey! Could we move our 1:1 to tomorrow?',
            },
            {
              style: 'Short',
              text: 'Move 1:1 to tomorrow?',
            },
          ],
          detected_platform: 'linkedin',
          detected_relationship: 'manager',
          detected_language: 'english',
          detected_tone: 'respectful',
        }),
      });
    });

    await page.goto('/');
    await expect(page.getByTestId('quota-usage-text')).toHaveText(
      '0 / 5 used (5 remaining)'
    );

    const rawMessage = page.getByLabel('Raw Message');
    await expect(async () => {
      await rawMessage.fill('Could we reschedule our 1:1 to tomorrow?');
      await expect(rawMessage).toHaveValue(
        'Could we reschedule our 1:1 to tomorrow?'
      );
    }).toPass({ timeout: 10000 });

    await page.getByLabel('Target Platform').selectOption('linkedin');
    await page.getByRole('button', { name: /Additional Context/ }).click();
    await page.getByLabel('Relationship (Optional)').selectOption('manager');
    await page.getByLabel('Tone (Optional)').selectOption('respectful');
    await page.getByLabel('Language').selectOption('english');

    await page.getByRole('button', { name: /Generate/ }).last().click();

    // Verify loading state while request is in flight
    await expect(
      page.getByRole('button', { name: /Generating/ })
    ).toBeDisabled();

    // First call returns 500 error
    await expect(
      page.getByText('Generation Error', { exact: true })
    ).toBeVisible();
    await expect(page.getByText('Temporary generation error.')).toBeVisible();

    // Retry succeeds
    await page.getByRole('button', { name: 'Retry' }).click();
    await expect(
      page.getByText('Messages Generated Successfully!')
    ).toBeVisible();
    await expect(page.getByTestId('quota-usage-text')).toHaveText(
      '1 / 5 used (4 remaining)'
    );

    expect(capturedBody).toMatchObject({
      message: 'Could we reschedule our 1:1 to tomorrow?',
      platform: 'linkedin',
      relationship: 'manager',
      tone: 'respectful',
      language: 'english',
    });

    // Verify copy functionality on a generated variant
    try {
      await page.context().grantPermissions(['clipboard-write']);
    } catch {
      // Firefox/WebKit do not support or require clipboard-write grant
    }
    await page
      .getByRole('button', { name: 'Copy Professional variant' })
      .click();
    await expect(page.getByText('Copied', { exact: true })).toBeVisible();
  });
});
